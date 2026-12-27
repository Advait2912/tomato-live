from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.models.order import OrderStatus


class OrderCreate(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    restaurant_id: str = Field(..., min_length=1)
    total: Decimal = Field(..., gt=0, decimal_places=2, max_digits=10)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    pickup_lat: Decimal = Field(..., ge=-90, le=90, decimal_places=6)
    pickup_lng: Decimal = Field(..., ge=-180, le=180, decimal_places=6)
    dropoff_lat: Decimal = Field(..., ge=-90, le=90, decimal_places=6)
    dropoff_lng: Decimal = Field(..., ge=-180, le=180, decimal_places=6)
    pickup_address: str = Field(..., min_length=1, max_length=500)
    dropoff_address: str = Field(..., min_length=1, max_length=500)
    notes: str | None = Field(default=None, max_length=1000)


class OrderStatusUpdate(BaseModel):
    status: OrderStatus


class OrderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    customer_id: str
    restaurant_id: str
    rider_id: str | None = None
    status: OrderStatus
    total: Decimal
    currency: str
    pickup_lat: Decimal
    pickup_lng: Decimal
    dropoff_lat: Decimal
    dropoff_lng: Decimal
    pickup_address: str
    dropoff_address: str
    notes: str | None = None
    created_at: datetime
    updated_at: datetime
    accepted_at: datetime | None = None
    ready_at: datetime | None = None
    picked_up_at: datetime | None = None
    delivered_at: datetime | None = None
    cancelled_at: datetime | None = None


class OrderListResponse(BaseModel):
    orders: list[OrderResponse]
    total: int
    page: int
    page_size: int
