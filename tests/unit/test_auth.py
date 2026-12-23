import pytest
from httpx import AsyncClient
from app.models.user import User


@pytest.mark.asyncio
async def test_register_customer(client: AsyncClient):
    response = await client.post(
        "/api/auth/register",
        json={
            "email": "newcustomer@test.com",
            "phone": "+919876543210",
            "password": "password123",
            "full_name": "New Customer",
            "role": "customer",
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert "access_token" in data
    assert "refresh_token" in data
    assert data["token_type"] == "bearer"


@pytest.mark.asyncio
async def test_register_rider(client: AsyncClient):
    response = await client.post(
        "/api/auth/register",
        json={
            "email": "newrider@test.com",
            "phone": "+919876543211",
            "password": "password123",
            "full_name": "New Rider",
            "role": "rider",
        },
    )
    assert response.status_code == 201
    data = response.json()
    assert "access_token" in data


@pytest.mark.asyncio
async def test_login(client: AsyncClient, test_customer: User, auth_headers_customer: dict):
    response = await client.post(
        "/api/auth/login",
        json={"email": test_customer.email, "password": "test1234"},
    )
    assert response.status_code == 200
    data = response.json()
    assert "access_token" in data


@pytest.mark.asyncio
async def test_login_invalid_password(client: AsyncClient, test_customer: User):
    response = await client.post(
        "/api/auth/login",
        json={"email": test_customer.email, "password": "wrongpassword"},
    )
    assert response.status_code == 401