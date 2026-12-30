# Tomato Live

**A runnable order-dispatch backend for learning real-time logistics systems.**

[Live API](https://3.6.164.72.sslip.io) · [Health](https://3.6.164.72.sslip.io/health) · [Swagger UI](https://3.6.164.72.sslip.io/docs) · [OpenAPI JSON](https://3.6.164.72.sslip.io/openapi.json) · [Architecture](ARCHITECTURE.md)

Order dispatch and real-time tracking backend built for the India AI Open 2026 Round 2 challenge. Built with FastAPI (HTTP and SSE), PostgreSQL/PostGIS (durable order state and assignments), Redis (geospatial indexing, freshness tracking, and Pub/Sub), and a dedicated async dispatch worker. The live deployment runs on AWS (`ap-south-1`, Mumbai) behind Caddy with automatic TLS.

## What to explore

- How a dispatch worker ranks nearby riders, tracks availability and retries offers.
- How PostgreSQL locks and idempotency prevent over-allocation and duplicate orders.
- How SSE, signed payment events and an optional AI support endpoint fit into the lifecycle.

**Verified workload:** 300 orders, 100 riders, 30.26 seconds on AWS HTTPS, zero duplicate assignments or capacity violations. See the [benchmark details](#verified-results) for the workload and limitations.

[Quick start](#local-setup) · [Order walkthrough](#order-lifecycle-walkthrough) · [Architecture](ARCHITECTURE.md) · [Contributing](CONTRIBUTING.md)

The hosted API is a submission/demo environment, not a service for real deliveries. Inspect its documentation or health endpoint; run simulations and load tests only on your own isolated local instance.

## Local Setup

Requires Docker with Compose v2.24 or newer:

```sh
cp .env.example .env
docker compose up -d --build
docker compose ps
curl http://localhost:8000/health
```

Swagger UI is available at `http://localhost:8000/docs`. The development Compose file provides local database credentials and enables evaluation hooks. Both bonus feature flags (`ENABLE_ROUTE_BATCHING`, `ENABLE_SURGE_DISPATCH`) default to `true` in Compose; override either to `false` in `.env` and run `docker compose up -d` to disable it.

## Authentication & Test Actors

Evaluation identities support isolated local development. Keep `BASE` pointed at your own local instance; do not create test orders or load-test the hosted submission endpoint:

```sh
BASE=http://localhost:8000
curl -sS "$BASE/api/eval/actors" \
  -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":26.85,"lng":80.95},"rider_capacity":2}'
```

The response returns `riders`, `restaurants`, and `customers`, each containing an `id` and JWT `token` (plus `capacity` for riders). Pass the token as `Authorization: Bearer <token>`. Riders must send a GPS update before becoming eligible for dispatch offers.

Standard authentication is available via `POST /api/auth/register` and `POST /api/auth/login`. Public registration blocks `admin` accounts.

## Order Lifecycle Walkthrough

1. **Customer** — Create an order with an `Idempotency-Key` header. Reusing the same key and payload replays the original order; reusing the key with a modified payload returns `409`.
2. **Customer** — Open the SSE tracking stream (`GET /api/orders/{id}/track`). The stream emits the current order state immediately.
3. **Payment Provider** — Send a signed `payment.succeeded` webhook over the raw request bytes. Payment transitions the order from `PLACED` to `ACCEPTED`; duplicate events return `duplicate` without mutating state.
4. **Restaurant** — Transition the order to `READY`. The dispatch worker picks it up from PostgreSQL.
5. **Rider** — Post GPS updates every 5 seconds, poll offers, and accept within 30 seconds. Accepting an offer assigns `rider_id` and reserves capacity while keeping status `READY` until the rider explicitly marks `PICKED_UP` and then `DELIVERED`.
6. **Customer** — Query `POST /api/support/ask` before and after acceptance. Answers are grounded strictly in live order records (`waiting for a rider` vs `rider assigned`).

```sh
curl -sS "$BASE/api/orders" \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H "Idempotency-Key: demo-001" \
  -H "Content-Type: application/json" \
  -d '{"restaurant_id":"'"$RESTAURANT_ID"'","total":"150.00","currency":"INR","pickup_lat":26.85,"pickup_lng":80.95,"pickup_address":"Cafe","dropoff_lat":26.86,"dropoff_lng":80.96,"dropoff_address":"Home"}'

curl -N "$BASE/api/orders/$ORDER_ID/track" \
  -H "Authorization: Bearer $CUSTOMER_TOKEN"
```

The [simulator](simulator/simulate.py) exercises the full delivery lifecycle. Payment webhooks follow the contract:

- **Body:** `{"id":"evt-001","type":"payment.succeeded","data":{"order_id":"<id>","amount":150}}`
- **Header:** `X-Signature: t=<unix_seconds>,v1=<hex_digest>` where the digest is `HMAC-SHA256(secret, "<t>.<raw_body>")`
- **Evaluation secret:** use the secret configured for your isolated test instance. Never publish a live key; use a fresh private secret and set `EVAL_ENABLED=false` outside evaluation.

## API & Feature Matrix

Full request/response schemas are documented in [Swagger UI](https://3.6.164.72.sslip.io/docs). Error responses share a uniform envelope (`code`, `message`, `details`).

| Module | Endpoint(s) | Notes |
| --- | --- | --- |
| M1 Auth & Roles | `POST /api/auth/register`, `/login`, `/refresh` | `customer`, `restaurant`, `rider`, and `admin` roles with JWT access/refresh separation. |
| Evaluation | `POST /api/eval/actors` | Gated by `EVAL_ENABLED=true`. |
| M2 Orders | `POST /api/orders`, `GET /api/orders/{id}` | User-scoped idempotency with payload hash and resource ownership checks. |
| M2 State Machine | `POST /api/orders/{id}/status` | Enforces payment before `ACCEPTED` and per-transition roles. Customers and restaurants may cancel until delivery. |
| M3 Locations | `POST /api/riders/{id}/location` | Stores latitude, longitude, and UTC timestamp. Silent riders go offline after 60 seconds. |
| M4 Dispatch | `GET /api/riders/{id}/offers`, `POST /api/riders/{id}/offers/{offerId}/accept` | Offers only fresh unexpired `READY` orders to the nearest eligible rider within 5 km; retries on expiry. |
| M5 Tracking | `GET /api/orders/{id}/track` | SSE stream delivering status transitions, rider coordinates, and ETA in seconds. |
| M6 Payments | `POST /api/payments/webhook` | Raw-body HMAC-SHA256 verification, replay window, unique event ID, and exact `Decimal` amount validation. |
| M7 Support | `POST /api/support/ask` | Grounded answers with `tools_used` and `delay_reason` classification. |
| Batching | `GET /api/riders/{id}/route` | Combines two assigned orders sharing the same pickup with dropoffs within 1 km. |
| Surge | Dispatch worker | Prioritizes orders waiting longest in `READY` when demand exceeds available rider slots. |
| Rate Limiting | API middleware | Actor- and endpoint-scoped limits (e.g. 61st location ping/min for a rider returns `429`). |

## Testing & Verification

Create the isolated test database once on a fresh local setup. Pytest and the local benchmark recreate tables in `tomato_live_test`, and the benchmark flushes Redis DB `1`.

```sh
docker compose exec -T postgres createdb -U postgres -T template_postgis tomato_live_test
docker compose exec -T app pytest tests -q
docker compose exec -T app python scripts/verify_300_100.py
docker compose exec -T app python -m simulator.simulate --orders 200 --riders 100
```

- Concurrency race tests live in [tests/concurrency](tests/concurrency).
- [simulator/simulate.py](simulator/simulate.py) runs moving riders, disconnects, signed payments, and SSE checks.
- [scripts/verify_300_100.py](scripts/verify_300_100.py) benchmarks 300 orders / 100 riders against an isolated test DB.
- [scripts/aws_stress.py](scripts/aws_stress.py) runs an end-to-end HTTPS stress test including 10× concurrent duplicate order and payment retries (run only against an authorized test deployment).

### Verified Results

| Check | Result |
| --- | --- |
| Test suite (`pytest`) | **76 passed** (unit, integration, RBAC, and dispatch races) |
| Moving-rider simulation | **200/200 delivered**, 100 riders, 1,026 GPS pings, SSE check passed |
| Isolated local benchmark | **300/300 delivered** in **27.98 s** |
| AWS HTTPS stress test | **300/300 delivered** in **30.26 s** (100 riders, capacity 2) |
| Concurrent retries on AWS | 10× duplicate orders returned 1 order ID; 10× duplicate webhooks processed once |

The AWS run recorded **0 duplicate assignments**, **0 HTTP `429`**, and **0 HTTP `5xx`** responses, with no riders exceeding capacity in the post-run database check. Concurrent acceptance races are verified separately in the test suite to rule out transient over-allocation.

Route batching, surge ordering, and live ETA updates were additionally verified with 3 orders competing for 2 slots: the rider received the oldest two orders, the combined route included both stops, customer ETA updated from `192` to `112` seconds as the rider moved, and the third order completed once a slot freed up.

## AI Support & Groq Integration

When enabled, Groq selects a single read-only tool name for the incoming question. The API enforces ownership first and renders the response exclusively from database records. Only the raw question text and tool schemas are sent to the provider—never order IDs, tokens, GPS coordinates, or database rows.

The live deployment uses `openai/gpt-oss-20b` via the [Groq API](https://console.groq.com/docs/openai). Fresh local checkouts default to deterministic local routing. To enable Groq with Compose v2.24+, create a private `.env.groq` (`chmod 600 .env.groq`) alongside the Compose file:

```dotenv
AI_PROVIDER=groq
GROQ_MODEL=openai/gpt-oss-20b
GROQ_API_KEY=<your private key>
```

Only the `app` container loads `.env.groq`; it is ignored by Git and Docker builds. Apply changes with:

```sh
docker compose up -d --no-deps --force-recreate app
# On production:
docker compose -f docker-compose.prod.yml up -d --no-deps --force-recreate app
```

Application-level inference quotas cap external calls at **5 per user/minute** and **20 total/minute** per API process (independent of [Groq account limits](https://console.groq.com/docs/rate-limits)). On `429`, calls pause for the `Retry-After` window (defaulting to 60 seconds). Timeouts, missing keys, authentication errors, or invalid tool selections fall back seamlessly to deterministic database lookups while still returning HTTP `200`:

```json
{
  "answer": "Payment has not yet been confirmed.",
  "delay_reason": "payment_pending",
  "provider": "deterministic",
  "fallback_reason": "rate_limited",
  "notice": "The AI request limit was reached. This answer comes directly from your order records."
}
```

Successful Groq calls return `"provider": "groq"` without `fallback_reason`. Standard HTTP rate limiting remains active independently and returns `429` when exceeded.

## Production Deployment

Copy `.env.prod.example` to `.env` on the host (`chmod 600 .env`) and configure `DOMAIN`, PostgreSQL credentials, `DATABASE_URL`, independent `SECRET_KEY` and `JWT_SECRET_KEY` values, and evaluation flags. Point DNS at the host and allow ports `80/tcp` and `443/tcp` for Caddy.

```sh
cp Caddyfile.example Caddyfile
docker compose -f docker-compose.prod.yml up -d postgres redis
docker compose -f docker-compose.prod.yml build app worker
docker compose -f docker-compose.prod.yml run --rm app alembic upgrade head
docker compose -f docker-compose.prod.yml up -d
```

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md) for local development, regression tests, and safe test-environment requirements.

## AI Usage

AI agents were used to orchestrate implementation, testing, and documentation workflows, while all technical and architectural decisions were made by the author.
