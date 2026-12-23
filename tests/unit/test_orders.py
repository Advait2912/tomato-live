import pytest
import uuid
from decimal import Decimal
from httpx import AsyncClient
from app.models.order import OrderStatus


@pytest.mark.asyncio
async def test_create_order(client: AsyncClient, auth_headers_customer: dict, test_restaurant: User):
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
async def test_create_order_idempotent(client: AsyncClient, auth_headers_customer: dict, test_restaurant: User):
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

    response1 = await client.post("/api/orders", json=payload, headers={**auth_headers_customer, "Idempotency-Key": idempotency_key})
    assert response1.status_code == 201

    response2 = await client.post("/api/orders", json=payload, headers={**auth_headers_customer, "Idempotency-Key": idempotency_key})
    assert response2.status_code == 409
    assert response2.json()["code"] == "IDEMPOTENCY_CONFLICT"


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
async def test_update_order_status_restaurant(client: AsyncClient, auth_headers_restaurant: dict, auth_headers_customer: dict, test_restaurant: User):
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

    response = await client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "ACCEPTED"},
        headers=auth_headers_restaurant,
    )
    assert response.status_code == 200
    assert response.json()["status"] == "ACCEPTED"


@pytest.mark.asyncio
async def test_invalid_state_transition(client: AsyncClient, auth_headers_restaurant: dict, auth_headers_customer: dict, test_restaurant: User):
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

    response = await client.post(
        f"/api/orders/{order_id}/status",
        json={"status": "DELIVERED"},
        headers=auth_headers_restaurant,
    )
    assert response.status_code == 409
    assert response.json()["code"] == "INVALID_STATE_TRANSITION"