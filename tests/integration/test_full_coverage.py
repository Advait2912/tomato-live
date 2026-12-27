"""Exercise order, dispatch and tracking flows across the API and database."""

import asyncio
import hashlib
import hmac
import json
import time
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token, decode_token, get_password_hash
from app.models.offer import Offer, OfferStatus
from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.models.tracking import OrderTracking
from app.models.user import User, UserRole
from app.services.dispatch_service import DispatchService
from app.services.tracking_service import TrackingService, _locks, _subscriptions
from app.workers.dispatch_worker import DispatchWorker


def _sign(body: bytes, secret: str = "whsec_aiopen_r2_test") -> str:
    ts = int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


async def _make_user_with_hdr(
    db: AsyncSession, role: UserRole, prefix: str, capacity: int = 2
) -> tuple[str, dict]:
    uid = str(uuid.uuid4())
    u = uuid.uuid4().hex[:8]
    digits = f"{uuid.uuid4().int % 10**8:08d}"
    user = User(
        id=uid,
        email=f"{prefix}_{u}@cov.test",
        phone=f"+9160{digits}",
        password_hash=get_password_hash("Pass1234!"),
        full_name=f"Cov {prefix}",
        role=role,
    )
    db.add(user)
    await db.flush()
    if role == UserRole.RIDER:
        db.add(Rider(id=uid, capacity=capacity, current_load=0, status=RiderStatus.ONLINE))
    await db.commit()
    hdr = {"Authorization": f"Bearer {create_access_token({'sub': uid, 'role': role.value})}"}
    return uid, hdr


@pytest.mark.asyncio
async def test_full_end_to_end_order_lifecycle(
    client: AsyncClient, test_session_factory, db_session: AsyncSession
):
    u = uuid.uuid4().hex[:8]
    digits = f"{uuid.uuid4().int % 10**8:08d}"

    # 1. Register + login + refresh customer
    r = await client.post(
        "/api/auth/register",
        json={
            "email": f"fcust_{u}@test.com",
            "phone": f"+9181{digits}",
            "password": "Password123!",
            "full_name": "Full Cust",
            "role": "customer",
        },
    )
    assert r.status_code == 201
    r_login = await client.post(
        "/api/auth/login", json={"email": f"fcust_{u}@test.com", "password": "Password123!"}
    )
    assert r_login.status_code == 200
    cust_tok = r_login.json()["access_token"]
    cust_id = decode_token(cust_tok).sub
    cust_hdr = {"Authorization": f"Bearer {cust_tok}"}
    r_ref = await client.post(
        "/api/auth/refresh", params={"refresh_token": r_login.json()["refresh_token"]}
    )
    assert r_ref.status_code == 200

    # 2. Register restaurant & rider
    r_rest = await client.post(
        "/api/auth/register",
        json={
            "email": f"frest_{u}@test.com",
            "phone": f"+9182{digits}",
            "password": "Password123!",
            "full_name": "Full Rest",
            "role": "restaurant",
        },
    )
    assert r_rest.status_code == 201
    rest_tok = r_rest.json()["access_token"]
    rest_id = decode_token(rest_tok).sub
    rest_hdr = {"Authorization": f"Bearer {rest_tok}"}

    r_rider = await client.post(
        "/api/auth/register",
        json={
            "email": f"frider_{u}@test.com",
            "phone": f"+9183{digits}",
            "password": "Password123!",
            "full_name": "Full Rider",
            "role": "rider",
        },
    )
    assert r_rider.status_code == 201
    rider_tok = r_rider.json()["access_token"]
    rider_id = decode_token(rider_tok).sub
    rider_hdr = {"Authorization": f"Bearer {rider_tok}"}

    # 3. Rider comes online via GPS at unique coordinates
    assert (
        await client.post(
            f"/api/riders/{rider_id}/location",
            json={
                "latitude": "23.100000",
                "longitude": "84.100000",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers=rider_hdr,
        )
    ).status_code == 204

    # 4. Customer places order + signed payment webhook transitions PLACED -> ACCEPTED
    r_ord = await client.post(
        "/api/orders",
        json={
            "restaurant_id": rest_id,
            "total": "275.00",
            "currency": "INR",
            "pickup_lat": "23.100000",
            "pickup_lng": "84.100000",
            "dropoff_lat": "23.110000",
            "dropoff_lng": "84.110000",
            "pickup_address": "Full Rest",
            "dropoff_address": "Full Home",
        },
        headers={**cust_hdr, "Idempotency-Key": f"full-{u}"},
    )
    assert r_ord.status_code == 201
    order_id = r_ord.json()["id"]

    wh_body = json.dumps(
        {
            "id": f"evt_full_{u}",
            "type": "payment.succeeded",
            "data": {"order_id": order_id, "amount": 275.0},
        }
    ).encode("utf-8")
    r_wh = await client.post(
        "/api/payments/webhook",
        content=wh_body,
        headers={"Content-Type": "application/json", "X-Signature": _sign(wh_body)},
    )
    assert r_wh.status_code == 200 and r_wh.json()["status"] == "processed"

    # 5. Subscribe SSE before status/accept/GPS updates
    async with test_session_factory() as s:
        q = await TrackingService(s).subscribe(order_id, cust_id)
        initial_evt = q.get_nowait()
        assert initial_evt["status"] == "ACCEPTED"

    # 6. Restaurant marks READY -> SSE receives status_update
    r_ready = await client.post(
        f"/api/orders/{order_id}/status", json={"status": "READY"}, headers=rest_hdr
    )
    assert r_ready.status_code == 200
    assert q.get_nowait()["status"] == "READY"

    # 7. Real dispatch worker assigns offer -> rider accepts (assigned, still READY) -> explicitly picks up
    worker = DispatchWorker()
    with patch("app.workers.dispatch_worker.async_session_maker", test_session_factory):
        await worker._process_ready_orders()

    offers = (await client.get(f"/api/riders/{rider_id}/offers", headers=rider_hdr)).json()[
        "offers"
    ]
    assert len(offers) == 1
    r_acc = await client.post(
        f"/api/riders/{rider_id}/offers/{offers[0]['offer_id']}/accept", headers=rider_hdr
    )
    assert r_acc.status_code == 200
    assert r_acc.json()["status"] == "READY"
    assert r_acc.json()["rider_id"] == rider_id
    assert q.get_nowait()["status"] == "READY"

    r_pick = await client.post(
        f"/api/orders/{order_id}/status", json={"status": "PICKED_UP"}, headers=rider_hdr
    )
    assert r_pick.status_code == 200 and r_pick.json()["status"] == "PICKED_UP"
    assert q.get_nowait()["status"] == "PICKED_UP"

    # 8. GPS update updates OrderTracking + pushes location_update with ETA to SSE subscriber
    assert (
        await client.post(
            f"/api/riders/{rider_id}/location",
            json={
                "latitude": "23.105000",
                "longitude": "84.105000",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers=rider_hdr,
        )
    ).status_code == 204
    loc_evt = q.get_nowait()
    assert loc_evt["event_type"] == "location_update"
    assert loc_evt["eta_seconds"] is not None

    async with test_session_factory() as s:
        tr = (
            await s.execute(select(OrderTracking).where(OrderTracking.order_id == order_id))
        ).scalar_one()
        assert tr.eta_seconds is not None

    # 9. AI support endpoints return real order-backed answers
    for question in ("Where is my order?", "Why is my order late?", "When will my order arrive?"):
        r_ai = await client.post(
            "/api/support/ask", json={"question": question, "order_id": order_id}, headers=cust_hdr
        )
        assert r_ai.status_code == 200 and len(r_ai.json()["answer"]) > 0

    # 10. Deliver order -> SSE receives DELIVERED & rider load released
    r_del = await client.post(
        f"/api/orders/{order_id}/status", json={"status": "DELIVERED"}, headers=rider_hdr
    )
    assert r_del.status_code == 200
    assert q.get_nowait()["status"] == "DELIVERED"

    async with test_session_factory() as s:
        rider_row = (await s.execute(select(Rider).where(Rider.id == rider_id))).scalar_one()
        assert rider_row.current_load == 0
        assert rider_row.status == RiderStatus.ONLINE
        await TrackingService(s).unsubscribe(order_id, q)

    assert order_id not in _subscriptions
    assert order_id not in _locks


@pytest.mark.asyncio
async def test_sse_endpoint_authorization_and_ai_support_guards(
    client: AsyncClient, db_session: AsyncSession
):
    cust1_id, cust1_hdr = await _make_user_with_hdr(db_session, UserRole.CUSTOMER, "ssec1")
    _, cust2_hdr = await _make_user_with_hdr(db_session, UserRole.CUSTOMER, "ssec2")
    rest1_id, rest1_hdr = await _make_user_with_hdr(db_session, UserRole.RESTAURANT, "sser1")
    _, rest2_hdr = await _make_user_with_hdr(db_session, UserRole.RESTAURANT, "sser2")
    rider1_id, rider1_hdr = await _make_user_with_hdr(db_session, UserRole.RIDER, "sserd1")
    _, rider2_hdr = await _make_user_with_hdr(db_session, UserRole.RIDER, "sserd2")

    order = Order(
        id=str(uuid.uuid4()),
        customer_id=cust1_id,
        restaurant_id=rest1_id,
        rider_id=rider1_id,
        status=OrderStatus.PICKED_UP,
        total=Decimal("100.00"),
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
    order_id = order.id

    # SSE endpoint rejects unauthenticated & unrelated actors
    assert (await client.get(f"/api/orders/{order_id}/track")).status_code == 401
    assert (await client.get(f"/api/orders/{order_id}/track", headers=cust2_hdr)).status_code == 403
    assert (await client.get(f"/api/orders/{order_id}/track", headers=rest2_hdr)).status_code == 403
    assert (
        await client.get(f"/api/orders/{order_id}/track", headers=rider2_hdr)
    ).status_code == 403
    assert (
        await client.get(f"/api/orders/{uuid.uuid4()}/track", headers=cust1_hdr)
    ).status_code == 404

    # AI support guards
    assert (
        await client.post(
            "/api/support/ask",
            json={"question": "Where is my order?", "order_id": order_id},
            headers=cust2_hdr,
        )
    ).status_code == 403
    assert (
        await client.post(
            "/api/support/ask",
            json={"question": "Where is my order?", "order_id": str(uuid.uuid4())},
            headers=cust1_hdr,
        )
    ).status_code == 404
    r_no_id = await client.post(
        "/api/support/ask", json={"question": "Where is my order?"}, headers=cust1_hdr
    )
    assert r_no_id.status_code == 200 and "order ID" in r_no_id.json()["answer"]

    # Rider location endpoint rejects spoofing another rider
    assert (
        await client.post(
            f"/api/riders/{rider1_id}/location",
            json={
                "latitude": "26.850000",
                "longitude": "80.950000",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers=rider2_hdr,
        )
    ).status_code == 403

    # Order status rejects unrelated customer/restaurant/rider
    assert (
        await client.post(
            f"/api/orders/{order_id}/status", json={"status": "DELIVERED"}, headers=cust2_hdr
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/orders/{order_id}/status", json={"status": "DELIVERED"}, headers=rest2_hdr
        )
    ).status_code == 403
    assert (
        await client.post(
            f"/api/orders/{order_id}/status", json={"status": "DELIVERED"}, headers=rider2_hdr
        )
    ).status_code == 403


@pytest.mark.asyncio
async def test_cancel_picked_up_order_releases_rider_capacity(
    client: AsyncClient, test_session_factory, db_session: AsyncSession
):
    cust_id, cust_hdr = await _make_user_with_hdr(db_session, UserRole.CUSTOMER, "cncc")
    rest_id, _ = await _make_user_with_hdr(db_session, UserRole.RESTAURANT, "cncr")
    rider_id, _ = await _make_user_with_hdr(db_session, UserRole.RIDER, "cncrd", capacity=1)

    order = Order(
        id=str(uuid.uuid4()),
        customer_id=cust_id,
        restaurant_id=rest_id,
        rider_id=rider_id,
        status=OrderStatus.PICKED_UP,
        total=Decimal("90.00"),
        currency="INR",
        pickup_lat=Decimal("26.850000"),
        pickup_lng=Decimal("80.950000"),
        dropoff_lat=Decimal("26.860000"),
        dropoff_lng=Decimal("80.960000"),
        pickup_address="P",
        dropoff_address="D",
        idempotency_key=str(uuid.uuid4()),
    )
    rider = (await db_session.execute(select(Rider).where(Rider.id == rider_id))).scalar_one()
    rider.current_load = 1
    rider.status = RiderStatus.BUSY
    db_session.add(order)
    await db_session.commit()

    resp = await client.post(
        f"/api/orders/{order.id}/status", json={"status": "CANCELLED"}, headers=cust_hdr
    )
    assert resp.status_code == 200 and resp.json()["status"] == "CANCELLED"

    async with test_session_factory() as s:
        r_row = (await s.execute(select(Rider).where(Rider.id == rider_id))).scalar_one()
        assert r_row.current_load == 0
        assert r_row.status == RiderStatus.ONLINE


@pytest.mark.asyncio
async def test_stress_10x_duplicate_orders_and_8x_dispatch_and_10x_wrong_riders_and_20x_gps(
    make_isolated_client, test_session_factory, db_session: AsyncSession
):
    cust_id, cust_hdr = await _make_user_with_hdr(db_session, UserRole.CUSTOMER, "strc")
    rest_id, _ = await _make_user_with_hdr(db_session, UserRole.RESTAURANT, "strr")
    riders = [
        await _make_user_with_hdr(db_session, UserRole.RIDER, f"strrd{i}", capacity=2)
        for i in range(10)
    ]

    # 1. 10x concurrent duplicate orders with same key & payload -> all 201, exact same order ID, 1 DB row
    idem_key = f"stress-{uuid.uuid4().hex[:12]}"
    payload = {
        "restaurant_id": rest_id,
        "total": "100.00",
        "currency": "INR",
        "pickup_lat": "22.100000",
        "pickup_lng": "85.100000",
        "dropoff_lat": "22.110000",
        "dropoff_lng": "85.110000",
        "pickup_address": "P",
        "dropoff_address": "D",
    }

    async def _post_ord():
        async with make_isolated_client() as ac:
            return await ac.post(
                "/api/orders", json=payload, headers={**cust_hdr, "Idempotency-Key": idem_key}
            )

    ord_resps = await asyncio.gather(*[_post_ord() for _ in range(10)])
    assert all(r.status_code == 201 for r in ord_resps)
    assert len({r.json()["id"] for r in ord_resps}) == 1
    async with test_session_factory() as s:
        assert (
            await s.execute(
                select(func.count(Order.id)).where(
                    Order.customer_id == cust_id, Order.idempotency_key == idem_key
                )
            )
        ).scalar() == 1

    # 2. 10 riders try to accept the SAME offer belonging to riders[0] -> 1x200, 9x404
    order = Order(
        id=str(uuid.uuid4()),
        customer_id=cust_id,
        restaurant_id=rest_id,
        status=OrderStatus.READY,
        total=Decimal("100.00"),
        currency="INR",
        pickup_lat=Decimal("22.100000"),
        pickup_lng=Decimal("85.100000"),
        dropoff_lat=Decimal("22.110000"),
        dropoff_lng=Decimal("85.110000"),
        pickup_address="P",
        dropoff_address="D",
        idempotency_key=str(uuid.uuid4()),
    )
    offer_id = str(uuid.uuid4())
    db_session.add(order)
    await db_session.flush()
    db_session.add(
        Offer(
            id=offer_id,
            order_id=order.id,
            rider_id=riders[0][0],
            status=OfferStatus.PENDING,
            sequence_number=1,
            expires_at=datetime.now(UTC) + timedelta(seconds=30),
        )
    )
    await db_session.commit()

    async def _try_acc(rid, hdr):
        async with make_isolated_client() as ac:
            return (
                await ac.post(f"/api/riders/{rid}/offers/{offer_id}/accept", headers=hdr)
            ).status_code

    codes = await asyncio.gather(*[_try_acc(rid, hdr) for rid, hdr in riders])
    assert codes.count(200) == 1 and codes.count(404) == 9

    # 3. 8 concurrent dispatch workers on one READY order -> 1 winner, 1 offer row
    async with make_isolated_client() as ac:
        await ac.post(
            f"/api/riders/{riders[1][0]}/location",
            json={
                "latitude": "22.200000",
                "longitude": "85.200000",
                "timestamp": datetime.now(UTC).isoformat(),
            },
            headers=riders[1][1],
        )
    d_order = Order(
        id=str(uuid.uuid4()),
        customer_id=cust_id,
        restaurant_id=rest_id,
        status=OrderStatus.READY,
        total=Decimal("100.00"),
        currency="INR",
        pickup_lat=Decimal("22.200000"),
        pickup_lng=Decimal("85.200000"),
        dropoff_lat=Decimal("22.210000"),
        dropoff_lng=Decimal("85.210000"),
        pickup_address="P",
        dropoff_address="D",
        idempotency_key=str(uuid.uuid4()),
    )
    db_session.add(d_order)
    await db_session.commit()
    d_order_id = d_order.id

    async def _disp():
        async with test_session_factory() as s:
            return await DispatchService(s).dispatch_order(d_order_id)

    outcomes = await asyncio.gather(*[_disp() for _ in range(8)])
    assert outcomes.count(True) == 1
    async with test_session_factory() as s:
        assert (
            await s.execute(select(func.count(Offer.id)).where(Offer.order_id == d_order_id))
        ).scalar() == 1

    # 4. 20 simultaneous GPS pings -> all 204
    async def _ping(i):
        async with make_isolated_client() as ac:
            return (
                await ac.post(
                    f"/api/riders/{riders[2][0]}/location",
                    json={
                        "latitude": f"{22.3 + i * 0.0001:.6f}",
                        "longitude": f"{85.3 + i * 0.0001:.6f}",
                        "timestamp": datetime.now(UTC).isoformat(),
                    },
                    headers=riders[2][1],
                )
            ).status_code

    gps_codes = await asyncio.gather(*[_ping(i) for i in range(20)])
    assert gps_codes == [204] * 20


@pytest.mark.asyncio
async def test_eval_actors_disabled_returns_403(client: AsyncClient):
    import app.api.evaluation as eval_mod

    original = eval_mod.settings.EVAL_ENABLED
    eval_mod.settings.EVAL_ENABLED = False
    try:
        resp = await client.post(
            "/api/eval/actors",
            json={"riders": 1, "restaurants": 1, "customers": 1, "lat": 26.85, "lng": 80.95},
        )
        assert resp.status_code == 403
    finally:
        eval_mod.settings.EVAL_ENABLED = original
