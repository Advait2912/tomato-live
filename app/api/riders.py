from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from app.core.database import get_db
from app.core.exceptions import NotFoundError, OfferExpiredError, OfferAlreadyAcceptedError
from app.models.rider import Rider, RiderStatus
from app.models.rider_location import RiderLocation
from app.models.offer import Offer, OfferStatus
from app.schemas.rider import RiderLocationUpdate, RiderResponse, RiderOffersResponse, OfferResponse
from app.schemas.order import OrderResponse
from app.api.dependencies import get_current_user, require_role
from app.services.location_service import LocationService

router = APIRouter()


@router.post("/{rider_id}/location", status_code=status.HTTP_204_NO_CONTENT)
async def update_rider_location(
    rider_id: str,
    request: RiderLocationUpdate,
    current_user=Depends(require_role("rider")),
    db: AsyncSession = Depends(get_db),
):
    if current_user.id != rider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    result = await db.execute(select(Rider).where(Rider.id == rider_id))
    rider = result.scalar_one_or_none()
    if not rider:
        raise NotFoundError("Rider", rider_id)

    location_service = LocationService(db)
    await location_service.update_location(rider_id, request)

    rider.last_location_update = request.timestamp
    rider.status = RiderStatus.ONLINE
    await db.commit()


@router.get("/{rider_id}/offers", response_model=RiderOffersResponse)
async def get_rider_offers(
    rider_id: str,
    current_user=Depends(require_role("rider")),
    db: AsyncSession = Depends(get_db),
):
    if current_user.id != rider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    result = await db.execute(
        select(Offer)
        .where(Offer.rider_id == rider_id, Offer.status == OfferStatus.PENDING)
        .order_by(Offer.created_at)
    )
    offers = result.scalars().all()

    return RiderOffersResponse(offers=[OfferResponse(offer_id=o.id, order_id=o.order_id) for o in offers])


@router.post("/{rider_id}/offers/{offer_id}/accept", response_model=OrderResponse)
async def accept_offer(
    rider_id: str,
    offer_id: str,
    current_user=Depends(require_role("rider")),
    db: AsyncSession = Depends(get_db),
):
    from app.models.order import Order, OrderStatus

    if current_user.id != rider_id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    result = await db.execute(
        select(Offer)
        .where(Offer.id == offer_id, Offer.rider_id == rider_id)
        .options(selectinload(Offer.order))
    )
    offer = result.scalar_one_or_none()

    if not offer:
        raise NotFoundError("Offer", offer_id)

    if offer.status != OfferStatus.PENDING:
        if offer.status == OfferStatus.ACCEPTED:
            raise OfferAlreadyAcceptedError(offer_id)
        raise OfferExpiredError(offer_id)

    if offer.is_expired:
        offer.status = OfferStatus.EXPIRED
        await db.commit()
        raise OfferExpiredError(offer_id)

    order = offer.order
    if order.status != OrderStatus.READY:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Order not ready for pickup")

    rider_result = await db.execute(select(Rider).where(Rider.id == rider_id))
    rider = rider_result.scalar_one_or_none()
    if not rider or not rider.is_available:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Rider not available")

    offer.status = OfferStatus.ACCEPTED
    from datetime import datetime, timezone
    offer.accepted_at = datetime.now(timezone.utc)

    order.status = OrderStatus.PICKED_UP
    order.rider_id = rider_id
    order.picked_up_at = datetime.now(timezone.utc)

    rider.current_load += 1
    if rider.current_load >= rider.capacity:
        rider.status = RiderStatus.BUSY

    await db.commit()
    await db.refresh(order)

    return OrderResponse.model_validate(order)