from typing import Optional
from pydantic import BaseModel, Field, ConfigDict


class PaymentWebhookData(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    order_id: str
    amount: float = Field(..., gt=0)


class PaymentWebhookRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str
    type: str
    data: PaymentWebhookData