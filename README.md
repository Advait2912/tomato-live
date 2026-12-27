# Tomato Live

[Live API](https://3.6.164.72.sslip.io) · [Swagger](https://3.6.164.72.sslip.io/docs) · [OpenAPI](https://3.6.164.72.sslip.io/openapi.json) · [Architecture](ARCHITECTURE.md)

I built the dispatch and tracking backend for the India AI Open Round 2 challenge. The part I wanted to get right was the gap between a restaurant marking an order ready and a rider picking it up. A rider can ignore an offer, accept it just as it expires, or already have another delivery. The customer still needs a sensible answer to “Where’s my order?”

I use FastAPI for HTTP and server-sent events (SSE), PostgreSQL for orders and assignments, and Redis for nearby riders and live updates. A separate Python worker handles dispatch. The demo runs on one EC2 instance in Mumbai behind Caddy.

## Try it locally

You need Docker with Compose v2. From the repository root, run:

```sh
# On a fresh checkout
cp .env.example .env
docker compose up -d --build
docker compose ps
curl http://localhost:8000/health
```

Open [local Swagger](http://localhost:8000/docs). The development Compose file supplies local database credentials and enables the evaluation hook. Both bonus flags default to true in Compose. To run without either feature, set `ENABLE_ROUTE_BATCHING=false` or `ENABLE_SURGE_DISPATCH=false` in `.env` and run `docker compose up -d` again.

## Test logins

I use temporary test identities so two people trying the API don’t have to share an account. Set `BASE` to the public URL above to try the deployed version instead.

```sh
BASE=http://localhost:8000
curl -sS "$BASE/api/eval/actors" -H 'Content-Type: application/json' \
  -d '{"riders":2,"restaurants":1,"customers":1,"near":{"lat":26.85,"lng":80.95},"rider_capacity":2}'
```

The response has `riders`, `restaurants` and `customers`. Each entry has an ID and a token. Riders also have a capacity. Send the matching token as `Authorization: Bearer <token>`. Post a GPS ping before expecting a rider to receive an offer.

For a normal login, register at `POST /api/auth/register` and use the email and password at `POST /api/auth/login`. The public registration endpoint cannot create admins. The admin test uses an isolated database fixture.

## Follow one order

1. **Customer** — Create an order with a unique key. Reuse that key and body to retry safely. Changing the body with the same key returns 409.
2. **Customer** — Open the tracking stream in another terminal. It sends the current state first.
3. **Mock payment provider** — Sign the exact request bytes. Payment moves the order from PLACED to ACCEPTED. A duplicate event returns `duplicate` without changing the order again.
4. **Restaurant** — Mark the order READY. The worker now looks for nearby riders.
5. **Rider** — Send a location every five seconds. Poll offers and accept within 30 seconds. The order stays READY until the rider marks it PICKED_UP, then DELIVERED.
6. **Customer** — Ask support before and after acceptance. The first answer should say the order is waiting for a rider. The second should say a rider is assigned.

Here’s the first request. Replace the shell variables with values from the actors response.

```sh
curl -sS "$BASE/api/orders" \
  -H "Authorization: Bearer $CUSTOMER_TOKEN" \
  -H "Idempotency-Key: demo-001" -H "Content-Type: application/json" \
  -d '{"restaurant_id":"'"$RESTAURANT_ID"'","total":"150.00","currency":"INR","pickup_lat":26.85,"pickup_lng":80.95,"pickup_address":"Cafe","dropoff_lat":26.86,"dropoff_lng":80.96,"dropoff_address":"Home"}'

curl -N "$BASE/api/orders/$ORDER_ID/track" -H "Authorization: Bearer $CUSTOMER_TOKEN"
```

The [simulator](simulator/simulate.py) runs the delivery lifecycle. For signed payments it sends `{"id":"evt-001","type":"payment.succeeded","data":{"order_id":"<id>","amount":150}}`. The header is `X-Signature: t=<unix_seconds>,v1=<hex_digest>`. The digest is HMAC-SHA256 over the ASCII timestamp, a period and the original body bytes. The published challenge key is `whsec_aiopen_r2_test`. Use a private key and disable actor creation outside evaluation.

## API and feature status

All rows below are implemented. [Swagger](https://3.6.164.72.sslip.io/docs) has the request schemas. Errors share `code`, `message` and `details`.

| Feature | Endpoint | What to check |
| --- | --- | --- |
| M1 Roles | `POST /api/auth/register`, `/api/auth/login`, `/api/auth/refresh` | Customer, restaurant, rider and admin permissions. Use an access token for API calls. |
| Evaluation | `POST /api/eval/actors` | Requires `EVAL_ENABLED=true`. |
| M2 Orders | `POST /api/orders`, `GET /api/orders/{id}` | Customer-scoped idempotency and ownership checks. |
| M2 Status | `POST /api/orders/{id}/status` | Send e.g. `{"status":"READY"}`. A customer or restaurant can cancel until delivery, including after pickup. |
| M3 GPS | `POST /api/riders/{id}/location` | Send latitude, longitude and a UTC timestamp. Silent riders drop out of matching after 60 seconds. |
| M4 Dispatch | `GET /api/riders/{id}/offers`, `POST /api/riders/{id}/offers/{offerId}/accept` | Nearest eligible rider within 5 km, then retry after expiry. |
| M5 Tracking | `GET /api/orders/{id}/track` | SSE status, coordinates and ETA in seconds when GPS is available. |
| M6 Payments | `POST /api/payments/webhook` | Signature, timestamp, event ID and exact amount checks. |
| M7 Support | `POST /api/support/ask` | Send `{"order_id":"<id>","question":"Why is it late?"}`. Inspect `tools_used` and `delay_reason`. |
| Batching | `GET /api/riders/{id}/route` | Two assigned orders with the same pickup and nearby destinations share a route. |
| Surge | Dispatch worker | When orders outnumber slots, prioritize time spent READY. |
| Rate limits | API middleware | The 61st location request in a minute returns 429 for that rider. |

## Tests and results

Create the test database once on a fresh local install. Pytest and the benchmark recreate tables in `tomato_live_test`. The benchmark also clears Redis database 1. Run these commands one at a time on the local stack.

```sh
docker compose exec -T postgres createdb -U postgres -T template_postgis tomato_live_test
docker compose exec -T app pytest tests -q
docker compose exec -T app python scripts/verify_300_100.py
docker compose exec -T app python -m simulator.simulate --orders 200 --riders 100
```

G1 covers dispatch races in [tests/concurrency](tests/concurrency). G2 moves riders and simulates disconnects. The separate 300-order benchmark uses an isolated database and invokes worker cycles directly. The [HTTPS test](scripts/aws_stress.py) exercises a running worker and retries the same order and payment ten times concurrently. Only run it against a test deployment you control.

### What I measured on December 27

| Check | Result |
| --- | --- |
| Local test suite | 68 passed, including role checks and dispatch races |
| Moving-rider simulation | 200 of 200 delivered, 100 riders, 1,026 GPS pings, SSE check passed |
| Isolated local benchmark | 300 of 300 delivered in 27.98 s |
| AWS over HTTPS | 300 of 300 delivered in 30.26 s with 100 riders at capacity two |
| Concurrent retries on AWS | 10 order requests returned one ID. Replaying a signed payment 10 times processed it once. |

The AWS run recorded no duplicate assignments, 429s or 5xx responses. I checked the database afterward and found no riders above capacity. That snapshot alone can’t rule out a transient overload, so the test suite also races simultaneous acceptances.

The 300-order script usually delivers before the next assigned GPS ping. I checked tracking separately with three orders competing for two slots. The rider received the oldest two, the route included both stops, and the customer’s ETA changed from 192 to 112 seconds as the rider moved. The third order was delivered after a slot opened.

## Deployment

Copy `.env.prod.example` to `.env` on the host. Set the domain, matching PostgreSQL credentials and database URL, independent JWT and application secrets, and the evaluation settings. Keep the file private. Point the domain at the host and allow HTTP and HTTPS for Caddy.

```sh
cp Caddyfile.example Caddyfile
docker compose -f docker-compose.prod.yml up -d postgres redis
docker compose -f docker-compose.prod.yml build app worker
docker compose -f docker-compose.prod.yml run --rm app alembic upgrade head
docker compose -f docker-compose.prod.yml up -d
```

## AI usage log

- During development I used AI coding assistants for implementation, debugging, test cases and documentation.
- On December 27 I used Codex to review the code against the brief, fix payment notifications and support answers, add batching and surge scheduling, and run Docker and AWS checks. Codex also helped revise this README and the architecture notes.
- At runtime the demo uses deterministic tool calls against order data. The optional OpenAI path can select tools when `AI_PROVIDER=openai` and `AI_API_KEY` are set. The API builds the customer-facing status from the tool results. The deployed demo makes no external model calls.
