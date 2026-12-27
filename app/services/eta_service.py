from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.order import Order
from app.models.tracking import OrderTracking
from app.core.config import get_settings
from app.services.route_service import active_orders, plan_pair, remaining_km


class ETAService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.AVG_SPEED_KMH = 25.0

    async def calculate_eta(self, order: Order) -> Optional[int]:
        if order.status not in ["PICKED_UP", "READY"]:
            return None

        if not order.rider_id:
            return None

        tracking = await self.db.execute(
            select(OrderTracking).where(OrderTracking.order_id == order.id)
        )
        tracking = tracking.scalar_one_or_none()

        if not tracking or tracking.rider_latitude is None or tracking.rider_longitude is None:
            return None

        pair = []
        if get_settings().ENABLE_ROUTE_BATCHING:
            pair = plan_pair(await active_orders(self.db, order.rider_id))
        distance_km = remaining_km(
            (float(tracking.rider_latitude), float(tracking.rider_longitude)), order, pair
        )

        time_hours = distance_km / self.AVG_SPEED_KMH
        eta_seconds = int(time_hours * 3600)

        return max(eta_seconds, 60)

    async def calculate_eta_by_id(self, order_id: str) -> Optional[int]:
        result = await self.db.execute(select(Order).where(Order.id == order_id))
        order = result.scalar_one_or_none()
        if not order:
            return None
        return await self.calculate_eta(order)