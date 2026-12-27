import json
import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.exceptions import NotFoundError, WebhookSignatureInvalidError
from app.core.security import verify_webhook_signature
from app.models.order import Order, OrderStatus
from app.models.payment import Payment, PaymentStatus
from app.schemas.payment import PaymentWebhookRequest
from app.services.tracking_service import TrackingService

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

    try:
        payload = json.loads(raw_body)
        webhook_request = PaymentWebhookRequest(**payload)
    except (json.JSONDecodeError, ValueError, UnicodeDecodeError):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid payload"
        ) from None

    if webhook_request.type != "payment.succeeded":
        return {"status": "ignored"}

    existing_payment = await db.execute(
        select(Payment).where(Payment.provider_event_id == webhook_request.id)
    )
    if existing_payment.scalar_one_or_none():
        return {"status": "duplicate"}

    # Lock order row so concurrent webhook inserts serialize order state transitions
    order_result = await db.execute(
        select(Order).where(Order.id == webhook_request.data.order_id).with_for_update()
    )
    order = order_result.scalar_one_or_none()
    if not order:
        raise NotFoundError("Order", webhook_request.data.order_id)

    if webhook_request.data.amount != order.total:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Amount mismatch")

    payment = Payment(
        id=str(uuid.uuid4()),
        order_id=order.id,
        amount=webhook_request.data.amount,
        currency=order.currency,
        status=PaymentStatus.SUCCEEDED,
        provider="mock",
        provider_event_id=webhook_request.id,
        raw_payload=raw_body.decode("utf-8", errors="replace"),
    )
    db.add(payment)

    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        err_text = str(exc.orig or exc).lower()
        if "provider_event_id" in err_text or "uq_payments_provider_event_id" in err_text:
            return {"status": "duplicate"}
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Payment processing failed"
        ) from exc

    changed = order.status == OrderStatus.PLACED
    if changed:
        order.status = OrderStatus.ACCEPTED
        order.accepted_at = datetime.now(UTC)

    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        err_text = str(exc.orig or exc).lower()
        if "provider_event_id" in err_text or "uq_payments_provider_event_id" in err_text:
            return {"status": "duplicate"}
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Payment processing failed"
        ) from exc

    if changed:
        await TrackingService(db).broadcast_status_update(order.id, OrderStatus.ACCEPTED)
    return {"status": "processed"}
