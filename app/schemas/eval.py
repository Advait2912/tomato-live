from typing import Optional
from pydantic import BaseModel, Field, ConfigDict, model_validator


class EvalActorBase(BaseModel):
    id: str
    token: str


class EvalRider(EvalActorBase):
    capacity: int


class EvalRestaurant(EvalActorBase):
    pass


class EvalCustomer(EvalActorBase):
    pass


class EvalCoordinates(BaseModel):
    lat: float = Field(..., ge=-90, le=90)
    lng: float = Field(..., ge=-180, le=180)


class EvalActorsRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    riders: int = Field(..., ge=1, le=1000)
    restaurants: int = Field(..., ge=1, le=1000)
    customers: int = Field(..., ge=1, le=1000)
    near: Optional[EvalCoordinates] = None
    near_lat: Optional[float] = Field(default=None, ge=-90, le=90, alias="lat")
    near_lng: Optional[float] = Field(default=None, ge=-180, le=180, alias="lng")
    rider_capacity: int = Field(default=2, ge=1, le=10)

    @model_validator(mode="after")
    def _ensure_coordinates(self) -> "EvalActorsRequest":
        if self.near is not None:
            self.near_lat = self.near.lat
            self.near_lng = self.near.lng
        if self.near_lat is None or self.near_lng is None:
            raise ValueError("Provide either 'near': {'lat', 'lng'} or top-level 'lat' and 'lng'")
        return self


class EvalActorsResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    riders: list[EvalRider]
    restaurants: list[EvalRestaurant]
    customers: list[EvalCustomer]