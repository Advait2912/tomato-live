"""Reproducible HTTP stress & evaluator benchmark script.

Runs against any live or local Tomato Live instance with EVAL_ENABLED=true:
  1. 10x concurrent duplicate order creation (same Idempotency-Key & payload).
  2. 10x concurrent duplicate signed payment webhooks (same event ID).
  3. 100 riders (capacity=2) + 300 full orders:
     PLACED -> signed webhook -> READY -> dispatch -> accept -> PICKED_UP -> DELIVERED.

Usage (run only against an authorized test or staging instance):
  BASE_URL=https://your-test-instance.example.com python scripts/aws_stress.py
  BASE_URL=http://127.0.0.1:8000 python scripts/aws_stress.py
"""

import asyncio
import hashlib
import hmac
import json
import os
import random
import time
import uuid
from datetime import UTC, datetime

import httpx

BASE_URL = os.getenv("BASE_URL", "http://127.0.0.1:8000")
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "whsec_aiopen_r2_test")
BASE_LAT, BASE_LNG = 26.85, 80.95


def sign_webhook(body: bytes) -> str:
    ts = int(time.time())
    sig = hmac.new(WEBHOOK_SECRET.encode(), f"{ts}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def pctl(vals: list[float], p: float) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    return round(s[min(len(s) - 1, int(round((p / 100.0) * (len(s) - 1))))], 1)


async def main() -> None:
    http_429 = 0
    http_5xx = 0
    latencies: dict[str, list[float]] = {
        "order_create": [],
        "webhook": [],
        "gps": [],
        "offers": [],
        "accept": [],
        "status": [],
    }

    async def on_resp(resp: httpx.Response) -> None:
        nonlocal http_429, http_5xx
        if resp.status_code == 429:
            http_429 += 1
        elif resp.status_code >= 500:
            http_5xx += 1

    limits = httpx.Limits(max_connections=40, max_keepalive_connections=20)
    async with httpx.AsyncClient(
        base_url=BASE_URL, timeout=30.0, limits=limits, event_hooks={"response": [on_resp]}
    ) as ac:
        t_start = time.perf_counter()

        # --- Stress 1: 10x concurrent duplicate orders ---
        r = await ac.post(
            "/api/eval/actors",
            json={
                "riders": 1,
                "restaurants": 1,
                "customers": 1,
                "near": {"lat": BASE_LAT, "lng": BASE_LNG},
                "rider_capacity": 1,
            },
        )
        assert r.status_code == 200, r.text
        a1 = r.json()
        ch = {"Authorization": f"Bearer {a1['customers'][0]['token']}"}
        dup_key = f"dup-{uuid.uuid4().hex[:12]}"
        dup_payload = {
            "restaurant_id": a1["restaurants"][0]["id"],
            "total": "150.00",
            "currency": "INR",
            "pickup_lat": f"{BASE_LAT:.6f}",
            "pickup_lng": f"{BASE_LNG:.6f}",
            "dropoff_lat": f"{BASE_LAT + 0.01:.6f}",
            "dropoff_lng": f"{BASE_LNG + 0.01:.6f}",
            "pickup_address": "Dup R",
            "dropoff_address": "Dup C",
        }
        dup_resps = await asyncio.gather(
            *[
                ac.post("/api/orders", json=dup_payload, headers={**ch, "Idempotency-Key": dup_key})
                for _ in range(10)
            ]
        )
        dup_ids = {x.json()["id"] for x in dup_resps if x.status_code == 201}
        dup_ok = all(x.status_code == 201 for x in dup_resps) and len(dup_ids) == 1
        dup_order_id = next(iter(dup_ids))

        # --- Stress 2: 10x concurrent duplicate webhooks ---
        wh_body = json.dumps(
            {
                "id": f"evt_dup_{uuid.uuid4().hex}",
                "type": "payment.succeeded",
                "data": {"order_id": dup_order_id, "amount": 150.0},
            }
        ).encode("utf-8")
        wh_hdr = {"Content-Type": "application/json", "X-Signature": sign_webhook(wh_body)}
        wh_resps = await asyncio.gather(
            *[ac.post("/api/payments/webhook", content=wh_body, headers=wh_hdr) for _ in range(10)]
        )
        wh_statuses = sorted(x.json()["status"] for x in wh_resps if x.status_code == 200)
        wh_ok = wh_statuses.count("processed") == 1 and wh_statuses.count("duplicate") == 9

        # --- Stress 3: 100 riders (cap=2) + 300 full-lifecycle orders ---
        r_eval = await ac.post(
            "/api/eval/actors",
            json={
                "riders": 100,
                "restaurants": 10,
                "customers": 50,
                "near": {"lat": BASE_LAT, "lng": BASE_LNG},
                "rider_capacity": 2,
            },
        )
        assert r_eval.status_code == 200, r_eval.text
        eval_data = r_eval.json()
        riders = [
            {
                **x,
                "headers": {"Authorization": f"Bearer {x['token']}"},
                "lat": BASE_LAT + random.uniform(-0.02, 0.02),
                "lng": BASE_LNG + random.uniform(-0.02, 0.02),
            }
            for x in eval_data["riders"]
        ]
        rests = [
            {**x, "headers": {"Authorization": f"Bearer {x['token']}"}}
            for x in eval_data["restaurants"]
        ]
        custs = [
            {**x, "headers": {"Authorization": f"Bearer {x['token']}"}}
            for x in eval_data["customers"]
        ]

        sem = asyncio.Semaphore(20)

        async def send_gps_all() -> int:
            async def _one(rd: dict) -> bool:
                rd["lat"] += random.uniform(-0.001, 0.001)
                rd["lng"] += random.uniform(-0.001, 0.001)
                async with sem:
                    t0 = time.perf_counter()
                    resp = await ac.post(
                        f"/api/riders/{rd['id']}/location",
                        json={
                            "latitude": f"{rd['lat']:.6f}",
                            "longitude": f"{rd['lng']:.6f}",
                            "timestamp": datetime.now(UTC).isoformat(),
                        },
                        headers=rd["headers"],
                    )
                    latencies["gps"].append((time.perf_counter() - t0) * 1000)
                    return resp.status_code == 204

            return sum(await asyncio.gather(*[_one(rd) for rd in riders]))

        gps_ok = await send_gps_all()

        async def create_paid_ready_order(i: int):
            c = random.choice(custs)
            rs = random.choice(rests)
            amt = round(random.uniform(80, 400), 2)
            plat = BASE_LAT + random.uniform(-0.02, 0.02)
            plng = BASE_LNG + random.uniform(-0.02, 0.02)
            async with sem:
                t0 = time.perf_counter()
                ro = await ac.post(
                    "/api/orders",
                    json={
                        "restaurant_id": rs["id"],
                        "total": f"{amt:.2f}",
                        "currency": "INR",
                        "pickup_lat": f"{plat:.6f}",
                        "pickup_lng": f"{plng:.6f}",
                        "dropoff_lat": f"{plat + 0.01:.6f}",
                        "dropoff_lng": f"{plng + 0.01:.6f}",
                        "pickup_address": f"P{i}",
                        "dropoff_address": f"D{i}",
                    },
                    headers={**c["headers"], "Idempotency-Key": f"stress300-{uuid.uuid4().hex}"},
                )
                latencies["order_create"].append((time.perf_counter() - t0) * 1000)
                if ro.status_code != 201:
                    return None
                oid = ro.json()["id"]
                wb = json.dumps(
                    {
                        "id": f"stress300_evt_{uuid.uuid4().hex}",
                        "type": "payment.succeeded",
                        "data": {"order_id": oid, "amount": amt},
                    }
                ).encode()
                t0 = time.perf_counter()
                rw = await ac.post(
                    "/api/payments/webhook",
                    content=wb,
                    headers={"Content-Type": "application/json", "X-Signature": sign_webhook(wb)},
                )
                latencies["webhook"].append((time.perf_counter() - t0) * 1000)
                if rw.status_code != 200:
                    return None
                t0 = time.perf_counter()
                rr = await ac.post(
                    f"/api/orders/{oid}/status", json={"status": "READY"}, headers=rs["headers"]
                )
                latencies["status"].append((time.perf_counter() - t0) * 1000)
                return oid if rr.status_code == 200 else None

        created_ids = [
            x for x in await asyncio.gather(*[create_paid_ready_order(i) for i in range(300)]) if x
        ]
        assigned_orders: set[str] = set()
        dup_assignments = 0
        delivered_count = 0
        accepted_count = 0

        deadline = time.perf_counter() + 120.0
        while delivered_count < len(created_ids) and time.perf_counter() < deadline:
            await asyncio.sleep(1.5)
            gps_ok += await send_gps_all()

            async def poll_accept_deliver(rd: dict) -> None:
                nonlocal dup_assignments, accepted_count, delivered_count
                async with sem:
                    t0 = time.perf_counter()
                    ro = await ac.get(f"/api/riders/{rd['id']}/offers", headers=rd["headers"])
                    latencies["offers"].append((time.perf_counter() - t0) * 1000)
                    if ro.status_code != 200:
                        return
                    for off in ro.json().get("offers", []):
                        oid = off["order_id"]
                        t0 = time.perf_counter()
                        ra = await ac.post(
                            f"/api/riders/{rd['id']}/offers/{off['offer_id']}/accept",
                            headers=rd["headers"],
                        )
                        latencies["accept"].append((time.perf_counter() - t0) * 1000)
                        if ra.status_code == 200:
                            if oid in assigned_orders:
                                dup_assignments += 1
                            assigned_orders.add(oid)
                            accepted_count += 1
                            t0 = time.perf_counter()
                            rp = await ac.post(
                                f"/api/orders/{oid}/status",
                                json={"status": "PICKED_UP"},
                                headers=rd["headers"],
                            )
                            latencies["status"].append((time.perf_counter() - t0) * 1000)
                            if rp.status_code == 200:
                                t0 = time.perf_counter()
                                rd_resp = await ac.post(
                                    f"/api/orders/{oid}/status",
                                    json={"status": "DELIVERED"},
                                    headers=rd["headers"],
                                )
                                latencies["status"].append((time.perf_counter() - t0) * 1000)
                                if rd_resp.status_code == 200:
                                    delivered_count += 1

            await asyncio.gather(*[poll_accept_deliver(rd) for rd in riders])

        total_s = round(time.perf_counter() - t_start, 2)
        summary = {
            "target": BASE_URL,
            "total_elapsed_s": total_s,
            "stress_10x_dup_orders_ok": dup_ok,
            "stress_10x_dup_webhooks_ok": wh_ok,
            "orders_created_paid_ready": f"{len(created_ids)}/300",
            "gps_pings_204": gps_ok,
            "offers_accepted": accepted_count,
            "orders_delivered": f"{delivered_count}/{len(created_ids)}",
            "duplicate_assignments": dup_assignments,
            "http_429_count": http_429,
            "http_5xx_count": http_5xx,
            "latency_p50_ms": {k: pctl(v, 50) for k, v in latencies.items()},
            "latency_p95_ms": {k: pctl(v, 95) for k, v in latencies.items()},
        }
        print("=== LIVE HTTPS STRESS TEST RESULTS ===")
        print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
