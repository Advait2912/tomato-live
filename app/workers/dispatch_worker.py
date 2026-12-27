import asyncio
import signal
import sys
from datetime import datetime, timezone
from sqlalchemy import select, text

from app.core.config import get_settings
from app.core.database import async_session_maker, init_db
from app.core.logging import configure_logging, get_logger
from app.models.order import Order, OrderStatus
from app.models.offer import Offer, OfferStatus
from app.services.dispatch_service import DispatchService
from app.services.location_service import LocationService

settings = get_settings()
logger = get_logger(__name__)


async def free_slots(db):
    """Count fresh online slots once per cycle. Locked offer checks remain authoritative."""
    return await db.scalar(text("""
        SELECT COALESCE(SUM(GREATEST(0, r.capacity - r.current_load - COALESCE(p.n, 0))), 0)
        FROM riders r
        LEFT JOIN (
            SELECT rider_id, COUNT(*) AS n FROM offers
            WHERE status = 'pending' AND expires_at > NOW() GROUP BY rider_id
        ) p ON p.rider_id = r.id
        WHERE r.status = 'online'
          AND r.last_location_update > NOW() - make_interval(secs => :seconds)
    """), {"seconds": settings.RIDER_OFFLINE_THRESHOLD_SECONDS})


def schedule(rows, slots):
    surge = slots is not None and len(rows) > slots
    if surge:
        rows = sorted(rows, key=lambda r: (r.ready_at or r.created_at, r.id))
    return [r.id for r in rows], surge


def wave_size(demand, slots, concurrency):
    # With only a handful of slots two contenders may target one rider.
    # SKIP LOCKED could otherwise let a newer order jump ahead.
    if slots is None or demand <= slots:
        return demand
    if 0 < slots <= concurrency:
        return 1
    return max(1, concurrency)


class DispatchWorker:
    def __init__(self):
        self.running = False
        self.tasks: list[asyncio.Task] = []

    async def start(self):
        configure_logging()
        logger.info("Starting dispatch worker")
        await init_db()
        self.running = True

        self.tasks = [
            asyncio.create_task(self._dispatch_loop()),
            asyncio.create_task(self._expiry_loop()),
            asyncio.create_task(self._redispatch_loop()),
            asyncio.create_task(self._offline_loop()),
        ]

        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def stop(self):
        logger.info("Stopping dispatch worker")
        self.running = False
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    async def _dispatch_loop(self):
        while self.running:
            try:
                await self._process_ready_orders()
            except Exception as e:
                logger.error("Error in dispatch loop", error=str(e))
            await asyncio.sleep(1)

    async def _process_ready_orders(self):
        async with async_session_maker() as db:
            # Select only order IDs to avoid ORM hydration bugs with raw text()
            query = text("""
                SELECT o.id, o.ready_at, o.created_at FROM orders o
                LEFT JOIN offers off ON off.order_id = o.id AND off.status IN ('pending', 'accepted')
                WHERE o.status = 'READY' AND o.rider_id IS NULL AND off.id IS NULL
                ORDER BY o.created_at ASC
            """)
            result = await db.execute(query)
            rows = result.all()
            slots = await free_slots(db) if rows and settings.ENABLE_SURGE_DISPATCH else None
            order_ids, surge = schedule(rows, slots)
            if surge:
                logger.info("Surge dispatch", demand=len(rows), slots=int(slots))

        if not order_ids:
            return

        sem = asyncio.Semaphore(max(1, settings.DISPATCH_WORKER_CONCURRENCY))

        async def _dispatch_one(oid: str) -> bool:
            async with sem:
                async with async_session_maker() as session:
                    try:
                        return await DispatchService(session).dispatch_order(oid)
                    except Exception as e:
                        logger.error("Failed to dispatch order", order_id=oid, error=str(e))

                        return False

        # Let the oldest waiting orders compete for scarce slots first.
        width = wave_size(len(order_ids), slots, settings.DISPATCH_WORKER_CONCURRENCY)
        for start in range(0, len(order_ids), width):
            issued = await asyncio.gather(*(_dispatch_one(oid) for oid in order_ids[start:start + width]))
            if surge and slots > 0:
                slots -= sum(issued)
                if slots <= 0:
                    break

    async def _expiry_loop(self):
        while self.running:
            try:
                async with async_session_maker() as db:
                    dispatch_service = DispatchService(db)
                    expired = await dispatch_service.expire_offers()
                    if expired > 0:
                        logger.info("Expired offers", count=expired)
            except Exception as e:
                logger.error("Error in expiry loop", error=str(e))
            await asyncio.sleep(5)

    async def _redispatch_loop(self):
        while self.running:
            try:
                async with async_session_maker() as db:
                    dispatch_service = DispatchService(db)
                    redispatched = await dispatch_service.redispatch_expired_orders()
                    if redispatched > 0:
                        logger.info("Redispatched orders", count=redispatched)
            except Exception as e:
                logger.error("Error in redispatch loop", error=str(e))
            await asyncio.sleep(10)

    async def _offline_loop(self):
        """Mark riders silent past RIDER_OFFLINE_THRESHOLD_SECONDS (60s) offline."""
        while self.running:
            try:
                async with async_session_maker() as db:
                    marked = await LocationService(db).mark_offline_riders()
                    if marked > 0:
                        logger.info("Marked silent riders offline", count=marked)
            except Exception as e:
                logger.error("Error in offline detection loop", error=str(e))
            await asyncio.sleep(15)


async def main():
    worker = DispatchWorker()

    def signal_handler():
        asyncio.create_task(worker.stop())

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            asyncio.get_event_loop().add_signal_handler(sig, signal_handler)
        except NotImplementedError:
            pass

    try:
        await worker.start()
    except KeyboardInterrupt:
        await worker.stop()


if __name__ == "__main__":
    asyncio.run(main())