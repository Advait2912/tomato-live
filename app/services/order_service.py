from datetime import datetime, timezone
from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from sqlalchemy.orm import selectinload

from app.models.order import Order, OrderStatus
from app.models.idempotency_key import IdempotencyKey
from app.models.rider import Rider
from app.models.offer import Offer
from app.schemas.order import OrderCreate


class OrderService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_order(self, customer_id: str, order_data: OrderCreate, idempotency_key: str) -> Order:
        existing = await self.db.execute(select(IdempotencyKey).where(IdempotencyKey.key == idempotency_key))
        if existing.scalar_one_or_none():
            raise ValueError("Idempotency key already used")

        order = Order(
            customer_id=customer_id,
            restaurant_id=order_data.restaurant_id,
            total=order_data.total,
            currency=order_data.currency,
            pickup_lat=order_data.pickup_lat,
            pickup_lng=order_data.pickup_lng,
            dropoff_lat=order_data.dropoff_lat,
            dropoff_lng=order_data.dropoff_lng,
            pickup_address=order_data.pickup_address,
            dropoff_address=order_data.dropoff_address,
            notes=order_data.notes,
            idempotency_key=idempotency_key,
            status=OrderStatus.PLACED,
        )
        self.db.add(order)
        await self.db.flush()

        idempotency_record = IdempotencyKey(
            key=idempotency_key,
            user_id=customer_id,
            request_hash=idempotency_key,
            response_status=201,
            response_body="",
        )
        self.db.add(idempotency_record)

        await self.db.commit()
        await self.db.refresh(order)
        return order

    async def get_order(self, order_id: str) -> Optional[Order]:
        result = await self.db.execute(select(Order).where(Order.id == order_id))
        return result.scalar_one_or_none()

    async def update_order_status(self, order_id: str, new_status: OrderStatus) -> Optional[Order]:
        result = await self.db.execute(select(Order).where(Order.id == order_id))
        order = result.scalar_one_or_none()
        if not order:
            return None

        if not order.can_transition_to(new_status):
            raise ValueError(f"Invalid state transition from {order.status} to {new_status}")

        order.status = new_status
        now = datetime.now(timezone.utc)
        if new_status == OrderStatus.ACCEPTED:
            order.accepted_at = now
        elif new_status == OrderStatus.READY:
            order.ready_at = now
        elif new_status == OrderStatus.PICKED_UP:
            order.picked_up_at = now
        elif new_status == OrderStatus.DELIVERED:
            order.delivered_at = now
        elif new_status == OrderStatus.CANCELLED:
            order.cancelled_at = now

        await self.db.commit()
        await self.db.refresh(order)
        return order

    async def get_orders_for_rider(self, rider_id: str, statuses: list[OrderStatus]) -> list[Order]:
        result = await self.db.execute(
            select(Order)
            .where(Order.rider_id == rider_id, Order.status.in_(statuses))
            .order_by(Order.created_at.desc())
        )
        return result.scalars().all()

    async def assign_rider(self, order_id: str, rider_id: str) -> bool:
        result = await self.db.execute(
            select(Order).where(Order.id == order_id, Order.status == OrderStatus.READY.value)
        )
        order = result.scalar_one_or_none()
        if not order:
            return False

        order.rider_id = rider_id
        order.status = OrderStatus.PICKED_UP
        order.picked_up_at = datetime.now(timezone.utc)

        rider_result = await self.db.execute(select(Rider).where(Rider.id == rider_id))
        rider = rider_result.scalar_one_or_none()
        if rider:
            rider.current_load += 1

        await self.db.commit()
        return True