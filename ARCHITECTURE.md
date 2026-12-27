# Tomato Live — Architecture

The core invariant in Tomato Live is the separation between **an offer, an assignment, and a pickup**. An offer reserves a rider slot for 30 seconds. Accepting the offer assigns the rider while leaving the order `READY`. Only an explicit `READY → PICKED_UP` transition marks the order as in transit.

The API and dispatch worker share the same codebase, models, and transaction helpers, but execute as separate processes. An HTTP request can therefore mark an order `READY` even while the worker is restarting.

## Order Flow & System Topology

```mermaid
flowchart LR
    C[Customer] -->|Order and support| API[FastAPI]
    S[Restaurant] -->|Ready| API
    P[Mock provider] -->|Signed payment| API
    R[Rider] -->|GPS and offer acceptance| API
    API -->|Orders and rider load| DB[(PostgreSQL + PostGIS)]
    API -->|Coordinates and freshness| K[(Redis)]
    W[Dispatch worker] -->|Read READY orders and write offers| DB
    W -->|Nearest riders| K
    DB -->|Offers on request| API
    API -->|Offers| R
    K -->|Order events| API
    API -->|SSE status and ETA| C
```

Caddy terminates HTTPS and proxies SSE streams without buffering (`flush_interval -1`). Caddy, the FastAPI API, the dispatch worker, PostgreSQL/PostGIS, and Redis share a private Docker network on a single AWS EC2 instance.

### Order State Transitions

| State | Entry Condition | Next Action |
| --- | --- | --- |
| `PLACED` | Customer creates order | Await payment confirmation. Restaurants cannot bypass the payment gate. |
| `ACCEPTED` | Signed `payment.succeeded` webhook verifies exact amount | Restaurant prepares and marks order `READY`. |
| `READY` | Restaurant marks food ready | Worker dispatches offers. Order may carry `rider_id` while remaining `READY`. |
| `PICKED_UP` | Assigned rider confirms physical collection | GPS pings continuously update customer ETA. |
| `DELIVERED` | Assigned rider confirms delivery | Releases one rider capacity slot. |
| `CANCELLED` | Customer or restaurant cancels prior to delivery (including post-pickup) | Releases any assigned rider load. Terminal state. |

Admins may execute legal transitions; the state machine and payment gate remain enforced. See [app/models/order.py](app/models/order.py) and [app/api/orders.py](app/api/orders.py).

## Durable Dispatch Queue (PostgreSQL)

A `READY` order with `rider_id IS NULL` and no active offer constitutes queued work. The [dispatch worker](app/workers/dispatch_worker.py) polls roughly once per second. Using PostgreSQL as the durable work list eliminates dual-write failure modes between order commits and an external message broker: if a worker crashes, the next poll automatically picks up unclaimed orders.

The trade-off is a periodic table scan per dispatch cycle. The worker reads eligible rows and dispatches them with bounded concurrency. Under larger sustained backlogs, future work would paginate by `ready_at` and instrument oldest-order wait time before scaling out workers.

## Concurrency Control & Race Prevention

Consider two workers observing the same `READY` order while a rider with one remaining slot is also a candidate for another order:

1. **Order claim:** The [dispatch engine](app/services/dispatch_engine.py) locks the `READY` order with `FOR UPDATE SKIP LOCKED`. Any competing worker skips it. The winner verifies no `pending` or `accepted` offer already exists.
2. **Candidate selection:** Redis returns riders ordered by distance within `5 km`. The engine filters out stale, unavailable, and previously expired/rejected candidates, expanding the search limit (`50 → 200 → 1,000`) when needed so ineligible nearby riders do not mask eligible ones.
3. **Capacity reservation:** The [offer manager](app/services/offer_manager.py) locks and reloads the `Rider` row, counts assigned load plus unexpired `pending` offers, and proceeds only if strictly below `capacity`.
4. **Atomic acceptance:** Acceptance executes a conditional `UPDATE` targeting a single unexpired `pending` offer owned by the caller. It then locks the order and rider, rechecks availability, assigns `order.rider_id`, and increments `current_load` in a single transaction. Any failed invariant triggers rollback.

**Late acceptance (after 30s):** The conditional `UPDATE` enforces `expires_at > NOW()`, so late acceptances fail even before the background expiry sweep executes. Offer polling (`GET /api/riders/{id}/offers`) also filters out expired rows. The expiry sweep runs roughly every 5 seconds, after which redispatch excludes the prior rider and selects the next eligible candidate.

## Data Model

| Table | Responsibility |
| --- | --- |
| `users`, `riders` | Identity, role, online status, last ping timestamp, capacity, and current load (`rider.id == user.id`). |
| `orders` | Customer/restaurant references, optional `rider_id`, pickup/dropoff coordinates, total, status, and timestamps. |
| `idempotency_keys` | User-scoped key, canonical request-body hash, and stored response. |
| `offers` | Per-attempt dispatch offer with order, rider, sequence number, expiry, and acceptance time. |
| `payments` | Unique provider event ID, order reference, amount, and status. |
| `rider_locations` | Timestamped GPS history for persistence and PostGIS fallback queries. |
| `order_tracking` | Latest customer-facing coordinates and computed ETA for an order. |

[Migration 002](migrations/versions/002_user_scoped_idempotency.py) scopes idempotency uniqueness to `(user_id, key)`. Independent customers may reuse the same key. Retrying the same key with an identical payload replays the original response; reusing the key with a different payload returns `409`.

Payment webhook deduplication relies on a unique `provider_event_id`. The [webhook handler](app/api/payments.py) verifies HMAC-SHA256 over the original raw request bytes, rejects timestamps outside a 5-minute window, locks the order row, and enforces exact `Decimal` amount equality. Duplicate events return HTTP `200` with `{"status": "duplicate"}`. Only the initial `PLACED → ACCEPTED` transition broadcasts an SSE status event.

## Location Ingestion & Live Tracking

At one ping every 5 seconds, 100 active riders generate ~20 GPS writes per second. [Location ingestion](app/services/location_service.py) persists a history row in PostgreSQL and pipelines two Redis updates:

- **GEO set (`riders:locations`)** for nearest-neighbor candidate lookups.
- **Sorted set (`riders:last_update`)** storing per-rider Unix timestamps, queried in batch via `ZMSCORE`.

Dispatch excludes pings older than 60 seconds. The offline sweep runs every 15 seconds, so persisted `riders.status` can lag that threshold briefly. When Redis is unavailable, PostGIS provides fallback nearest-rider lookup using the latest persisted row per rider (more expensive than Redis GEO). At higher scale, future work includes a dedicated latest-position table and time-partitioned location history.

[Tracking](app/services/tracking_service.py) sends an initial snapshot followed by real-time status, coordinate, and ETA events over SSE. Redis Pub/Sub bridges updates across API processes using `_origin` tagging to prevent duplicate local delivery. Processes without local subscribers skip the ETA database lookup on status updates. Because Pub/Sub has no replay log, reconnecting clients receive the current snapshot rather than missed intermediate events.

## Bonus Features

**Route batching (`ENABLE_ROUTE_BATCHING`).** Nearest-rider dispatch remains unchanged. When a single rider holds two active orders with identical pickup coordinates and dropoffs within `1 km`, the [route service](app/services/route_service.py) compares both delivery sequences. Because the inter-dropoff leg is symmetric, the shorter first leg wins. Riders see both stops; customers see only their own order. Routes recompute dynamically on reads and GPS updates.

**Surge prioritization (`ENABLE_SURGE_DISPATCH`).** Each cycle, the worker compares `READY` demand against fresh online capacity after subtracting assigned load and active reservations. Under normal load, orders follow creation order; during a shortage, dispatch prioritizes longest wait in `READY`. When available slots are less than or equal to worker concurrency (e.g., 3 orders competing for 2 slots), orders dispatch sequentially (`wave_size = 1`) so lock contention cannot let newer orders jump ahead. Larger pools dispatch concurrently. Capacity estimation is citywide and may miss localized shortages, though the `5 km` radius and row-level capacity checks remain enforced.

**Rate limiting.** [Sliding-window limiters](app/core/rate_limit.py) partition GPS ingestion, offer polling, and general requests by authenticated actor (`sub`), alongside an aggregate per-IP guard. Counters live in-process; a multi-replica deployment would move them to Redis.

## ETA & Grounded AI Support

The [ETA service](app/services/eta_service.py) estimates arrival time from straight-line distance at `25 km/h` with a 1-minute floor. For batched orders, distance includes the shared pickup (while pending) and the first dropoff en route to the second. Single orders estimate directly to the dropoff. Road networks, kitchen prep time, and live traffic are not modeled; when no rider GPS exists, no ETA is returned.

The [support service](app/services/ai_support_service.py) verifies ownership before executing four read-only database tools: `get_order_status`, `get_rider_location`, `get_order_eta`, and `classify_delay_reason`. The [support router](app/services/support_router.py) sends only the question text and tool schemas to Groq, accepting only a validated tool name and discarding any model-supplied arguments. Identity, order selection, and authorization stay strictly inside the API.

Inference uses a single attempt with a 3-second deadline. On timeout, missing credentials, provider outage, or invalid output, deterministic local rules select the tools. A `429` from Groq triggers a bounded cooldown window. Responses separate delivery state (`delay_reason`) from inference state (`fallback_reason`, `notice`) so provider issues never obscure real order status.

External inference budgets and cooldowns live inside the single Uvicorn process and reset on restart; multi-replica deployments would require shared Redis counters. See [README.md](README.md#ai-support--groq-integration) for configuration and example payloads.

## Deployment Constraints & Future Work

Running on a single EC2 host keeps operations simple but introduces a single point of failure. Published benchmarks measure short burst workloads rather than sustained full-day traffic. Before scaling out, the priority signals to instrument are dispatch queue age, database connection-pool wait times, and GPS write latency—which will determine whether to split the dispatch worker, location store, or API tier first.
