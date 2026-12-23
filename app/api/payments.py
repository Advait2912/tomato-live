from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import NotFoundError, WebhookSignatureInvalidError, WebhookStaleEventError
from app.core.security import verify_webhook_signature
from app.models.order import Order, OrderStatus
from app.models.payment import Payment, PaymentStatus
from app.schemas.payment import PaymentWebhookRequest
from app.api.dependencies import get_current_user

router = APIRouter()
settings = get_settings()


@router.post("/webhook", status_code=status.HTTP_200_OK)
async def payment_webhook(
    request: Request,
    x_signature: str = Header(..., alias="X-Signature"),
    db: AsyncSession = Depends(get_db),
):
    raw_body = await request.body()

    if not verify_webhook_signature(raw_body, x_signature, settings.WEBHOOK_SECRET):
        raise WebhookSignatureInvalidError()

    import json
    try:
        payload = json.loads(raw_body)
        webhook_request = PaymentWebhookRequest(**payload)
    except (json.JSONDecodeError, ValueError):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload")

    if webhook_request.type != "payment.succeeded":
        return {"status": "ignored"}

    existing_payment = await db.execute(
        select(Payment).where(Payment.provider_event_id == webhook_request.id)
    )
    if existing_payment.scalar_one_or_none():
        return {"status": "duplicate"}

    order_result = await db.execute(select(Order).where(Order.id == webhook_request.data.order_id))
    order = order_result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", webhook_request.data.order_id)

    if abs(webhook_request.data.amount - float(order.total)) > 0.01:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Amount mismatch")

    payment = Payment(
        order_id=order.id,
        amount=webhook_request.data.amount,
        currency=order.currency,
        status=PaymentStatus.SUCCEEDED,
        provider="mock",
        provider_event_id=webhook_request.id,
        raw_payload=raw_body.decode(),
    )
    db.add(payment)

    if order.status == OrderStatus.PLACED:
        order.status = OrderStatus.ACCEPTED
        from datetime import datetime, timezone
        order.accepted_at = datetime.now(timezone.utc)

    await db.commit()

    return {"status": "processed"}