from typing import Optional, List
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from app.models.rider import Rider, RiderStatus
from app.models.user import User
from app.schemas.rider import RiderResponse


class RiderService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_rider(self, rider_id: str) -> Optional[Rider]:
        result = await self.db.execute(select(Rider).where(Rider.id == rider_id))
        return result.scalar_one_or_none()

    async def get_rider_by_user_id(self, user_id: str) -> Optional[Rider]:
        result = await self.db.execute(select(Rider).where(Rider.user_id == user_id))
        return result.scalar_one_or_none()

    async def get_available_riders(self, limit: int = 100) -> List[Rider]:
        result = await self.db.execute(
            select(Rider)
            .where(Rider.status == RiderStatus.ONLINE.value)
            .where(Rider.current_load < Rider.capacity)
            .order_by(Rider.current_load.asc())
            .limit(limit)
        )
        return result.scalars().all()

    async def update_rider_status(self, rider_id: str, status: RiderStatus) -> bool:
        result = await self.db.execute(select(Rider).where(Rider.id == rider_id))
        rider = result.scalar_one_or_none()
        if not rider:
            return False

        rider.status = status
        await self.db.commit()
        return True

    async def increment_load(self, rider_id: str) -> bool:
        result = await self.db.execute(select(Rider).where(Rider.id == rider_id))
        rider = result.scalar_one_or_none()
        if not rider or rider.current_load >= rider.capacity:
            return False

        rider.current_load += 1
        if rider.current_load >= rider.capacity:
            rider.status = RiderStatus.BUSY

        await self.db.commit()
        return True

    async def decrement_load(self, rider_id: str) -> bool:
        result = await self.db.execute(select(Rider).where(Rider.id == rider_id))
        rider = result.scalar_one_or_none()
        if not rider or rider.current_load <= 0:
            return False

        rider.current_load -= 1
        if rider.current_load < rider.capacity and rider.status == RiderStatus.BUSY:
            rider.status = RiderStatus.ONLINE

        await self.db.commit()
        return True

    async def get_rider_with_offers(self, rider_id: str) -> Optional[Rider]:
        result = await self.db.execute(
            select(Rider)
            .where(Rider.id == rider_id)
            .options(selectinload(Rider.offers))
        )
        return result.scalar_one_or_none()