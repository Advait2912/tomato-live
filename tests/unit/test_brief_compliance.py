"""Tests verifying exact India AI Open brief contract, redispatch, AI tools, and rate limiting."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import create_access_token, get_password_hash
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.models.user import User, UserRole
from app.services.dispatch_service import DispatchService


@pytest.mark.asyncio
async def test_eval_actors_accepts_nested_near_contract(client: AsyncClient):
    resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 1,
            "near": {"lat": 26.85, "lng": 80.95},
            "rider_capacity": 2,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert len(data["riders"]) == 2
    assert len(data["restaurants"]) == 1
    assert len(data["customers"]) == 1
    assert {"id", "token", "capacity"} <= set(data["riders"][0].keys())


@pytest.mark.asyncio
async def test_redispatch_moves_to_next_nearest_rider_after_expiry(
    client: AsyncClient,
    test_session_factory,
    db_session: AsyncSession,
    test_customer,
    test_restaurant,
):
    riders = []
    for idx, lat in enumerate(("20.100000", "20.102000")):
        u = uuid.uuid4().hex[:8]
        d = f"{uuid.uuid4().int % 10**7:07d}"
        user = User(
            email=f"rdnext_{idx}_{u}@test.com",
            phone=f"+9150{idx}{d}",
            password_hash=get_password_hash("test1234"),
            full_name=f"Rider {idx}",
            role=UserRole.RIDER,
        )
        db_session.add(user)
        await db_session.flush()
        db_session.add(Rider(id=user.id, capacity=2, current_load=0, status=RiderStatus.ONLINE))
        await db_session.commit()
        hdr = {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'role': 'rider'})}"}
        await client.post(
            f"/api/riders/{user.id}/location",
            json={
                "latitude": lat,
                "longitude": "87.100000",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers=hdr,
        )
        riders.append(user.id)

    order = Order(
        id=str(uuid.uuid4()),
        customer_id=test_customer.id,
        restaurant_id=test_restaurant.id,
        status=OrderStatus.READY,
        total=Decimal("100.00"),
        currency="INR",
        pickup_lat=Decimal("20.100000"),
        pickup_lng=Decimal("87.100000"),
        dropoff_lat=Decimal("20.110000"),
        dropoff_lng=Decimal("87.110000"),
        pickup_address="P",
        dropoff_address="D",
        idempotency_key=str(uuid.uuid4()),
    )
    db_session.add(order)
    await db_session.commit()
    order_id = order.id

    # First dispatch goes to nearest rider (riders[0])
    async with test_session_factory() as s:
        assert await DispatchService(s).dispatch_order(order_id) is True
        off1 = (await s.execute(select(Offer).where(Offer.order_id == order_id))).scalar_one()
        assert off1.rider_id == riders[0]
        off1.status = OfferStatus.EXPIRED
        await s.commit()

    # Redispatch must skip riders[0] and pick riders[1]
    async with test_session_factory() as s:
        assert await DispatchService(s).redispatch_expired_orders() == 1
        active = (
            await s.execute(
                select(Offer).where(
                    Offer.order_id == order_id, Offer.status == OfferStatus.PENDING.value
                )
            )
        ).scalar_one()
        assert active.rider_id == riders[1]


@pytest.mark.asyncio
async def test_ai_support_tools_and_delay_classification(
    client: AsyncClient,
    db_session: AsyncSession,
    test_customer,
    test_restaurant,
    auth_headers_customer,
):
    order = Order(
        id=str(uuid.uuid4()),
        customer_id=test_customer.id,
        restaurant_id=test_restaurant.id,
        status=OrderStatus.READY,
        total=Decimal("180.00"),
        currency="INR",
        pickup_lat=Decimal("26.850000"),
        pickup_lng=Decimal("80.950000"),
        dropoff_lat=Decimal("26.860000"),
        dropoff_lng=Decimal("80.960000"),
        pickup_address="P",
        dropoff_address="D",
        idempotency_key=str(uuid.uuid4()),
    )
    db_session.add(order)
    await db_session.commit()

    r = await client.post(
        "/api/support/ask",
        json={"question": "Why is my order late?", "order_id": order.id},
        headers=auth_headers_customer,
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["delay_reason"] == "no_rider_available"
    assert "get_order_status" in body["tools_used"]
    assert "classify_delay_reason" in body["tools_used"]


@pytest.mark.asyncio
async def test_rate_limiter_enforces_429_and_exempts_health(monkeypatch):
    from httpx import ASGITransport
    from httpx import AsyncClient as HttpxClient

    from app.main import create_app

    settings = get_settings()
    monkeypatch.setattr(settings, "RATE_LIMIT_ENABLED", True)
    monkeypatch.setattr(settings, "AUTH_RATE_LIMIT_PER_MINUTE", 2)

    app = create_app()
    async with HttpxClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        assert (await ac.get("/health")).status_code == 200
        # 1st & 2nd auth requests pass limiter (may return 401/422)
        r1 = await ac.post(
            "/api/auth/login", json={"email": "x@y.com", "password": "wrongpassword"}
        )
        r2 = await ac.post(
            "/api/auth/login", json={"email": "x@y.com", "password": "wrongpassword"}
        )
        r3 = await ac.post(
            "/api/auth/login", json={"email": "x@y.com", "password": "wrongpassword"}
        )
        assert r1.status_code != 429
        assert r2.status_code != 429
        assert r3.status_code == 429
        assert r3.json()["code"] == "RATE_LIMITED"
        # Health remains exempt even after auth bucket exhausted
        assert (await ac.get("/health")).status_code == 200
