#!/usr/bin/env python3
"""
Simulator for Tomato Live - drives eval actors, orders, concurrent GPS updates,
rider disconnect/reconnect, offer acceptance, expiry/retry, and SSE tracking.
"""
import argparse
import asyncio
import hashlib
import hmac
import json
import os
import random
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import httpx
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.security import create_access_token, get_password_hash
from app.models.order import Order, OrderStatus
from app.models.rider import Rider, RiderStatus
from app.models.user import User, UserRole

BASE_LAT = 26.85
BASE_LNG = 80.95


def random_location(base_lat: float = BASE_LAT, base_lng: float = BASE_LNG) -> tuple[Decimal, Decimal]:
    lat_offset = random.uniform(-0.02, 0.02)
    lng_offset = random.uniform(-0.02, 0.02)
    return (
        Decimal(f"{base_lat + lat_offset:.6f}"),
        Decimal(f"{base_lng + lng_offset:.6f}"),
    )


def _assert_safe_db_url(db_url: str) -> None:
    db_name = make_url(db_url).database or ""
    if db_name == "tomato_live" and os.getenv("SIM_ALLOW_DEV_DB") != "1":
        raise RuntimeError(
            "Refusing direct DB writes to development database 'tomato_live'. "
            "Pass a dedicated *_test database via SIM_DATABASE_URL or use --use-eval-api."
        )


async def create_actors_via_api(
    client: httpx.AsyncClient,
    num_riders: int,
    num_restaurants: int,
    num_customers: int,
    rider_capacity: int = 2,
) -> tuple[list[dict], list[dict], list[dict]]:
    resp = await client.post(
        "/api/eval/actors",
        json={
            "riders": num_riders,
            "restaurants": num_restaurants,
            "customers": num_customers,
            "near": {"lat": BASE_LAT, "lng": BASE_LNG},
            "rider_capacity": rider_capacity,
        },
    )
    resp.raise_for_status()
    data = resp.json()

    riders = []
    for r in data["riders"]:
        lat, lng = random_location()
        riders.append(
            {
                "id": r["id"],
                "token": r["token"],
                "headers": {"Authorization": f"Bearer {r['token']}"},
                "capacity": r["capacity"],
                "lat": lat,
                "lng": lng,
                "connected": True,
            }
        )

    restaurants = [
        {"id": r["id"], "token": r["token"], "headers": {"Authorization": f"Bearer {r['token']}"}}
        for r in data["restaurants"]
    ]
    customers = [
        {"id": c["id"], "token": c["token"], "headers": {"Authorization": f"Bearer {c['token']}"}}
        for c in data["customers"]
    ]
    return riders, restaurants, customers


async def create_actors_direct_db(
    db_url: str,
    num_riders: int,
    num_restaurants: int,
    num_customers: int,
    rider_capacity: int = 2,
) -> tuple[list[dict], list[dict], list[dict]]:
    _assert_safe_db_url(db_url)
    engine = create_async_engine(db_url)
    sf = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    riders, restaurants, customers = [], [], []
    pw_hash = get_password_hash("sim1234")
    async with sf() as db:
        for i in range(num_riders):
            uid = str(uuid.uuid4())
            db.add(
                User(
                    id=uid,
                    email=f"sim_rider_{i}_{uuid.uuid4().hex[:8]}@sim.test",
                    phone=f"+9190{uuid.uuid4().int % 10**8:08d}",
                    password_hash=pw_hash,
                    full_name=f"Sim Rider {i}",
                    role=UserRole.RIDER,
                )
            )
            await db.flush()
            db.add(
                Rider(
                    id=uid,
                    capacity=rider_capacity,
                    current_load=0,
                    status=RiderStatus.ONLINE,
                )
            )
            token = create_access_token({"sub": uid, "role": "rider"})
            lat, lng = random_location()
            riders.append(
                {
                    "id": uid,
                    "token": token,
                    "headers": {"Authorization": f"Bearer {token}"},
                    "capacity": rider_capacity,
                    "lat": lat,
                    "lng": lng,
                    "connected": True,
                }
            )

        for i in range(num_restaurants):
            uid = str(uuid.uuid4())
            db.add(
                User(
                    id=uid,
                    email=f"sim_rest_{i}_{uuid.uuid4().hex[:8]}@sim.test",
                    phone=f"+9191{uuid.uuid4().int % 10**8:08d}",
                    password_hash=pw_hash,
                    full_name=f"Sim Restaurant {i}",
                    role=UserRole.RESTAURANT,
                )
            )
            token = create_access_token({"sub": uid, "role": "restaurant"})
            restaurants.append({"id": uid, "token": token, "headers": {"Authorization": f"Bearer {token}"}})

        for i in range(num_customers):
            uid = str(uuid.uuid4())
            db.add(
                User(
                    id=uid,
                    email=f"sim_cust_{i}_{uuid.uuid4().hex[:8]}@sim.test",
                    phone=f"+9192{uuid.uuid4().int % 10**8:08d}",
                    password_hash=pw_hash,
                    full_name=f"Sim Customer {i}",
                    role=UserRole.CUSTOMER,
                )
            )
            token = create_access_token({"sub": uid, "role": "customer"})
            customers.append({"id": uid, "token": token, "headers": {"Authorization": f"Bearer {token}"}})

        await db.commit()
    await engine.dispose()
    return riders, restaurants, customers


def _sign_webhook(raw_body: bytes, secret: str) -> str:
    ts = int(time.time())
    sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw_body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


async def create_orders_via_api(
    client: httpx.AsyncClient,
    customers: list[dict],
    restaurants: list[dict],
    count: int,
    concurrency: int = 20,
    webhook_secret: str | None = None,
) -> list[dict]:
    secret = webhook_secret or os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
    sem = asyncio.Semaphore(concurrency)
    created: list[dict] = []

    async def _one(idx: int) -> dict | None:
        customer = random.choice(customers)
        restaurant = random.choice(restaurants)
        p_lat, p_lng = random_location()
        d_lat, d_lng = random_location()
        total_amount = round(random.uniform(50, 500), 2)
        idem_key = f"sim-{uuid.uuid4().hex}"
        async with sem:
            r = await client.post(
                "/api/orders",
                json={
                    "restaurant_id": restaurant["id"],
                    "total": f"{total_amount:.2f}",
                    "currency": "INR",
                    "pickup_lat": str(p_lat),
                    "pickup_lng": str(p_lng),
                    "dropoff_lat": str(d_lat),
                    "dropoff_lng": str(d_lng),
                    "pickup_address": f"Pickup {idx}",
                    "dropoff_address": f"Dropoff {idx}",
                },
                headers={**customer["headers"], "Idempotency-Key": idem_key},
            )
            if r.status_code != 201:
                return None
            order = r.json()
            # Pay via signed mock payment webhook before restaurant READY transition
            wh_body = json.dumps(
                {
                    "id": f"sim_evt_{uuid.uuid4().hex}",
                    "type": "payment.succeeded",
                    "data": {"order_id": order["id"], "amount": total_amount},
                }
            ).encode("utf-8")
            wr = await client.post(
                "/api/payments/webhook",
                content=wh_body,
                headers={"Content-Type": "application/json", "X-Signature": _sign_webhook(wh_body, secret)},
            )
            if wr.status_code != 200:
                return None
            sr = await client.post(
                f"/api/orders/{order['id']}/status",
                json={"status": "READY"},
                headers=restaurant["headers"],
            )
            if sr.status_code != 200:
                return None
            order = sr.json()
            return {"order": order, "customer": customer, "restaurant": restaurant}

    results = await asyncio.gather(*[_one(i) for i in range(count)])
    for item in results:
        if item is not None:
            created.append(item)
    return created


async def send_gps_tick(
    client: httpx.AsyncClient,
    riders: list[dict],
    concurrency: int = 25,
    disconnect_rate: float = 0.05,
) -> tuple[int, int]:
    sem = asyncio.Semaphore(concurrency)
    sent = 0
    skipped = 0

    async def _ping(rider: dict) -> bool:
        if not rider["connected"]:
            if random.random() < 0.3:
                rider["connected"] = True
            else:
                return False
        elif random.random() < disconnect_rate:
            rider["connected"] = False
            return False

        rider["lat"] = rider["lat"] + Decimal(f"{random.uniform(-0.001, 0.001):.6f}")
        rider["lng"] = rider["lng"] + Decimal(f"{random.uniform(-0.001, 0.001):.6f}")
        async with sem:
            r = await client.post(
                f"/api/riders/{rider['id']}/location",
                json={
                    "latitude": str(rider["lat"]),
                    "longitude": str(rider["lng"]),
                    "accuracy": 10.0,
                    "heading": random.uniform(0, 360),
                    "speed": random.uniform(0, 10),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                },
                headers=rider["headers"],
            )
            return r.status_code == 204

    outcomes = await asyncio.gather(*[_ping(r) for r in riders])
    for ok in outcomes:
        if ok:
            sent += 1
        else:
            skipped += 1
    return sent, skipped


async def poll_and_accept_offers(
    client: httpx.AsyncClient,
    riders: list[dict],
    concurrency: int = 20,
    accept_rate: float = 0.85,
) -> tuple[int, int]:
    sem = asyncio.Semaphore(concurrency)
    accepted = 0
    rejected = 0

    async def _check(rider: dict) -> tuple[int, int]:
        if not rider["connected"]:
            return 0, 0
        async with sem:
            resp = await client.get(f"/api/riders/{rider['id']}/offers", headers=rider["headers"])
            if resp.status_code != 200:
                return 0, 0
            offers = resp.json().get("offers", [])
            loc_acc = 0
            loc_rej = 0
            for off in offers:
                if random.random() <= accept_rate:
                    ar = await client.post(
                        f"/api/riders/{rider['id']}/offers/{off['offer_id']}/accept",
                        headers=rider["headers"],
                    )
                    if ar.status_code == 200:
                        loc_acc += 1
                        # Explicitly transition READY -> PICKED_UP after assignment
                        pr = await client.post(
                            f"/api/orders/{off['order_id']}/status",
                            json={"status": "PICKED_UP"},
                            headers=rider["headers"],
                        )
                        if pr.status_code == 200:
                            rider.setdefault("in_flight_orders", []).append(off["order_id"])
                    else:
                        loc_rej += 1
            return loc_acc, loc_rej

    results = await asyncio.gather(*[_check(r) for r in riders])
    for a, r in results:
        accepted += a
        rejected += r
    return accepted, rejected


async def complete_deliveries(
    client: httpx.AsyncClient,
    riders: list[dict],
    concurrency: int = 20,
) -> tuple[int, int]:
    """Transition in-flight PICKED_UP orders to DELIVERED so riders release capacity."""
    sem = asyncio.Semaphore(concurrency)
    delivered = 0
    failed = 0

    async def _deliver_one(rider: dict, order_id: str) -> bool:
        async with sem:
            dr = await client.post(
                f"/api/orders/{order_id}/status",
                json={"status": "DELIVERED"},
                headers=rider["headers"],
            )
            return dr.status_code == 200

    tasks = []
    pairs = []
    for rider in riders:
        in_flight = rider.get("in_flight_orders", [])
        if not in_flight:
            continue
        for oid in list(in_flight):
            tasks.append(_deliver_one(rider, oid))
            pairs.append((rider, oid))

    if not tasks:
        return 0, 0

    outcomes = await asyncio.gather(*tasks)
    for (rider, oid), ok in zip(pairs, outcomes):
        if ok:
            delivered += 1
            rider["in_flight_orders"].remove(oid)
        else:
            failed += 1
    return delivered, failed


async def check_sse_tracking_once(client: httpx.AsyncClient, order_item: dict) -> bool:
    order_id = order_item["order"]["id"]
    headers = order_item["customer"]["headers"]
    try:
        async with client.stream("GET", f"/api/orders/{order_id}/track", headers=headers, timeout=5.0) as resp:
            if resp.status_code != 200:
                return False
            async for line in resp.aiter_lines():
                if line.startswith("data:"):
                    return True
    except Exception:
        return False
    return False


async def run_simulation(
    base_url: str,
    num_riders: int,
    num_restaurants: int,
    num_customers: int,
    num_orders: int,
    duration_seconds: int,
    concurrency: int,
    use_eval_api: bool,
    db_url: str | None,
) -> dict:
    async with httpx.AsyncClient(base_url=base_url, timeout=15.0) as client:
        if use_eval_api:
            riders, restaurants, customers = await create_actors_via_api(
                client, num_riders, num_restaurants, num_customers
            )
        else:
            if not db_url:
                raise RuntimeError("db_url is required when use_eval_api=False")
            riders, restaurants, customers = await create_actors_direct_db(
                db_url, num_riders, num_restaurants, num_customers
            )

        orders = await create_orders_via_api(client, customers, restaurants, num_orders, concurrency=concurrency)
        total_sent = 0
        total_skipped = 0
        total_accepted = 0
        total_rejected = 0
        total_delivered = 0
        total_delivery_failed = 0

        ticks = max(1, duration_seconds // 5)
        for _ in range(ticks):
            sent, skipped = await send_gps_tick(client, riders, concurrency=concurrency)
            acc, rej = await poll_and_accept_offers(client, riders, concurrency=concurrency)
            deliv, deliv_fail = await complete_deliveries(client, riders, concurrency=concurrency)
            total_sent += sent
            total_skipped += skipped
            total_accepted += acc
            total_rejected += rej
            total_delivered += deliv
            total_delivery_failed += deliv_fail
            if ticks > 1:
                await asyncio.sleep(5)

        sse_ok = False
        if orders:
            sse_ok = await check_sse_tracking_once(client, orders[0])

    return {
        "riders": len(riders),
        "restaurants": len(restaurants),
        "customers": len(customers),
        "orders_created": len(orders),
        "gps_sent": total_sent,
        "gps_skipped_disconnected": total_skipped,
        "offers_accepted": total_accepted,
        "offers_failed": total_rejected,
        "orders_delivered": total_delivered,
        "delivery_failed": total_delivery_failed,
        "sse_check_ok": sse_ok,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Tomato Live load/smoke simulator")
    parser.add_argument("--base-url", default=os.getenv("SIM_BASE_URL", "http://localhost:8000"))
    parser.add_argument("--db-url", default=os.getenv("SIM_DATABASE_URL"))
    parser.add_argument("--direct-db", action="store_true", help="Create actors directly in SIM_DATABASE_URL")
    parser.add_argument("--riders", type=int, default=100)
    parser.add_argument("--restaurants", type=int, default=10)
    parser.add_argument("--customers", type=int, default=50)
    parser.add_argument("--orders", type=int, default=200)
    parser.add_argument("--duration", type=int, default=60)
    parser.add_argument("--concurrency", type=int, default=20)
    parser.add_argument("--smoke", action="store_true", help="Run small smoke profile (3 riders, 2 orders, 5s)")
    args = parser.parse_args()

    if args.smoke:
        args.riders, args.restaurants, args.customers, args.orders, args.duration = 3, 1, 2, 2, 5

    summary = asyncio.run(
        run_simulation(
            base_url=args.base_url,
            num_riders=args.riders,
            num_restaurants=args.restaurants,
            num_customers=args.customers,
            num_orders=args.orders,
            duration_seconds=args.duration,
            concurrency=args.concurrency,
            use_eval_api=not args.direct_db,
            db_url=args.db_url,
        )
    )
    print(summary)


if __name__ == "__main__":
    main()
