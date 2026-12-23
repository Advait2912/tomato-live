from typing import Optional
from pydantic import BaseModel, Field, ConfigDict


class EvalActorBase(BaseModel):
    id: str
    token: str


class EvalRider(EvalActorBase):
    capacity: int


class EvalRestaurant(EvalActorBase):
    pass


class EvalCustomer(EvalActorBase):
    pass


class EvalActorsRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    riders: int = Field(..., ge=1, le=1000)
    restaurants: int = Field(..., ge=1, le=1000)
    customers: int = Field(..., ge=1, le=1000)
    near_lat: float = Field(..., ge=-90, le=90, alias="lat")
    near_lng: float = Field(..., ge=-180, le=180, alias="lng")
    rider_capacity: int = Field(default=2, ge=1, le=10)


class EvalActorsResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    riders: list[EvalRider]
    restaurants: list[EvalRestaurant]
    customers: list[EvalCustomer]