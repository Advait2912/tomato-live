from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict

from app.models.order import OrderStatus


class TrackingEvent(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    event_type: Literal["status_update", "location_update", "eta_update"]
    order_id: str
    status: OrderStatus | None = None
    rider_latitude: Decimal | None = None
    rider_longitude: Decimal | None = None
    rider_heading: float | None = None
    rider_speed: float | None = None
    eta_seconds: int | None = None
    timestamp: datetime


class OrderTrackingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_id: str
    status: OrderStatus
    rider_latitude: Decimal | None = None
    rider_longitude: Decimal | None = None
    rider_heading: float | None = None
    rider_speed: float | None = None
    eta_seconds: int | None = None
    last_location_update: datetime | None = None
    updated_at: datetime
