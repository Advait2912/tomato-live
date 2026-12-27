import uuid

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import get_db
from app.core.security import create_access_token, get_password_hash
from app.models.rider import Rider, RiderStatus
from app.models.user import User, UserRole
from app.schemas.eval import (
    EvalActorsRequest,
    EvalActorsResponse,
    EvalCustomer,
    EvalRestaurant,
    EvalRider,
)

router = APIRouter()
settings = get_settings()

_EVAL_PASSWORD_HASH = None


def _get_eval_password_hash() -> str:
    global _EVAL_PASSWORD_HASH
    if _EVAL_PASSWORD_HASH is None:
        _EVAL_PASSWORD_HASH = get_password_hash(uuid.uuid4().hex)
    return _EVAL_PASSWORD_HASH


@router.post("/actors", response_model=EvalActorsResponse)
async def generate_eval_actors(request: EvalActorsRequest, db: AsyncSession = Depends(get_db)):
    if not settings.EVAL_ENABLED:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Evaluation endpoint disabled"
        )

    riders = []
    restaurants = []
    customers = []

    for i in range(request.riders):
        rider_id = str(uuid.uuid4())
        user = User(
            id=rider_id,
            email=f"r{i}_{uuid.uuid4().hex}@eval.test",
            phone=f"+91900{uuid.uuid4().int % 10000000000:010d}",
            password_hash=_get_eval_password_hash(),
            full_name=f"Eval Rider {i}",
            role=UserRole.RIDER,
        )
        db.add(user)

        rider = Rider(
            id=rider_id, capacity=request.rider_capacity, current_load=0, status=RiderStatus.ONLINE
        )
        db.add(rider)

        token = create_access_token({"sub": rider_id, "role": "rider"})
        riders.append(EvalRider(id=rider_id, token=token, capacity=request.rider_capacity))

    for i in range(request.restaurants):
        restaurant_id = str(uuid.uuid4())
        user = User(
            id=restaurant_id,
            email=f"rest{i}_{uuid.uuid4().hex}@eval.test",
            phone=f"+91910{uuid.uuid4().int % 10000000000:010d}",
            password_hash=_get_eval_password_hash(),
            full_name=f"Eval Restaurant {i}",
            role=UserRole.RESTAURANT,
        )
        db.add(user)

        token = create_access_token({"sub": restaurant_id, "role": "restaurant"})
        restaurants.append(EvalRestaurant(id=restaurant_id, token=token))

    for i in range(request.customers):
        customer_id = str(uuid.uuid4())
        user = User(
            id=customer_id,
            email=f"cust{i}_{uuid.uuid4().hex}@eval.test",
            phone=f"+91920{uuid.uuid4().int % 10000000000:010d}",
            password_hash=_get_eval_password_hash(),
            full_name=f"Eval Customer {i}",
            role=UserRole.CUSTOMER,
        )
        db.add(user)

        token = create_access_token({"sub": customer_id, "role": "customer"})
        customers.append(EvalCustomer(id=customer_id, token=token))

    await db.commit()

    return EvalActorsResponse(riders=riders, restaurants=restaurants, customers=customers)
