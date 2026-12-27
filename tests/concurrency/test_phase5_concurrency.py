import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, get_password_hash
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.models.user import User, UserRole
from app.services.dispatch_service import DispatchService
from app.services.location_service import LocationService


async def _make_rider_at(
    client: AsyncClient,
    db: AsyncSession,
    lat: str,
    lng: str,
    capacity: int = 1,
    ts: datetime | None = None,
) -> tuple[str, dict]:
    unique = uuid.uuid4().hex[:8]
    digits = f"{uuid.uuid4().int % 10**7:07d}"
    user = User(
        email=f"p5r_{unique}@test.com",
        phone=f"+91700{digits}",
        password_hash=get_password_hash("test1234"),
        full_name="Concurrency test rider",
        role=UserRole.RIDER,
    )
    db.add(user)
    await db.flush()
    db.add(Rider(id=user.id, capacity=capacity, current_load=0, status=RiderStatus.ONLINE))
    await db.commit()

    hdr = {"Authorization": f"Bearer {create_access_token({'sub': user.id, 'role': 'rider'})}"}
    await client.post(
        f"/api/riders/{user.id}/location",
        json={
            "latitude": lat,
            "longitude": lng,
            "timestamp": (ts or datetime.now(UTC)).isoformat(),
        },
        headers=hdr,
    )
    return user.id, hdr


async def _make_order_at(
    db: AsyncSession, customer_id: str, restaurant_id: str, lat: str, lng: str
) -> str:
    order = Order(
        id=str(uuid.uuid4()),
        customer_id=customer_id,
        restaurant_id=restaurant_id,
        status=OrderStatus.READY,
        total=Decimal("125.00"),
        currency="INR",
        pickup_lat=Decimal(lat),
        pickup_lng=Decimal(lng),
        dropoff_lat=Decimal(f"{float(lat) + 0.01:.6f}"),
        dropoff_lng=Decimal(f"{float(lng) + 0.01:.6f}"),
        pickup_address="P5 Pickup",
        dropoff_address="P5 Dropoff",
        idempotency_key=str(uuid.uuid4()),
    )
    db.add(order)
    await db.commit()
    return order.id


async def _assert_capacity_invariant(sf, rider_id: str) -> tuple[int, int, int]:
    now = datetime.now(UTC)
    async with sf() as db:
        rider = (await db.execute(select(Rider).where(Rider.id == rider_id))).scalar_one()
        active_pending = int(
            (
                await db.execute(
                    select(func.count(Offer.id)).where(
                        Offer.rider_id == rider_id,
                        Offer.status == OfferStatus.PENDING.value,
                        Offer.expires_at > now,
                    )
                )
            ).scalar()
            or 0
        )
        assert rider.current_load + active_pending <= rider.capacity, (
            f"Invariant violated for {rider_id}: load={rider.current_load} "
            f"+ active_pending={active_pending} > capacity={rider.capacity}"
        )
        return rider.current_load, active_pending, rider.capacity


@pytest.mark.asyncio
async def test_p5_two_workers_reserving_same_rider_simultaneously(
    client: AsyncClient,
    test_session_factory,
    db_session: AsyncSession,
    test_customer,
    test_restaurant,
):
    rider_id, _ = await _make_rider_at(client, db_session, "24.100000", "83.100000", capacity=1)
    o1 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.100000", "83.100000"
    )
    o2 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.100000", "83.100000"
    )

    async def _disp(oid: str) -> bool:
        async with test_session_factory() as s:
            return await DispatchService(s).dispatch_order(oid)

    results = await asyncio.gather(_disp(o1), _disp(o2))
    assert sorted(results) == [False, True], f"Expected exactly 1 win: {results}"
    await _assert_capacity_invariant(test_session_factory, rider_id)


@pytest.mark.asyncio
async def test_p5_simultaneous_accept_and_dispatch(
    client: AsyncClient,
    make_isolated_client,
    test_session_factory,
    db_session: AsyncSession,
    test_customer,
    test_restaurant,
):
    rider_id, hdr = await _make_rider_at(client, db_session, "24.200000", "83.200000", capacity=1)
    o1 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.200000", "83.200000"
    )
    o2 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.200000", "83.200000"
    )

    async with test_session_factory() as s:
        assert await DispatchService(s).dispatch_order(o1) is True
        off1_id = (await s.execute(select(Offer.id).where(Offer.order_id == o1))).scalar_one()

    async def _accept():
        async with make_isolated_client() as ac:
            return await ac.post(f"/api/riders/{rider_id}/offers/{off1_id}/accept", headers=hdr)

    async def _disp2():
        async with test_session_factory() as s:
            return await DispatchService(s).dispatch_order(o2)

    acc_resp, disp2_ok = await asyncio.gather(_accept(), _disp2())
    assert acc_resp.status_code == 200
    assert disp2_ok is False
    load, pending, cap = await _assert_capacity_invariant(test_session_factory, rider_id)
    assert (load, pending, cap) == (1, 0, 1)


@pytest.mark.asyncio
async def test_p5_offer_expiry_racing_with_new_offer_creation(
    client: AsyncClient,
    test_session_factory,
    db_session: AsyncSession,
    test_customer,
    test_restaurant,
):
    rider_id, _ = await _make_rider_at(client, db_session, "24.300000", "83.300000", capacity=1)
    o1 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.300000", "83.300000"
    )
    o2 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.300000", "83.300000"
    )

    # Seed an already-expired offer on o1
    db_session.add(
        Offer(
            id=str(uuid.uuid4()),
            order_id=o1,
            rider_id=rider_id,
            status=OfferStatus.PENDING,
            sequence_number=1,
            expires_at=datetime.now(UTC) - timedelta(seconds=1),
        )
    )
    await db_session.commit()

    async def _expire():
        async with test_session_factory() as s:
            return await DispatchService(s).expire_offers()

    async def _disp2():
        async with test_session_factory() as s:
            return await DispatchService(s).dispatch_order(o2)

    _, disp2_ok = await asyncio.gather(_expire(), _disp2())
    assert disp2_ok is True
    await _assert_capacity_invariant(test_session_factory, rider_id)


@pytest.mark.asyncio
async def test_p5_multiple_pending_offers_respect_capacity_2(
    client: AsyncClient,
    test_session_factory,
    db_session: AsyncSession,
    test_customer,
    test_restaurant,
):
    rider_id, _ = await _make_rider_at(client, db_session, "24.400000", "83.400000", capacity=2)
    orders = [
        await _make_order_at(
            db_session, test_customer.id, test_restaurant.id, "24.400000", "83.400000"
        )
        for _ in range(5)
    ]

    async def _disp(oid: str) -> bool:
        async with test_session_factory() as s:
            return await DispatchService(s).dispatch_order(oid)

    results = await asyncio.gather(*[_disp(oid) for oid in orders])
    # Under SKIP LOCKED contention, at least 1 and at most 2 win in the same burst
    assert 1 <= results.count(True) <= 2, f"Expected 1-2 wins in burst, got {results}"
    await _assert_capacity_invariant(test_session_factory, rider_id)

    # Next sequential dispatch pass fills remaining capacity up to exactly 2, never 3
    for oid, won in zip(orders, results, strict=False):
        if not won:
            await _disp(oid)
    load, pending, cap = await _assert_capacity_invariant(test_session_factory, rider_id)
    assert (load, pending, cap) == (0, 2, 2)


@pytest.mark.asyncio
async def test_p5_rider_disconnect_with_pending_offer_and_offline_cleanup(
    client: AsyncClient,
    test_session_factory,
    db_session: AsyncSession,
    test_customer,
    test_restaurant,
):
    stale_ts = datetime.now(UTC) - timedelta(seconds=120)
    rider_id, _ = await _make_rider_at(
        client, db_session, "24.500000", "83.500000", capacity=1, ts=stale_ts
    )
    o1 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.500000", "83.500000"
    )

    # Seed pending offer while rider has stale timestamp
    db_session.add(
        Offer(
            id=str(uuid.uuid4()),
            order_id=o1,
            rider_id=rider_id,
            status=OfferStatus.PENDING,
            sequence_number=1,
            expires_at=datetime.now(UTC) + timedelta(seconds=30),
        )
    )
    await db_session.commit()

    async with test_session_factory() as s:
        marked = await LocationService(s).mark_offline_riders()
        assert marked >= 1
        rider = (await s.execute(select(Rider).where(Rider.id == rider_id))).scalar_one()
        assert rider.status == RiderStatus.OFFLINE

    await _assert_capacity_invariant(test_session_factory, rider_id)


@pytest.mark.asyncio
async def test_p5_delivery_releases_capacity_and_re_enables_rider(
    client: AsyncClient,
    test_session_factory,
    db_session: AsyncSession,
    test_customer,
    test_restaurant,
):
    rider_id, hdr = await _make_rider_at(client, db_session, "24.600000", "83.600000", capacity=1)
    o1 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.600000", "83.600000"
    )
    o2 = await _make_order_at(
        db_session, test_customer.id, test_restaurant.id, "24.600000", "83.600000"
    )

    async with test_session_factory() as s:
        assert await DispatchService(s).dispatch_order(o1) is True
        off1_id = (await s.execute(select(Offer.id).where(Offer.order_id == o1))).scalar_one()

    # Accept o1 -> rider assigned (load=1/1, BUSY), order stays READY until explicit PICKED_UP
    r_acc = await client.post(f"/api/riders/{rider_id}/offers/{off1_id}/accept", headers=hdr)
    assert r_acc.status_code == 200
    assert r_acc.json()["status"] == "READY"
    assert r_acc.json()["rider_id"] == rider_id
    async with test_session_factory() as s:
        assert await DispatchService(s).dispatch_order(o2) is False

    # Rider explicitly marks PICKED_UP, then DELIVERED
    assert (
        await client.post(f"/api/orders/{o1}/status", json={"status": "PICKED_UP"}, headers=hdr)
    ).status_code == 200
    r_del = await client.post(f"/api/orders/{o1}/status", json={"status": "DELIVERED"}, headers=hdr)
    assert r_del.status_code == 200

    async with test_session_factory() as s:
        rider = (await s.execute(select(Rider).where(Rider.id == rider_id))).scalar_one()
        assert rider.current_load == 0
        assert rider.status == RiderStatus.ONLINE
        assert await DispatchService(s).dispatch_order(o2) is True

    await _assert_capacity_invariant(test_session_factory, rider_id)
