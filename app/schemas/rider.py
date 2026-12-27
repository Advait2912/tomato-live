from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field

from app.models.rider import RiderStatus


class RiderLocationUpdate(BaseModel):
    latitude: Decimal = Field(..., ge=-90, le=90, decimal_places=6)
    longitude: Decimal = Field(..., ge=-180, le=180, decimal_places=6)
    accuracy: float | None = Field(default=None, ge=0)
    heading: float | None = Field(default=None, ge=0, le=360)
    speed: float | None = Field(default=None, ge=0)
    timestamp: datetime


class RiderResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    user_id: str
    capacity: int
    current_load: int
    status: RiderStatus
    vehicle_type: str | None = None
    license_plate: str | None = None
    last_location_update: datetime | None = None
    created_at: datetime
    updated_at: datetime

    @property
    def available_capacity(self) -> int:
        return self.capacity - self.current_load


class OfferResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    offer_id: str
    order_id: str


class RiderOffersResponse(BaseModel):
    offers: list[OfferResponse]
