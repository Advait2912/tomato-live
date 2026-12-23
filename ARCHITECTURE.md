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

- **PLACED → ACCEPTED**: Payment webhook success OR restaurant accepts
- **ACCEPTED → READY**: Restaurant marks food ready
- **READY → PICKED_UP**: Rider accepts offer, dispatch assigns
- **PICKED_UP → DELIVERED**: Rider marks delivered
- **Any → CANCELLED**: Customer/restaurant/rider cancels (with rules)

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
    loop For each rider (by distance)
        DispatchService->>Offer: Create offer (30s expiry)
        DispatchService->>Rider: Notify (push/SSE)
        alt Rider accepts within 30s
            Rider->>Offer: Accept
            Offer->>Order: PICKED_UP, assign rider
            DispatchService->>Offer: Cancel other pending offers
        else Timeout
            Offer->>Offer: EXPIRED
            DispatchService->>DispatchService: Try next rider
        end
    end
```

### Dispatch Guarantees

1. **One order → One rider**: Unique constraint on `offers.order_id` + `status IN (PENDING, ACCEPTED)`
2. **Capacity enforcement**: `rider.current_load < rider.capacity` checked in transaction
3. **Concurrency safety**: `SELECT ... FOR UPDATE` on rider row during assignment
4. **Atomic offer creation**: Single transaction creates offer, updates rider load
5. **Expiry handling**: Background worker marks expired, triggers redispatch

## 6. Rider Offer Lifecycle

```
PENDING → ACCEPTED → (order PICKED_UP)
    ↓
EXPIRED → (redispatch to next rider)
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

- **GEO index**: `GEOADD riders:locations` for O(log N) nearest neighbor
- **TTL-based expiry**: Rider locations auto-expire after 120s (2x offline threshold)
- **Distributed locks**: `SET key value NX EX 30` for critical sections (fallback)

### Worker Concurrency

- **DispatchWorker**: Single instance recommended, or use Redis distributed lock for leader election
- **Concurrency setting**: `DISPATCH_WORKER_CONCURRENCY=5` for parallel order processing

## 8. Idempotency Implementation

### Order Creation

```
Client                    Server
  │                         │
  ├── POST /api/orders ────►│
  │   Idempotency-Key: K    │
  │                         ├── SELECT * FROM idempotency_keys WHERE key = K
  │                         │   ├─ Found → 409 CONFLICT
  │                         │   └─ Not found → proceed
  │                         ├── INSERT INTO orders (..., idempotency_key=K)
  │                         ├── INSERT INTO idempotency_keys (key=K, ...)
  │                         └── COMMIT
  │◄── 201 Created ─────────│
```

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
                └── Redis (GEO index)
                    - Real-time nearest neighbor
                    - TTL: 120 seconds
                    - Key: riders:locations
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

### Connection Management

- Per-order subscription map: `order_id → Set[asyncio.Queue]`
- Max queue size: 100 events (drop oldest on overflow)
- Heartbeat: Comment line `:keepalive` every 15 seconds
- Graceful cleanup on disconnect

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

```
User Question → LLM (with tools) → Tool Calls → Backend Data → LLM → Answer
```

### Deterministic Guarantees

- Tools query actual database, never generate fake data
- If data unavailable → explicit "unavailable" response
- No external LLM required (mock implementation provided)
- Modular: swap `AI_PROVIDER` to use OpenAI/Anthropic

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

### Performance Targets

- **Order creation**: < 100ms p99
- **Location ingest**: < 50ms p99
- **Dispatch decision**: < 200ms p99
- **SSE latency**: < 100ms end-to-end
- **Concurrent riders**: 10,000+ with Redis GEO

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

*Document version: 1.0*
*Last updated: 2024-12-23*


---

## 9. Hardened Runtime Architecture (Updated)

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
