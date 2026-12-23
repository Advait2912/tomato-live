from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import get_db
from app.core.exceptions import NotFoundError
from app.models.order import Order, OrderStatus
from app.models.rider import Rider
from app.models.rider_location import RiderLocation
from app.schemas.support import SupportAskRequest, SupportAskResponse
from app.api.dependencies import get_current_user
from app.services.ai_support_service import AISupportService

router = APIRouter()


@router.post("/ask", response_model=SupportAskResponse)
async def ask_support(
    request: SupportAskRequest,
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    if request.order_id:
        order_result = await db.execute(select(Order).where(Order.id == request.order_id))
        order = order_result.scalar_one_or_none()
        if not order:
            raise NotFoundError("Order", request.order_id)

        if current_user.role.value == "customer" and order.customer_id != current_user.id:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Not authorized")

    ai_service = AISupportService(db)
    response = await ai_service.answer_question(request.question, request.order_id, current_user)

    return response