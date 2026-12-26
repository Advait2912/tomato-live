# Tomato Live

**Tomato Live: Order Dispatch and Live Tracking Backend**

**Backend system for food delivery order dispatch and real-time tracking, built for India AI Open 2026 Round 2.**

## Live Deployment (AWS `ap-south-1`)

- **Base URL:** `https://3.6.164.72.sslip.io` *(stable Elastic IP + Caddy Let's Encrypt HTTPS)*
- **Health Check:** `https://3.6.164.72.sslip.io/health`
- **Swagger / OpenAPI Docs:** `https://3.6.164.72.sslip.io/docs`
- **Infrastructure:** Single EC2 `t3.small` (`CpuCredits=standard`, 2 GB RAM + 2 GB swap, 25 GB `gp3`), private PostgreSQL 16 + PostGIS 3.4 & Redis 7 (no public DB/Redis/API ports), `APP_ENV=production`, `DEBUG=false`, `EVAL_ENABLED=true`, `WEBHOOK_SECRET=whsec_aiopen_r2_test`.

## Features

- **Authentication & Authorization**: JWT-based auth with roles (customer, restaurant, rider, admin)
- **Order State Machine**: PLACED → ACCEPTED → READY → PICKED_UP → DELIVERED with validation
- **Idempotent Order Creation**: Idempotency-Key header prevents duplicate orders
- **Rider Location Ingestion**: PostGIS + Redis GEO for real-time location tracking
- **Dispatch Engine**: Nearest available rider assignment with 30-second acceptance window
- **Concurrency Safety**: Database-level locking, unique constraints, atomic transactions
- **Live Tracking**: SSE endpoint for real-time rider location and order status updates
- **ETA Calculation**: Haversine-based ETA from actual rider location
- **Payment Webhook**: HMAC-SHA256 verified mock payment integration
- **AI Support**: Tool-calling AI for order status, tracking, and delay reasons
- **Evaluation Hooks**: Actor generation and offer inspection endpoints

## Technology Stack

- **Language**: Python 3.12+
- **Framework**: FastAPI (async)
- **Database**: PostgreSQL 16 + PostGIS 3.4
- **ORM**: SQLAlchemy 2.0 (async)
- **Migrations**: Alembic
- **Cache/Queue**: Redis 7
- **Auth**: JWT (python-jose), bcrypt (passlib)
- **Real-time**: Server-Sent Events (SSE)
- **Testing**: pytest, pytest-asyncio
- **Deployment**: Docker, Docker Compose
- **Documentation**: OpenAPI/Swagger

## Prerequisites

- Docker and Docker Compose
- Python 3.12+ (for local development)
- PostgreSQL 16+ with PostGIS (if running without Docker)

## Installation

### Using Docker (Recommended)

```bash
# Clone the repository
git clone <repository-url>
cd tomato-live

# Copy environment file
cp .env.example .env

# Start services
docker-compose up -d

# Run migrations
docker-compose exec app alembic upgrade head

# Access API docs at http://localhost:8000/docs
```

### Local Development

```bash
# Create virtual environment
python -m venv venv
source venv/bin/activate

# Install dependencies
pip install -r requirements.txt

# Set environment variables
cp .env.example .env
# Edit .env with your database/Redis URLs

# Run migrations
alembic upgrade head

# Start server
uvicorn app.main:app --reload

# Start dispatch worker (separate terminal)
python -m app.workers.dispatch_worker
```

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `DATABASE_URL` | PostgreSQL connection string | Required |
| `REDIS_URL` | Redis connection string | Required |
| `SECRET_KEY` | App secret key (32+ chars) | Required |
| `JWT_SECRET_KEY` | JWT signing key (32+ chars) | Required |
| `WEBHOOK_SECRET` | Payment webhook secret | `whsec_aiopen_r2_test` |
| `DISPATCH_SEARCH_RADIUS_KM` | Max distance for rider search | `5.0` |
| `DISPATCH_OFFER_TIMEOUT_SECONDS` | Offer acceptance window | `30` |
| `RIDER_OFFLINE_THRESHOLD_SECONDS` | Rider offline timeout | `60` |
| `EVAL_ENABLED` | Enable evaluation endpoints | `false` |
| `APP_ENV` | Environment (development/production/test) | `development` |

## Database Migrations

```bash
# Create new migration
alembic revision --autogenerate -m "description"

# Apply migrations
alembic upgrade head

# Rollback
alembic downgrade -1
```

## Running the Server

```bash
# Development
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000

# Production
gunicorn app.main:app -w 4 -k uvicorn.workers.UvicornWorker --bind 0.0.0.0:8000
```

## Running Background Workers

```bash
# Dispatch worker (handles order assignment, offer expiry, redispatch)
python -m app.workers.dispatch_worker
```

## Running Tests

```bash
# All tests
pytest

# Unit tests
pytest tests/unit/

# Integration tests
pytest tests/integration/

# Concurrency tests
pytest tests/concurrency/

# With coverage
pytest --cov=app --cov-report=html
```

## API Documentation

- **Swagger UI**: http://localhost:8000/docs
- **ReDoc**: http://localhost:8000/redoc
- **OpenAPI JSON**: http://localhost:8000/openapi.json

### Required API Contract

| Method | Endpoint | Description |
|--------|----------|-------------|
| POST | `/api/orders` | Create order (Idempotency-Key header) |
| POST | `/api/orders/:id/status` | Update order status |
| POST | `/api/riders/:id/location` | Ingest rider location |
| POST | `/api/riders/:id/offers/:offerId/accept` | Accept dispatch offer |
| GET | `/api/orders/:id` | Fetch order |
| GET | `/api/orders/:id/track` | SSE tracking endpoint |
| POST | `/api/payments/webhook` | Payment webhook |
| POST | `/api/support/ask` | AI support |
| POST | `/api/eval/actors` | Generate test actors |
| GET | `/api/riders/:id/offers` | Get rider offers |

## Test Accounts

After running `POST /api/eval/actors` (requires `EVAL_ENABLED=true`):

```json
{
  "riders": 10,
  "restaurants": 10,
  "customers": 10,
  "near": {"lat": 26.85, "lng": 80.95},
  "rider_capacity": 2
}
```

Returns JWT tokens for all actors.

## Feature Implementation Status

| Module | Status |
|--------|--------|
| M1: Authentication & Roles | ✅ Implemented (bcrypt, HS256 JWT, refresh token type guard, rate limiting) |
| M2: Order State Machine & Idempotency | ✅ Implemented (user-scoped `Idempotency-Key`, SHA-256 payload hash, row locking) |
| M3: Rider Location Ingestion | ✅ Implemented (pipelined Redis GEO + `riders:last_update` ZSET, PostGIS fallback, 60s offline loop) |
| M4: Dispatch Engine | ✅ Implemented (`DispatchEngine`, `OfferManager`, `RedispatchService`, next-rider redispatch) |
| M5: Live Tracking & ETA | ✅ Implemented (SSE + Redis Pub/Sub publish + Haversine ETA updates) |
| M6: Payment Webhook | ✅ Implemented (raw-bytes HMAC-SHA256, 300s replay guard, unique `provider_event_id`) |
| M7: AI Support | ✅ Implemented (deterministic read-only tool calls + `delay_reason` classification) |
| G1: Tests & Concurrency Suite | ✅ **55/55 passing** (isolated `tomato_live_test` + Redis DB `1`) |
| G2: Simulator | ✅ Implemented (`simulator/simulate.py` — signed webhooks, `PICKED_UP` → `DELIVERED`, disconnects, SSE) |
| Bonus: Rate Limiting | ✅ Implemented (actor + endpoint sliding-window buckets, aggregate IP guard) |

## Measured Latencies & Benchmarks

### Live Public HTTPS AWS Stress Test (`https://3.6.164.72.sslip.io`, `t3.small`)

- **Total elapsed (10× dup orders + 10× dup webhooks + 100 riders + 300 full orders):** **`27.9 s`** *(previous run: `28.26 s`)*
- **10× concurrent duplicate orders / webhooks:** **PASS** / **PASS**
- **Orders created → paid → `READY` → accepted → `PICKED_UP` → `DELIVERED`:** **`300 / 300`**
- **Duplicate assignments:** **`0`** | **HTTP `429`:** **`0`** | **HTTP `5xx`:** **`0`**
- **EC2 memory right after stress test:** `864 MiB` used / `1.0 GiB` available (`~392 MiB` across all 5 containers)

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

### Live Dispatch Architecture Comparison (300 orders / 150 riders, `capacity=2`)

| Architecture | Dispatch Time | Offered | Avg Pickup | p95 Pickup | Duplicates | Over-Cap |
|---|---:|---:|---:|---:|---:|---:|
| **Greedy (`conc=5`, current)** | `1,808.3 ms` | `278` | `0.565 km` | `1.560 km` | `0` | `0` |
| **Greedy (`conc=15`)** | `2,171.1 ms` | `278` | `0.569 km` | `1.559 km` | `0` | `0` |
| **Two-Pass Batch (hybrid)** | `1,505.9 ms` | `276` | `0.521 km` | `1.846 km` | `0` | `0` |

See [ARCHITECTURE.md](ARCHITECTURE.md) for full details on concurrency safety, edge-case prevention, Redis/PostGIS design, and scaling trade-offs.

## AI Usage Log

- GitHub Copilot: Code generation assistance
- No external LLM API used for AI support (mock implementation)

## Deployment

### Docker (Production)

```bash
docker-compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

### AWS (Example)

1. **ECS Fargate** for app and worker services
2. **RDS PostgreSQL** with PostGIS extension
3. **ElastiCache Redis** for caching and geo
4. **ALB** for load balancing
5. **Secrets Manager** for credentials

See `docs/aws-deployment.md` for detailed instructions.

### Simpler Alternative

- **Railway** / **Render** / **Fly.io** for container deployment
- **Managed PostgreSQL** (Supabase, Neon, Railway)
- **Managed Redis** (Upstash, Railway)

## Architecture

See [ARCHITECTURE.md](ARCHITECTURE.md) for detailed architecture documentation including:
- System architecture diagram
- Database schema
- Concurrency control strategy
- Dispatch lifecycle
- Real-time tracking strategy
- Failure handling

## License

MIT License - see LICENSE file for details.