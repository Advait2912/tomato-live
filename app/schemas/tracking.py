from datetime import datetime
from decimal import Decimal
from typing import Optional, Literal
from pydantic import BaseModel, Field, ConfigDict
from app.models.order import OrderStatus


class TrackingEvent(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    event_type: Literal["status_update", "location_update", "eta_update"]
    order_id: str
    status: Optional[OrderStatus] = None
    rider_latitude: Optional[Decimal] = None
    rider_longitude: Optional[Decimal] = None
    rider_heading: Optional[float] = None
    rider_speed: Optional[float] = None
    eta_seconds: Optional[int] = None
    timestamp: datetime


class OrderTrackingResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    order_id: str
    status: OrderStatus
    rider_latitude: Optional[Decimal] = None
    rider_longitude: Optional[Decimal] = None
    rider_heading: Optional[float] = None
    rider_speed: Optional[float] = None
    eta_seconds: Optional[int] = None
    last_location_update: Optional[datetime] = None
    updated_at: datetime