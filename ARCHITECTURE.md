# How Tomato Live works

The most important distinction in this project is between **an offer, an assignment and a pickup**. An offer holds a slot for 30 seconds. Accepting it assigns a rider. Only a pickup tells the customer that the food is on its way.

I kept the API and the worker in the same codebase. They share models and transactions, but they run as separate processes. An HTTP request can mark an order READY even if the worker is restarting.

## The path of an order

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

Caddy terminates HTTPS and forwards the event stream without buffering. The API, worker, database, Redis and Caddy share a private Docker network on one EC2 instance.

### What changes the order

| State | How it gets there | What happens next |
| --- | --- | --- |
| PLACED | A customer creates the order | Wait for payment. A restaurant cannot bypass the payment check. |
| ACCEPTED | A signed success event confirms the amount | The restaurant marks the food READY. |
| READY | The restaurant finishes preparation | The worker offers it to a rider. The order can have a rider and still be READY. |
| PICKED_UP | The assigned rider confirms collection | GPS pings update the customer’s ETA. |
| DELIVERED | The rider confirms delivery | Release one slot. |
| CANCELLED | Customer or restaurant cancels before delivery, including after pickup | Release any assigned load. No further transitions are allowed. |

An admin can perform legal transitions. The state machine and payment gate still apply. See [the transition table](app/models/order.py) and [the HTTP handlers](app/api/orders.py).

## Why I use PostgreSQL as the queue

A READY row with no rider and no active offer is queued work. The [worker](app/workers/dispatch_worker.py) polls about once a second. There’s no second write to a message broker that could fail after the order commits. If a worker dies, the next poll sees the work again.

That choice costs a database scan each cycle. The current worker reads the whole eligible queue and dispatches with bounded concurrency. If the backlog grows, I’d page by ready time and measure how long the oldest order waits before adding workers.

## Two workers, one order

Suppose two workers find the same order while a rider with one free slot is also a candidate for another order.

1. The [dispatch engine](app/services/dispatch_engine.py) locks the READY order with `FOR UPDATE SKIP LOCKED`. A competing worker skips it. The winner checks for an existing pending or accepted offer.
2. Redis returns riders in distance order within 5 km. The worker filters out stale, unavailable and previously expired candidates. It expands the search from 50 to 200 to 1,000 candidates if needed.
3. The [offer manager](app/services/offer_manager.py) takes a rider lock and reloads the row. It counts assigned orders plus unexpired pending offers. If that reaches capacity, the worker tries the next candidate.
4. Acceptance conditionally updates a single pending offer that belongs to the caller and has not expired. It locks the order and the rider, rechecks availability, assigns the order and increments the load in one transaction. A failed check rolls back the change.

**What if the rider accepts at 31 seconds?** The database update requires `expires_at > now`. The request fails even if the expiry sweep has not run yet. Offer polling also hides expired entries. The sweep runs about every five seconds, so the next offer can appear a few seconds after the deadline. The previous rider is excluded on retry.

## What I store

| Table | Responsibility |
| --- | --- |
| `users`, `riders` | Identity, role, online state, last ping, capacity and load. The rider ID is the user ID. |
| `orders` | Customer and restaurant, optional rider, pickup and drop-off, amount, state and timestamps. |
| `idempotency_keys` | A key scoped to one user, the request hash and original response. |
| `offers` | One attempt per row with order, rider, sequence, expiry and acceptance time. |
| `payments` | Provider event ID, order, amount and payment result. |
| `rider_locations` | Timestamped GPS observations for persisted history and fallback queries. |
| `order_tracking` | Latest customer-facing coordinates and ETA for an order. |

[Migration 002](migrations/versions/002_user_scoped_idempotency.py) scopes uniqueness to a customer. Two customers can use the same key. If one customer retries, the matching request gets the original response. Reusing that key with a different body returns 409.

Payment retries use a separate unique provider event ID. The [webhook](app/api/payments.py) verifies the HMAC over the original bytes and rejects timestamps outside a five-minute window. It locks the order and checks the exact amount before applying a successful payment. A repeated event gets a 200 acknowledgement with `duplicate`. Only the first PLACED to ACCEPTED transition publishes that status.

## Where the rider is

At one ping every five seconds, 100 active riders produce about 20 GPS updates a second. [Location ingestion](app/services/location_service.py) writes a history row and pipelines two Redis updates. The GEO index answers “who is close?” and the sorted set answers “when did they last report?” A single batch read checks freshness for the candidates.

Matching excludes pings older than 60 seconds. The offline sweep runs every 15 seconds, so the stored status can lag that cutoff. PostGIS can find recent riders when Redis is unavailable. The fallback has to read the latest location per rider, which is more expensive than a GEO lookup. At higher volume I’d measure write latency, keep a compact latest-position table and partition older GPS history.

[Tracking](app/services/tracking_service.py) sends an initial snapshot, then status and location events. Redis Pub/Sub carries updates between API processes. The sender tags its own events to avoid delivering them twice. Processes without a listener skip the status ETA query. Pub/Sub has no replay log, so a reconnect gets the current snapshot and can miss intermediate events.

## The three bonus features

**Batching.** I keep the nearest-rider decision intact. Once the same rider has two active orders with identical pickup coordinates and destinations within 1 km of each other, the [route service](app/services/route_service.py) compares the two possible delivery orders. The leg between destinations is the same either way, so the shorter first leg wins. The rider sees both stops. Customers only see their own order. The route is recalculated from active orders on the next read or GPS update.

**Surge.** The worker compares demand against fresh online slots after subtracting assigned load and live reservations. Normally it uses creation order. During a shortage it prioritizes time spent READY. For example, if three orders compete for two slots, it tries them one at a time so that contention for one rider lock doesn’t let the newest order jump ahead. Larger groups still run concurrently. The estimate is citywide, so it can miss a local shortage. The 5 km search radius and capacity checks still apply.

**Rate limiting.** [Sliding windows](app/core/rate_limit.py) separate GPS writes, offer polling and other requests by signed-in actor. An additional IP limit covers aggregate traffic. The windows live in the API process. A multi-replica deployment would need shared counters.

## What I tell the customer

The [ETA service](app/services/eta_service.py) uses straight-line distance, 25 km/h and a one-minute floor. For a pair it includes the shared pickup while collection is pending and the first drop-off on the way to the second. For a single delivery it estimates distance directly to the destination. There’s no road network, kitchen wait estimate or traffic feed. Without a rider position there’s no ETA.

The [support service](app/services/ai_support_service.py) checks ownership and uses four read-only tools: `get_order_status`, `get_rider_location`, `get_order_eta` and `classify_delay_reason`. The demo selects tools deterministically. An optional model can choose tools, but the API renders facts from their outputs.

For example, a READY order without a rider is waiting for acceptance. Once assigned, the same question returns `awaiting_pickup`. The reason codes describe the available evidence. A long ETA alone can’t tell me that traffic caused a delay.

## Limits of this deployment

One host keeps deployment simple and gives me a single point of failure. The benchmark in the [README](README.md) measures a short burst, not a day of sustained demand. For a larger deployment I’d start by tracking queue age, database pool wait time and GPS write latency. Those measurements would tell me whether to split the worker, the location store or the API first.
