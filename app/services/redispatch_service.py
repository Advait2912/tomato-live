"""Redispatch service for READY orders whose previous offers expired."""

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.services.dispatch_engine import DispatchEngine


class RedispatchService:
    """Re-dispatches READY orders that have expired offers and no active offer."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.engine = DispatchEngine(db)

    async def redispatch_expired_orders(self) -> int:
        active_offer_orders = select(Offer.order_id).where(
            Offer.status.in_([OfferStatus.PENDING.value, OfferStatus.ACCEPTED.value])
        )
        expired_offer_orders = (
            select(Offer.order_id).where(Offer.status == OfferStatus.EXPIRED.value).distinct()
        )
        order_ids = list(
            (
                await self.db.execute(
                    select(Order.id)
                    .where(Order.status == OrderStatus.READY.value)
                    .where(Order.rider_id.is_(None))
                    .where(Order.id.in_(expired_offer_orders))
                    .where(~Order.id.in_(active_offer_orders))
                )
            )
            .scalars()
            .all()
        )

        redispatched = 0
        for order_id in order_ids:
            if await self.engine.dispatch_order(order_id):
                redispatched += 1

        return redispatched
