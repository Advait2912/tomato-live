import uuid
from datetime import UTC, datetime
from decimal import Decimal
from weakref import WeakKeyDictionary

import redis.asyncio as redis
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.logging import get_logger
from app.models.rider import Rider, RiderStatus
from app.models.rider_location import RiderLocation
from app.schemas.rider import RiderLocationUpdate
from app.services.rider_state import RiderStateMachine

settings = get_settings()
logger = get_logger(__name__)


_redis_clients_by_loop: WeakKeyDictionary = WeakKeyDictionary()


def _get_redis_client(url: str) -> redis.Redis:
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return redis.from_url(url, decode_responses=True)
    loop_clients = _redis_clients_by_loop.setdefault(loop, {})
    client = loop_clients.get(url)
    if client is None:
        client = redis.from_url(url, decode_responses=True)
        loop_clients[url] = client
    return client


async def close_redis_clients():
    import asyncio

    for client in _redis_clients_by_loop.pop(asyncio.get_running_loop(), {}).values():
        await client.aclose()


class LocationService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self._redis: redis.Redis | None = None

    @property
    def redis(self) -> redis.Redis:
        if self._redis is None:
            self._redis = _get_redis_client(get_settings().REDIS_URL)
        return self._redis

    async def update_location(self, rider_id: str, location: RiderLocationUpdate) -> RiderLocation:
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

        ts = location.timestamp
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=UTC)
        await self._update_redis_geo(rider_id, location.latitude, location.longitude, ts)

        await self.db.flush()
        return location_record

    async def _update_redis_geo(
        self, rider_id: str, lat: Decimal, lng: Decimal, timestamp: datetime | None = None
    ) -> None:
        try:
            ts_epoch = (timestamp or datetime.now(UTC)).timestamp()
            # Batch GEOADD + ZADD in a single Redis round trip
            async with self.redis.pipeline(transaction=False) as pipe:
                pipe.geoadd("riders:locations", (float(lng), float(lat), rider_id))
                pipe.zadd("riders:last_update", {rider_id: ts_epoch})
                await pipe.execute()
        except Exception as exc:
            logger.warning(
                "Redis GEO update failed; relying on PostGIS", rider_id=rider_id, error=str(exc)
            )

    async def get_nearest_riders(
        self, lat: Decimal, lng: Decimal, radius_km: float, limit: int = 10
    ) -> list[dict]:
        try:
            threshold = (
                datetime.now(UTC).timestamp() - get_settings().RIDER_OFFLINE_THRESHOLD_SECONDS
            )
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
            rider_ids = [r[0] for r in results]
            if not rider_ids:
                return await self._get_nearest_riders_postgis(lat, lng, radius_km, limit)

            # Batch-fetch per-rider freshness timestamps in a single Redis round trip
            scores = await self.redis.zmscore("riders:last_update", rider_ids)
            fresh = []
            for r, last_ts in zip(results, scores, strict=False):
                if last_ts is None or last_ts < threshold:
                    continue
                fresh.append(
                    {
                        "rider_id": r[0],
                        "distance_km": r[1],
                        "latitude": Decimal(str(r[2][1])),
                        "longitude": Decimal(str(r[2][0])),
                    }
                )
            if fresh and (len(results) < limit or len(fresh) == limit):
                return fresh
            # Stale records can crowd fresh candidates out of the Redis limit.
        except Exception as exc:
            logger.warning("Redis GEO lookup failed; falling back to PostGIS", error=str(exc))
        return await self._get_nearest_riders_postgis(lat, lng, radius_km, limit)

    async def _get_nearest_riders_postgis(
        self, lat: Decimal, lng: Decimal, radius_km: float, limit: int
    ) -> list[dict]:
        threshold = datetime.now(UTC).timestamp() - get_settings().RIDER_OFFLINE_THRESHOLD_SECONDS
        query = text("""
            WITH latest_locations AS (
                SELECT DISTINCT ON (rl.rider_id)
                    rl.rider_id,
                    rl.latitude,
                    rl.longitude,
                    rl.timestamp
                FROM rider_locations rl
                ORDER BY rl.rider_id, rl.timestamp DESC
            )
            SELECT
                r.id AS rider_id,
                ll.latitude,
                ll.longitude,
                ST_Distance(
                    ST_SetSRID(ST_MakePoint(ll.longitude::double precision, ll.latitude::double precision), 4326)::geography,
                    ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography
                ) AS distance_m
            FROM riders r
            JOIN latest_locations ll ON r.id = ll.rider_id
            WHERE r.status = 'online'
              AND ll.timestamp >= :cutoff
              AND ST_Distance(
                    ST_SetSRID(ST_MakePoint(ll.longitude::double precision, ll.latitude::double precision), 4326)::geography,
                    ST_SetSRID(ST_MakePoint(:lng, :lat), 4326)::geography
                  ) <= :radius_m
            ORDER BY distance_m ASC
            LIMIT :limit
        """)

        result = await self.db.execute(
            query,
            {
                "lat": float(lat),
                "lng": float(lng),
                "radius_m": float(radius_km) * 1000.0,
                "cutoff": datetime.fromtimestamp(threshold, tz=UTC),
                "limit": limit,
            },
        )
        return [
            {
                "rider_id": row.rider_id,
                "distance_km": float(row.distance_m) / 1000.0,
                "latitude": row.latitude,
                "longitude": row.longitude,
            }
            for row in result
        ]

    async def mark_offline_riders(self) -> int:
        threshold = datetime.now(UTC).timestamp() - get_settings().RIDER_OFFLINE_THRESHOLD_SECONDS

        try:
            rider_ids = await self.redis.zrangebyscore("riders:last_update", 0, threshold)
            if rider_ids:
                await self.redis.zrem("riders:last_update", *rider_ids)
                await self.redis.zrem("riders:locations", *rider_ids)
        except Exception as exc:
            logger.warning("Redis stale-rider cleanup failed", error=str(exc))

        result = await self.db.execute(
            select(Rider).where(
                Rider.status == RiderStatus.ONLINE.value,
                Rider.last_location_update < datetime.fromtimestamp(threshold, tz=UTC),
            )
        )
        riders = result.scalars().all()

        count = 0
        for rider in riders:
            if RiderStateMachine.go_offline(rider):
                count += 1

        await self.db.commit()
        return count

    async def get_rider_location(self, rider_id: str) -> dict | None:
        try:
            pos = await self.redis.geopos("riders:locations", rider_id)
            if pos and pos[0]:
                return {
                    "rider_id": rider_id,
                    "longitude": Decimal(str(pos[0][0])),
                    "latitude": Decimal(str(pos[0][1])),
                }
        except Exception as exc:
            logger.warning(
                "Redis GEO update failed; relying on PostGIS", rider_id=rider_id, error=str(exc)
            )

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
