import uuid
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator

def normalize_currency(value: str) -> str:
    code = value.strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError("currency must be a 3-letter ISO-4217 code (e.g., NGN, USD)")
    return code


class PaymentWebhookRequest(BaseModel):
    event_id: str = Field(..., min_length=1, max_length=128)
    provider: str = Field(default="paystack", min_length=1, max_length=64)
    account_id: uuid.UUID
    amount_minor: int = Field(
        ..., gt=0, description="Deposit amount in integer minor units (kobo/cents)"
    )
    currency: str = Field(..., min_length=3, max_length=3)

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        return normalize_currency(v)


class PaymentWebhookResponse(BaseModel):
    status: str
    event_id: str
    transaction_id: uuid.UUID | None = None
    account_id: uuid.UUID | None = None
    amount_minor: int | None = None
    currency: str | None = None
    duplicate: bool = False
