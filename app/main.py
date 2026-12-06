from contextlib import asynccontextmanager

import uuid

from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import engine, get_db_session
from app.models import Account, AccountStatus, Base
from app.schemas import (
    AccountBalanceResponse,
    AccountCreateRequest,
    AccountResponse,
    PaymentWebhookRequest,
    PaymentWebhookResponse,
    TransferRequest,
    TransferResponse,
)
from app.services.ledger import compute_account_balance_minor, execute_transfer
from app.services.webhooks import process_payment_webhook, verify_webhook_signature

settings = get_settings()


@asynccontextmanager
async def lifespan(application: FastAPI):
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    application.state.redis = Redis.from_url(
        settings.redis_url,
        decode_responses=True,
    )
    try:
        yield
    finally:
        await application.state.redis.aclose()


app = FastAPI(
    title="Double-Entry Ledger & Payment Webhook Service",
    lifespan=lifespan,
)


def get_redis_client(request: Request) -> Redis | None:
    return getattr(request.app.state, "redis", None)


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post(
    "/api/v1/accounts",
    response_model=AccountResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_account(
    payload: AccountCreateRequest,
    session: AsyncSession = Depends(get_db_session),
) -> Account:
    account = Account(
        owner_id=payload.owner_id,
        currency=payload.currency,
        status=AccountStatus.ACTIVE,
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return account


@app.get(
    "/api/v1/accounts/{account_id}/balance",
    response_model=AccountBalanceResponse,
)
async def get_account_balance(
    account_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
) -> AccountBalanceResponse:
    account = await session.scalar(select(Account).where(Account.id == account_id))
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account not found",
        )

    balance = await compute_account_balance_minor(session, account.id)
    return AccountBalanceResponse(
        account_id=account.id,
        currency=account.currency,
        status=account.status,
        balance_minor=balance,
    )


@app.post(
    "/api/v1/transfers",
    response_model=TransferResponse,
)
async def create_transfer(
    payload: TransferRequest,
    response: Response,
    Idempotency_Key: str = Header(..., alias="Idempotency-Key"),
    session: AsyncSession = Depends(get_db_session),
    redis: Redis | None = Depends(get_redis_client),
) -> TransferResponse:
    transfer = await execute_transfer(
        session=session,
        redis=redis,
        idempotency_key=Idempotency_Key,
        payload=payload,
    )
    response.status_code = (
        status.HTTP_200_OK
        if transfer.idempotent_replay
        else status.HTTP_201_CREATED
    )
    return transfer


@app.post(
    "/api/v1/webhooks/payments",
    response_model=PaymentWebhookResponse,
)
async def receive_payment_webhook(
    request: Request,
    X_Webhook_Signature: str = Header(..., alias="X-Webhook-Signature"),
    session: AsyncSession = Depends(get_db_session),
) -> PaymentWebhookResponse:
    raw_body = await request.body()
    if not verify_webhook_signature(
        raw_body,
        X_Webhook_Signature,
        settings.webhook_secret,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )

    try:
        webhook_request = PaymentWebhookRequest.model_validate_json(raw_body)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc

    return await process_payment_webhook(
        session=session,
        raw_body=raw_body,
        webhook_req=webhook_request,
    )
