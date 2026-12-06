import hashlib
import hmac
import json
import uuid
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import (
    Account,
    AccountStatus,
    LedgerDirection,
    LedgerEntry,
    Transaction,
    TransactionStatus,
    TransactionType,
    WebhookEvent,
)
from app.schemas import PaymentWebhookRequest, PaymentWebhookResponse


def verify_webhook_signature(
    raw_body: bytes, signature_header: str, secret: str
) -> bool:
    provided = signature_header.strip()
    if provided.startswith("sha256="):
        provided = provided.split("=", 1)[1].strip()
    expected_hex = hmac.new(
        key=secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).hexdigest()
    return hmac.compare_digest(expected_hex.lower(), provided.lower())


async def process_payment_webhook(
    session: AsyncSession,
    raw_body: bytes,
    webhook_req: PaymentWebhookRequest,
) -> PaymentWebhookResponse:
    existing_event = await session.scalar(
        select(WebhookEvent).where(WebhookEvent.event_id == webhook_req.event_id)
    )
    if existing_event is not None:
        return PaymentWebhookResponse(
            status="processed",
            event_id=webhook_req.event_id,
            account_id=webhook_req.account_id,
            amount_minor=webhook_req.amount_minor,
            currency=webhook_req.currency,
            duplicate=True,
        )

    account = await session.scalar(
        select(Account).where(Account.id == webhook_req.account_id).with_for_update()
    )
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target account not found",
        )

    if account.status != AccountStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Target account is {account.status.value}",
        )

    if account.currency != webhook_req.currency:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook currency does not match account currency",
        )

    parsed_payload = json.loads(raw_body.decode("utf-8"))
    request_hash = hashlib.sha256(raw_body).hexdigest()
    tx_id = uuid.uuid4()
    entry_id = uuid.uuid4()
    idempotency_key = f"webhook:{webhook_req.provider}:{webhook_req.event_id}"

    response_payload = {
        "status": "credited",
        "event_id": webhook_req.event_id,
        "transaction_id": str(tx_id),
        "account_id": str(account.id),
        "amount_minor": webhook_req.amount_minor,
        "currency": webhook_req.currency,
        "duplicate": False,
    }

    webhook_record = WebhookEvent(
        event_id=webhook_req.event_id,
        provider=webhook_req.provider,
        payload=parsed_payload,
    )
    tx = Transaction(
        id=tx_id,
        idempotency_key=idempotency_key,
        request_hash=request_hash,
        type=TransactionType.DEPOSIT,
        status=TransactionStatus.COMPLETED,
        response_payload=response_payload,
    )
    credit_entry = LedgerEntry(
        id=entry_id,
        transaction_id=tx_id,
        account_id=account.id,
        direction=LedgerDirection.CREDIT,
        amount_minor=webhook_req.amount_minor,
    )

    session.add_all([webhook_record, tx, credit_entry])

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        return PaymentWebhookResponse(
            status="processed",
            event_id=webhook_req.event_id,
            account_id=webhook_req.account_id,
            amount_minor=webhook_req.amount_minor,
            currency=webhook_req.currency,
            duplicate=True,
        )

    return PaymentWebhookResponse.model_validate(response_payload)
