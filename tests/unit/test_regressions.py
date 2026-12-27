import asyncio
import hashlib
import hmac
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import get_password_hash, verify_webhook_signature
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.models.rider_location import RiderLocation
from app.models.user import User, UserRole
from app.services.location_service import LocationService
from app.services.tracking_service import TrackingService, _locks, _subscriptions
from app.workers.dispatch_worker import DispatchWorker


async def _create_order(
    db: AsyncSession, customer_id: str, restaurant_id: str, status: OrderStatus = OrderStatus.READY
) -> Order:
    order = Order(
        id=str(uuid.uuid4()),
        customer_id=customer_id,
        restaurant_id=restaurant_id,
        status=status,
        total=Decimal("150.00"),
        currency="INR",
        pickup_lat=Decimal("26.850000"),
        pickup_lng=Decimal("80.950000"),
        dropoff_lat=Decimal("26.860000"),
        dropoff_lng=Decimal("80.960000"),
        pickup_address="Pickup Addr",
        dropoff_address="Dropoff Addr",
        idempotency_key=str(uuid.uuid4()),
    )
    db.add(order)
    await db.commit()
    await db.refresh(order)
    return order


@pytest.mark.asyncio
async def test_busy_rider_stays_busy_on_location_ping(
    client: AsyncClient, db_session: AsyncSession, test_rider: User, auth_headers_rider: dict
):
    result = await db_session.execute(select(Rider).where(Rider.id == test_rider.id))
    rider = result.scalar_one()
    rider.status = RiderStatus.BUSY
    rider.current_load = rider.capacity
    await db_session.commit()

    resp = await client.post(
        f"/api/riders/{test_rider.id}/location",
        json={
            "latitude": "26.851000",
            "longitude": "80.951000",
            "timestamp": datetime.now(UTC).isoformat(),
        },
        headers=auth_headers_rider,
    )
    assert resp.status_code == 204

    await db_session.refresh(rider)
    assert rider.status == RiderStatus.BUSY


@pytest.mark.asyncio
async def test_postgis_nearest_riders_uses_meters_and_latest_location(
    db_session: AsyncSession, test_rider: User
):
    now = datetime.now(UTC)
    # Old location far away (50km+)
    db_session.add(
        RiderLocation(
            id=str(uuid.uuid4()),
            rider_id=test_rider.id,
            latitude=Decimal("27.400000"),
            longitude=Decimal("81.500000"),
            timestamp=now - timedelta(minutes=2),
        )
    )
    # Latest location right next to pickup (~0.11km)
    db_session.add(
        RiderLocation(
            id=str(uuid.uuid4()),
            rider_id=test_rider.id,
            latitude=Decimal("26.851000"),
            longitude=Decimal("80.950000"),
            timestamp=now,
        )
    )
    await db_session.commit()

    loc_svc = LocationService(db_session)
    nearby = await loc_svc._get_nearest_riders_postgis(
        Decimal("26.850000"), Decimal("80.950000"), radius_km=2.0, limit=10
    )
    matches = [r for r in nearby if r["rider_id"] == test_rider.id]
    assert len(matches) == 1
    assert 0.05 < matches[0]["distance_km"] < 0.25


@pytest.mark.asyncio
async def test_redis_last_update_tracks_stale_riders(
    db_session: AsyncSession, test_rider: User, auth_headers_rider: dict, client: AsyncClient
):
    stale_ts = datetime.now(UTC) - timedelta(seconds=120)
    resp = await client.post(
        f"/api/riders/{test_rider.id}/location",
        json={"latitude": "26.850000", "longitude": "80.950000", "timestamp": stale_ts.isoformat()},
        headers=auth_headers_rider,
    )
    assert resp.status_code == 204

    loc_svc = LocationService(db_session)
    score = await loc_svc.redis.zscore("riders:last_update", test_rider.id)
    assert score is not None

    marked = await loc_svc.mark_offline_riders()
    assert marked >= 1

    rider_result = await db_session.execute(select(Rider).where(Rider.id == test_rider.id))
    assert rider_result.scalar_one().status == RiderStatus.OFFLINE


@pytest.mark.asyncio
async def test_dispatch_worker_handles_ready_orders(
    test_session_factory,
    db_session: AsyncSession,
    test_customer: User,
    test_restaurant: User,
    test_rider: User,
    client: AsyncClient,
    auth_headers_rider: dict,
):
    await client.post(
        f"/api/riders/{test_rider.id}/location",
        json={
            "latitude": "28.500000",
            "longitude": "77.200000",
            "timestamp": datetime.now(UTC).isoformat(),
        },
        headers=auth_headers_rider,
    )
    order = Order(
        id=str(uuid.uuid4()),
        customer_id=test_customer.id,
        restaurant_id=test_restaurant.id,
        status=OrderStatus.READY,
        total=Decimal("150.00"),
        currency="INR",
        pickup_lat=Decimal("28.500000"),
        pickup_lng=Decimal("77.200000"),
        dropoff_lat=Decimal("28.510000"),
        dropoff_lng=Decimal("77.210000"),
        pickup_address="Pickup Addr",
        dropoff_address="Dropoff Addr",
        idempotency_key=str(uuid.uuid4()),
    )
    db_session.add(order)
    await db_session.commit()
    await db_session.refresh(order)

    worker = DispatchWorker()
    with patch("app.workers.dispatch_worker.async_session_maker", test_session_factory):
        await worker._process_ready_orders()

    offer_result = await db_session.execute(select(Offer).where(Offer.order_id == order.id))
    offer = offer_result.scalar_one_or_none()
    assert offer is not None
    assert offer.status == OfferStatus.PENDING
    assert offer.rider_id == test_rider.id


@pytest.mark.asyncio
async def test_accept_offer_cancels_competing_and_rejects_concurrent_duplicate(
    make_isolated_client,
    db_session: AsyncSession,
    test_customer: User,
    test_restaurant: User,
    test_rider: User,
    auth_headers_rider: dict,
):
    # Create a second rider
    unique = uuid.uuid4().hex[:8]
    rider2_user = User(
        email=f"rider2_{unique}@test.com",
        phone=f"+91930{unique[:7]}",
        password_hash=get_password_hash("test1234"),
        full_name="Test Rider 2",
        role=UserRole.RIDER,
    )
    db_session.add(rider2_user)
    await db_session.flush()
    db_session.add(Rider(id=rider2_user.id, capacity=1, current_load=0, status=RiderStatus.ONLINE))

    order = await _create_order(db_session, test_customer.id, test_restaurant.id)
    now = datetime.now(UTC)
    offer1 = Offer(
        id=str(uuid.uuid4()),
        order_id=order.id,
        rider_id=test_rider.id,
        status=OfferStatus.PENDING,
        sequence_number=1,
        expires_at=now + timedelta(seconds=30),
    )
    offer2 = Offer(
        id=str(uuid.uuid4()),
        order_id=order.id,
        rider_id=rider2_user.id,
        status=OfferStatus.PENDING,
        sequence_number=2,
        expires_at=now + timedelta(seconds=30),
    )
    db_session.add_all([offer1, offer2])
    await db_session.commit()

    async def accept():
        async with make_isolated_client() as ac:
            return await ac.post(
                f"/api/riders/{test_rider.id}/offers/{offer1.id}/accept", headers=auth_headers_rider
            )

    responses = await asyncio.gather(accept(), accept())
    assert sorted(r.status_code for r in responses) == [200, 409]

    offer2_id = offer2.id
    db_session.expire_all()
    offer2_refreshed = (
        await db_session.execute(select(Offer).where(Offer.id == offer2_id))
    ).scalar_one()
    assert offer2_refreshed.status == OfferStatus.CANCELLED


@pytest.mark.asyncio
async def test_accept_expired_offer_returns_409(
    client: AsyncClient,
    db_session: AsyncSession,
    test_customer: User,
    test_restaurant: User,
    test_rider: User,
    auth_headers_rider: dict,
):
    order = await _create_order(db_session, test_customer.id, test_restaurant.id)
    expired_offer = Offer(
        id=str(uuid.uuid4()),
        order_id=order.id,
        rider_id=test_rider.id,
        status=OfferStatus.PENDING,
        sequence_number=1,
        expires_at=datetime.now(UTC) - timedelta(seconds=10),
    )
    db_session.add(expired_offer)
    await db_session.commit()

    resp = await client.post(
        f"/api/riders/{test_rider.id}/offers/{expired_offer.id}/accept", headers=auth_headers_rider
    )
    assert resp.status_code == 409
    assert resp.json()["code"] == "OFFER_EXPIRED"


@pytest.mark.asyncio
async def test_sse_shared_registry_broadcast_and_cleanup(
    db_session: AsyncSession, test_customer: User, test_restaurant: User
):
    order = await _create_order(db_session, test_customer.id, test_restaurant.id)

    sub_svc = TrackingService(db_session)
    # Restaurant role must be allowed to subscribe
    queue = await sub_svc.subscribe(order.id, test_restaurant.id)
    # Drain initial state event
    initial = queue.get_nowait()
    assert initial["order_id"] == order.id

    # Separate TrackingService instance broadcasts to subscriber
    pub_svc = TrackingService(db_session)
    await pub_svc.broadcast_status_update(order.id, OrderStatus.PICKED_UP)

    event = queue.get_nowait()
    assert event["event_type"] == "status_update"
    assert event["status"] == "PICKED_UP"

    await sub_svc.unsubscribe(order.id, queue)
    assert order.id not in _subscriptions
    assert order.id not in _locks


def test_webhook_hmac_uses_raw_bytes():
    secret = "whsec_test_secret"
    ts = int(time.time())
    # Raw bytes including arbitrary spacing and non-ASCII UTF-8 bytes
    raw_body = b'{ "id": "evt_1", "amount":  100.00, "note": "caf\xc3\xa9" }'
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    header = f"t={ts},v1={sig}"

    assert verify_webhook_signature(raw_body, header, secret) is True
    # Tampered raw whitespace must fail
    tampered = raw_body.replace(b"  ", b" ")
    assert verify_webhook_signature(tampered, header, secret) is False
    # Invalid UTF-8 bytes must not raise UnicodeDecodeError
    assert verify_webhook_signature(b"\xff\xfe", header, secret) is False


def _sign_webhook(raw_body: bytes, secret: str = "whsec_aiopen_r2_test") -> str:
    ts = int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode() + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


@pytest.mark.asyncio
async def test_capacity_1_rider_five_concurrent_accepts(
    make_isolated_client, db_session: AsyncSession, test_customer: User, test_restaurant: User
):
    from app.core.security import create_access_token

    unique = uuid.uuid4().hex[:8]
    rider_user = User(
        email=f"cap1_{unique}@test.com",
        phone=f"+91940{unique[:7]}",
        password_hash=get_password_hash("test1234"),
        full_name="Cap 1 Rider",
        role=UserRole.RIDER,
    )
    db_session.add(rider_user)
    await db_session.flush()
    db_session.add(Rider(id=rider_user.id, capacity=1, current_load=0, status=RiderStatus.ONLINE))

    orders = [
        await _create_order(db_session, test_customer.id, test_restaurant.id) for _ in range(5)
    ]
    order_ids = [o.id for o in orders]
    now = datetime.now(UTC)
    offer_ids = []
    for o in orders:
        off = Offer(
            id=str(uuid.uuid4()),
            order_id=o.id,
            rider_id=rider_user.id,
            status=OfferStatus.PENDING,
            sequence_number=1,
            expires_at=now + timedelta(seconds=30),
        )
        db_session.add(off)
        offer_ids.append(off.id)
    await db_session.commit()

    hdr = {
        "Authorization": f"Bearer {create_access_token({'sub': rider_user.id, 'role': 'rider'})}"
    }

    async def try_accept(oid: str):
        async with make_isolated_client() as ac:
            return await ac.post(f"/api/riders/{rider_user.id}/offers/{oid}/accept", headers=hdr)

    responses = await asyncio.gather(*[try_accept(oid) for oid in offer_ids])
    codes = sorted(r.status_code for r in responses)
    assert codes == [
        200,
        409,
        409,
        409,
        409,
    ], f"Unexpected: {codes}, bodies={[r.text for r in responses]}"

    rider_user_id = rider_user.id
    db_session.expire_all()
    rider_row = (
        await db_session.execute(select(Rider).where(Rider.id == rider_user_id))
    ).scalar_one()
    assert rider_row.current_load == 1
    assert rider_row.current_load <= rider_row.capacity
    assert rider_row.status == RiderStatus.BUSY

    assigned = (
        (
            await db_session.execute(
                select(Order).where(Order.id.in_(order_ids), Order.rider_id == rider_user_id)
            )
        )
        .scalars()
        .all()
    )
    assert len(assigned) == 1


@pytest.mark.asyncio
async def test_concurrent_duplicate_payment_webhooks(
    make_isolated_client, db_session: AsyncSession, test_customer: User, test_restaurant: User
):
    import json

    from app.models.payment import Payment

    order = await _create_order(
        db_session, test_customer.id, test_restaurant.id, status=OrderStatus.PLACED
    )
    event_id = f"evt_{uuid.uuid4().hex}"
    body = json.dumps(
        {
            "id": event_id,
            "type": "payment.succeeded",
            "data": {"order_id": order.id, "amount": float(order.total)},
        }
    ).encode("utf-8")
    sig_header = _sign_webhook(body)

    async def send():
        async with make_isolated_client() as ac:
            return await ac.post(
                "/api/payments/webhook",
                content=body,
                headers={"Content-Type": "application/json", "X-Signature": sig_header},
            )

    responses = await asyncio.gather(*[send() for _ in range(5)])
    assert all(r.status_code == 200 for r in responses), [r.text for r in responses]
    statuses = sorted(r.json()["status"] for r in responses)
    assert statuses == ["duplicate", "duplicate", "duplicate", "duplicate", "processed"], statuses

    payments = (
        (await db_session.execute(select(Payment).where(Payment.provider_event_id == event_id)))
        .scalars()
        .all()
    )
    assert len(payments) == 1


@pytest.mark.asyncio
async def test_invalid_payment_webhooks(
    client: AsyncClient, db_session: AsyncSession, test_customer: User, test_restaurant: User
):
    import json

    order = await _create_order(
        db_session, test_customer.id, test_restaurant.id, status=OrderStatus.PLACED
    )

    # Bad signature -> 401
    good_body = json.dumps(
        {
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order.id, "amount": float(order.total)},
        }
    ).encode("utf-8")
    r1 = await client.post(
        "/api/payments/webhook",
        content=good_body,
        headers={"Content-Type": "application/json", "X-Signature": f"t={int(time.time())},v1=bad"},
    )
    assert r1.status_code == 401

    # Invalid JSON -> 400
    bad_json = b"{not-json"
    r2 = await client.post(
        "/api/payments/webhook",
        content=bad_json,
        headers={"Content-Type": "application/json", "X-Signature": _sign_webhook(bad_json)},
    )
    assert r2.status_code == 400

    # Amount mismatch -> 400
    mismatch = json.dumps(
        {
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": order.id, "amount": 999.99},
        }
    ).encode("utf-8")
    r3 = await client.post(
        "/api/payments/webhook",
        content=mismatch,
        headers={"Content-Type": "application/json", "X-Signature": _sign_webhook(mismatch)},
    )
    assert r3.status_code == 400

    # Unknown order -> 404
    missing_order = json.dumps(
        {
            "id": f"evt_{uuid.uuid4().hex}",
            "type": "payment.succeeded",
            "data": {"order_id": str(uuid.uuid4()), "amount": 100.0},
        }
    ).encode("utf-8")
    r4 = await client.post(
        "/api/payments/webhook",
        content=missing_order,
        headers={"Content-Type": "application/json", "X-Signature": _sign_webhook(missing_order)},
    )
    assert r4.status_code == 404


@pytest.mark.asyncio
async def test_eval_actors_contract_top_level_lat_lng(client: AsyncClient):
    resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": 2,
            "restaurants": 1,
            "customers": 1,
            "lat": 26.85,
            "lng": 80.95,
            "rider_capacity": 2,
        },
    )
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["riders"]) == 2
    assert len(data["restaurants"]) == 1
    assert len(data["customers"]) == 1
    assert {"id", "token", "capacity"} <= set(data["riders"][0].keys())


@pytest.mark.asyncio
async def test_pending_offer_prevents_overbooking_and_expired_reeligible(
    client: AsyncClient,
    test_session_factory,
    db_session: AsyncSession,
    test_customer: User,
    test_restaurant: User,
):
    from app.core.security import create_access_token
    from app.services.dispatch_service import DispatchService

    unique = uuid.uuid4().hex[:8]
    rider_user = User(
        email=f"pob_{unique}@test.com",
        phone=f"+91960{unique[:7]}",
        password_hash=get_password_hash("test1234"),
        full_name="Pending Overbook Rider",
        role=UserRole.RIDER,
    )
    db_session.add(rider_user)
    await db_session.flush()
    db_session.add(Rider(id=rider_user.id, capacity=1, current_load=0, status=RiderStatus.ONLINE))
    await db_session.commit()

    hdr = {
        "Authorization": f"Bearer {create_access_token({'sub': rider_user.id, 'role': 'rider'})}"
    }
    # Unique coordinates far from other tests
    await client.post(
        f"/api/riders/{rider_user.id}/location",
        json={
            "latitude": "25.100000",
            "longitude": "82.100000",
            "timestamp": datetime.now(UTC).isoformat(),
        },
        headers=hdr,
    )

    o1 = Order(
        id=str(uuid.uuid4()),
        customer_id=test_customer.id,
        restaurant_id=test_restaurant.id,
        status=OrderStatus.READY,
        total=Decimal("100.00"),
        currency="INR",
        pickup_lat=Decimal("25.100000"),
        pickup_lng=Decimal("82.100000"),
        dropoff_lat=Decimal("25.110000"),
        dropoff_lng=Decimal("82.110000"),
        pickup_address="P1",
        dropoff_address="D1",
        idempotency_key=str(uuid.uuid4()),
    )
    o2 = Order(
        id=str(uuid.uuid4()),
        customer_id=test_customer.id,
        restaurant_id=test_restaurant.id,
        status=OrderStatus.READY,
        total=Decimal("120.00"),
        currency="INR",
        pickup_lat=Decimal("25.100000"),
        pickup_lng=Decimal("82.100000"),
        dropoff_lat=Decimal("25.120000"),
        dropoff_lng=Decimal("82.120000"),
        pickup_address="P2",
        dropoff_address="D2",
        idempotency_key=str(uuid.uuid4()),
    )
    db_session.add_all([o1, o2])
    await db_session.commit()
    o1_id, o2_id, rider_id = o1.id, o2.id, rider_user.id

    # Concurrent dispatch of two READY orders with one cap=1 rider -> exactly one wins
    async def _disp(oid: str) -> bool:
        async with test_session_factory() as s:
            return await DispatchService(s).dispatch_order(oid)

    res = await asyncio.gather(_disp(o1_id), _disp(o2_id))
    assert sorted(res) == [False, True], f"Expected one winner and one skip, got {res}"

    winning_order_id = o1_id if res[0] else o2_id
    waiting_order_id = o2_id if res[0] else o1_id

    # Expire the winning order's offer -> rider must become eligible again for waiting order
    async with test_session_factory() as s:
        off = (
            await s.execute(select(Offer).where(Offer.order_id == winning_order_id))
        ).scalar_one()
        off.status = OfferStatus.EXPIRED
        await s.commit()

    assert await _disp(waiting_order_id) is True
    async with test_session_factory() as s:
        new_off = (
            await s.execute(select(Offer).where(Offer.order_id == waiting_order_id))
        ).scalar_one()
        assert new_off.rider_id == rider_id
        assert new_off.status == OfferStatus.PENDING


@pytest.mark.asyncio
async def test_auth_security_and_refresh_and_rider_profile(
    client: AsyncClient,
    db_session: AsyncSession,
    auth_headers_customer: dict,
    test_restaurant: User,
):
    unique = uuid.uuid4().hex[:8]
    digits = f"{uuid.uuid4().int % 10**7:07d}"
    # 1. Self-registration as admin must be blocked
    r_admin = await client.post(
        "/api/auth/register",
        json={
            "email": f"evil_{unique}@test.com",
            "phone": f"+91970{digits}",
            "password": "Password123!",
            "full_name": "Evil Admin",
            "role": "admin",
        },
    )
    assert r_admin.status_code in (400, 422)

    # 2. Registering as rider creates Rider profile row so /location works
    r_rider = await client.post(
        "/api/auth/register",
        json={
            "email": f"newrider_{unique}@test.com",
            "phone": f"+91980{digits}",
            "password": "Password123!",
            "full_name": "New Rider",
            "role": "rider",
        },
    )
    assert r_rider.status_code == 201
    tokens = r_rider.json()
    from app.core.security import decode_token

    rider_id = decode_token(tokens["access_token"]).sub
    r_loc = await client.post(
        f"/api/riders/{rider_id}/location",
        json={
            "latitude": "26.850000",
            "longitude": "80.950000",
            "timestamp": datetime.now(UTC).isoformat(),
        },
        headers={"Authorization": f"Bearer {tokens['access_token']}"},
    )
    assert r_loc.status_code == 204

    # 3. /api/auth/refresh works with refresh token and rejects access token
    r_ref_ok = await client.post(
        "/api/auth/refresh", params={"refresh_token": tokens["refresh_token"]}
    )
    assert r_ref_ok.status_code == 200
    assert "access_token" in r_ref_ok.json()

    r_ref_bad = await client.post(
        "/api/auth/refresh", params={"refresh_token": tokens["access_token"]}
    )
    assert r_ref_bad.status_code == 401

    # 4. Different restaurant cannot view another restaurant's order
    create_resp = await client.post(
        "/api/orders",
        json={
            "restaurant_id": test_restaurant.id,
            "total": "100.00",
            "currency": "INR",
            "pickup_lat": "26.850000",
            "pickup_lng": "80.950000",
            "dropoff_lat": "26.860000",
            "dropoff_lng": "80.960000",
            "pickup_address": "P",
            "dropoff_address": "D",
        },
        headers={**auth_headers_customer, "Idempotency-Key": str(uuid.uuid4())},
    )
    order_id = create_resp.json()["id"]

    from app.core.security import create_access_token

    other_rest = User(
        email=f"otherrest_{unique}@test.com",
        phone=f"+91990{unique[:7]}",
        password_hash=get_password_hash("test1234"),
        full_name="Other Restaurant",
        role=UserRole.RESTAURANT,
    )
    db_session.add(other_rest)
    await db_session.commit()
    other_hdr = {
        "Authorization": f"Bearer {create_access_token({'sub': other_rest.id, 'role': 'restaurant'})}"
    }
    r_get = await client.get(f"/api/orders/{order_id}", headers=other_hdr)
    assert r_get.status_code == 403
