from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.order import Order
from app.models.tracking import OrderTracking
from app.models.rider_location import RiderLocation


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

        if not tracking or not tracking.rider_latitude or not tracking.rider_longitude:
            return None

        from math import radians, sin, cos, sqrt, atan2

        def haversine(lat1, lon1, lat2, lon2):
            R = 6371.0
            lat1, lon1, lat2, lon2 = map(radians, [float(lat1), float(lon1), float(lat2), float(lon2)])
            dlat = lat2 - lat1
            dlon = lon2 - lon1
            a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
            c = 2 * atan2(sqrt(a), sqrt(1 - a))
            return R * c

        distance_km = haversine(
            float(tracking.rider_latitude),
            float(tracking.rider_longitude),
            float(order.dropoff_lat),
            float(order.dropoff_lng),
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