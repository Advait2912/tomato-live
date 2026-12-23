from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession
import asyncio
import json

from app.core.database import get_db
from app.core.exceptions import NotFoundError
from app.models.order import Order
from app.api.dependencies import get_current_user
from app.services.tracking_service import TrackingService

router = APIRouter()


@router.get("/{order_id}/track")
async def track_order(
    order_id: str,
    request: Request,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    # Verify order exists and user has access
    from sqlalchemy import select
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

    tracking_service = TrackingService(db)
    queue = await tracking_service.subscribe(order_id, current_user.id, order=order)

    async def event_generator():
        try:
            # Send initial event
            yield "retry: 10000\n\n"

            while True:
                # Check if client disconnected
                if await request.is_disconnected():
                    break

                try:
                    event = await asyncio.wait_for(queue.get(), timeout=30.0)
                    yield f"event: {event['event_type']}\n"
                    yield f"data: {json.dumps(event, default=str)}\n\n"
                except asyncio.TimeoutError:
                    # Send keepalive
                    yield ":keepalive\n\n"
                except Exception:
                    break
        finally:
            await tracking_service.unsubscribe(order_id, queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )