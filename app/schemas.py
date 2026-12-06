import uuid
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models import (
    AccountStatus,
    LedgerDirection,
    TransactionStatus,
    TransactionType,
)


def normalize_currency(value: str) -> str:
    code = value.strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError("currency must be a 3-letter ISO-4217 code (e.g., NGN, USD)")
    return code


class AccountCreateRequest(BaseModel):
    owner_id: str = Field(..., min_length=1, max_length=128)
    currency: str = Field(..., min_length=3, max_length=3)

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        return normalize_currency(v)


class AccountResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    owner_id: str
    currency: str
    status: AccountStatus
    created_at: datetime


class AccountBalanceResponse(BaseModel):
    account_id: uuid.UUID
    currency: str
    status: AccountStatus
    balance_minor: int


class TransferRequest(BaseModel):
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount_minor: int = Field(
        ..., gt=0, description="Transfer amount in integer minor units (kobo/cents)"
    )
    currency: str = Field(..., min_length=3, max_length=3)

    @field_validator("currency")
    @classmethod
    def validate_currency(cls, v: str) -> str:
        return normalize_currency(v)


class LedgerEntryRead(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    direction: LedgerDirection
    amount_minor: int


class TransferResponse(BaseModel):
    transaction_id: uuid.UUID
    idempotency_key: str
    type: TransactionType
    status: TransactionStatus
    source_account_id: uuid.UUID
    destination_account_id: uuid.UUID
    amount_minor: int
    currency: str
    idempotent_replay: bool = False
    entries: list[LedgerEntryRead]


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
