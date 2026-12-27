"""Core dispatch engine: nearest eligible rider selection and order assignment."""

from datetime import UTC, datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.services.location_service import LocationService
from app.services.offer_manager import OfferManager

settings = get_settings()


class DispatchEngine:
    """Finds nearest eligible riders and issues dispatch offers safely."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self.location_service = LocationService(db)
        self.offer_manager = OfferManager(db)

    async def dispatch_order(self, order_id: str) -> bool:
        """Lock an unassigned READY order with SKIP LOCKED and offer it to the nearest eligible rider."""
        order = (
            await self.db.execute(
                select(Order)
                .where(
                    Order.id == order_id,
                    Order.status == OrderStatus.READY.value,
                    Order.rider_id.is_(None),
                )
                .with_for_update(skip_locked=True)
            )
        ).scalar_one_or_none()
        if not order:
            return False

        existing_offer = (
            await self.db.execute(
                select(Offer.id).where(
                    Offer.order_id == order_id,
                    Offer.status.in_([OfferStatus.PENDING.value, OfferStatus.ACCEPTED.value]),
                )
            )
        ).scalar_one_or_none()
        if existing_offer:
            return False

        eligible_riders = await self.find_eligible_riders(order)
        for rider in eligible_riders:
            if await self.offer_manager.create_offer(order, rider):
                return True

        return False

    async def find_eligible_riders(self, order: Order) -> list[Rider]:
        """Return ONLINE riders with free effective capacity, ordered nearest-first.

        Expands the candidate limit within DISPATCH_SEARCH_RADIUS_KM so that >20
        nearby ineligible (full/offline/prior-failed) riders never hide a free
        eligible rider further out inside the radius.
        """
        now = datetime.now(UTC)
        prior_failed_riders = set(
            (
                await self.db.execute(
                    select(Offer.rider_id).where(
                        Offer.order_id == order.id,
                        Offer.status.in_([OfferStatus.EXPIRED.value, OfferStatus.REJECTED.value]),
                    )
                )
            )
            .scalars()
            .all()
        )

        # Expand search window progressively until eligible riders are found or radius exhausted
        for search_limit in (50, 200, 1000):
            nearby = await self.location_service.get_nearest_riders(
                order.pickup_lat,
                order.pickup_lng,
                settings.DISPATCH_SEARCH_RADIUS_KM,
                limit=search_limit,
            )
            if not nearby:
                return []

            rider_ids = [r["rider_id"] for r in nearby]
            distance_rank = {rid: idx for idx, rid in enumerate(rider_ids)}
            candidate_ids = [rid for rid in rider_ids if rid not in prior_failed_riders]

            if candidate_ids:
                pending_counts_result = await self.db.execute(
                    select(Offer.rider_id, func.count(Offer.id))
                    .where(
                        Offer.rider_id.in_(candidate_ids),
                        Offer.status == OfferStatus.PENDING.value,
                        Offer.expires_at > now,
                    )
                    .group_by(Offer.rider_id)
                )
                pending_counts = {row[0]: int(row[1]) for row in pending_counts_result.all()}

                riders = [
                    r
                    for r in (
                        await self.db.execute(
                            select(Rider)
                            .where(Rider.id.in_(candidate_ids))
                            .where(Rider.status == RiderStatus.ONLINE.value)
                            .where(Rider.current_load < Rider.capacity)
                        )
                    )
                    .scalars()
                    .all()
                    if (r.current_load + pending_counts.get(r.id, 0)) < r.capacity
                ]
                if riders:
                    riders.sort(key=lambda r: distance_rank.get(r.id, len(rider_ids)))
                    return riders

            # No eligible riders in this batch; stop if Redis/PostGIS returned everything in radius
            if len(nearby) < search_limit:
                return []

        return []
