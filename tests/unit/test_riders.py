import pytest
from datetime import datetime, timezone
from decimal import Decimal
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_update_rider_location(client: AsyncClient, auth_headers_rider: dict, test_rider):
    response = await client.post(
        f"/api/riders/{test_rider.id}/location",
        json={
            "latitude": "26.850000",
            "longitude": "80.950000",
            "accuracy": 10.0,
            "heading": 90.0,
            "speed": 5.0,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        },
        headers=auth_headers_rider,
    )
    assert response.status_code == 204


@pytest.mark.asyncio
async def test_get_rider_offers(client: AsyncClient, auth_headers_rider: dict, test_rider):
    response = await client.get(f"/api/riders/{test_rider.id}/offers", headers=auth_headers_rider)
    assert response.status_code == 200
    data = response.json()
    assert "offers" in data
    assert isinstance(data["offers"], list)