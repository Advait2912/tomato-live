"""Backward-compatible facade delegating to DispatchEngine, OfferManager, and RedispatchService."""
from typing import List

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.offer import Offer, OfferStatus
from app.models.order import Order
from app.models.rider import Rider
from app.services.dispatch_engine import DispatchEngine
from app.services.offer_manager import OfferManager
from app.services.redispatch_service import RedispatchService


class DispatchService:
    """Thin facade preserving existing call sites while delegating to focused services."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.engine = DispatchEngine(db)
        self.offer_manager = OfferManager(db)
        self.redispatch_service = RedispatchService(db)
        self.location_service = self.engine.location_service

    async def dispatch_order(self, order_id: str) -> bool:
        return await self.engine.dispatch_order(order_id)

    async def _find_eligible_riders(self, order: Order) -> List[Rider]:
        return await self.engine.find_eligible_riders(order)

    async def _create_offer(self, order: Order, rider: Rider) -> bool:
        return await self.offer_manager.create_offer(order, rider)

    async def accept_offer_atomic(self, offer_id: str, rider_id: str) -> Order:
        return await self.offer_manager.accept_offer_atomic(offer_id, rider_id)

    async def handle_offer_acceptance(self, offer_id: str, rider_id: str) -> bool:
        return await self.offer_manager.handle_offer_acceptance(offer_id, rider_id)

    async def expire_offers(self) -> int:
        return await self.offer_manager.expire_offers()

    async def redispatch_expired_orders(self) -> int:
        return await self.redispatch_service.redispatch_expired_orders()

    @staticmethod
    def _get_pending_offer_order_ids():
        return select(Offer.order_id).where(
            Offer.status.in_([OfferStatus.PENDING.value, OfferStatus.ACCEPTED.value])
        )
