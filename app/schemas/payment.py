from decimal import Decimal

from pydantic import BaseModel, ConfigDict, Field


class PaymentWebhookData(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    order_id: str
    amount: Decimal = Field(..., gt=0, decimal_places=2, max_digits=10)


class PaymentWebhookRequest(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    id: str = Field(min_length=1, max_length=100)
    type: str
    data: PaymentWebhookData
