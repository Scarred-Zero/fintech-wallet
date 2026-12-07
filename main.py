import json
import uuid
from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Header, HTTPException, Request, Response, status
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.database import AsyncSessionLocal, engine, get_db_session
from app.models.account import Account, Base
from app.schemas.account import AccountBalanceResponse, AccountCreateRequest, AccountResponse
from app.schemas.webhooks import PaymentWebhookRequest, PaymentWebhookResponse
from app.schemas.transaction import TransferRequest, TransferResponse
from app.services.ledger import compute_account_balance_minor, execute_transfer
from app.services.webhooks import process_payment_webhook, verify_webhook_signature

settings = get_settings()


async def enforce_rate_limit(request: Request) -> None:
    redis: Redis | None = getattr(request.app.state, "redis", None)
    if redis is None:
        return
    client_ip = request.client.host if request.client else "unknown"
    bucket_key = f"ratelimit:{client_ip}:{request.url.path}"
    current = await redis.incr(bucket_key)
    if current == 1:
        await redis.expire(bucket_key, 60)
    if current > settings.rate_limit_per_minute:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Rate limit exceeded",
        )


def get_redis_client(request: Request) -> Redis | None:
    return getattr(request.app.state, "redis", None)


@asynccontextmanager
async def lifespan(app: FastAPI):
    redis_client: Redis | None = None
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
        app.state.redis = redis_client
        app.state.session_factory = AsyncSessionLocal
        yield
    finally:
        try:
            if redis_client is not None:
                await redis_client.aclose()
        finally:
            await engine.dispose()


app = FastAPI(
    title="Double-Entry Ledger & Payment Webhook Service",
    version="1.0.0",
    lifespan=lifespan,
)


@app.get("/health")
async def health_check():
    return {"status": "ok"}


@app.post(
    "/api/v1/accounts",
    response_model=AccountResponse,
    status_code=status.HTTP_201_CREATED,
    dependencies=[Depends(enforce_rate_limit)],
)
async def create_account(
    payload: AccountCreateRequest,
    session: AsyncSession = Depends(get_db_session),
):
    account = Account(
        owner_id=payload.owner_id,
        currency=payload.currency,
    )
    session.add(account)
    await session.commit()
    await session.refresh(account)
    return AccountResponse.model_validate(account)


@app.get(
    "/api/v1/accounts/{account_id}/balance",
    response_model=AccountBalanceResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def get_account_balance(
    account_id: uuid.UUID,
    session: AsyncSession = Depends(get_db_session),
):
    account = await session.get(Account, account_id)
    if account is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Account not found",
        )

    balance_minor = await compute_account_balance_minor(session, account.id)
    return AccountBalanceResponse(
        account_id=account.id,
        currency=account.currency,
        status=account.status,
        balance_minor=balance_minor,
    )


@app.post(
    "/api/v1/transfers",
    response_model=TransferResponse,
    dependencies=[Depends(enforce_rate_limit)],
)
async def create_transfer(
    payload: TransferRequest,
    response: Response,
    idempotency_key: str = Header(
        ..., alias="Idempotency-Key", min_length=1, max_length=128
    ),
    session: AsyncSession = Depends(get_db_session),
    redis: Redis | None = Depends(get_redis_client),
):
    result = await execute_transfer(
        session=session,
        redis=redis,
        idempotency_key=idempotency_key,
        payload=payload,
    )
    response.status_code = (
        status.HTTP_200_OK if result.idempotent_replay else status.HTTP_201_CREATED
    )
    return result


@app.post(
    "/api/v1/webhooks/payments",
    response_model=PaymentWebhookResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(enforce_rate_limit)],
)
async def receive_payment_webhook(
    request: Request,
    x_webhook_signature: str | None = Header(default=None, alias="X-Webhook-Signature"),
    session: AsyncSession = Depends(get_db_session),
):
    raw_body = await request.body()
    if not x_webhook_signature or not verify_webhook_signature(
        raw_body=raw_body,
        signature_header=x_webhook_signature,
        secret=settings.webhook_secret,
    ):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid webhook signature",
        )

    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        webhook_req = PaymentWebhookRequest.model_validate(parsed)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError) as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Invalid webhook payload",
        ) from exc

    return await process_payment_webhook(
        session=session,
        raw_body=raw_body,
        webhook_req=webhook_req,
    )
