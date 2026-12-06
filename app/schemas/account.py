import uuid
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator
from app.models.account import AccountStatus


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
