import hashlib
import hmac
import json
import uuid
from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.account import Account, AccountStatus
from app.models.ledger_entry import LedgerDirection, LedgerEntry
from app.models.transaction import Transaction, TransactionStatus, TransactionType
from app.models.webhooks import WebhookEvent
from app.schemas.webhooks import PaymentWebhookRequest, PaymentWebhookResponse


def clearing_owner_id(currency: str) -> str:
    return f"system:clearing:{currency.upper()}"

def verify_webhook_signature(
    raw_body: bytes,
    signature_header: str,
    secret: str,
) -> bool:
    expected = hmac.new(
        secret.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()

    provided = signature_header.strip()
    if provided.lower().startswith("sha256="):
        provided = provided.split("=", 1)[1].strip()

    return hmac.compare_digest(expected, provided)


async def get_or_create_clearing_account(
    session: AsyncSession,
    currency: str,
) -> Account:
    owner = clearing_owner_id(currency)
    clearing = await session.scalar(
        select(Account).where(Account.owner_id == owner, Account.currency == currency)
    )
    if clearing is not None:
        return clearing

    clearing = Account(
        owner_id=owner,
        currency=currency,
        status=AccountStatus.ACTIVE,
    )
    session.add(clearing)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        clearing = await session.scalar(
            select(Account).where(
                Account.owner_id == owner, Account.currency == currency
            )
        )
        if clearing is None:
            raise
    return clearing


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

    clearing_account = await get_or_create_clearing_account(
        session, webhook_req.currency
    )

    # Lock clearing and target wallet in deterministic UUID order to prevent deadlocks
    ordered_ids = sorted([clearing_account.id, webhook_req.account_id], key=str)
    locked_rows = await session.execute(
        select(Account)
        .where(Account.id.in_(ordered_ids))
        .order_by(Account.id.asc())
        .with_for_update()
    )
    locked_by_id = {acc.id: acc for acc in locked_rows.scalars().all()}

    clearing = locked_by_id.get(clearing_account.id)
    target_account = locked_by_id.get(webhook_req.account_id)

    if target_account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Target account not found",
        )
    if target_account.status != AccountStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Target account is {target_account.status.value}",
        )
    if target_account.currency != webhook_req.currency:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Webhook currency does not match account currency",
        )
    if clearing is None or clearing.status != AccountStatus.ACTIVE:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="System clearing account unavailable",
        )

    parsed_payload = json.loads(raw_body.decode("utf-8"))
    request_hash = hashlib.sha256(raw_body).hexdigest()
    tx_id = uuid.uuid4()
    debit_entry_id = uuid.uuid4()
    credit_entry_id = uuid.uuid4()
    idempotency_key = f"webhook:{webhook_req.provider}:{webhook_req.event_id}"

    response_payload = {
        "status": "credited",
        "event_id": webhook_req.event_id,
        "transaction_id": str(tx_id),
        "account_id": str(target_account.id),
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
    clearing_debit = LedgerEntry(
        id=debit_entry_id,
        transaction_id=tx_id,
        account_id=clearing.id,
        direction=LedgerDirection.DEBIT,
        amount_minor=webhook_req.amount_minor,
    )
    wallet_credit = LedgerEntry(
        id=credit_entry_id,
        transaction_id=tx_id,
        account_id=target_account.id,
        direction=LedgerDirection.CREDIT,
        amount_minor=webhook_req.amount_minor,
    )

    session.add_all([webhook_record, tx, clearing_debit, wallet_credit])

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
