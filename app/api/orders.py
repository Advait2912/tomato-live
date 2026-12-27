import hashlib
import json
from datetime import UTC

from fastapi import APIRouter, Depends, Header, HTTPException, status
from fastapi.responses import JSONResponse
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_current_user, require_role
from app.core.database import get_db
from app.core.exceptions import (
    IdempotencyConflictError,
    InvalidStateTransitionError,
    NotFoundError,
    PaymentRequiredError,
)
from app.models.idempotency_key import IdempotencyKey
from app.models.order import Order, OrderStatus
from app.models.payment import Payment, PaymentStatus
from app.schemas.order import OrderCreate, OrderResponse, OrderStatusUpdate

router = APIRouter()
require_customer = require_role("customer")


def _compute_request_hash(payload: OrderCreate) -> str:
    canonical = json.dumps(payload.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _is_idempotency_violation(exc: IntegrityError) -> bool:
    orig = exc.orig
    constraint = getattr(orig, "constraint_name", None) or getattr(
        getattr(orig, "diag", None), "constraint_name", None
    )
    if constraint:
        return constraint in {
            "idempotency_keys_pkey",
            "uq_orders_customer_idempotency_key",
            "uq_orders_idempotency_key",
        }
    err_text = str(orig or exc).lower()
    return (
        "idempotency_keys_pkey" in err_text
        or "uq_orders_customer_idempotency_key" in err_text
        or "uq_orders_idempotency_key" in err_text
        or "idempotency_key" in err_text
    )


@router.post("", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
async def create_order(
    request: OrderCreate,
    idempotency_key: str = Header(
        ..., alias="Idempotency-Key", min_length=1, max_length=64, pattern=r"\S"
    ),
    current_user=Depends(require_customer),
    db: AsyncSession = Depends(get_db),
):
    user_id = current_user.id
    request_hash = _compute_request_hash(request)

    existing_key = await db.execute(
        select(IdempotencyKey).where(
            IdempotencyKey.user_id == user_id, IdempotencyKey.key == idempotency_key
        )
    )
    existing_record = existing_key.scalar_one_or_none()
    if existing_record:
        if existing_record.request_hash == request_hash:
            return JSONResponse(
                status_code=existing_record.response_status,
                content=json.loads(existing_record.response_body),
            )
        raise IdempotencyConflictError(idempotency_key)

    from app.models.user import User, UserRole

    restaurant = await db.scalar(
        select(User.id).where(
            User.id == request.restaurant_id,
            User.role == UserRole.RESTAURANT,
            User.is_active.is_(True),
        )
    )
    if restaurant is None:
        raise HTTPException(status_code=400, detail="Invalid restaurant_id")

    order = Order(
        customer_id=user_id,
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
    try:
        await db.flush()

        idempotency_record = IdempotencyKey(
            key=idempotency_key,
            user_id=user_id,
            request_hash=request_hash,
            response_status=status.HTTP_201_CREATED,
            response_body=OrderResponse.model_validate(order).model_dump_json(),
            expires_at=None,
        )
        db.add(idempotency_record)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if not _is_idempotency_violation(exc):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Order creation violates a database constraint",
            ) from exc
        # Re-read the winning record to replay matching payloads or reject conflicts
        winner = (
            await db.execute(
                select(IdempotencyKey).where(
                    IdempotencyKey.user_id == user_id, IdempotencyKey.key == idempotency_key
                )
            )
        ).scalar_one_or_none()
        if winner and winner.request_hash == request_hash:
            return JSONResponse(
                status_code=winner.response_status, content=json.loads(winner.response_body)
            )
        raise IdempotencyConflictError(idempotency_key) from exc

    await db.refresh(order)
    return OrderResponse.model_validate(order)


@router.get("/{order_id}", response_model=OrderResponse)
async def get_order(
    order_id: str, current_user=Depends(get_current_user), db: AsyncSession = Depends(get_db)
):
    result = await db.execute(select(Order).where(Order.id == order_id))
    order = result.scalar_one_or_none()

    if not order:
        raise NotFoundError("Order", order_id)

    is_admin = current_user.role.value == "admin"
    is_owner = (
        order.customer_id == current_user.id
        or order.restaurant_id == current_user.id
        or order.rider_id == current_user.id
    )
    if not is_admin and not is_owner:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized to view this order"
        )

    return OrderResponse.model_validate(order)


@router.post("/{order_id}/status", response_model=OrderResponse)
async def update_order_status(
    order_id: str,
    request: OrderStatusUpdate,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(select(Order).where(Order.id == order_id).with_for_update())
    order = result.scalar_one_or_none()

    if not order:
        raise NotFoundError("Order", order_id)

    role = current_user.role.value
    if role == "customer" and order.customer_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    if role == "restaurant" and order.restaurant_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    if role == "rider" and order.rider_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    # Enforce per-transition role permissions (admins may perform any legal transition)
    if role != "admin":
        allowed_roles_by_target = {
            OrderStatus.ACCEPTED: {"restaurant"},
            OrderStatus.READY: {"restaurant"},
            OrderStatus.PICKED_UP: {"rider"},
            OrderStatus.DELIVERED: {"rider"},
            OrderStatus.CANCELLED: {"customer", "restaurant"},
        }
        allowed_roles = allowed_roles_by_target.get(request.status, set())
        if role not in allowed_roles:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Role '{role}' is not authorized to transition order to {request.status.value}",
            )

    if not order.can_transition_to(request.status):
        raise InvalidStateTransitionError(order.status.value, request.status.value)

    # Require a succeeded payment before accepting a PLACED order
    if order.status == OrderStatus.PLACED and request.status == OrderStatus.ACCEPTED:
        paid = (
            await db.execute(
                select(Payment.id).where(
                    Payment.order_id == order.id, Payment.status == PaymentStatus.SUCCEEDED.value
                )
            )
        ).scalar_one_or_none()
        if not paid:
            raise PaymentRequiredError(order.id)

    previous_status = order.status
    order.status = request.status

    from datetime import datetime

    from app.models.rider import Rider

    now = datetime.now(UTC)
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

    # Release reserved rider capacity once an assigned order finishes (DELIVERED or CANCELLED)
    if (
        previous_status in (OrderStatus.READY, OrderStatus.PICKED_UP)
        and request.status in (OrderStatus.DELIVERED, OrderStatus.CANCELLED)
        and order.rider_id
    ):
        rider_result = await db.execute(
            select(Rider).where(Rider.id == order.rider_id).with_for_update()
        )
        rider = rider_result.scalar_one_or_none()
        if rider:
            from app.services.rider_state import RiderStateMachine

            RiderStateMachine.complete_order(rider)

    await db.commit()
    await db.refresh(order)

    from app.services.tracking_service import TrackingService

    await TrackingService(db).broadcast_status_update(order.id, order.status)

    return OrderResponse.model_validate(order)
