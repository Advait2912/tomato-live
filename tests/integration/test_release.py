from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from app.core.config import get_settings
from app.models.order import Order, OrderStatus
from app.services.ai_support_service import AISupportService
from app.services.route_service import itinerary, plan_pair, remaining_km
from app.services.tracking_service import TrackingService
from app.workers.dispatch_worker import free_slots, schedule


def stop(key, lat):
    return Order(
        id=key,
        status=OrderStatus.READY,
        pickup_lat=10,
        pickup_lng=20,
        dropoff_lat=lat,
        dropoff_lng=20,
    )


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("surge", [False, True])
def test_modes(monkeypatch, batch, surge):
    monkeypatch.setattr(get_settings(), "ENABLE_ROUTE_BATCHING", batch)
    orders = [stop("a", 10.006), stop("b", 10.002)]
    route = itinerary(orders)
    assert route["batched"] is batch
    assert route["deliveries"][0]["order_id"] == ("b" if batch else "a")
    rows = [SimpleNamespace(id="a", ready_at=2), SimpleNamespace(id="b", ready_at=1)]
    assert schedule(rows, 1 if surge else None) == ((["b", "a"] if surge else ["a", "b"]), surge)
    assert schedule(rows, 2) == (["a", "b"], False)


def test_route_distance_and_cancellation():
    a, b = stop("a", 10.004), stop("b", 9.998)
    pair = plan_pair([a, b])
    assert remaining_km((10, 20), a, pair) > remaining_km((10, 20), a, [])
    b.status = OrderStatus.PICKED_UP
    assert itinerary(pair)["pickup_pending"]
    assert plan_pair([a]) == []
    assert not plan_pair([a, stop("c", 11)])
    b.pickup_lng = 21
    assert not plan_pair([a, b])


@pytest.mark.asyncio
async def test_support_assignment(db_session):
    service = AISupportService(db_session)
    order = stop("a", 10)
    order.status = OrderStatus.PLACED
    assert service.tool_classify_delay_reason(order, None)["code"] == "payment_pending"
    order.status = OrderStatus.READY
    assert "being assigned" in (await service.tool_get_order_status(order))["message"]
    order.rider_id = "rider"
    assert "is assigned" in (await service.tool_get_order_status(order))["message"]
    assert service.tool_classify_delay_reason(order, None)["code"] == "awaiting_pickup"


@pytest.mark.asyncio
async def test_route_permissions(client, auth_headers_rider, test_rider, db_session):
    assert (await client.get("/", follow_redirects=False)).headers["location"] == "/docs"
    assert (
        await client.get(f"/api/riders/{uuid4()}/route", headers=auth_headers_rider)
    ).status_code == 403
    response = await client.get(f"/api/riders/{test_rider.id}/route", headers=auth_headers_rider)
    assert response.json()["deliveries"] == []
    assert await free_slots(db_session) >= 0


@pytest.mark.asyncio
async def test_payment_publishes_once(
    client, test_customer, test_restaurant, db_session, monkeypatch
):
    import json

    from tests.integration.test_full_coverage import _sign

    order = stop(str(uuid4()), 10)
    order.customer_id, order.restaurant_id = test_customer.id, test_restaurant.id
    order.status, order.total = OrderStatus.PLACED, 150
    order.pickup_address, order.dropoff_address = "A", "B"
    order.idempotency_key = str(uuid4())
    db_session.add(order)
    await db_session.commit()
    publish = AsyncMock()
    monkeypatch.setattr(TrackingService, "_publish_redis_event", publish)
    body = json.dumps(
        {
            "id": str(uuid4()),
            "type": "payment.succeeded",
            "data": {"order_id": order.id, "amount": 150},
        }
    ).encode()
    for expected in ("processed", "duplicate"):
        response = await client.post(
            "/api/payments/webhook", content=body, headers={"X-Signature": _sign(body)}
        )
        assert response.json()["status"] == expected
    publish.assert_awaited_once()
    assert publish.await_args.args[1]["status"] == "ACCEPTED"


@pytest.mark.asyncio
async def test_no_local_subscriber_still_publishes_without_eta_query(db_session):
    service = TrackingService(db_session)
    service._publish_redis_event = AsyncMock()
    service.eta_service.calculate_eta_by_id = AsyncMock()
    await service.broadcast_status_update(str(uuid4()), OrderStatus.PICKED_UP)
    service.eta_service.calculate_eta_by_id.assert_not_awaited()
    service._publish_redis_event.assert_awaited_once()


def test_scarce_slots_avoid_competing_for_one_rider():
    from app.workers.dispatch_worker import wave_size

    assert wave_size(3, 2, 5) == 1
    assert wave_size(300, 200, 5) == 5
    assert wave_size(3, None, 5) == 3


@pytest.mark.asyncio
async def test_validation_and_refresh_token_boundaries(
    client, test_customer, auth_headers_customer
):
    from app.core.security import create_refresh_token

    token = create_refresh_token({"sub": test_customer.id, "role": "customer"})
    unauthorized = await client.get(
        "/api/orders/example", headers={"Authorization": f"Bearer {token}"}
    )
    malformed = await client.post("/api/orders", headers=auth_headers_customer, json={})
    missing = await client.get("/api/missing")
    for response, code in [(unauthorized, 401), (malformed, 422), (missing, 404)]:
        assert response.status_code == code
        assert set(response.json()) == {"code", "message", "details"}
    assert malformed.json()["code"] == "VALIDATION_ERROR"


def test_payment_precision():
    from decimal import Decimal

    from app.schemas.payment import PaymentWebhookData

    assert PaymentWebhookData(order_id="a", amount="99.99").amount == Decimal("99.99")
    with pytest.raises(ValueError):
        PaymentWebhookData(order_id="a", amount="99.999")


@pytest.mark.asyncio
async def test_admin_reads_another_customers_order(
    client, db_session, test_customer, test_restaurant
):
    from app.core.security import create_access_token
    from app.models.user import User, UserRole

    admin = User(
        email=f"{uuid4().hex}@example.org",
        phone=f"+99{uuid4().int % 10**12:012d}",
        password_hash="disabled",
        full_name="Test admin",
        role=UserRole.ADMIN,
    )
    order = stop(str(uuid4()), 10)
    order.customer_id, order.restaurant_id = test_customer.id, test_restaurant.id
    order.total = 150
    order.pickup_address, order.dropoff_address = "A", "B"
    order.idempotency_key = str(uuid4())
    db_session.add_all([order, admin])
    await db_session.flush()
    token = create_access_token({"sub": admin.id, "role": admin.role.value})
    headers = {"Authorization": f"Bearer {token}"}
    response = await client.get(f"/api/orders/{order.id}", headers=headers)
    assert response.status_code == 200
    assert response.json()["id"] == order.id
    denied = await client.post(
        "/api/orders", headers={**headers, "Idempotency-Key": str(uuid4())}, json={}
    )
    assert denied.status_code == 403
