import pytest
import asyncio
import uuid
from decimal import Decimal
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.models.offer import Offer, OfferStatus
from app.core.security import create_access_token
from app.core.database import async_session_maker


@pytest.mark.asyncio
async def test_dispatch_assigns_nearest_rider(client: AsyncClient, test_restaurant, test_customer, auth_headers_customer):
    from app.models.user import User
    from app.models.rider import Rider, RiderStatus
    from app.core.security import get_password_hash

    async with async_session_maker() as db:
        rider_user = User(
            id=str(uuid.uuid4()),
            email=f"rider_near_{uuid.uuid4().hex[:8]}@test.com",
            phone=f"+919300000000",
            password_hash=get_password_hash("test1234"),
            full_name="Near Rider",
            role=UserRole.RIDER,
        )
        db.add(rider_user)
        await db.flush()

        rider = Rider(
            id=rider_user.id,
            user_id=rider_user.id,
            capacity=2,
            current_load=0,
            status=RiderStatus.ONLINE,
        )
        db.add(rider)
        await db.commit()

    idempotency_key = str(uuid.uuid4())
    create_response = await client.post(
        "/api/orders",
        json={
            "restaurant_id": test_restaurant.id,
            "total": "100.00",
            "currency": "INR",
            "pickup_lat": "26.850000",
            "pickup_lng": "80.950000",
            "dropoff_lat": "26.860000",
            "dropoff_lng": "80.960000",
            "pickup_address": "Test Restaurant, Lucknow",
            "dropoff_address": "Test Customer, Lucknow",
        },
        headers={**auth_headers_customer, "Idempotency-Key": idempotency_key},
    )
    order_id = create_response.json()["id"]

    async with async_session_maker() as db:
        from app.services.dispatch_service import DispatchService
        dispatch_service = DispatchService(db)
        await dispatch_service.dispatch_order(order_id)

        result = await db.execute(select(Offer).where(Offer.order_id == order_id))
        offer = result.scalar_one_or_none()
        assert offer is not None
        assert offer.status == OfferStatus.PENDING
        assert offer.rider_id == rider.id


@pytest.mark.asyncio
async def test_concurrent_offer_acceptance():
    pass