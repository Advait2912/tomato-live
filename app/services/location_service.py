import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete, func, text
from sqlalchemy.dialects.postgresql import insert

import redis.asyncio as redis

from app.core.config import get_settings
from app.models.rider_location import RiderLocation
from app.models.rider import Rider, RiderStatus
from app.schemas.rider import RiderLocationUpdate

settings = get_settings()


class LocationService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self._redis: Optional[redis.Redis] = None

    @property
    def redis(self) -> redis.Redis:
        if self._redis is None:
            self._redis = redis.from_url(settings.REDIS_URL, decode_responses=True)
        return self._redis

    async def update_location(self, rider_id: str, location: RiderLocationUpdate) -> None:
        location_record = RiderLocation(
            id=str(uuid.uuid4()),
            rider_id=rider_id,
            latitude=location.latitude,
            longitude=location.longitude,
            accuracy=location.accuracy,
            heading=location.heading,
            speed=location.speed,
            timestamp=location.timestamp,
        )
        self.db.add(location_record)

        await self._update_redis_geo(rider_id, location.latitude, location.longitude)

        await self.db.flush()

    async def _update_redis_geo(self, rider_id: str, lat: Decimal, lng: Decimal) -> None:
        try:
            await self.redis.geoadd("riders:locations", (float(lng), float(lat), rider_id))
            await self.redis.expire("riders:locations", settings.RIDER_OFFLINE_THRESHOLD_SECONDS * 2)
        except Exception:
            pass

    async def get_nearest_riders(
        self,
        lat: Decimal,
        lng: Decimal,
        radius_km: float,
        limit: int = 10,
    ) -> list[dict]:
        try:
            results = await self.redis.georadius(
                "riders:locations",
                float(lng),
                float(lat),
                radius_km,
                unit="km",
                withdist=True,
                withcoord=True,
                count=limit,
                sort="ASC",
            )
            return [
                {
                    "rider_id": r[0],
                    "distance_km": r[1],
                    "latitude": Decimal(str(r[2][1])),
                    "longitude": Decimal(str(r[2][0])),
                }
                for r in results
            ]
        except Exception:
            return await self._get_nearest_riders_postgis(lat, lng, radius_km, limit)

    async def _get_nearest_riders_postgis(
        self,
        lat: Decimal,
        lng: Decimal,
        radius_km: float,
        limit: int,
    ) -> list[dict]:
        from geoalchemy2.functions import ST_Distance, ST_MakePoint, ST_SetSRID
        from sqlalchemy import select

        point = ST_SetSRID(ST_MakePoint(float(lng), float(lat)), 4326)

        query = (
            select(
                Rider.id,
                Rider.latitude,
                Rider.longitude,
                ST_Distance(Rider.geom, point).label("distance"),
            )
            .where(Rider.status == RiderStatus.ONLINE.value)
            .where(ST_Distance(Rider.geom, point) <= radius_km * 1000)
            .order_by("distance")
            .limit(limit)
        )

        result = await self.db.execute(query)
        return [
            {
                "rider_id": row.id,
                "distance_km": float(row.distance) / 1000,
                "latitude": row.latitude,
                "longitude": row.longitude,
            }
            for row in result
        ]

    async def mark_offline_riders(self) -> int:
        threshold = datetime.now(timezone.utc).timestamp() - settings.RIDER_OFFLINE_THRESHOLD_SECONDS

        try:
            rider_ids = await self.redis.zrangebyscore("riders:last_update", 0, threshold)
            if rider_ids:
                await self.redis.zrem("riders:last_update", *rider_ids)
                await self.redis.zrem("riders:locations", *rider_ids)
        except Exception:
            pass

        result = await self.db.execute(
            select(Rider).where(
                Rider.status == RiderStatus.ONLINE.value,
                Rider.last_location_update < datetime.fromtimestamp(threshold, tz=timezone.utc),
            )
        )
        riders = result.scalars().all()

        count = 0
        for rider in riders:
            rider.status = RiderStatus.OFFLINE
            count += 1

        await self.db.commit()
        return count

    async def get_rider_location(self, rider_id: str) -> Optional[dict]:
        try:
            pos = await self.redis.geopos("riders:locations", rider_id)
            if pos and pos[0]:
                return {
                    "rider_id": rider_id,
                    "longitude": Decimal(str(pos[0][0])),
                    "latitude": Decimal(str(pos[0][1])),
                }
        except Exception:
            pass

        result = await self.db.execute(
            select(RiderLocation)
            .where(RiderLocation.rider_id == rider_id)
            .order_by(RiderLocation.timestamp.desc())
            .limit(1)
        )
        location = result.scalar_one_or_none()
        if location:
            return {
                "rider_id": rider_id,
                "latitude": location.latitude,
                "longitude": location.longitude,
                "timestamp": location.timestamp,
            }
        return None