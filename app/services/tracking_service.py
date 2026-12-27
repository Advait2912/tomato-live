import asyncio
import json
import uuid
from datetime import datetime, timezone
from typing import Optional, Dict, Set
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.order import Order, OrderStatus
from app.models.tracking import OrderTracking
from app.models.rider_location import RiderLocation
from app.services.eta_service import ETAService
from app.services.location_service import _get_redis_client

logger = get_logger(__name__)

# Process-wide subscription registry for fast local SSE fan-out.
# Events are also published to Redis channel `order:{order_id}:events` tagged
# with `_origin` so remote workers deliver them without duplicating local events.
_PROCESS_ID = uuid.uuid4().hex
_subscriptions: Dict[str, Set[asyncio.Queue]] = {}
_locks: Dict[str, asyncio.Lock] = {}
_pubsub_task: Optional[asyncio.Task] = None


def order_events_channel(order_id: str) -> str:
    """Return the Redis Pub/Sub channel name for an order's live events."""
    return f"order:{order_id}:events"


async def _fanout_local(order_id: str, event: dict) -> None:
    lock = _locks.get(order_id)
    if lock is None:
        return
    async with lock:
        if order_id not in _subscriptions:
            return
        dead_queues = set()
        for queue in _subscriptions[order_id]:
            try:
                queue.put_nowait(event)
            except asyncio.QueueFull:
                dead_queues.add(queue)
        for dead_queue in dead_queues:
            _subscriptions[order_id].discard(dead_queue)
        if not _subscriptions[order_id]:
            del _subscriptions[order_id]
            _locks.pop(order_id, None)


async def _pubsub_listener_loop() -> None:
    """Subscribe to `order:*:events` and forward remote events to local SSE queues."""
    redis_client = _get_redis_client(get_settings().REDIS_URL)
    pubsub = redis_client.pubsub()
    try:
        await pubsub.psubscribe("order:*:events")
        while True:
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if not msg or msg.get("type") != "pmessage":
                await asyncio.sleep(0.05)
                continue
            try:
                data = json.loads(msg["data"])
            except Exception:
                continue
            if data.get("_origin") == _PROCESS_ID:
                continue
            data.pop("_origin", None)
            oid = data.get("order_id")
            if oid and oid in _subscriptions:
                # Only the API process serving an interested client needs this ETA.
                if (data.get("event_type") == "status_update"
                        and data.get("status") in ("READY", "PICKED_UP")
                        and data.get("eta_seconds") is None):
                    from app.core.database import async_session_maker
                    try:
                        async with async_session_maker() as db:
                            data["eta_seconds"] = await ETAService(db).calculate_eta_by_id(oid)
                    except Exception as exc:
                        logger.warning("Remote ETA unavailable", order_id=oid, error=str(exc))
                await _fanout_local(oid, data)
    except asyncio.CancelledError:
        pass
    except Exception as exc:
        logger.warning("Redis Pub/Sub listener stopped", error=str(exc))
    finally:
        try:
            await pubsub.punsubscribe("order:*:events")
            await pubsub.aclose()
        except Exception:
            pass


def start_pubsub_listener() -> None:
    global _pubsub_task
    if _pubsub_task is None or _pubsub_task.done():
        _pubsub_task = asyncio.create_task(_pubsub_listener_loop())


async def stop_pubsub_listener() -> None:
    global _pubsub_task
    if _pubsub_task is not None and not _pubsub_task.done():
        _pubsub_task.cancel()
        try:
            await _pubsub_task
        except asyncio.CancelledError:
            pass
    _pubsub_task = None


class TrackingService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.eta_service = ETAService(db)

    def _get_lock(self, order_id: str) -> asyncio.Lock:
        if order_id not in _locks:
            _locks[order_id] = asyncio.Lock()
        return _locks[order_id]

    async def subscribe(
        self,
        order_id: str,
        user_id: str,
        order: Optional[Order] = None,
    ) -> asyncio.Queue:
        if order is None:
            order = await self._get_order_with_auth(order_id, user_id)
        if not order:
            raise ValueError("Order not found or unauthorized")

        queue: asyncio.Queue = asyncio.Queue(maxsize=100)

        async with self._get_lock(order_id):
            if order_id not in _subscriptions:
                _subscriptions[order_id] = set()
            _subscriptions[order_id].add(queue)

        await self._send_current_state(queue, order)

        return queue

    async def unsubscribe(self, order_id: str, queue: asyncio.Queue) -> None:
        async with self._get_lock(order_id):
            if order_id in _subscriptions:
                _subscriptions[order_id].discard(queue)
                if not _subscriptions[order_id]:
                    del _subscriptions[order_id]
                    _locks.pop(order_id, None)

    async def _send_current_state(self, queue: asyncio.Queue, order: Order) -> None:
        tracking = await self._get_or_create_tracking(order.id)
        eta = await self.eta_service.calculate_eta(order)

        event = {
            "event_type": "status_update",
            "order_id": order.id,
            "status": order.status.value,
            "eta_seconds": eta,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if tracking.rider_latitude and tracking.rider_longitude:
            event["event_type"] = "location_update"
            event["rider_latitude"] = str(tracking.rider_latitude)
            event["rider_longitude"] = str(tracking.rider_longitude)
            if tracking.rider_heading:
                event["rider_heading"] = tracking.rider_heading
            if tracking.rider_speed:
                event["rider_speed"] = tracking.rider_speed

        try:
            queue.put_nowait(event)
        except asyncio.QueueFull:
            pass

    async def broadcast_location_update(self, order_id: str, rider_location: RiderLocation) -> None:
        tracking = await self._get_or_create_tracking(order_id)
        tracking.rider_latitude = rider_location.latitude
        tracking.rider_longitude = rider_location.longitude
        tracking.last_location_update = rider_location.timestamp
        tracking.updated_at = datetime.now(timezone.utc)

        # Sessions disable autoflush. ETA must use this ping, not the previous one.
        await self.db.flush()
        eta = await self.eta_service.calculate_eta_by_id(order_id)
        tracking.eta_seconds = eta

        await self.db.commit()

        event = {
            "event_type": "location_update",
            "order_id": order_id,
            "rider_latitude": str(rider_location.latitude),
            "rider_longitude": str(rider_location.longitude),
            "rider_heading": rider_location.heading,
            "rider_speed": rider_location.speed,
            "eta_seconds": eta,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        await self._broadcast(order_id, event)

    async def broadcast_status_update(self, order_id: str, status: OrderStatus) -> None:
        # Remote subscribers may exist even when this process has no listeners.
        eta = None
        if order_id in _subscriptions and status in (OrderStatus.READY, OrderStatus.PICKED_UP):
            eta = await self.eta_service.calculate_eta_by_id(order_id)

        event = {
            "event_type": "status_update",
            "order_id": order_id,
            "status": status.value,
            "eta_seconds": eta,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        await self._broadcast(order_id, event)

    async def _broadcast(self, order_id: str, event: dict) -> None:
        await _fanout_local(order_id, event)

        # Best-effort cross-process publish via Redis Pub/Sub
        await self._publish_redis_event(order_id, event)

    async def _publish_redis_event(self, order_id: str, event: dict) -> None:
        try:
            redis_client = _get_redis_client(get_settings().REDIS_URL)
            envelope = {**event, "_origin": _PROCESS_ID}
            await redis_client.publish(order_events_channel(order_id), json.dumps(envelope, default=str))
        except Exception as exc:
            logger.warning("Redis Pub/Sub publish failed", order_id=order_id, error=str(exc))

    async def _get_order_with_auth(self, order_id: str, user_id: str) -> Optional[Order]:
        result = await self.db.execute(
            select(Order).where(
                Order.id == order_id,
                (Order.customer_id == user_id)
                | (Order.restaurant_id == user_id)
                | (Order.rider_id == user_id),
            )
        )
        return result.scalar_one_or_none()

    async def _get_or_create_tracking(self, order_id: str) -> OrderTracking:
        result = await self.db.execute(select(OrderTracking).where(OrderTracking.order_id == order_id))
        tracking = result.scalar_one_or_none()

        if not tracking:
            tracking = OrderTracking(
                id=str(order_id),
                order_id=order_id,
            )
            self.db.add(tracking)
            await self.db.flush()

        return tracking