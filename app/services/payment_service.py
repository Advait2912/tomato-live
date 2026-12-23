from typing import Optional
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.order import Order, OrderStatus
from app.models.payment import Payment, PaymentStatus


class PaymentService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def process_webhook(
        self,
        event_id: str,
        order_id: str,
        amount: float,
    ) -> Optional[Payment]:
        existing = await self.db.execute(select(Payment).where(Payment.provider_event_id == event_id))
        if existing.scalar_one_or_none():
            return None

        order_result = await self.db.execute(select(Order).where(Order.id == order_id))
        order = order_result.scalar_one_or_none()
        if not order:
            raise ValueError("Order not found")

        if abs(amount - float(order.total)) > 0.01:
            raise ValueError("Amount mismatch")

        payment = Payment(
            order_id=order.id,
            amount=amount,
            currency=order.currency,
            status=PaymentStatus.SUCCEEDED,
            provider="mock",
            provider_event_id=event_id,
        )
        self.db.add(payment)

        if order.status == OrderStatus.PLACED:
            order.status = OrderStatus.ACCEPTED

        await self.db.commit()
        await self.db.refresh(payment)

        return payment

    async def get_payment_for_order(self, order_id: str) -> Optional[Payment]:
        result = await self.db.execute(
            select(Payment).where(Payment.order_id == order_id).order_by(Payment.created_at.desc())
        )
        return result.scalar_one_or_none()