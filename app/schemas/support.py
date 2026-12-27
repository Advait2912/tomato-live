from pydantic import BaseModel, ConfigDict, Field


class SupportAskRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    question: str = Field(..., min_length=1, max_length=1000)
    order_id: str | None = Field(default=None)


class SupportAskResponse(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    answer: str
    sources: list[str] = []
    confidence: float = Field(..., ge=0, le=1)
    delay_reason: str | None = None
    tools_used: list[str] = []
    provider: str = "deterministic"
    fallback_reason: str | None = None
    notice: str | None = None
