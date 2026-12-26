from typing import Optional
from pydantic import BaseModel, Field, ConfigDict


class SupportAskRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    question: str = Field(..., min_length=1, max_length=1000)
    order_id: Optional[str] = Field(default=None)


class SupportAskResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    answer: str
    sources: list[str] = []
    confidence: float = Field(..., ge=0, le=1)
    delay_reason: Optional[str] = None
    tools_used: list[str] = []
