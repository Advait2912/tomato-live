"""Isolated local 300-order / 100-rider (cap=2) lifecycle verification.

Runs against a dedicated *_test PostgreSQL database and Redis DB 1 using a real
Uvicorn server with RateLimitMiddleware enabled and signed payment webhooks.

Usage:
  TEST_DATABASE_URL=postgresql+asyncpg://postgres:postgres@localhost:5432/tomato_live_test \
  TEST_REDIS_URL=redis://localhost:6379/1 \
  python scripts/verify_300_100.py
"""

import asyncio
import json
import os
import time
from urllib.parse import urlparse

from sqlalchemy.engine import make_url

TEST_DATABASE_URL = os.getenv(
    "TEST_DATABASE_URL", "postgresql+asyncpg://postgres:postgres@postgres:5432/tomato_live_test"
)
TEST_REDIS_URL = os.getenv("TEST_REDIS_URL", "redis://redis:6379/1")

_ALLOWED_LOCAL_PG_HOSTS = {"localhost", "127.0.0.1", "::1", "postgres"}
_ALLOWED_LOCAL_REDIS_HOSTS = {"localhost", "127.0.0.1", "::1", "redis"}

_pg_url = make_url(TEST_DATABASE_URL)
_db_name = _pg_url.database or ""
_pg_host = (_pg_url.host or "").lower()
if _pg_host not in _ALLOWED_LOCAL_PG_HOSTS:
    raise RuntimeError(f"Refusing to run destructive benchmark on non-local DB host: {_pg_host!r}")
if not _db_name.endswith("_test") or _db_name == "tomato_live":
    raise RuntimeError(f"Refusing to run destructive benchmark on non-test DB: {_db_name!r}")

_redis_parsed = urlparse(TEST_REDIS_URL)
_redis_host = (_redis_parsed.hostname or "").lower()
_redis_db = (_redis_parsed.path or "").lstrip("/")
if _redis_host not in _ALLOWED_LOCAL_REDIS_HOSTS:
    raise RuntimeError(f"Refusing to flush non-local Redis host: {_redis_host!r}")
if _redis_db != "1":
    raise RuntimeError(f"Refusing to flush Redis DB other than '1': {_redis_db!r}")

os.environ["APP_ENV"] = "production"
os.environ["DEBUG"] = "false"
os.environ["DATABASE_URL"] = TEST_DATABASE_URL
os.environ["REDIS_URL"] = TEST_REDIS_URL
os.environ["SECRET_KEY"] = "sim-secret-key-for-isolated-verification-32c"
os.environ["JWT_SECRET_KEY"] = "sim-jwt-secret-key-for-isolated-verification-32c"
os.environ["WEBHOOK_SECRET"] = "whsec_aiopen_r2_test"
os.environ["EVAL_ENABLED"] = "true"
os.environ["RATE_LIMIT_ENABLED"] = "true"
os.environ["LOG_LEVEL"] = "WARNING"

import httpx
import uvicorn
from sqlalchemy import func, select

import simulator.simulate as sim
from app.core.config import get_settings
from app.core.database import Base, async_session_maker, engine
from app.core.logging import configure_logging
from app.main import app as fastapi_app
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.models.rider import Rider
from app.services.location_service import LocationService
from app.workers.dispatch_worker import DispatchWorker

get_settings.cache_clear()


async def wait_healthy(base_url: str, timeout_s: float = 15.0) -> None:
    deadline = time.perf_counter() + timeout_s
    async with httpx.AsyncClient(base_url=base_url, timeout=2.0) as c:
        while time.perf_counter() < deadline:
            try:
                if (await c.get("/health")).status_code == 200:
                    return
            except Exception:
                pass
            await asyncio.sleep(0.1)
    raise RuntimeError("uvicorn not healthy")


async def main() -> None:
    configure_logging()
    async with async_session_maker() as db:
        await LocationService(db).redis.flushdb()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)

    config = uvicorn.Config(
        fastapi_app, host="127.0.0.1", port=8025, log_level="warning", access_log=False
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    base_url = "http://127.0.0.1:8025"

    http_429_count = 0

    async def _on_response(response: httpx.Response) -> None:
        nonlocal http_429_count
        if response.status_code == 429:
            http_429_count += 1

    try:
        await wait_healthy(base_url)
        t0 = time.perf_counter()
        async with httpx.AsyncClient(
            base_url=base_url, timeout=30.0, event_hooks={"response": [_on_response]}
        ) as ac:
            riders, rests, custs = await sim.create_actors_via_api(
                ac, 100, 10, 50, rider_capacity=2
            )
            gps_sent = 0
            s, _ = await sim.send_gps_tick(ac, riders, concurrency=25, disconnect_rate=0.0)
            gps_sent += s

            orders = await sim.create_orders_via_api(ac, custs, rests, 300, concurrency=25)

            worker = DispatchWorker()
            total_accepted = 0
            total_rejected = 0
            total_delivered = 0
            total_deliv_failed = 0
            rounds = 0

            for _ in range(9):
                rounds += 1
                await worker._process_ready_orders()
                s, _ = await sim.send_gps_tick(ac, riders, concurrency=25, disconnect_rate=0.0)
                gps_sent += s
                acc, rej = await sim.poll_and_accept_offers(
                    ac, riders, concurrency=25, accept_rate=1.0
                )
                deliv, dfail = await sim.complete_deliveries(ac, riders, concurrency=25)
                total_accepted += acc
                total_rejected += rej
                total_delivered += deliv
                total_deliv_failed += dfail

                async with async_session_maker() as db:
                    rem = (
                        await db.execute(
                            select(func.count(Order.id)).where(
                                Order.status.in_(
                                    [OrderStatus.READY.value, OrderStatus.PICKED_UP.value]
                                )
                            )
                        )
                    ).scalar() or 0
                if rem == 0:
                    break

        elapsed_s = round(time.perf_counter() - t0, 2)
        async with async_session_maker() as db:
            statuses = dict(
                (
                    await db.execute(
                        select(Order.status, func.count(Order.id)).group_by(Order.status)
                    )
                ).all()
            )
            dup_assign = len(
                (
                    await db.execute(
                        select(Offer.order_id)
                        .where(Offer.status == OfferStatus.ACCEPTED.value)
                        .group_by(Offer.order_id)
                        .having(func.count(Offer.id) > 1)
                    )
                ).all()
            )
            cap_viol = (
                await db.execute(
                    select(func.count(Rider.id)).where(Rider.current_load > Rider.capacity)
                )
            ).scalar() or 0

        result = {
            "elapsed_seconds": elapsed_s,
            "rounds": rounds,
            "riders": len(riders),
            "orders_created_paid_ready": len(orders),
            "gps_pings_sent": gps_sent,
            "offers_accepted": total_accepted,
            "offers_rejected": total_rejected,
            "orders_delivered": total_delivered,
            "delivery_failed": total_deliv_failed,
            "order_statuses": {str(k.value): v for k, v in statuses.items()},
            "http_429_count": http_429_count,
            "duplicate_assignments": dup_assign,
            "capacity_violations": int(cap_viol),
        }
        print("=== REAL 300-ORDER / 100-RIDER SIMULATION (ISOLATED TEST DB) ===")
        print(json.dumps(result, indent=2))
    finally:
        server.should_exit = True
        await task
        from app.services.location_service import close_redis_clients

        await close_redis_clients()
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
