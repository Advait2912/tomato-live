from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import get_db
from app.core.exceptions import IdempotencyConflictError, InvalidStateTransitionError, NotFoundError
from app.models.order import Order, OrderStatus
from app.models.idempotency_key import IdempotencyKey
from app.schemas.order import OrderCreate, OrderResponse, OrderStatusUpdate
from app.api.dependencies import get_current_user, require_role

router = APIRouter()


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order(
    request: OrderCreate,
    idempotency_key: str = Header(..., alias="Idempotency-Key"),
    current_user=Depends(require_role("customer")),
    db: AsyncSession = Depends(get_db),
):
    existing_key = await db.execute(select(IdempotencyKey).where(IdempotencyKey.key == idempotency_key))
    if existing_key.scalar_one_or_none():
        raise IdempotencyConflictError(idempotency_key)

    order = Order(
        customer_id=current_user.id,
        restaurant_id=request.restaurant_id,
        total=request.total,
        currency=request.currency,
        pickup_lat=request.pickup_lat,
        pickup_lng=request.pickup_lng,
        dropoff_lat=request.dropoff_lat,
        dropoff_lng=request.dropoff_lng,
        pickup_address=request.pickup_address,
        dropoff_address=request.dropoff_address,
        notes=request.notes,
        idempotency_key=idempotency_key,
        status=OrderStatus.PLACED,
    )
    db.add(order)
    await db.flush()

    idempotency_record = IdempotencyKey(
        key=idempotency_key,
        user_id=current_user.id,
        request_hash=idempotency_key,
        response_status=status.HTTP_201_CREATED,
        response_body=OrderResponse.model_validate(order).model_dump_json(),
        expires_at=None,
    )
    db.add(idempotency_record)

    await db.commit()
    await db.refresh(order)

    return OrderResponse.model_validate(order)


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: str,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()

    if not order:
        raise NotFoundError("Order", order_id)

    if current_user.role.value not in ["admin", "restaurant"] and order.customer_id != current_user.id and order.rider_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to view this order")

    return OrderResponse.model_validate(order)


@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status(
    order_id: str,
    request: OrderStatusUpdate,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()

    if not order:
        raise NotFoundError("Order", order_id)

    if current_user.role.value == "customer" and order.customer_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    if current_user.role.value == "restaurant" and order.restaurant_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    if current_user.role.value == "rider" and order.rider_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    if not order.can_transition_to(request.status):
        raise InvalidStateTransitionError(order.status.value, request.status.value)

    order.status = request.status

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc)
    if request.status == OrderStatus.ACCEPTED:
        order.accepted_at = now
    elif request.status == OrderStatus.READY:
        order.ready_at = now
    elif request.status == OrderStatus.PICKED_UP:
        order.picked_up_at = now
    elif request.status == OrderStatus.DELIVERED:
        order.delivered_at = now
    elif request.status == OrderStatus.CANCELLED:
        order.cancelled_at = now

    await db.commit()
    await db.refresh(order)

    return OrderResponse.model_validate(order)