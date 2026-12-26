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
                SELECT o.id FROM orders o
                LEFT JOIN offers off ON off.order_id = o.id AND off.status IN ('pending', 'accepted')
                WHERE o.status = 'READY' AND o.rider_id IS NULL AND off.id IS NULL
                ORDER BY o.created_at ASC
            """)
            result = await db.execute(query)
            order_ids = list(result.scalars().all())

        if not order_ids:
            return

        sem = asyncio.Semaphore(max(1, settings.DISPATCH_WORKER_CONCURRENCY))

        async def _dispatch_one(oid: str) -> None:
            async with sem:
                async with async_session_maker() as session:
                    try:
                        await DispatchService(session).dispatch_order(oid)
                    except Exception as e:
                        logger.error("Failed to dispatch order", order_id=oid, error=str(e))

        await asyncio.gather(*[_dispatch_one(oid) for oid in order_ids])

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