"""Offer lifecycle management: creation, atomic acceptance, and bulk expiry.

Lock ordering invariant:
  1. Offer row (atomic conditional UPDATE for accept_offer_atomic)
  2. Order row (SELECT ... FOR UPDATE)
  3. Rider row (SELECT ... FOR UPDATE)
Acceptance checks capacity under the rider lock. Dispatch skips locked rows
so competing workers can continue with other orders.
"""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.exceptions import (
    AppException,
    CapacityExceededError,
    ConflictError,
    NotFoundError,
    OfferAlreadyAcceptedError,
    OfferExpiredError,
)
from app.core.logging import get_logger
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.services.rider_state import RiderStateMachine

settings = get_settings()
logger = get_logger(__name__)


class OfferManager:
    """Manages offer creation, atomic acceptance, and expiration."""

    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_offer(self, order: Order, rider: Rider) -> bool:
        """Create a pending offer after re-checking rider capacity under row lock."""
        now = datetime.now(UTC)
        expires_at = now + timedelta(seconds=settings.DISPATCH_OFFER_TIMEOUT_SECONDS)

        # Refresh the candidate in the identity map after taking the lock. A concurrent
        # acceptance may have changed current_load since the distance lookup.
        locked_rider_result = await self.db.execute(
            select(Rider)
            .where(Rider.id == rider.id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        )
        locked_rider = locked_rider_result.scalar_one_or_none()
        if not locked_rider or locked_rider.status != RiderStatus.ONLINE:
            return False

        active_pending_result = await self.db.execute(
            select(func.count(Offer.id)).where(
                Offer.rider_id == locked_rider.id,
                Offer.status == OfferStatus.PENDING.value,
                Offer.expires_at > now,
            )
        )
        active_pending = int(active_pending_result.scalar() or 0)
        if locked_rider.current_load + active_pending >= locked_rider.capacity:
            return False

        max_seq = (
            await self.db.execute(
                select(func.max(Offer.sequence_number)).where(Offer.order_id == order.id)
            )
        ).scalar() or 0

        self.db.add(
            Offer(
                id=str(uuid.uuid4()),
                order_id=order.id,
                rider_id=locked_rider.id,
                status=OfferStatus.PENDING,
                sequence_number=max_seq + 1,
                expires_at=expires_at,
            )
        )

        try:
            await self.db.commit()
            return True
        except SQLAlchemyError as exc:
            await self.db.rollback()
            logger.warning(
                "Failed to create dispatch offer",
                order_id=order.id,
                rider_id=locked_rider.id,
                error=str(exc),
            )
            return False

    async def accept_offer_atomic(self, offer_id: str, rider_id: str) -> Order:
        """Atomically accept a pending, unexpired offer and cancel competing offers."""
        now = datetime.now(UTC)

        # Step 1: atomic CAS on Offer row prevents double-accept and expiry races
        cas_result = await self.db.execute(
            update(Offer)
            .where(
                Offer.id == offer_id,
                Offer.rider_id == rider_id,
                Offer.status == OfferStatus.PENDING.value,
                Offer.expires_at > now,
            )
            .values(status=OfferStatus.ACCEPTED.value, accepted_at=now)
            .returning(Offer.order_id)
        )
        order_id = cas_result.scalar_one_or_none()

        if order_id is None:
            existing = (
                await self.db.execute(
                    select(Offer).where(Offer.id == offer_id, Offer.rider_id == rider_id)
                )
            ).scalar_one_or_none()
            if not existing:
                raise NotFoundError("Offer", offer_id)
            if existing.status == OfferStatus.ACCEPTED:
                raise OfferAlreadyAcceptedError(offer_id)
            if existing.status == OfferStatus.PENDING and existing.expires_at <= now:
                existing.status = OfferStatus.EXPIRED
                await self.db.commit()
            raise OfferExpiredError(offer_id)

        # Step 2: lock Order row
        order = (
            await self.db.execute(select(Order).where(Order.id == order_id).with_for_update())
        ).scalar_one_or_none()
        if not order or order.status != OrderStatus.READY or order.rider_id is not None:
            await self.db.rollback()
            raise ConflictError("Order not ready or already assigned")

        # Step 3: lock Rider row and capture attributes before any rollback
        rider = (
            await self.db.execute(select(Rider).where(Rider.id == rider_id).with_for_update())
        ).scalar_one_or_none()
        if not rider:
            await self.db.rollback()
            raise ConflictError("Rider not available")

        rider_capacity = rider.capacity
        rider_load = rider.current_load
        rider_status = rider.status

        if rider_load >= rider_capacity:
            await self.db.rollback()
            raise CapacityExceededError(rider_id, rider_capacity, rider_load)

        if rider_status == RiderStatus.OFFLINE:
            await self.db.rollback()
            raise ConflictError("Rider not available")

        # Offer acceptance assigns the rider and reserves capacity, but does NOT
        # imply physical pickup; the rider transitions READY -> PICKED_UP separately.
        order.rider_id = rider.id

        RiderStateMachine.assign_order(rider)

        await self.db.execute(
            update(Offer)
            .where(
                Offer.order_id == order.id,
                Offer.id != offer_id,
                Offer.status == OfferStatus.PENDING.value,
            )
            .values(status=OfferStatus.CANCELLED.value)
        )

        await self.db.commit()
        await self.db.refresh(order)
        return order

    async def handle_offer_acceptance(self, offer_id: str, rider_id: str) -> bool:
        try:
            await self.accept_offer_atomic(offer_id, rider_id)
            return True
        except AppException:
            return False

    async def expire_offers(self) -> int:
        """Bulk-expire all overdue pending offers in a single statement."""
        now = datetime.now(UTC)
        result = await self.db.execute(
            update(Offer)
            .where(Offer.status == OfferStatus.PENDING.value, Offer.expires_at < now)
            .values(status=OfferStatus.EXPIRED.value)
        )
        count = result.rowcount or 0
        if count > 0:
            await self.db.commit()
        return count
