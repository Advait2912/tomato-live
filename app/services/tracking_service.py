import asyncio
import json
from datetime import datetime, timezone
from typing import Optional, Dict, Set
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.order import Order, OrderStatus
from app.models.tracking import OrderTracking
from app.models.rider_location import RiderLocation
from app.services.eta_service import ETAService


class TrackingService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.eta_service = ETAService(db)
        self._subscriptions: Dict[str, Set[asyncio.Queue]] = {}
        self._locks: Dict[str, asyncio.Lock] = {}

    def _get_lock(self, order_id: str) -> asyncio.Lock:
        if order_id not in self._locks:
            self._locks[order_id] = asyncio.Lock()
        return self._locks[order_id]

    async def subscribe(self, order_id: str, customer_id: str) -> asyncio.Queue:
        order = await self._get_order_with_auth(order_id, customer_id)
        if not order:
            raise ValueError("Order not found or unauthorized")

        queue: asyncio.Queue = asyncio.Queue(maxsize=100)

        async with self._get_lock(order_id):
            if order_id not in self._subscriptions:
                self._subscriptions[order_id] = set()
            self._subscriptions[order_id].add(queue)

        await self._send_current_state(queue, order)

        return queue

    async def unsubscribe(self, order_id: str, queue: asyncio.Queue) -> None:
        async with self._get_lock(order_id):
            if order_id in self._subscriptions:
                self._subscriptions[order_id].discard(queue)
                if not self._subscriptions[order_id]:
                    del self._subscriptions[order_id]
                    if order_id in self._locks:
                        del self._locks[order_id]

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
        async with self._get_lock(order_id):
            if order_id in self._subscriptions:
                dead_queues = set()
                for queue in self._subscriptions[order_id]:
                    try:
                        queue.put_nowait(event)
                    except asyncio.QueueFull:
                        dead_queues.add(queue)

                for dead_queue in dead_queues:
                    self._subscriptions[order_id].discard(dead_queue)

    async def _get_order_with_auth(self, order_id: str, customer_id: str) -> Optional[Order]:
        result = await self.db.execute(
            select(Order).where(Order.id == order_id, Order.customer_id == customer_id)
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