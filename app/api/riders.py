from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import require_role
from app.core.database import get_db
from app.core.exceptions import NotFoundError
from app.models.offer import Offer, OfferStatus
from app.models.rider import Rider
from app.schemas.order import OrderResponse
from app.schemas.rider import OfferResponse, RiderLocationUpdate, RiderOffersResponse
from app.services.location_service import LocationService

router = APIRouter()
require_rider = require_role("rider")


@router.post("/{rider_id}/location", status_code=status.HTTP_204_NO_CONTENT)
async def update_rider_location(
    rider_id: str,
    request: RiderLocationUpdate,
    current_user=Depends(require_rider),
    db: AsyncSession = Depends(get_db),
):
    if current_user.id != rider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    result = await db.execute(select(Rider).where(Rider.id == rider_id))
    rider = result.scalar_one_or_none()
    if not rider:
        raise NotFoundError("Rider", rider_id)

    location_service = LocationService(db)
    latest_loc = await location_service.update_location(rider_id, request)

    from app.services.rider_state import RiderStateMachine

    rider.last_location_update = request.timestamp
    # Never overwrite BUSY back to ONLINE simply because a GPS ping arrived
    RiderStateMachine.go_online(rider)
    await db.commit()

    # Only active orders should receive this GPS ping.
    from app.models.order import Order, OrderStatus
    from app.services.tracking_service import TrackingService

    active_orders = await db.execute(
        select(Order.id).where(
            Order.rider_id == rider_id, Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP])
        )
    )
    active_order_ids = list(active_orders.scalars().all())
    if active_order_ids:
        tracking_service = TrackingService(db)
        for oid in active_order_ids:
            await tracking_service.broadcast_location_update(oid, latest_loc)


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
async def get_rider_offers(
    rider_id: str, current_user=Depends(require_rider), db: AsyncSession = Depends(get_db)
):
    if current_user.id != rider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    from app.models.order import Order, OrderStatus

    result = await db.execute(
        select(Offer)
        .join(Order, Offer.order_id == Order.id)
        .where(Order.status == OrderStatus.READY)
        .where(
            Offer.rider_id == rider_id,
            Offer.status == OfferStatus.PENDING,
            Offer.expires_at > func.now(),
        )
        .order_by(Offer.created_at)
    )
    offers = result.scalars().all()

    return RiderOffersResponse(
        offers=[OfferResponse(offer_id=o.id, order_id=o.order_id) for o in offers]
    )


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=OrderResponse)
async def accept_offer(
    rider_id: str,
    offer_id: str,
    current_user=Depends(require_rider),
    db: AsyncSession = Depends(get_db),
):
    from app.services.dispatch_service import DispatchService

    if current_user.id != rider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    dispatch_service = DispatchService(db)
    order = await dispatch_service.accept_offer_atomic(offer_id, rider_id)

    from app.services.tracking_service import TrackingService

    await TrackingService(db).broadcast_status_update(order.id, order.status)

    return OrderResponse.model_validate(order)


@router.get("/{rider_id}/route")
async def get_route(
    rider_id: str, current_user=Depends(require_rider), db: AsyncSession = Depends(get_db)
):
    """Show active delivery stops only to their assigned rider."""
    from app.services.route_service import active_orders, itinerary

    if current_user.id != rider_id:
        raise HTTPException(status_code=403, detail="Not authorized")
    return itinerary(await active_orders(db, rider_id))
