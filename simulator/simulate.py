#!/usr/bin/env python3
"""
Simulator for Tomato Live - creates test orders and riders to verify dispatch correctness.
"""
import asyncio
import random
import uuid
from decimal import Decimal
from datetime import datetime, timezone

import httpx
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from sqlalchemy import select

from app.core.config import get_settings
from app.core.database import Base
from app.core.security import get_password_hash, create_access_token
from app.models.user import User, UserRole
from app.models.rider import Rider, RiderStatus
from app.models.order import Order, OrderStatus


settings = get_settings()

BASE_LAT = 26.85
BASE_LNG = 80.95
RADIUS_KM = 3.0


def random_location():
    lat_offset = random.uniform(-0.03, 0.03)
    lng_offset = random.uniform(-0.03, 0.03)
    return Decimal(str(BASE_LAT + lat_offset)), Decimal(str(BASE_LNG + lng_offset))


async def create_test_users(db_session, num_riders: int, num_restaurants: int, num_customers: int):
    riders = []
    restaurants = []
    customers = []

    for i in range(num_riders):
        user = User(
            id=str(uuid.uuid4()),
            email=f"sim_rider_{i}_{uuid.uuid4().hex[:8]}@sim.test",
            phone=f"+919000{i:07d}",
            password_hash=get_password_hash("sim1234"),
            full_name=f"Sim Rider {i}",
            role=UserRole.RIDER,
        )
        db_session.add(user)
        await db_session.flush()

        lat, lng = random_location()
        rider = Rider(
            id=user.id,
            user_id=user.id,
            capacity=2,
            current_load=0,
            status=RiderStatus.ONLINE,
        )
        db_session.add(rider)
        riders.append({"user": user, "rider": rider, "lat": lat, "lng": lng})

    for i in range(num_restaurants):
        user = User(
            id=str(uuid.uuid4()),
            email=f"sim_restaurant_{i}_{uuid.uuid4().hex[:8]}@sim.test",
            phone=f"+919100{i:07d}",
            password_hash=get_password_hash("sim1234"),
            full_name=f"Sim Restaurant {i}",
            role=UserRole.RESTAURANT,
        )
        db_session.add(user)
        restaurants.append(user)

    for i in range(num_customers):
        user = User(
            id=str(uuid.uuid4()),
            email=f"sim_customer_{i}_{uuid.uuid4().hex[:8]}@sim.test",
            phone=f"+919200{i:07d}",
            password_hash=get_password_hash("sim1234"),
            full_name=f"Sim Customer {i}",
            role=UserRole.CUSTOMER,
        )
        db_session.add(user)
        customers.append(user)

    await db_session.commit()
    return riders, restaurants, customers


async def create_orders(db_session, customers, restaurants, count: int):
    orders = []
    for i in range(count):
        customer = random.choice(customers)
        restaurant = random.choice(restaurants)
        pickup_lat, pickup_lng = random_location()
        dropoff_lat, dropoff_lng = random_location()

        order = Order(
            id=str(uuid.uuid4()),
            customer_id=customer.id,
            restaurant_id=restaurant.id,
            total=Decimal(str(random.uniform(50, 500))).quantize(Decimal("0.01")),
            currency="INR",
            pickup_lat=pickup_lat,
            pickup_lng=pickup_lng,
            dropoff_lat=dropoff_lat,
            dropoff_lng=dropoff_lng,
            pickup_address=f"Pickup {i}",
            dropoff_address=f"Dropoff {i}",
            status=OrderStatus.READY,
            ready_at=datetime.now(timezone.utc),
        )
        db_session.add(order)
        orders.append(order)

    await db_session.commit()
    return orders


async def simulate_rider_movement(riders, duration_seconds: int = 60):
    async with httpx.AsyncClient(base_url="http://localhost:8000") as client:
        for rider_data in riders:
            token = create_access_token({"sub": rider_data["user"].id, "role": "rider"})
            headers = {"Authorization": f"Bearer {token}"}

        for _ in range(duration_seconds // 5):
            for rider_data in riders:
                lat_offset = random.uniform(-0.001, 0.001)
                lng_offset = random.uniform(-0.001, 0.001)
                new_lat = rider_data["lat"] + Decimal(str(lat_offset))
                new_lng = rider_data["lng"] + Decimal(str(lng_offset))

                rider_data["lat"] = new_lat
                rider_data["lng"] = new_lng

                token = create_access_token({"sub": rider_data["user"].id, "role": "rider"})
                headers = {"Authorization": f"Bearer {token}"}

                await client.post(
                    f"/api/riders/{rider_data['rider'].id}/location",
                    json={
                        "latitude": str(new_lat),
                        "longitude": str(new_lng),
                        "accuracy": 10.0,
                        "heading": random.uniform(0, 360),
                        "speed": random.uniform(0, 10),
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    },
                    headers=headers,
                )

            await asyncio.sleep(5)


async def main():
    print("Starting Tomato Live Simulator...")

    engine = create_async_engine(settings.DATABASE_URL)
    async_session = async_sessionmaker(engine, expire_on_commit=False)

    async with async_session() as db:
        print("Creating test users...")
        riders, restaurants, customers = await create_test_users(db, 100, 10, 50)

        print("Creating orders...")
        orders = await create_orders(db, customers, restaurants, 200)

        print(f"Created {len(riders)} riders, {len(restaurants)} restaurants, {len(customers)} customers, {len(orders)} orders")

        print("Simulating rider movement...")
        await simulate_rider_movement(riders, 60)

        print("Simulation complete!")

    await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())