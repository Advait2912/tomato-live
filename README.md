# Tomato Live

**Tomato Live: Order Dispatch and Live Tracking Backend**

Backend system for food delivery order dispatch and real-time tracking, built for India AI Open 2026 Round 2.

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
| M1: Authentication | ✅ Implemented |
| M2: Order State Machine | ✅ Implemented |
| M3: Rider Location Ingestion | ✅ Implemented |
| M4: Dispatch Engine | ✅ Implemented |
| M5: Live Tracking & ETA | ✅ Implemented |
| M6: Payment Webhook | ✅ Implemented |
| M7: AI Support | ✅ Implemented |
| G1: Integration Tests | 🚧 In Progress |
| G2: Simulator | ✅ Implemented |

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