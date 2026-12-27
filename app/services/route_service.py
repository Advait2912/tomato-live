"""Build a two-order itinerary from active assignments, without reserving capacity."""

from math import atan2, cos, radians, sin, sqrt

from sqlalchemy import select

from app.core.config import get_settings
from app.models.order import Order, OrderStatus


def haversine(lat1, lon1, lat2, lon2):
    R = 6371.0
    lat1, lon1, lat2, lon2 = map(radians, [float(lat1), float(lon1), float(lat2), float(lon2)])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    c = 2 * atan2(sqrt(a), sqrt(1 - a))
    return R * c


def pickup(order):
    return float(order.pickup_lat), float(order.pickup_lng)


def destination(order):
    return float(order.dropoff_lat), float(order.dropoff_lng)


def plan_pair(orders):
    if len(orders) != 2:
        return []
    a, b = orders
    if pickup(a) != pickup(b) or haversine(*destination(a), *destination(b)) > 1.0:
        return []
    # The between-deliveries leg is symmetric, so only the first leg differs.
    return sorted(orders, key=lambda o: (haversine(*pickup(o), *destination(o)), o.id))


async def active_orders(db, rider_id):
    result = await db.scalars(
        select(Order)
        .where(
            Order.rider_id == rider_id, Order.status.in_([OrderStatus.READY, OrderStatus.PICKED_UP])
        )
        .order_by(Order.id)
    )
    return list(result)


def itinerary(orders):
    pair = plan_pair(orders) if get_settings().ENABLE_ROUTE_BATCHING else []
    return {
        "batched": bool(pair),
        "pickup_pending": any(o.status == OrderStatus.READY for o in orders),
        "deliveries": [
            {"order_id": o.id, "lat": destination(o)[0], "lng": destination(o)[1]}
            for o in pair or orders
        ],
    }


def remaining_km(position, order, pair):
    if not pair or order.id not in {o.id for o in pair}:
        return haversine(*position, *destination(order))
    points = [position]
    if any(o.status == OrderStatus.READY for o in pair):
        points.append(pickup(pair[0]))
    for stop in pair:
        points.append(destination(stop))
        if stop.id == order.id:
            break
    return sum(haversine(*a, *b) for a, b in zip(points, points[1:], strict=False))
