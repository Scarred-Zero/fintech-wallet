import uuid
from datetime import datetime
from pydantic import BaseModel, ConfigDict, Field, field_validator
from app.models.ledger_entry import LedgerDirection



def normalize_currency(value: str) -> str:
    code = value.strip().upper()
    if len(code) != 3 or not code.isalpha():
        raise ValueError("currency must be a 3-letter ISO-4217 code (e.g., NGN, USD)")
    return code


class LedgerEntryRead(BaseModel):
    id: uuid.UUID
    account_id: uuid.UUID
    direction: LedgerDirection
    amount_minor: int
