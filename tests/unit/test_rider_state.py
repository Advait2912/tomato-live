"""Unit tests for RiderStateMachine transitions and Redis-fallback resilience."""
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.rider import Rider, RiderStatus
from app.models.rider_location import RiderLocation
from app.models.user import User
from app.services.location_service import LocationService
from app.services.rider_state import RiderStateMachine


def _rider(status: RiderStatus, load: int = 0, capacity: int = 2) -> Rider:
    return Rider(id="r-1", status=status, current_load=load, capacity=capacity)


def test_go_online_only_from_offline_with_capacity():
    r = _rider(RiderStatus.OFFLINE, load=0, capacity=2)
    assert RiderStateMachine.go_online(r) is True
    assert r.status == RiderStatus.ONLINE

    busy = _rider(RiderStatus.BUSY, load=2, capacity=2)
    assert RiderStateMachine.go_online(busy) is False
    assert busy.status == RiderStatus.BUSY

    full_offline = _rider(RiderStatus.OFFLINE, load=2, capacity=2)
    assert RiderStateMachine.go_online(full_offline) is False
    assert full_offline.status == RiderStatus.OFFLINE


def test_assign_and_complete_order_transitions():
    r = _rider(RiderStatus.ONLINE, load=0, capacity=2)
    RiderStateMachine.assign_order(r)
    assert (r.current_load, r.status) == (1, RiderStatus.ONLINE)

    RiderStateMachine.assign_order(r)
    assert (r.current_load, r.status) == (2, RiderStatus.BUSY)

    RiderStateMachine.complete_order(r)
    assert (r.current_load, r.status) == (1, RiderStatus.ONLINE)

    # Clamps at 0 even if called extra times
    RiderStateMachine.complete_order(r)
    RiderStateMachine.complete_order(r)
    assert r.current_load == 0
    assert r.status == RiderStatus.ONLINE


def test_go_offline_only_transitions_online_riders():
    online = _rider(RiderStatus.ONLINE)
    assert RiderStateMachine.go_offline(online) is True
    assert online.status == RiderStatus.OFFLINE

    busy = _rider(RiderStatus.BUSY, load=2, capacity=2)
    assert RiderStateMachine.go_offline(busy) is False
    assert busy.status == RiderStatus.BUSY


@pytest.mark.asyncio
async def test_get_nearest_riders_falls_back_to_postgis_when_redis_fails(
    db_session: AsyncSession, test_rider: User
):
    now = datetime.now(timezone.utc)
    db_session.add(
        RiderLocation(
            id="loc-fb-1",
            rider_id=test_rider.id,
            latitude=Decimal("26.850500"),
            longitude=Decimal("80.950500"),
            timestamp=now,
        )
    )
    await db_session.commit()

    svc = LocationService(db_session)
    with patch.object(svc, "_redis", AsyncMock()) as mock_redis:
        mock_redis.georadius.side_effect = ConnectionError("redis down")
        nearby = await svc.get_nearest_riders(
            Decimal("26.850000"), Decimal("80.950000"), radius_km=2.0, limit=10
        )

    assert any(r["rider_id"] == test_rider.id for r in nearby)


@pytest.mark.asyncio
async def test_tracking_service_publishes_to_redis_pubsub(db_session: AsyncSession):
    import json
    from app.core.config import get_settings
    from app.services.location_service import _get_redis_client
    from app.services.tracking_service import TrackingService, order_events_channel

    order_id = "ord-pubsub-test-1"
    channel = order_events_channel(order_id)
    r = _get_redis_client(get_settings().REDIS_URL)
    pubsub = r.pubsub()
    await pubsub.subscribe(channel)
    try:
        # Drain subscribe confirmation message
        await pubsub.get_message(timeout=1.0)
        svc = TrackingService(db_session)
        await svc._publish_redis_event(order_id, {"event_type": "status_update", "status": "READY"})

        msg = None
        for _ in range(5):
            candidate = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.5)
            if candidate:
                msg = candidate
                break
        assert msg is not None, "Expected Redis Pub/Sub message on order events channel"
        payload = json.loads(msg["data"])
        assert payload["status"] == "READY"
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()


def test_dispatch_facade_delegates_to_decomposed_services():
    from app.services import (
        DispatchEngine,
        DispatchService,
        OfferManager,
        RedispatchService,
    )

    svc = DispatchService(db=None)  # type: ignore[arg-type]
    assert isinstance(svc.engine, DispatchEngine)
    assert isinstance(svc.offer_manager, OfferManager)
    assert isinstance(svc.redispatch_service, RedispatchService)
