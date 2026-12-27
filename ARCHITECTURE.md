# Tomato Live - Architecture Documentation

## 1. System Architecture Diagram

```mermaid
graph TB
    subgraph "Client Layer"
        C1[Customer App]
        C2[Restaurant Dashboard]
        C3[Rider App]
        C4[Admin Panel]
    end

    subgraph "API Gateway"
        GW[FastAPI Application]
    end

    subgraph "Core Services"
        AS[Auth Service]
        OS[Order Service]
        DS[Dispatch Service]
        RS[Rider Service]
        LS[Location Service]
        TS[Tracking Service]
        ES[ETA Service]
        PS[Payment Service]
        AI[AI Support Service]
    end

    subgraph "Background Workers"
        DW[Dispatch Worker]
        OW[Offline Worker]
    end

    subgraph "Data Layer"
        PG[(PostgreSQL + PostGIS)]
        RD[(Redis)]
    end

    C1 --> GW
    C2 --> GW
    C3 --> GW
    C4 --> GW

    GW --> AS
    GW --> OS
    GW --> RS
    GW --> LS
    GW --> TS
    GW --> PS
    GW --> AI

    DS --> DW
    LS --> OW

    AS --> PG
    OS --> PG
    DS --> PG
    DS --> RD
    RS --> PG
    LS --> PG
    LS --> RD
    TS --> PG
    ES --> PG
    PS --> PG
    AI --> PG
</mermaid>

## 2. Module Responsibilities

### API Layer (`app/api/`)
- **auth.py**: Registration, login, token refresh
- **orders.py**: Order CRUD, status transitions, idempotency
- **riders.py**: Location ingestion, offer management, acceptance
- **payments.py**: Webhook handling with HMAC verification
- **support.py**: AI-powered customer support
- **evaluation.py**: Test actor generation, offer inspection

### Core (`app/core/`)
- **config.py**: Pydantic Settings management
- **database.py**: SQLAlchemy async engine, session management
- **security.py**: JWT, password hashing, webhook verification
- **exceptions.py**: Structured error responses
- **logging.py**: Structured JSON logging with structlog

### Models (`app/models/`)
- **User**: Base user with roles (customer, restaurant, rider, admin)
- **Rider**: Rider profile with capacity, load, status
- **Order**: Order with state machine, geospatial fields
- **RiderLocation**: Location history with timestamps
- **Offer**: Dispatch offer with expiry, sequence number
- **Payment**: Payment records with webhook event IDs
- **IdempotencyKey**: Deduplication for order creation
- **OrderTracking**: Real-time tracking state for SSE

### Services (`app/services/`)
- **LocationService**: Redis GEO + PostGIS hybrid for nearest rider queries
- **OrderService**: Order lifecycle, idempotency, state transitions
- **DispatchService**: Core assignment logic, offer creation, expiry handling
- **RiderService**: Rider availability, capacity management
- **TrackingService**: SSE connection management, event broadcasting
- **ETAService**: Haversine-based ETA calculation
- **PaymentService**: Webhook processing, idempotency
- **AISupportService**: Tool-calling AI with deterministic functions

### Workers (`app/workers/`)
- **DispatchWorker**: Background loops for dispatch, expiry, redispatch

## 3. Database Schema and Relationships

```mermaid
erDiagram
    USERS ||--o{ ORDERS : "customer"
    USERS ||--o{ ORDERS : "restaurant"
    USERS ||--o{ ORDERS : "rider"
    USERS ||--|| RIDERS : "profile"
    USERS ||--o{ IDEMPOTENCY_KEYS : "owner"
    
    RIDERS ||--o{ RIDER_LOCATIONS : "locations"
    RIDERS ||--o{ OFFERS : "offers"
    
    ORDERS ||--o{ OFFERS : "offers"
    ORDERS ||--o{ PAYMENTS : "payments"
    ORDERS ||--|| ORDER_TRACKING : "tracking"
    
    USERS {
        string id PK
        string email UK
        string phone UK
        string password_hash
        string full_name
        enum role
        boolean is_active
        datetime created_at
        datetime updated_at
    }
    
    RIDERS {
        string id PK,FK
        string user_id UK
        int capacity
        int current_load
        enum status
        string vehicle_type
        string license_plate
        datetime last_location_update
    }
    
    ORDERS {
        string id PK
        string customer_id FK
        string restaurant_id FK
        string rider_id FK
        enum status
        decimal total
        string currency
        decimal pickup_lat
        decimal pickup_lng
        decimal dropoff_lat
        decimal dropoff_lng
        text pickup_address
        text dropoff_address
        text notes
        string idempotency_key UK
        datetime created_at
        datetime accepted_at
        datetime ready_at
        datetime picked_up_at
        datetime delivered_at
        datetime cancelled_at
    }
    
    RIDER_LOCATIONS {
        string id PK
        string rider_id FK
        decimal latitude
        decimal longitude
        float accuracy
        float heading
        float speed
        datetime timestamp
    }
    
    OFFERS {
        string id PK
        string order_id FK
        string rider_id FK
        enum status
        int sequence_number
        datetime expires_at
        datetime accepted_at
    }
    
    PAYMENTS {
        string id PK
        string order_id FK
        decimal amount
        string currency
        enum status
        string provider
        string provider_payment_id
        string provider_event_id UK
        text raw_payload
    }
    
    IDEMPOTENCY_KEYS {
        string key PK
        string user_id FK
        string request_hash
        int response_status
        text response_body
        datetime expires_at
    }
    
    ORDER_TRACKING {
        string id PK
        string order_id FK UK
        decimal rider_latitude
        decimal rider_longitude
        float rider_heading
        float rider_speed
        int eta_seconds
        datetime last_location_update
    }
```

## 4. Order Lifecycle

```
PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED
                ↓          ↓          ↓
             CANCELLED  CANCELLED  CANCELLED
```

### State Transitions

| Current State | Valid Next States |
|---------------|-------------------|
| PLACED | ACCEPTED, CANCELLED |
| ACCEPTED | READY, CANCELLED |
| READY | PICKED_UP, CANCELLED |
| PICKED_UP | DELIVERED, CANCELLED |
| DELIVERED | (terminal) |
| CANCELLED | (terminal) |

### Transition Triggers

- **PLACED → ACCEPTED**: Successful signed payment webhook (`POST /api/payments/webhook`), or `POST /api/orders/:id/status` by the restaurant **only after** a `Payment(status=SUCCEEDED)` record exists (otherwise returns `402 PAYMENT_REQUIRED`).
- **ACCEPTED → READY**: Restaurant marks food ready.
- **READY (assigned)**: Rider accepts a dispatch offer — this sets `order.rider_id` and reserves rider capacity while leaving `order.status == READY`.
- **READY → PICKED_UP**: Explicit transition by the assigned rider upon physical pickup.
- **PICKED_UP → DELIVERED**: Explicit transition by the assigned rider; releases rider capacity.
- **CANCELLED**: Allowed for customer or restaurant (`admin` allowed any legal transition); releases rider capacity if a rider was already assigned (both `READY` and `PICKED_UP` states).

## 5. Dispatch Lifecycle

```mermaid
sequenceDiagram
    participant Order
    participant DispatchService
    participant LocationService
    participant Rider
    participant Offer

    Order->>DispatchService: Order becomes READY
    DispatchService->>LocationService: Find nearest riders (5km)
    LocationService-->>DispatchService: List of eligible riders
    loop For each rider (by distance, expanding search 50 -> 200 -> 1000)
        DispatchService->>Offer: Create offer (30s expiry)
        DispatchService->>Rider: Notify (offer available via polling)
        alt Rider accepts within 30s
            Rider->>Offer: Accept (atomic CAS)
            Offer->>Order: Assign rider_id, reserve capacity (keep status READY)
            DispatchService->>Offer: Cancel other pending offers
            Rider->>Order: Explicit READY -> PICKED_UP on physical pickup
        else Timeout
            Offer->>Offer: EXPIRED
            DispatchService->>DispatchService: Try next eligible rider
        end
    end
```

### Dispatch Guarantees

1. **PostgreSQL is the durable work list**: `DispatchWorker` polls `orders WHERE status = 'READY' AND rider_id IS NULL` using `SELECT ... FOR UPDATE SKIP LOCKED`. **Redis is not the order queue** — losing Redis never loses an order or a dispatch job.
2. **One order → One rider**: Atomic conditional `UPDATE` on `offers` (`status='pending' AND expires_at > now`) plus locked `Order` row and cancellation of competing `pending` offers in the same transaction.
3. **Capacity enforcement**: `rider.current_load + active_unexpired_pending_offers < rider.capacity` checked under a locked `Rider` row (`FOR UPDATE SKIP LOCKED`).
4. **Expanding nearest-rider search**: Candidate lookup expands `50 → 200 → 1000` within `DISPATCH_SEARCH_RADIUS_KM` (stopping early when fewer than `search_limit` riders exist) so >50 ineligible or stale riders never hide a free eligible rider.
5. **Expiry & redispatch**: Background worker bulk-expires overdue offers and re-dispatches to the next eligible rider (excluding riders with prior `expired` or `rejected` offers for the same `order_id`).

## 6. Rider Offer Lifecycle

```
PENDING → ACCEPTED → (order stays READY, rider_id assigned) → explicit READY → PICKED_UP
    ↓
EXPIRED → (redispatch to next eligible rider)
    ↓
CANCELLED (when another offer accepted)
```

### Offer Properties

- **sequence_number**: Incremental per order (1, 2, 3...)
- **expires_at**: `created_at + 30 seconds`
- **accepted_at**: Timestamp when rider accepts
- **Status transitions**: PENDING → ACCEPTED/EXPIRED/REJECTED/CANCELLED

## 7. Concurrency Control Strategy

### Database-Level Mechanisms

1. **Unique Constraints**
   - `orders.idempotency_key` - prevents duplicate orders
   - `payments.provider_event_id` - prevents duplicate webhook processing
   - `offers (order_id, status)` partial index - one active offer per order

2. **Row-Level Locking**
   ```sql
   SELECT * FROM riders WHERE id = ? FOR UPDATE
   ```
   Used when assigning rider to prevent double-booking

3. **Atomic Updates**
   ```sql
   UPDATE riders SET current_load = current_load + 1 
   WHERE id = ? AND current_load < capacity
   ```
   Returns 0 rows if capacity exceeded

4. **Transactional Boundaries**
   - Offer creation + rider load increment = single transaction
   - Offer acceptance + order assignment + other offer cancellation = single transaction

### Redis-Level Mechanisms

- **GEO index (`riders:locations`)**: `GEOADD riders:locations` for O(log N) nearest-neighbor candidate lookup.
- **Per-rider freshness ZSET (`riders:last_update`)**: Sorted set storing Unix timestamps per rider, pipelined with `GEOADD`. Freshness is checked via batched `ZMSCORE`, and stale riders silent >60s are explicitly marked `OFFLINE` and evicted by `DispatchWorker._offline_loop()` (every 15s) — not by a whole-key TTL.
- **Cross-process SSE Pub/Sub (`order:{order_id}:events`)**: Best-effort broadcast bridge across API workers with `_origin` deduplication. Redis is **not** used as the durable order queue.

### Worker Concurrency

- **DispatchWorker**: Single instance recommended, or use Redis distributed lock for leader election
- **Concurrency setting**: `DISPATCH_WORKER_CONCURRENCY=5` for parallel order processing

## 8. Idempotency Implementation

### Order Creation

Idempotency keys are **user-scoped** via composite PK `(user_id, key)` on `idempotency_keys` and unique `(customer_id, idempotency_key)` on `orders` (migration `002`), paired with a SHA-256 hash of the canonical JSON request body:

- **Same user + same key + same payload:** Replays the original `201 Created` order response (safe retry).
- **Same user + same key + different payload:** Returns `409 Conflict` (`IDEMPOTENCY_CONFLICT`).
- **Different users + same key:** Completely independent; both succeed.
- **Concurrent race:** Both `flush()` and `commit()` execute inside `try/except IntegrityError`, checking `constraint_name` so unrelated FK errors are never masked.

### Payment Webhook

```
Payment Provider           Server
  │                         │
  ├── POST /webhook ───────►│
  │   X-Signature: sig      │
  │                         ├── Verify HMAC-SHA256
  │                         ├── SELECT * FROM payments WHERE provider_event_id = event.id
  │                         │   ├─ Found → 200 OK (duplicate)
  │                         │   └─ Not found → process
  │                         ├── INSERT INTO payments (provider_event_id=event.id, ...)
  │                         ├── UPDATE orders SET status=ACCEPTED WHERE status=PLACED
  │                         └── COMMIT
  │◄── 200 OK ──────────────│
```

## 9. Location Storage Strategy

### Dual-Write Pattern

```
Rider App → POST /api/riders/:id/location
                │
                ├── PostgreSQL (rider_locations table)
                │   - Full history, audit trail
                │   - PostGIS index for complex queries
                │
                └── Redis (GEO + freshness ZSET)
                    - Real-time nearest neighbor (riders:locations)
                    - Per-rider Unix timestamp (riders:last_update)
                    - Stale riders (>60s silent) evicted by offline_loop
```

### Query Strategy

1. **Primary**: Redis `GEORADIUS` - sub-millisecond, approximate
2. **Fallback**: PostGIS `ST_Distance` - exact, consistent
3. **Offline detection**: Redis sorted set `riders:last_update` + background worker

### Data Validation

- Latitude: -90 to 90, 6 decimal places
- Longitude: -180 to 180, 6 decimal places
- Timestamp: Within 10 seconds of server time
- Reject invalid coordinates with 422

## 10. Real-Time Tracking Strategy

### Server-Sent Events (SSE)

```
Client                          Server
  │                               │
  ├── GET /api/orders/:id/track ──►│
  │   Accept: text/event-stream   │
  │                               ├── Authenticate, authorize
  │                               ├── Create queue, subscribe
  │                               ├── Send current state
  │◄── event: status_update ──────│
  │   data: {...}                 │
  │                               │
  │◄── event: location_update ────│ (rider moves)
  │   data: {...}                 │
  │                               │
  │◄── event: eta_update ─────────│ (ETA recalculated)
  │   data: {...}                 │
  │                               │
  ├── (disconnect) ──────────────►│
  │                               ├── Unsubscribe, cleanup queue
```

### Connection Management & Cross-Process Bridge

- Per-order subscription map: `order_id → Set[asyncio.Queue]`
- Max queue size: 100 events (drop oldest on overflow)
- Heartbeat: Comment line `:keepalive` every 15 seconds
- Graceful cleanup of empty queues/locks on disconnect
- **Short-circuit optimization:** Skips DB queries when no local SSE subscriber is attached
- **Redis Pub/Sub bridge:** Publishes events tagged with `_origin` to `order:{order_id}:events` and runs a `PSUBSCRIBE order:*:events` listener in non-test app lifespan, ignoring self-originated events to prevent duplicates
- **Proxy streaming:** Caddy uses `flush_interval -1` so SSE events flush immediately without buffering

### Event Types

1. **status_update**: Order state changed
2. **location_update**: Rider position changed
3. **eta_update**: ETA recalculated (throttled to 10s)

## 11. ETA Calculation Strategy

### Algorithm

```python
def haversine(lat1, lon1, lat2, lon2):
    R = 6371  # Earth radius in km
    # ... haversine formula ...
    return distance_km

eta_seconds = (distance_km / AVG_SPEED_KMH) * 3600
```

### Parameters

- **AVG_SPEED_KMH**: 25 km/h (urban default, configurable)
- **Minimum ETA**: 60 seconds
- **Update frequency**: On rider location change (throttled)

### Limitations (Documented)

- Straight-line distance, not road network
- Fixed average speed, no traffic data
- No rider behavior modeling (breaks, multi-order)
- Future: OSRM integration, historical data, ML model

## 12. Payment Verification

### Webhook Flow

```
1. Receive POST /api/payments/webhook
2. Read raw request body (bytes)
3. Parse X-Signature header: t=timestamp,v1=signature
4. Verify: HMAC-SHA256(secret, "t.raw_body") == v1
5. Check timestamp within 5 minutes (replay protection)
6. Check provider_event_id not already processed
7. Verify order_id exists, amount matches order.total
8. Insert payment record, update order status
9. Return 200 OK
```

### Security

- **Constant-time comparison**: `hmac.compare_digest()`
- **Raw body verification**: Must use unparsed bytes
- **Idempotency**: `provider_event_id` unique constraint
- **Amount validation**: Float comparison with 0.01 tolerance

## 13. AI Tool Architecture

### Tool Definitions

```python
TOOLS = [
    {
        "name": "get_order_status",
        "description": "Get current order status and timestamps",
        "parameters": {"order_id": "string"}
    },
    {
        "name": "get_order_tracking",
        "description": "Get real-time rider location and ETA",
        "parameters": {"order_id": "string"}
    },
    {
        "name": "get_rider_location",
        "description": "Get rider's last known location",
        "parameters": {"rider_id": "string"}
    },
    {
        "name": "get_order_eta",
        "description": "Calculate ETA for order",
        "parameters": {"order_id": "string"}
    },
    {
        "name": "get_delay_reason",
        "description": "Classify delay reason for order",
        "parameters": {"order_id": "string"}
    }
]
```

### Execution Flow

- **Default / deployed (`AI_PROVIDER=mock`):** Deterministic read-only routing directly over the backend database tools (`get_order_status`, `get_rider_location`, `get_order_eta`, `classify_delay_reason`). No external LLM call is made.
- **Optional LLM mode (`AI_PROVIDER=openai` + `AI_API_KEY`):** Uses `openai.AsyncOpenAI` tool calling strictly constrained to those same read-only database tools, falling back honestly to deterministic tool routing if the LLM is unavailable or unconfigured.

### Grounding Guarantees

- All status, ETA, and delay explanations come from live PostgreSQL queries — the assistant never invents order states.
- If order data is unavailable, it returns an explicit unavailable response.

## 14. Failure Handling

### Database Failures

- **Connection pool exhaustion**: `pool_pre_ping=True`, circuit breaker
- **Deadlocks**: Retry with exponential backoff (max 3)
- **Constraint violations**: Map to appropriate HTTP errors

### Redis Failures

- **Connection loss**: Fallback to PostGIS queries
- **GEO index unavailable**: Log warning, use database
- **Pub/Sub loss**: SSE continues with DB polling fallback

### Worker Failures

- **DispatchWorker crash**: Kubernetes/Docker restart policy
- **Offer expiry missed**: Idempotent redispatch on startup
- **Partial dispatch**: Transaction rollback, order stays READY

### Network Partitions

- **Client disconnect**: SSE cleanup, no duplicate delivery
- **Rider app offline**: Location TTL expires, rider marked offline
- **Webhook timeout**: Payment provider retries, idempotency handles duplicates

## 15. Scaling Considerations

### Horizontal Scaling

| Component | Strategy |
|-----------|----------|
| API Server | Stateless, multiple replicas behind LB |
| DispatchWorker | Single leader (Redis lock) or partitioned by zone |
| PostgreSQL | Read replicas for tracking queries |
| Redis | Cluster mode for GEO sharding |

### Future Work / Unverified Scalability Targets

The following targets represent **future engineering goals** beyond what has been benchmarked so far (see Section 19 & Section 21 for measured results):

- **Order creation:** `< 100ms p99` (measured on `t3.small` HTTPS: `194.8 ms p50`, `337.6 ms p95`)
- **Location ingest:** `< 50ms p99` (measured on `t3.small` HTTPS: `193.0 ms p50`, `386.3 ms p95`)
- **Dispatch decision:** `< 200ms p99`
- **SSE latency:** `< 100ms` end-to-end
- **Concurrent riders:** `10,000+` with sharded Redis GEO / zone partitioning (verified locally up to `500` riders / `1,000` orders in `48.43 s`)

### Bottleneck Mitigation

- **Dispatch contention**: Partition by geographic zone
- **Location writes**: Batch inserts, async Redis
- **SSE connections**: Connection pooling, event throttling

## 16. Security Considerations

### Authentication

- JWT with 30min access, 7d refresh tokens
- bcrypt with cost factor 12
- Token rotation on refresh

### Authorization

- Role-based access control (RBAC)
- Resource ownership checks (customer/restaurant/rider)
- Admin bypass for all resources

### Data Protection

- No PII in logs (structlog processors)
- Passwords never logged
- HTTPS enforced in production
- CORS configured for specific origins

### Injection Prevention

- SQLAlchemy ORM (parameterized queries)
- Pydantic validation on all inputs
- Raw body only for webhook verification

## 17. Technology Trade-offs

| Decision | Rationale | Alternative Considered |
|----------|-----------|------------------------|
| FastAPI vs Django | Async native, OpenAPI auto-gen, performance | Django (more batteries, sync) |
| PostgreSQL + PostGIS vs MongoDB | ACID, relational integrity, geospatial | MongoDB (flexible schema) |
| Redis GEO vs Pure PostGIS | Sub-ms nearest neighbor, TTL support | Pure PostGIS (consistent, slower) |
| SSE vs WebSocket | Simpler, HTTP/2 compatible, auto-reconnect | WebSocket (bidirectional, more complex) |
| SQLAlchemy 2.0 vs Raw SQL | Type safety, migration support, async | Raw SQL (max control) |
| Modular Monolith vs Microservices | Simpler deployment, transactions, debugging | Microservices (independent scaling) |
| Background Worker vs Celery | No extra broker, simpler, sufficient for scale | Celery (distributed task queue) |
| Pydantic v2 vs v1 | Performance, strict mode, better errors | v1 (legacy) |

---

*Document version: 2.0 (Submission)*
*Last updated: 2026-12-26*


---

## 17b. Hardened Runtime Architecture

### Service Decomposition
- `DispatchEngine` (`app/services/dispatch_engine.py`): locks `READY` orders (`FOR UPDATE SKIP LOCKED`), selects nearest eligible riders accounting for `current_load + active_unexpired_pending_offers < capacity`.
- `OfferManager` (`app/services/offer_manager.py`): creates offers under locked `Rider` rows, performs atomic compare-and-swap offer acceptance, cancels competing pending offers, and bulk-expires overdue offers.
- `RedispatchService` (`app/services/redispatch_service.py`): re-dispatches distinct `READY` orders with expired offers and no active offer.
- `DispatchService` (`app/services/dispatch_service.py`): thin backward-compatible facade delegating to the three focused services above.
- `RiderStateMachine` (`app/services/rider_state.py`): single source of truth for `OFFLINE <-> ONLINE <-> BUSY` transitions.

### Lock Ordering Invariant
To prevent deadlocks under concurrent dispatch and API requests, locks are always acquired in strict order:
1. `offers` (atomic conditional `UPDATE ... RETURNING order_id` during acceptance)
2. `orders` (`SELECT ... FOR UPDATE` / `SKIP LOCKED`)
3. `riders` (`SELECT ... FOR UPDATE` / `SKIP LOCKED`)

### Redis Key Schema
| Key / Channel | Type | Purpose |
|---|---|---|
| `riders:locations` | GEO set | Rider longitude/latitude for nearest-neighbor queries |
| `riders:last_update` | Sorted Set (ZSET) | Per-rider Unix epoch timestamp for freshness filtering (`ZMSCORE`) and stale eviction (`ZRANGEBYSCORE`) |
| `order:{order_id}:events` | Pub/Sub Channel | Best-effort cross-process broadcast for SSE tracking events |

PostgreSQL/PostGIS remains authoritative for rider status, history, capacity, order state, and idempotency. Redis accelerates lookup and cross-process event fan-out.


---

## 18. Edge-Case Prevention Matrix

Every critical correctness and security invariant is enforced at both the database and service layers and verified in `tests/` (`65/65` passing against isolated `tomato_live_test` + Redis DB `1`).

| Edge Case | How Tomato Live Prevents It | Key Files |
|---|---|---|
| **Double assignment (two riders accept same order)** | Atomic conditional `UPDATE offers SET status='accepted', accepted_at=:now WHERE id=:offer_id AND rider_id=:rider_id AND status='pending' AND expires_at > :now RETURNING order_id`. Then locks `Order` and `Rider` rows and cancels all competing `pending` offers in the same transaction. | `app/services/offer_manager.py` |
| **Late accept after 30s timeout** | The conditional `UPDATE` matches 0 rows when `expires_at <= now`. Re-reads the offer, transitions `PENDING -> EXPIRED`, and returns `409 OFFER_EXPIRED`. | `app/services/offer_manager.py` |
| **Two dispatch workers on same `READY` order** | `DispatchEngine.dispatch_order()` locks `Order` with `FOR UPDATE SKIP LOCKED` before checking existing offers. | `app/services/dispatch_engine.py` |
| **Pending-offer overbooking** | `find_eligible_riders()` counts unexpired `PENDING` offers (`current_load + active_pending < capacity`). `OfferManager.create_offer()` locks the `Rider` row (`FOR UPDATE SKIP LOCKED`) and re-verifies before insert. | `app/services/dispatch_engine.py`, `app/services/offer_manager.py` |
| **Expired offer re-offered to same rider** | `find_eligible_riders()` excludes riders with prior `expired` or `rejected` offers for the same `order_id`, forcing redispatch to move to the next nearest eligible rider. | `app/services/dispatch_engine.py` |
| **Rider capacity stuck `BUSY` after delivery/cancel** | `update_order_status()` locks the `Order` row and calls `RiderStateMachine.complete_order()` when transitioning `PICKED_UP -> DELIVERED` or `PICKED_UP -> CANCELLED`, decrementing `current_load` (clamped at `0`) and flipping `BUSY -> ONLINE`. | `app/api/orders.py`, `app/services/rider_state.py` |
| **GPS ping overwriting `BUSY` to `ONLINE`** | `RiderStateMachine.go_online()` only transitions `OFFLINE -> ONLINE` when `current_load < capacity`. | `app/services/rider_state.py`, `app/api/riders.py` |
| **Concurrent duplicate order creation** | User-scoped composite PK `(user_id, key)` on `idempotency_keys` and unique `(customer_id, idempotency_key)` on `orders` (migration `002`). SHA-256 hash of canonical JSON payload distinguishes replay (`201`, original order ID) from conflict (`409 IDEMPOTENCY_CONFLICT`). `flush()` and `commit()` both sit inside `try/except IntegrityError`, inspecting `constraint_name` so FK errors are not masked. | `app/api/orders.py`, `migrations/versions/002_user_scoped_idempotency.py` |
| **Forged / replayed payment webhooks** | Verifies `HMAC-SHA256(secret, "<t>." + raw_body)` using constant-time `hmac.compare_digest` over unmodified raw request bytes, rejects timestamps outside 300s, serializes order state with `FOR UPDATE`, and catches `IntegrityError` on `provider_event_id` to return `200 {"status": "duplicate"}`. | `app/core/security.py`, `app/api/payments.py` |
| **Silent riders staying `ONLINE` forever** | `LocationService` records per-rider timestamps in Redis ZSET `riders:last_update` (pipelined with `GEOADD`). `DispatchWorker._offline_loop()` runs every 15s, marks riders silent >60s `OFFLINE`, and evicts them from both Redis keys. | `app/services/location_service.py`, `app/workers/dispatch_worker.py` |
| **Redis outage** | `LocationService` logs structured warnings and falls back to PostGIS `DISTINCT ON (rider_id)` + `ST_Distance(...::geography)` (meters, not degrees). | `app/services/location_service.py` |
| **Privilege escalation & cross-tenant access** | Public `/api/auth/register` blocks `admin`; `/api/auth/refresh` enforces `TokenData.type == "refresh"`; `require_role()` checks strict membership; `GET /api/orders/:id` and `GET /api/orders/:id/track` enforce customer/restaurant/rider ownership. | `app/api/auth.py`, `app/api/dependencies.py`, `app/api/orders.py`, `app/api/tracking.py` |
| **SSE broadcasts with no listeners / multi-worker** | `TrackingService.broadcast_status_update()` short-circuits before querying DB when no local queue is subscribed, cleans up empty locks/queues on disconnect, publishes `_origin`-tagged events to Redis `order:{order_id}:events`, and receives cross-process updates via `PSUBSCRIBE order:*:events`. | `app/services/tracking_service.py`, `app/main.py` |
| **AI support inventing status** | `AISupportService` routes all answers strictly through read-only DB tools (`get_order_status`, `get_rider_location`, `get_order_eta`, `classify_delay_reason`), using optional `openai.AsyncOpenAI` tool calling when configured and deterministic fallback otherwise. | `app/services/ai_support_service.py` |
| **Eval endpoint contract mismatch** | `EvalActorsRequest` accepts both nested `{"near": {"lat", "lng"}}` (official brief) and top-level `lat`/`lng`, gated by `EVAL_ENABLED`. | `app/schemas/eval.py` |
| **Burst / brute-force traffic behind shared NAT** | `RateLimitMiddleware` uses actor + endpoint class sliding-window buckets (JWT `sub`: `location` `60/min`, `offers` `180/min`, `api` `600/min`; unauthenticated: `auth` `120/min`/IP, `eval` `600/min`/IP) plus an aggregate per-IP guard (`10000/min`), exempting `/health`, `/docs`, `/redoc`, `/openapi.json`. | `app/core/rate_limit.py`, `app/core/config.py` |
| **Destructive tests hitting dev DB** | `tests/conftest.py` enforces `*_test` DB name and `!= tomato_live` before importing `app.*`, and points Redis to DB `1`. | `tests/conftest.py` |

---

## 19. Live Benchmarks & Architecture Comparison

All benchmarks ran against real Docker **PostgreSQL 16 + PostGIS 3.4**, **Redis 7**, and **Uvicorn** (`APP_ENV=production`, `DEBUG=false`, `AsyncAdaptedQueuePool(pool_size=20, max_overflow=10)`, isolated `tomato_live_test` + Redis DB `1`).

### Full-Lifecycle Scaling (Create → Dispatch → Accept → Deliver)

| Scale | Total Time | Delivered | 1st Dispatch Pass | 2nd Dispatch Pass | Duplicates | Cap Violations | Postgres Size | Redis Mem |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| **200 orders / 100 riders** (`NullPool` baseline) | `92.25 s` | `200/200` | `7,731.3 ms` | `401.4 ms` | `0` | `0` | `21.46 MB` | `1.70M` |
| **200 orders / 100 riders** (`QueuePool` + opts) | **`12.78 s`** | `200/200` | `1,557.2 ms` | **`116.0 ms`** | `0` | `0` | `21.78 MB` | `1.39M` |
| **500 orders / 250 riders** (`QueuePool` + opts) | **`29.11 s`** | `500/500` | `2,809.8 ms` | **`142.3 ms`** | `0` | `0` | `23.00 MB` | `1.44M` |
| **1,000 orders / 500 riders** (`QueuePool` + opts) | **`48.43 s`** | `1000/1000` | `5,326.2 ms` | **`282.6 ms`** | `0` | `0` | `25.14 MB` | `1.43M` |

### Dispatch Strategy Comparison (300 orders / 150 riders, `capacity=2`)

| Architecture | Dispatch Time | Offered | Avg Pickup | p95 Pickup | Duplicates | Over-Cap |
|---|---:|---:|---:|---:|---:|---:|
| **A: Greedy (`conc=5`, shipped)** | `1,808.3 ms` | **`278`** | `0.565 km` | **`1.560 km`** | `0` | `0` |
| **B: Greedy (`conc=15`)** | `2,171.1 ms` | `278` | `0.569 km` | `1.559 km` | `0` | `0` |
| **C: Two-Pass Batch (Zomato/Swiggy hybrid)** | **`1,505.9 ms`** | `276` | **`0.521 km`** | `1.846 km` | `0` | `0` |

**Why we shipped A (`conc=5`):**
- Increasing greedy concurrency from `5` → `15` made dispatch **20% slower** due to `Rider` row lock contention (`SKIP LOCKED` retries).
- Two-Pass Batch (`C`) is **16.7% faster** with **7.8% shorter average pickup**, at the cost of a slightly higher `p95` tail (`1.85 km` vs `1.56 km`) for outlier orders.
- Greedy (`conc=5`) keeps the implementation simple, delivers the fairest `p95` tail, and dispatches 300 orders in `1.8s` with zero duplicates or over-capacity errors.

### Geospatial Lookup Microbenchmark (Python 3.12, 3km radius, top-5)

| Riders | Queries | Linear Haversine | Spatial Grid (~2km cells) | Speedup |
|---:|---:|---:|---:|---:|
| `500` | `200` | `63.65 ms` | `7.41 ms` | **8.59×** |
| `2,000` | `500` | `345.11 ms` | `61.38 ms` | **5.62×** |
| `5,000` | `500` | `974.73 ms` | `148.84 ms` | **6.55×** |

### SQL Optimization Impact (200 orders / 100 riders)
- Short-circuiting `broadcast_status_update()` when no SSE subscriber is attached reduced `orders_200` from `3,000 → 2,600` queries (`-13.3%`, `-15.1%` SQL time) and `accept_pass_1` from `1,910 → 1,624` queries (`-15.0%`, `-11.2%` SQL time).
- Pipelining Redis `GEOADD` + `ZADD` and batching freshness checks with `ZMSCORE` eliminated per-rider round trips on GPS writes and dispatch lookups.

---

## 20. Scaling Roadmap & Operational Notes

| Scale Target | First Bottleneck | Upgrade Path |
|---|---|---|
| **50k orders/day** *(target, 100–500 riders)* | None (proven to 1,000/500 in `48.43s`) | Single API worker (`DEBUG=false`, `QueuePool`) + 1–2 dispatch workers |
| **200k–500k orders/day** *(multi-replica API)* | Process-local SSE `_subscriptions`, DB connection count, unbatched `READY` scan | Add Redis Pub/Sub subscriber loop per API worker, PgBouncer, `LIMIT 200` on dispatch poll, Two-Pass Batch dispatcher |
| **1M+ orders/day** *(multi-city)* | `rider_locations` growth, `SELECT users` per JWT, Haversine ETA | Partition/TTL `rider_locations` (or TimescaleDB), Redis Streams for GPS ingestion, H3 cells for surge/batching, OSRM routing |

### Docker Notes
- `docker-compose.yml` defines the base stack (`postgres`, `redis`, `app`, `worker`) with `DEBUG=false`, non-root `appuser`, HTTP healthcheck on `app`, and a Python `/proc` process healthcheck on `worker`.
- `docker-compose.override.yml` is gitignored and reserved for local-only dev overrides. For production/AWS, run `docker compose -f docker-compose.yml up -d --build`.


---

## 21. Pre-Submission Audit Fixes & Live AWS Deployment

### Pre-Submission Fixes Verified (`65/65` pytest passing on `tomato_live_test`)
1. **Payment Gating & Per-Transition RBAC (`app/api/orders.py`, `app/core/exceptions.py`):**
   - `PLACED → ACCEPTED` via `POST /api/orders/:id/status` requires a `Payment(status=SUCCEEDED)` record; unpaid attempts return `402 PAYMENT_REQUIRED`.
   - Enforces per-transition role permissions: `ACCEPTED`/`READY` → restaurant, `PICKED_UP`/`DELIVERED` → assigned rider, `CANCELLED` → customer or restaurant (`admin` allowed any legal transition).
   - `simulator/simulate.py` pays via signed mock `POST /api/payments/webhook` and explicitly transitions `READY → PICKED_UP → DELIVERED`.
2. **Offer Acceptance vs Physical Pickup (`app/services/offer_manager.py`, `app/api/orders.py`):**
   - Offer acceptance assigns `order.rider_id` and reserves rider capacity while leaving `order.status == READY` until the rider transitions `READY → PICKED_UP`.
   - Cancelling an assigned `READY` order or finishing a `PICKED_UP` order releases rider capacity via `RiderStateMachine.complete_order()`.
3. **Expanding Dispatch Search (`app/services/dispatch_engine.py`, `app/workers/dispatch_worker.py`, `app/services/redispatch_service.py`):**
   - Progressively expands candidate limit (`50 → 200 → 1000` within `DISPATCH_SEARCH_RADIUS_KM`) so >50 ineligible (full/offline/stale) nearby riders never hide a free eligible rider inside the radius.
   - Verified with `test_dispatch_expands_past_50_ineligible_and_stale_riders` (40 full + 10 offline + 5 stale → selects rider #56).
4. **Actor- & Endpoint-Aware Rate Limiting (`app/core/rate_limit.py`, `app/core/config.py`):**
   - Authenticated traffic is bucketed by JWT `sub` + endpoint class (`location`: `60/min`, `offers`: `180/min`, `api`: `600/min`, `auth`: `120/min`/IP, `eval`: `600/min`/IP) plus an aggregate per-IP guard (`10000/min`), allowing 100+ riders behind one evaluator/NAT IP with zero false `429`s.
5. **Cross-Process SSE Pub/Sub Bridge (`app/services/tracking_service.py`, `app/main.py`):**
   - Publishes events tagged with `_origin` to `order:{order_id}:events` and runs a `PSUBSCRIBE order:*:events` listener in non-test lifespan (ignoring self-originated events to prevent duplicates).
6. **AI Support LLM Tool-Calling Path (`app/services/ai_support_service.py`):**
   - Uses `openai.AsyncOpenAI` tool calling strictly over read-only DB tools when `AI_PROVIDER=openai` and `AI_API_KEY` are configured, falling back honestly to deterministic read-only tool routing otherwise.

### AWS Production Deployment (`ap-south-1` Mumbai)
- **Live URL:** [https://3.6.164.72.sslip.io](https://3.6.164.72.sslip.io) ([`/health`](https://3.6.164.72.sslip.io/health), [`/docs`](https://3.6.164.72.sslip.io/docs), [`/openapi.json`](https://3.6.164.72.sslip.io/openapi.json))
- **Instance:** Single AWS EC2 `t3.small` (2 vCPU, 2 GB RAM + 2 GB swapfile, 25 GB `gp3`, `CpuCredits=standard`, IMDSv2 required) behind a static Elastic IP with Caddy `2-alpine` Let's Encrypt HTTPS (`flush_interval -1` for unbuffered SSE).
- **Running Stack (`docker-compose.prod.yml`):**
  - `tomato-live-caddy` (`caddy:2-alpine`): TLS termination and reverse proxy to FastAPI
  - `tomato-live-app`: FastAPI + Uvicorn (single worker, `APP_ENV=production`, `DEBUG=false`, `EVAL_ENABLED=true`, `RATE_LIMIT_ENABLED=true`)
  - `tomato-live-worker`: async dispatch, offer expiry, redispatch, and offline-rider worker (polls PostgreSQL as the durable work list)
  - `tomato-live-postgres`: PostgreSQL 16 + PostGIS 3.4 (private Docker network only)
  - `tomato-live-redis`: Redis 7 with AOF persistence (private Docker network only — GEO index, freshness ZSET, SSE Pub/Sub)
- **Network Security:** Only ports `80/tcp` and `443/tcp` are open to the public internet (SSH restricted to the operator). PostgreSQL (`5432`), Redis (`6379`), and FastAPI (`8000`) are strictly private inside the Docker network.
- **Secrets & Templates:** Fresh CSPRNG secrets generated directly on the host in `.env` (`chmod 600`, never committed). Reproducible sanitized templates are included in the repo: `docker-compose.prod.yml`, `Caddyfile.example`, and `.env.prod.example`.

#### Local vs Live AWS Performance Comparison (300 orders / 100 riders, `capacity=2`)

| Environment | Total Runtime | Workload Scope | Delivered | Dup Assignments | HTTP `429` | HTTP `5xx` | Repro Script |
|---|---:|---|---:|---:|---:|---:|---|
| **Local Docker** (Dell G15, i5-13450HX, 16 logical CPUs; loopback HTTP, no TLS) | **`22.16 s`** | 300 orders / 100 riders lifecycle only | `300/300` | `0` | `0` | `0` | `scripts/verify_300_100.py` |
| **Live AWS HTTPS** (run #1, `t3.small`) | **`28.26 s`** | Same 300/100 lifecycle **+** 10× dup order & 10× dup webhook tests | `300/300` | `0` | `0` | `0` | `scripts/aws_stress.py` |
| **Live AWS HTTPS** (run #2, `t3.small`, tailing logs) | **`27.90 s`** | Same 300/100 lifecycle **+** 10× dup order & 10× dup webhook tests | `300/300` | `0` | `0` | `0` | `scripts/aws_stress.py` |

**Live AWS per-endpoint latencies (`https://3.6.164.72.sslip.io`, run #2):**

| Endpoint | p50 | p95 |
|---|---:|---:|
| `POST /api/orders` | `194.8 ms` | `337.6 ms` |
| `POST /api/payments/webhook` | `148.8 ms` | `294.5 ms` |
| `POST /api/riders/:id/location` | `193.0 ms` | `386.3 ms` |
| `GET /api/riders/:id/offers` | `156.4 ms` | `241.4 ms` |
| `POST /api/riders/:id/offers/:offerId/accept` | `215.0 ms` | `402.6 ms` |
| `POST /api/orders/:id/status` | `190.0 ms` | `329.3 ms` |

**Why AWS takes ~5.7–6.1 s longer than local (~26% overhead):**
1. **Public internet RTT + TLS termination:** Every HTTP call traverses the public internet to Mumbai (`ap-south-1`) and terminates TLS in Caddy before proxying to Uvicorn, whereas local benchmarks hit `127.0.0.1` over plaintext HTTP.
2. **Extra concurrency checks in the live script:** `aws_stress.py` also executes 10× concurrent duplicate order creation and 10× concurrent duplicate signed webhook tests before running the 300-order / 100-rider lifecycle.
3. **Shared `t3.small` compute (2 vCPU / 2 GB RAM):** PostgreSQL/PostGIS, Redis, FastAPI, Dispatch Worker, and Caddy all share 2 burstable vCPUs on `t3.small` instead of a multi-core local dev machine.
4. **Memory footprint remained healthy:** Post-test EC2 usage was `864 MiB` used / `1.0 GiB` available (`postgres` `194 MiB`, `app` `94 MiB`, `worker` `75 MiB`, `caddy` `23 MiB`, `redis` `5.8 MiB`, swap `4.3 MiB / 2.0 GiB`).

## 22. Route batching and surge scheduling

The worker compares the pending READY queue with free online slots each cycle. Free slots per fresh rider equal capacity less current load and unexpired pending offers, floored at zero. When demand exceeds supply the worker sorts by ready_at with a stable ID tie-break and runs bounded groups. When only one worker group or fewer slots remain at the start of a surge cycle, the worker issues offers sequentially to avoid skipping a locked rider. After filling the estimated positive supply it defers remaining work to the next cycle. Outside surge it keeps creation order. This citywide estimate affects priority only. It cannot reserve capacity. The nearest-rider query and transactional checks remain authoritative.

After assignment, the route service reads the rider's active orders. Exactly two at the same pickup with destinations within 1 km qualify. Both sequences share the same leg between the destinations, so visiting the one nearer the pickup first minimizes total straight-line distance. Order ID breaks ties. While any pickup is pending, both ETAs include the return to pickup. After pickup, the second ETA includes the first destination. A later ping or route read sees remaining active orders after a cancellation or delivery. The service uses a 25 km/h estimate and a 60-second floor. It does not model road restrictions or traffic.

The rider endpoint checks the token owner. Customer streams expose only their own order. A committed payment publishes ACCEPTED on the first transition, including to Redis when no local listener exists. Pub/Sub is best effort. Reconnecting clients receive current state from the database. No route table or migration is required.

### Walkthrough notes

- **Dispatch races.** Explain the order and rider row locks, active pending reservations and recheck at acceptance. Show the concurrency tests.
- **Late acceptance.** The acceptance query checks the deadline itself. A delayed cleanup worker does not extend an offer. Expiry and redispatch skip the previous rider.
- **Location throughput.** Explain the Redis GEO index, freshness sorted set, PostGIS fallback and 60-second cutoff. GPS writes for assigned riders also incur tracking and ETA work.
