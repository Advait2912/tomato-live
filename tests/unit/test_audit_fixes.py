"""Regression checks for payment gating, role permissions and dispatch."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.security import create_access_token, get_password_hash
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.models.payment import Payment, PaymentStatus
from app.models.rider import Rider, RiderStatus
from app.models.user import User, UserRole
from app.services.dispatch_service import DispatchService
from app.services.location_service import LocationService


async def _mk_actor(
    db: AsyncSession,
    role: UserRole,
    prefix: str,
    cap: int = 1,
    status: RiderStatus = RiderStatus.ONLINE,
    load: int = 0,
) -> tuple[str, dict]:
    uid = str(uuid.uuid4())
    u = uuid.uuid4().hex[:8]
    d = f"{uuid.uuid4().int % 10**8:08d}"
    db.add(
        User(
            id=uid,
            email=f"{prefix}_{u}@audit.test",
            phone=f"+9140{d}",
            password_hash=get_password_hash("Pass1234!"),
            full_name=prefix,
            role=role,
        )
    )
    await db.flush()
    if role == UserRole.RIDER:
        db.add(
            Rider(
                id=uid,
                capacity=cap,
                current_load=load,
                status=status,
                last_location_update=datetime.now(UTC),
            )
        )
    await db.commit()
    hdr = {"Authorization": f"Bearer {create_access_token({'sub': uid, 'role': role.value})}"}
    return uid, hdr


@pytest.mark.asyncio
async def test_per_transition_rbac_and_unpaid_acceptance(
    client: AsyncClient, db_session: AsyncSession
):
    cust_id, cust_hdr = await _mk_actor(db_session, UserRole.CUSTOMER, "rbc")
    rest_id, rest_hdr = await _mk_actor(db_session, UserRole.RESTAURANT, "rbr")
    rider_id, rider_hdr = await _mk_actor(db_session, UserRole.RIDER, "rbrd")

    r_ord = await client.post(
        "/api/orders",
        json={
            "restaurant_id": rest_id,
            "total": "120.00",
            "currency": "INR",
            "pickup_lat": "26.850000",
            "pickup_lng": "80.950000",
            "dropoff_lat": "26.860000",
            "dropoff_lng": "80.960000",
            "pickup_address": "P",
            "dropoff_address": "D",
        },
        headers={**cust_hdr, "Idempotency-Key": str(uuid.uuid4())},
    )
    assert r_ord.status_code == 201
    oid = r_ord.json()["id"]

    # Customer cannot accept own order
    assert (
        await client.post(
            f"/api/orders/{oid}/status", json={"status": "ACCEPTED"}, headers=cust_hdr
        )
    ).status_code == 403
    # Restaurant cannot accept unpaid order
    assert (
        await client.post(
            f"/api/orders/{oid}/status", json={"status": "ACCEPTED"}, headers=rest_hdr
        )
    ).status_code == 402

    # Mark paid directly for transition testing
    db_session.add(
        Payment(
            id=str(uuid.uuid4()),
            order_id=oid,
            amount=Decimal("120.00"),
            currency="INR",
            status=PaymentStatus.SUCCEEDED,
            provider="mock",
            provider_event_id=f"evt_{uuid.uuid4().hex}",
        )
    )
    await db_session.commit()

    assert (
        await client.post(
            f"/api/orders/{oid}/status", json={"status": "ACCEPTED"}, headers=rest_hdr
        )
    ).status_code == 200
    # Customer cannot mark READY
    assert (
        await client.post(f"/api/orders/{oid}/status", json={"status": "READY"}, headers=cust_hdr)
    ).status_code == 403
    assert (
        await client.post(f"/api/orders/{oid}/status", json={"status": "READY"}, headers=rest_hdr)
    ).status_code == 200

    # Assign rider
    order_row = (await db_session.execute(select(Order).where(Order.id == oid))).scalar_one()
    order_row.rider_id = rider_id
    await db_session.commit()

    # Restaurant cannot mark PICKED_UP or DELIVERED
    assert (
        await client.post(
            f"/api/orders/{oid}/status", json={"status": "PICKED_UP"}, headers=rest_hdr
        )
    ).status_code == 403
    # Assigned rider can mark PICKED_UP and DELIVERED, but cannot CANCEL
    assert (
        await client.post(
            f"/api/orders/{oid}/status", json={"status": "CANCELLED"}, headers=rider_hdr
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/orders/{oid}/status", json={"status": "PICKED_UP"}, headers=rider_hdr
        )
    ).status_code == 200
    assert (
        await client.post(
            f"/api/orders/{oid}/status", json={"status": "DELIVERED"}, headers=rider_hdr
        )
    ).status_code == 200


@pytest.mark.asyncio
async def test_dispatch_expands_past_50_ineligible_and_stale_riders(
    client: AsyncClient, test_session_factory, db_session: AsyncSession
):
    """Prove find_eligible_riders expands past initial search_limit=50 (40 full + 10 offline + 5 stale)."""
    cust_id, _ = await _mk_actor(db_session, UserRole.CUSTOMER, "excc")
    rest_id, _ = await _mk_actor(db_session, UserRole.RESTAURANT, "excr")
    now = datetime.now(UTC)
    fresh_epoch = now.timestamp()
    stale_epoch = (now - timedelta(seconds=120)).timestamp()
    base_lat, base_lng = 19.10, 72.85

    loc_svc = LocationService(db_session)
    # Flush test Redis DB so we control the exact candidate ranking within 5 km
    await loc_svc.redis.flushdb()

    # Seed 55 closest riders that are ALL ineligible:
    #   - 40 FULL (ONLINE, current_load == capacity)
    #   - 10 OFFLINE (current_load == 0)
    #   - 5 STALE (ONLINE, current_load == 0, but last_update > 60s old)
    async with loc_svc.redis.pipeline(transaction=False) as pipe:
        for i in range(40):
            rid, _ = await _mk_actor(
                db_session, UserRole.RIDER, f"full{i}", cap=1, status=RiderStatus.ONLINE, load=1
            )
            pipe.geoadd("riders:locations", (base_lng, base_lat + i * 0.0001, rid))
            pipe.zadd("riders:last_update", {rid: fresh_epoch})
        for i in range(10):
            rid, _ = await _mk_actor(
                db_session, UserRole.RIDER, f"off{i}", cap=1, status=RiderStatus.OFFLINE, load=0
            )
            pipe.geoadd("riders:locations", (base_lng, base_lat + (40 + i) * 0.0001, rid))
            pipe.zadd("riders:last_update", {rid: fresh_epoch})
        for i in range(5):
            rid, _ = await _mk_actor(
                db_session, UserRole.RIDER, f"stale{i}", cap=1, status=RiderStatus.ONLINE, load=0
            )
            pipe.geoadd("riders:locations", (base_lng, base_lat + (50 + i) * 0.0001, rid))
            pipe.zadd("riders:last_update", {rid: stale_epoch})

        # Rider #56 is farther away (~1.1 km, still well inside 5 km radius) and ELIGIBLE
        free_rid, _ = await _mk_actor(
            db_session, UserRole.RIDER, "free56", cap=1, status=RiderStatus.ONLINE, load=0
        )
        pipe.geoadd("riders:locations", (base_lng, base_lat + 0.01, free_rid))
        pipe.zadd("riders:last_update", {free_rid: fresh_epoch})
        await pipe.execute()

    order = Order(
        id=str(uuid.uuid4()),
        customer_id=cust_id,
        restaurant_id=rest_id,
        status=OrderStatus.READY,
        total=Decimal("100.00"),
        currency="INR",
        pickup_lat=Decimal(f"{base_lat:.6f}"),
        pickup_lng=Decimal(f"{base_lng:.6f}"),
        dropoff_lat=Decimal(f"{base_lat + 0.01:.6f}"),
        dropoff_lng=Decimal(f"{base_lng + 0.01:.6f}"),
        pickup_address="P",
        dropoff_address="D",
        idempotency_key=str(uuid.uuid4()),
    )
    db_session.add(order)
    await db_session.commit()
    order_id = order.id

    async with test_session_factory() as s:
        assert await DispatchService(s).dispatch_order(order_id) is True
        offer = (await s.execute(select(Offer).where(Offer.order_id == order_id))).scalar_one()
        assert offer.rider_id == free_rid


@pytest.mark.asyncio
async def test_cancel_assigned_ready_order_releases_rider_capacity(
    client: AsyncClient, test_session_factory, db_session: AsyncSession
):
    cust_id, cust_hdr = await _mk_actor(db_session, UserRole.CUSTOMER, "crcc")
    rest_id, _ = await _mk_actor(db_session, UserRole.RESTAURANT, "crcr")
    rider_id, rider_hdr = await _mk_actor(db_session, UserRole.RIDER, "crcrd", cap=1)

    order = Order(
        id=str(uuid.uuid4()),
        customer_id=cust_id,
        restaurant_id=rest_id,
        status=OrderStatus.READY,
        total=Decimal("110.00"),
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
        rider_id=rider_id,
        status=OfferStatus.PENDING,
        sequence_number=1,
        expires_at=datetime.now(UTC) + timedelta(seconds=30),
    )
    db_session.add_all([order, offer])
    await db_session.commit()

    # Accept assigns rider (load=1, BUSY) while order remains READY
    r_acc = await client.post(f"/api/riders/{rider_id}/offers/{offer.id}/accept", headers=rider_hdr)
    assert r_acc.status_code == 200 and r_acc.json()["status"] == "READY"

    # Customer cancels before pickup -> must release rider capacity
    r_cnc = await client.post(
        f"/api/orders/{order.id}/status", json={"status": "CANCELLED"}, headers=cust_hdr
    )
    assert r_cnc.status_code == 200 and r_cnc.json()["status"] == "CANCELLED"

    async with test_session_factory() as s:
        rider_row = (await s.execute(select(Rider).where(Rider.id == rider_id))).scalar_one()
        assert rider_row.current_load == 0
        assert rider_row.status == RiderStatus.ONLINE


@pytest.mark.asyncio
async def test_rate_limiter_actor_buckets_handle_100_riders_evaluator_profile():
    from fastapi import FastAPI

    from app.core.rate_limit import RateLimitMiddleware

    mini = FastAPI()
    mini.add_middleware(RateLimitMiddleware)

    @mini.post("/api/riders/{rider_id}/location")
    async def _stub_loc(rider_id: str):
        return {"ok": True}

    @mini.get("/api/riders/{rider_id}/offers")
    async def _stub_off(rider_id: str):
        return {"offers": []}

    tokens = [create_access_token({"sub": f"eval-rider-{i}", "role": "rider"}) for i in range(100)]

    async with AsyncClient(transport=ASGITransport(app=mini), base_url="http://test") as ac:
        # 100 riders x 12 pings (5s interval for 60s) + 12 offer polls = 2,400 requests from ONE IP
        for i, tok in enumerate(tokens):
            hdr = {"Authorization": f"Bearer {tok}"}
            for _ in range(12):
                r1 = await ac.post(f"/api/riders/eval-rider-{i}/location", headers=hdr)
                assert r1.status_code == 200, f"Rider {i} throttled on location ping"
                r2 = await ac.get(f"/api/riders/eval-rider-{i}/offers", headers=hdr)
                assert r2.status_code == 200, f"Rider {i} throttled on offer poll"

        # Verify a single abusive rider IS still throttled past 60 location pings/min
        spam_hdr = {
            "Authorization": f"Bearer {create_access_token({'sub': 'spam-rider', 'role': 'rider'})}"
        }
        settings = get_settings()
        codes = [
            (await ac.post("/api/riders/spam-rider/location", headers=spam_hdr)).status_code
            for _ in range(settings.LOCATION_RATE_LIMIT_PER_MINUTE + 1)
        ]
        assert codes[-1] == 429
