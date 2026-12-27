import uuid
from decimal import Decimal

import pytest
from httpx import AsyncClient

from app.models.user import User


@pytest.mark.asyncio
async def test_create_order(
    client: AsyncClient, auth_headers_customer: dict, test_restaurant: User
):
    idempotency_key = str(uuid.uuid4())
    response = await client.post(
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
    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "PLACED"
    assert data["total"] == "100.00"
    assert data["customer_id"] is not None
    assert data["restaurant_id"] == test_restaurant.id


@pytest.mark.asyncio
async def test_create_order_idempotent(
    client: AsyncClient, auth_headers_customer: dict, test_restaurant: User
):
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

    # Same key + same payload replays original response
    response1 = await client.post(
        "/api/orders",
        json=payload,
        headers={**auth_headers_customer, "Idempotency-Key": idempotency_key},
    )
    assert response1.status_code == 201

    response2 = await client.post(
        "/api/orders",
        json=payload,
        headers={**auth_headers_customer, "Idempotency-Key": idempotency_key},
    )
    assert response2.status_code == 201
    assert response2.json()["id"] == response1.json()["id"]

    # Same key + different payload returns 409
    different_payload = {**payload, "total": "250.00"}
    response3 = await client.post(
        "/api/orders",
        json=different_payload,
        headers={**auth_headers_customer, "Idempotency-Key": idempotency_key},
    )
    assert response3.status_code == 409
    assert response3.json()["code"] == "IDEMPOTENCY_CONFLICT"


@pytest.mark.asyncio
async def test_idempotency_scoped_per_user_and_fk_error_distinct(
    client: AsyncClient, db_session, auth_headers_customer: dict, test_restaurant: User
):
    from app.core.security import create_access_token, get_password_hash
    from app.models.user import UserRole

    unique = uuid.uuid4().hex[:8]
    customer2 = User(
        email=f"cust2_{unique}@test.com",
        phone=f"+91950{unique[:7]}",
        password_hash=get_password_hash("test1234"),
        full_name="Test Customer 2",
        role=UserRole.CUSTOMER,
    )
    db_session.add(customer2)
    await db_session.commit()
    cust2_hdr = {
        "Authorization": f"Bearer {create_access_token({'sub': customer2.id, 'role': 'customer'})}"
    }

    shared_key = f"shared-{uuid.uuid4().hex[:12]}"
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

    r1 = await client.post(
        "/api/orders",
        json=payload,
        headers={**auth_headers_customer, "Idempotency-Key": shared_key},
    )
    r2 = await client.post(
        "/api/orders", json=payload, headers={**cust2_hdr, "Idempotency-Key": shared_key}
    )
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json()["id"] != r2.json()["id"]

    # Unrelated IntegrityError (non-existent restaurant_id FK) must not be reported as 409 IDEMPOTENCY_CONFLICT
    bad_payload = {**payload, "restaurant_id": str(uuid.uuid4())}
    r_bad = await client.post(
        "/api/orders",
        json=bad_payload,
        headers={**auth_headers_customer, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert r_bad.status_code == 400


@pytest.mark.asyncio
async def test_get_order(client: AsyncClient, auth_headers_customer: dict, test_restaurant: User):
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

    response = await client.get(f"/api/orders/{order_id}", headers=auth_headers_customer)
    assert response.status_code == 200
    data = response.json()
    assert data["id"] == order_id
    assert data["status"] == "PLACED"


@pytest.mark.asyncio
async def test_update_order_status_restaurant(
    client: AsyncClient,
    db_session,
    auth_headers_restaurant: dict,
    auth_headers_customer: dict,
    test_restaurant: User,
):
    from app.models.payment import Payment, PaymentStatus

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

    # Unpaid manual acceptance must be rejected
    unpaid = await client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "ACCEPTED"},
        headers=auth_headers_restaurant,
    )
    assert unpaid.status_code == 402
    assert unpaid.json()["code"] == "PAYMENT_REQUIRED"

    # Once payment succeeds, restaurant may transition PLACED -> ACCEPTED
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

    response = await client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "ACCEPTED"},
        headers=auth_headers_restaurant,
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ACCEPTED"


@pytest.mark.asyncio
async def test_invalid_state_transition(
    client: AsyncClient,
    auth_headers_restaurant: dict,
    auth_headers_customer: dict,
    test_restaurant: User,
):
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

    # Restaurant is allowed to mark READY, so PLACED -> READY hits INVALID_STATE_TRANSITION (409)
    response = await client.post(
        f"/api/orders/{order_id}/status", json={"status": "READY"}, headers=auth_headers_restaurant
    )
    assert response.status_code == 409
    assert response.json()["code"] == "INVALID_STATE_TRANSITION"
