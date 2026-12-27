import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.services.dispatch_service import DispatchService


@pytest.mark.asyncio
async def test_dispatch_assigns_nearest_rider(
    client: AsyncClient,
    test_restaurant,
    test_customer,
    auth_headers_customer,
    auth_headers_restaurant,
    auth_headers_rider,
    test_rider,
    db_session: AsyncSession,
):
    # Set rider location near the restaurant
    await client.post(
        f"/api/riders/{test_rider.id}/location",
        json={
            "latitude": "26.850000",
            "longitude": "80.950000",
            "timestamp": datetime.now(UTC).isoformat(),
        },
        headers=auth_headers_rider,
    )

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

    # Record succeeded payment before restaurant marks ACCEPTED -> READY
    from app.models.payment import Payment, PaymentStatus

    db_session.add(
        Payment(
            id=str(uuid.uuid4()),
            order_id=order_id,
            amount=Decimal("100.00"),
            currency="INR",
            status=PaymentStatus.SUCCEEDED,
            provider="mock",
            provider_event_id=f"evt_{uuid.uuid4().hex}",
        )
    )
    await db_session.commit()

    # Update order status to ACCEPTED then READY (required for dispatch)
    await client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "ACCEPTED"},
        headers=auth_headers_restaurant,
    )
    await client.post(
        f"/api/orders/{order_id}/status", json={"status": "READY"}, headers=auth_headers_restaurant
    )

    dispatch_service = DispatchService(db_session)
    await dispatch_service.dispatch_order(order_id)

    result = await db_session.execute(select(Offer).where(Offer.order_id == order_id))
    offer = result.scalar_one_or_none()
    assert offer is not None
    assert offer.status == OfferStatus.PENDING
    assert offer.rider_id == test_rider.id


@pytest.mark.asyncio
async def test_concurrent_duplicate_order_creation(
    make_isolated_client,
    db_session: AsyncSession,
    test_restaurant,
    test_customer,
    auth_headers_customer,
):
    """Two concurrent requests with same Idempotency-Key and same payload return original 201 with 1 order row."""
    idempotency_key = str(uuid.uuid4())
    payload = {
        "restaurant_id": test_restaurant.id,
        "total": "100.00",
        "currency": "INR",
        "pickup_lat": "26.850000",
        "pickup_lng": "80.950000",
        "dropoff_lat": "26.860000",
        "dropoff_lng": "80.960000",
        "pickup_address": "Test Restaurant, Lucknow",
        "dropoff_address": "Test Customer, Lucknow",
    }

    async def make_request():
        async with make_isolated_client() as ac:
            return await ac.post(
                "/api/orders",
                json=payload,
                headers={**auth_headers_customer, "Idempotency-Key": idempotency_key},
            )

    responses = await asyncio.gather(make_request(), make_request())

    status_codes = [r.status_code for r in responses]
    assert status_codes == [
        201,
        201,
    ], f"Unexpected statuses: {status_codes}, bodies: {[r.text for r in responses]}"

    order_ids = {r.json()["id"] for r in responses}
    assert len(order_ids) == 1

    db_orders = (
        (
            await db_session.execute(
                select(Order).where(
                    Order.customer_id == test_customer.id, Order.idempotency_key == idempotency_key
                )
            )
        )
        .scalars()
        .all()
    )
    assert len(db_orders) == 1


@pytest.mark.asyncio
async def test_concurrent_offer_acceptance(
    make_isolated_client,
    db_session: AsyncSession,
    test_restaurant,
    test_customer,
    test_rider,
    auth_headers_rider,
):
    """Two concurrent accepts on the same offer by the owning rider: exactly one 200 and one 409."""
    order = Order(
        id=str(uuid.uuid4()),
        customer_id=test_customer.id,
        restaurant_id=test_restaurant.id,
        status=OrderStatus.READY,
        total=Decimal("100.00"),
        currency="INR",
        pickup_lat=Decimal("26.850000"),
        pickup_lng=Decimal("80.950000"),
        dropoff_lat=Decimal("26.860000"),
        dropoff_lng=Decimal("80.960000"),
        pickup_address="P",
        dropoff_address="D",
        idempotency_key=str(uuid.uuid4()),
    )
    offer = Offer(
        id=str(uuid.uuid4()),
        order_id=order.id,
        rider_id=test_rider.id,
        status=OfferStatus.PENDING,
        sequence_number=1,
        expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )
    db_session.add_all([order, offer])
    await db_session.commit()
    offer_id = offer.id

    async def _accept():
        async with make_isolated_client() as ac:
            return (
                await ac.post(
                    f"/api/riders/{test_rider.id}/offers/{offer_id}/accept",
                    headers=auth_headers_rider,
                )
            ).status_code

    codes = sorted(await asyncio.gather(_accept(), _accept()))
    assert codes == [200, 409], f"Expected [200, 409], got {codes}"
