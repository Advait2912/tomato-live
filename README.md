# Tomato Live

**Order Dispatch and Live Tracking Backend — India AI Open 2026 Round 2**

A FastAPI + PostgreSQL 16/PostGIS 3.4 + Redis 7 backend for hyperlocal food delivery dispatch, concurrency-safe offer acceptance, rider location ingestion, real-time SSE tracking with ETA updates, signed payment webhooks, and grounded AI support.

---

## Live Deployment (AWS `ap-south-1`)

- **Base URL:** [https://3.6.164.72.sslip.io](https://3.6.164.72.sslip.io)
- **Health Check:** [https://3.6.164.72.sslip.io/health](https://3.6.164.72.sslip.io/health)
- **Swagger UI:** [https://3.6.164.72.sslip.io/docs](https://3.6.164.72.sslip.io/docs)
- **OpenAPI JSON:** [https://3.6.164.72.sslip.io/openapi.json](https://3.6.164.72.sslip.io/openapi.json)

### Production Instance & Stack

| Component | Configuration |
|---|---|
| **Compute** | Single AWS EC2 `t3.small` (`ap-south-1` Mumbai) — 2 vCPU, 2 GB RAM + 2 GB swap, 25 GB `gp3`, `CpuCredits=standard`, IMDSv2 required |
| **TLS / Reverse Proxy** | `caddy:2-alpine` (`80/tcp`, `443/tcp`) with automatic Let's Encrypt HTTPS and `flush_interval -1` for unbuffered SSE |
| **API Server** | FastAPI + Uvicorn (single worker, `APP_ENV=production`, `DEBUG=false`, `RATE_LIMIT_ENABLED=true`, `EVAL_ENABLED=true`) — private port `8000` |
| **Dispatch Worker** | `python -m app.workers.dispatch_worker` — polls PostgreSQL `READY` orders, expires overdue offers, redispatches, and marks silent riders offline |
| **Database** | `postgis/postgis:16-3.4` — authoritative store and durable dispatch work list, private port `5432` |
| **Cache / Pub/Sub** | `redis:7-alpine` (AOF enabled) — GEO index, freshness sorted set, and cross-process SSE Pub/Sub bridge, private port `6379` |

PostgreSQL, Redis, and FastAPI are **not** exposed publicly — only ports `80/tcp` and `443/tcp` are open to the internet (with SSH restricted to the operator).

### Docker / Caddy Deployment Architecture

```mermaid
flowchart LR
    Client["Client / Evaluator<br/>(HTTPS / SSE)"] -->|443 / 80| Caddy["tomato-live-caddy<br/>Caddy 2 (TLS, flush_interval -1)"]
    subgraph Private["Private Docker Network"]
        Caddy -->|app:8000| App["tomato-live-app<br/>FastAPI + Uvicorn (1 worker)"]
        App <--> PG[("tomato-live-postgres<br/>PostgreSQL 16 + PostGIS 3.4<br/>(durable order work list)")]
        App <--> RD[("tomato-live-redis<br/>Redis 7 (GEO, ZSET, Pub/Sub)")]
        Worker["tomato-live-worker<br/>Dispatch + Expiry + Offline loops"] <--> PG
        Worker <--> RD
    end
```

---

## Live vs Local Benchmarks

### 300 Orders / 100 Riders (`capacity=2`) Full-Lifecycle Comparison

Both runs execute the **identical core lifecycle workload** against a real Uvicorn server with `RateLimitMiddleware` enabled: create 100 riders (`cap=2`), 10 restaurants, and 50 customers → GPS pings → 300 orders (`PLACED` → signed `POST /api/payments/webhook` → `READY` → dispatch → offer accept → `PICKED_UP` → `DELIVERED`).

| Environment | Total Runtime | Workload Scope | Delivered | Dup Assignments | HTTP `429` | HTTP `5xx` | Repro Script |
|---|---:|---|---:|---:|---:|---:|---|
| **Local Docker** (Dell G15, i5-13450HX, 16 logical CPUs; loopback HTTP, no TLS) | **`22.16 s`** | 300 orders / 100 riders only | `300/300` | `0` | `0` | `0` | `scripts/verify_300_100.py` |
| **Live AWS HTTPS** (run #1, `t3.small`) | **`28.26 s`** | Same 300/100 lifecycle **+** 10× dup order & 10× dup webhook concurrency tests | `300/300` | `0` | `0` | `0` | `scripts/aws_stress.py` |
| **Live AWS HTTPS** (run #2, `t3.small`, tailing logs) | **`27.90 s`** | Same 300/100 lifecycle **+** 10× dup order & 10× dup webhook concurrency tests | `300/300` | `0` | `0` | `0` | `scripts/aws_stress.py` |

**Correctness checks verified on live AWS:**
- `10×` concurrent duplicate order creation (same `Idempotency-Key` & payload): **PASS** (`10 × 201`, single order ID)
- `10×` concurrent duplicate signed webhooks (same event ID): **PASS** (`1 processed`, `9 duplicate`)
- Duplicate rider assignments: **`0`** | HTTP `429`: **`0`** | HTTP `5xx`: **`0`**

**Why AWS takes ~5.7–6.1 s longer than local:**
1. **Network RTT & TLS termination:** Every request travels over the public internet to Mumbai (`ap-south-1`) and terminates TLS in Caddy before proxying to Uvicorn; the local run uses plaintext loopback HTTP.
2. **Additional concurrency tests:** `scripts/aws_stress.py` also runs 10× concurrent duplicate order creation and 10× concurrent duplicate signed webhook verification before the 300-order lifecycle.
3. **Shared `t3.small` compute:** All 5 containers share 2 vCPU and 2 GB RAM (`864 MiB` used / `1.0 GiB` available right after the stress run; `postgres` `194 MiB`, `app` `94 MiB`, `worker` `75 MiB`, `caddy` `23 MiB`, `redis` `5.8 MiB`).

### Live AWS Endpoint Latencies (`https://3.6.164.72.sslip.io`, run #2)

| Endpoint | p50 | p95 |
|---|---:|---:|
| `POST /api/orders` | `194.8 ms` | `337.6 ms` |
| `POST /api/payments/webhook` | `148.8 ms` | `294.5 ms` |
| `POST /api/riders/:id/location` | `193.0 ms` | `386.3 ms` |
| `GET /api/riders/:id/offers` | `156.4 ms` | `241.4 ms` |
| `POST /api/riders/:id/offers/:offerId/accept` | `215.0 ms` | `402.6 ms` |
| `POST /api/orders/:id/status` | `190.0 ms` | `329.3 ms` |

### Local Docker Full-Lifecycle Scaling (Create → Dispatch → Accept → Deliver)

| Scale | Total Runtime | Delivered | 1st Dispatch Pass | 2nd Dispatch Pass | Duplicates | Cap Violations |
|---|---:|---:|---:|---:|---:|---:|
| **200 orders / 100 riders** | **12.78 s** | `200/200` | `1,557.2 ms` | `116.0 ms` | `0` | `0` |
| **500 orders / 250 riders** | **29.11 s** | `500/500` | `2,809.8 ms` | `142.3 ms` | `0` | `0` |
| **1,000 orders / 500 riders** | **48.43 s** | `1000/1000` | `5,326.2 ms` | `282.6 ms` | `0` | `0` |

### Local Dispatch Strategy Comparison (300 orders / 150 riders, `capacity=2`)

| Architecture | Dispatch Time | Offered | Avg Pickup | p95 Pickup | Duplicates | Over-Cap |
|---|---:|---:|---:|---:|---:|---:|
| **Greedy (`conc=5`, current)** | `1,808.3 ms` | `278` | `0.565 km` | `1.560 km` | `0` | `0` |
| **Greedy (`conc=15`)** | `2,171.1 ms` | `278` | `0.569 km` | `1.559 km` | `0` | `0` |
| **Two-Pass Batch (hybrid)** | `1,505.9 ms` | `276` | `0.521 km` | `1.846 km` | `0` | `0` |

See [ARCHITECTURE.md](ARCHITECTURE.md) for concurrency invariants, lock ordering, Redis/PostGIS design, edge-case prevention, and future scaling roadmap.

---

## Feature Implementation Status

| Module | Status |
|--------|--------|
| M1: Authentication & Roles | Implemented (bcrypt, HS256 JWT, refresh token type guard, actor-based rate limiting) |
| M2: Order State Machine & Idempotency | Implemented (user-scoped `Idempotency-Key`, canonical SHA-256 payload hash, row locking, payment-gated `PLACED → ACCEPTED`, per-transition RBAC) |
| M3: Rider Location Ingestion | Implemented (pipelined Redis GEO + `riders:last_update` ZSET, PostGIS fallback, 60s offline loop) |
| M4: Dispatch Engine | Implemented (`DispatchEngine`, `OfferManager`, `RedispatchService`; PostgreSQL is the durable work list; expanding search `50 → 200 → 1000`; offer accept assigns rider while keeping `READY` until explicit `PICKED_UP`) |
| M5: Live Tracking & ETA | Implemented (SSE + Redis `PSUBSCRIBE order:*:events` cross-process bridge + Haversine ETA updates) |
| M6: Payment Webhook | Implemented (raw-bytes HMAC-SHA256, 300s replay guard, unique `provider_event_id`) |
| M7: AI Support | Implemented (optional `openai.AsyncOpenAI` tool calling when `AI_PROVIDER=openai` & `AI_API_KEY` are set; deterministic read-only DB tool fallback otherwise) |
| G1: Tests & Concurrency Suite | **65/65 passing** (isolated `tomato_live_test` + Redis DB `1`) |
| G2: Simulator | Implemented (`simulator/simulate.py` — signed webhooks, `READY → PICKED_UP → DELIVERED`, disconnects, SSE) |
| Bonus: Route batching | Same pickup, two nearby destinations, shorter delivery sequence and route-aware ETA |
| Bonus: Surge dispatch | Prioritize longest READY wait when demand exceeds free slots |
| Bonus: Rate Limiting | Implemented (JWT `sub` + endpoint class sliding-window buckets with aggregate per-IP guard) |

---

## Technology Stack

- **Language:** Python 3.12+
- **Framework:** FastAPI (async) + Uvicorn
- **Database:** PostgreSQL 16 + PostGIS 3.4 (authoritative state + durable dispatch work list)
- **ORM & Migrations:** SQLAlchemy 2.0 (async) + Alembic
- **Cache / GEO / Pub/Sub:** Redis 7 (not used as the order queue)
- **Reverse Proxy (Prod):** Caddy 2 (automatic Let's Encrypt HTTPS, `flush_interval -1`)
- **Auth:** JWT (`python-jose`), bcrypt (`passlib`)
- **Real-time:** Server-Sent Events (SSE) with Redis Pub/Sub cross-process bridge
- **Testing:** `pytest`, `pytest-asyncio`

---

## December 27 verification

The updated AWS deployment completed scripts/aws_stress.py over HTTPS in **27.57 seconds** with both flags enabled. All 300 orders were delivered with 100 riders. Both 10-way idempotency checks passed. There were zero duplicate assignments, HTTP 429s or 5xx responses. The earlier AWS figures above are historical comparisons.

Local Docker delivered 300/300 in 33.49 seconds on the final verification run with no recorded duplicates or final capacity violations. Separate single-run profiles with a fixed random seed took 20.31 s (neither feature), 22.32 s (batching), 18.16 s (surge) and 18.45 s (both). These are variable observations, not a speedup claim. The simulation invokes worker cycles directly and normally completes delivery before the next assigned GPS ping. It does not measure the cost of sustained tracking.

A separate live test queued three READY orders before a capacity-two rider pinged. The oldest two were offered first, the rider saw a combined route, customer ETA changed from 192 to 112 seconds and the third order was served after capacity freed up.

## Test access and walkthrough

Open [Swagger](https://3.6.164.72.sslip.io/docs) and run `POST /api/eval/actors` with the example below. Each run creates fresh test identities. Use a returned token in Swagger Authorize or send `Authorization: Bearer <token>`. No shared password is needed. The hook creates customers, restaurants and riders only.

1. Create an order as the customer with a unique `Idempotency-Key`. Start tracking it as that customer.
2. Send a signed payment event. The stream should show ACCEPTED once even on retry. As the restaurant, mark the order READY.
3. Post rider GPS every five seconds and poll offers as that rider. Accept within 30 seconds. Ask support about the order before and after acceptance. It remains READY until pickup.
4. For batching, assign two orders at the same pickup with destinations within 1 km to the same capacity-two rider. Call `GET /api/riders/{rider_id}/route` with that rider's token. Check the delivery sequence and customer ETAs. Mark each PICKED_UP and DELIVERED as the rider.
5. For surge, queue more unoffered READY orders than fresh rider slots. Inspect worker logs for `Surge dispatch` and check that orders waiting longest since READY get the first chance. Supply returning to demand ends surge scheduling.

Set `ENABLE_ROUTE_BATCHING=true` on the API and `ENABLE_SURGE_DISPATCH=true` on the worker to enable both features. Both default to false in code. The production Compose services read .env. For local tests run:

```sh
docker compose exec -T -e ENABLE_ROUTE_BATCHING=true -e ENABLE_SURGE_DISPATCH=true app pytest tests -q
docker compose exec -T -e ENABLE_ROUTE_BATCHING=true -e ENABLE_SURGE_DISPATCH=true app python scripts/verify_300_100.py
```

Both commands recreate tables in the isolated test database. Run them in sequence.

## Required API Contract

| Method | Endpoint | Description |
|--------|----------|-------------|
| `POST` | `/api/orders` | Create order (`Idempotency-Key` header) |
| `POST` | `/api/orders/:id/status` | Transition order status (payment-gated & role-enforced) |
| `POST` | `/api/riders/:id/location` | Ingest rider GPS location |
| `GET` | `/api/riders/:id/offers` | List active offers for rider |
| `POST` | `/api/riders/:id/offers/:offerId/accept` | Accept offer (assigns `rider_id`, keeps `READY` until pickup) |
| `GET` | `/api/orders/:id` | Fetch order |
| `GET` | `/api/orders/:id/track` | SSE live tracking & ETA stream |
| `POST` | `/api/payments/webhook` | Signed payment webhook (`X-Signature: t=...,v1=...`) |
| `POST` | `/api/support/ask` | Grounded AI support (optional LLM / deterministic fallback) |
| `POST` | `/api/eval/actors` | Generate test actors (requires `EVAL_ENABLED=true`) |

### Evaluation Actors Request

```json
{
  "riders": 10,
  "restaurants": 10,
  "customers": 10,
  "near": {"lat": 26.85, "lng": 80.95},
  "rider_capacity": 2
}
```

---

## Running Locally

### Docker Compose (Development)

```bash
cp .env.example .env
docker compose up -d --build
docker compose exec app alembic upgrade head
# Swagger UI: http://localhost:8000/docs
```

### Without Docker

```bash
python -m venv venv
source venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit DATABASE_URL and REDIS_URL in .env

alembic upgrade head
uvicorn app.main:app --reload
# In a second terminal:
python -m app.workers.dispatch_worker
```

---

## Production Deployment (Docker Compose + Caddy)

This repository ships the exact production compose stack, Caddy template, and environment template:

- [docker-compose.prod.yml](docker-compose.prod.yml)
- [Caddyfile.example](Caddyfile.example)
- [.env.prod.example](.env.prod.example)

```bash
# 1. Create production env with fresh random secrets (never commit .env)
cp .env.prod.example .env
chmod 600 .env
# Generate values with: openssl rand -hex 32

# 2. Copy Caddyfile template (reads DOMAIN from .env)
cp Caddyfile.example Caddyfile

# 3. Build, run migrations, and start the stack
docker compose -f docker-compose.prod.yml build app worker
docker compose -f docker-compose.prod.yml up -d postgres redis
docker compose -f docker-compose.prod.yml run --rm app alembic upgrade head
docker compose -f docker-compose.prod.yml up -d app worker caddy
```

---

## Running Tests & Reproducing Benchmarks

### Automated Test Suite (`65/65` passing)

`tests/conftest.py` enforces that pytest only runs against a dedicated `*_test` database (never `tomato_live`) and Redis DB `1`.

```bash
TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/tomato_live_test \
TEST_REDIS_URL=redis://localhost:6379/1 \
pytest
```

### Local Isolated 300-Order / 100-Rider Simulation

```bash
TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/tomato_live_test \
TEST_REDIS_URL=redis://localhost:6379/1 \
python scripts/verify_300_100.py
```

### Authorized Test / Staging HTTP Stress Benchmark

Run only against an isolated or authorized test instance (never point load tests at the live submission URL):

```bash
BASE_URL=https://your-test-instance.example.com python scripts/aws_stress.py
# Or locally:
BASE_URL=http://127.0.0.1:8000 python scripts/aws_stress.py
```

---

## Key Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `DATABASE_URL` | PostgreSQL asyncpg URL | Required |
| `REDIS_URL` | Redis URL (GEO, freshness ZSET, SSE Pub/Sub) | Required |
| `SECRET_KEY` | App secret key (32+ chars) | Required |
| `JWT_SECRET_KEY` | JWT signing key (32+ chars) | Required |
| `WEBHOOK_SECRET` | Payment webhook HMAC secret | `whsec_aiopen_r2_test` |
| `EVAL_ENABLED` | Enable `POST /api/eval/actors` | `false` |
| `RATE_LIMIT_ENABLED` | Enable actor + endpoint rate limiting | `true` |
| `LOCATION_RATE_LIMIT_PER_MINUTE` | Per-rider GPS bucket | `60` |
| `OFFERS_RATE_LIMIT_PER_MINUTE` | Per-rider offer polling bucket | `180` |
| `ACTOR_RATE_LIMIT_PER_MINUTE` | General authenticated actor bucket | `600` |
| `AGGREGATE_IP_RATE_LIMIT_PER_MINUTE` | Aggregate per-IP safety guard | `10000` |
| `DISPATCH_SEARCH_RADIUS_KM` | Max rider search radius | `5.0` |
| `DISPATCH_OFFER_TIMEOUT_SECONDS` | Offer acceptance window | `30` |
| `RIDER_OFFLINE_THRESHOLD_SECONDS` | Silence before marking rider offline | `60` |
| `AI_PROVIDER` | `mock` (deterministic read-only tools) or `openai` | `mock` |
| `AI_API_KEY` | Optional LLM API key (only used when `AI_PROVIDER=openai`) | Empty |
| `AI_MODEL` | Optional LLM model name | `gpt-4o-mini` |

---

## AI Usage Disclosure

- Dec 27: Codex helped review the contract, implement payment notifications, support grounding, route sequencing and surge prioritization, write regression tests, and verify Docker and EC2 deployment. Runtime model output cannot directly supply the customer-facing order state.

- AI coding assistants were used during development and review.
- Runtime AI support (`POST /api/support/ask`) optionally uses `openai.AsyncOpenAI` tool calling strictly over read-only database tools when `AI_PROVIDER=openai` and `AI_API_KEY` are configured; in the default/deployed configuration (`AI_PROVIDER=mock`), it runs deterministically using those same read-only database tools with no external LLM calls.

---

## Architecture

See [ARCHITECTURE.md](ARCHITECTURE.md) for full details on:
- Service decomposition, lock ordering, and state machines
- Durable PostgreSQL dispatch queue semantics & concurrency control
- Redis GEO / freshness ZSET / PostGIS fallback design
- Cross-process SSE Pub/Sub bridge & Caddy streaming
- Edge-case prevention matrix & failure handling
- Reproducibility notes & future scaling roadmap
