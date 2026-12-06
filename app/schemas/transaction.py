import uuid
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.models.transaction import (
    TransactionStatus,
    TransactionType,
)

from app.schemas.ledger_entry import LedgerEntryRead


def normalize_currency(value: str) -> str:
    code = value.strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError("currency must be a 3-letter ISO-4217 code (e.g., NGN, USD)")
    return code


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
