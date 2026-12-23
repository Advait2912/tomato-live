import uuid
from datetime import datetime, timezone, timedelta
from typing import Optional, List
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update, func, and_
from sqlalchemy.orm import selectinload

from app.core.config import get_settings
from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.models.offer import Offer, OfferStatus
from app.services.location_service import LocationService

settings = get_settings()


class DispatchService:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.location_service = LocationService(db)

    async def dispatch_order(self, order_id: str) -> bool:
        result = await self.db.execute(
            select(Order).where(Order.id == order_id, Order.status == OrderStatus.READY.value)
        )
        order = result.scalar_one_or_none()
        if not order:
            return False

        existing_offers = await self.db.execute(
            select(Offer).where(Offer.order_id == order_id, Offer.status.in_([OfferStatus.PENDING.value, OfferStatus.ACCEPTED.value]))
        )
        if existing_offers.scalar_one_or_none():
            return False

        eligible_riders = await self._find_eligible_riders(order)
        if not eligible_riders:
            return False

        for rider in eligible_riders:
            success = await self._create_offer(order, rider)
            if success:
                return True

        return False

    async def _find_eligible_riders(self, order: Order) -> List[Rider]:
        nearby = await self.location_service.get_nearest_riders(
            order.pickup_lat,
            order.pickup_lng,
            settings.DISPATCH_SEARCH_RADIUS_KM,
            limit=20,
        )

        if not nearby:
            return []

        rider_ids = [r["rider_id"] for r in nearby]
        result = await self.db.execute(
            select(Rider)
            .where(Rider.id.in_(rider_ids))
            .where(Rider.status == RiderStatus.ONLINE.value)
            .where(Rider.current_load < Rider.capacity)
            .order_by(Rider.current_load.asc())
        )
        riders = result.scalars().all()

        eligible = []
        for rider in riders:
            nearby_info = next((r for r in nearby if r["rider_id"] == rider.id), None)
            if nearby_info:
                eligible.append(rider)

        return eligible

    async def _create_offer(self, order: Order, rider: Rider) -> bool:
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=settings.DISPATCH_OFFER_TIMEOUT_SECONDS)

        result = await self.db.execute(
            select(func.max(Offer.sequence_number)).where(Offer.order_id == order.id)
        )
        max_seq = result.scalar() or 0

        offer = Offer(
            id=str(uuid.uuid4()),
            order_id=order.id,
            rider_id=rider.id,
            status=OfferStatus.PENDING,
            sequence_number=max_seq + 1,
            expires_at=expires_at,
        )
        self.db.add(offer)

        try:
            await self.db.commit()
            return True
        except Exception:
            await self.db.rollback()
            return False

    async def handle_offer_acceptance(self, offer_id: str, rider_id: str) -> bool:
        result = await self.db.execute(
            select(Offer)
            .where(Offer.id == offer_id, Offer.rider_id == rider_id)
            .options(selectinload(Offer.order), selectinload(Offer.rider))
        )
        offer = result.scalar_one_or_none()
        if not offer:
            return False

        if offer.status != OfferStatus.PENDING:
            return False

        if offer.is_expired:
            offer.status = OfferStatus.EXPIRED
            await self.db.commit()
            return False

        order = offer.order
        rider = offer.rider

        if order.status != OrderStatus.READY:
            return False

        if not rider.is_available:
            return False

        offer.status = OfferStatus.ACCEPTED
        offer.accepted_at = datetime.now(timezone.utc)

        order.status = OrderStatus.PICKED_UP
        order.rider_id = rider.id
        order.picked_up_at = datetime.now(timezone.utc)

        rider.current_load += 1
        if rider.current_load >= rider.capacity:
            rider.status = RiderStatus.BUSY

        await self.db.execute(
            update(Offer)
            .where(Offer.order_id == order.id, Offer.id != offer_id, Offer.status == OfferStatus.PENDING.value)
            .values(status=OfferStatus.CANCELLED.value)
        )

        await self.db.commit()
        return True

    async def expire_offers(self) -> int:
        expired_offers = await self.db.execute(
            select(Offer).where(
                Offer.status == OfferStatus.PENDING.value,
                Offer.expires_at < datetime.now(timezone.utc),
            )
        )
        offers = expired_offers.scalars().all()

        count = 0
        for offer in offers:
            offer.status = OfferStatus.EXPIRED
            count += 1

        if count > 0:
            await self.db.commit()

        return count

    async def redispatch_expired_orders(self) -> int:
        expired_offers = await self.db.execute(
            select(Offer)
            .where(Offer.status == OfferStatus.EXPIRED.value)
            .options(selectinload(Offer.order))
        )
        offers = expired_offers.scalars().all()

        redispatched = 0
        for offer in offers:
            order = offer.order
            if order.status == OrderStatus.READY:
                success = await self.dispatch_order(order.id)
                if success:
                    redispatched += 1

        return redispatched

    @staticmethod
    def _get_pending_offer_order_ids():
        from app.models.offer import Offer, OfferStatus
        return select(Offer.order_id).where(Offer.status.in_([OfferStatus.PENDING.value, OfferStatus.ACCEPTED.value]))