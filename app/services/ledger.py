import asyncio
import hashlib
import json
import uuid
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import case, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models import (
    Account,
    AccountStatus,
    LedgerDirection,
    LedgerEntry,
    Transaction,
    TransactionStatus,
    TransactionType,
)
from app.schemas import TransferRequest, TransferResponse

settings = get_settings()


def compute_transfer_request_hash(payload: TransferRequest) -> str:
    canonical = json.dumps(
        {
            "source_account_id": str(payload.source_account_id),
            "destination_account_id": str(payload.destination_account_id),
            "amount_minor": payload.amount_minor,
            "currency": payload.currency,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def compute_global_ledger_imbalance_minor(session: AsyncSession) -> int:
    """Returns SUM(CREDIT) - SUM(DEBIT) across the entire ledger; must be 0."""
    net_expr = func.coalesce(
        func.sum(
            case(
                (
                    LedgerEntry.direction == LedgerDirection.CREDIT,
                    LedgerEntry.amount_minor,
                ),
                else_=-LedgerEntry.amount_minor,
            )
        ),
        0,
    )
    stmt = select(net_expr)
    result = await session.execute(stmt)
    return int(result.scalar_one())


async def compute_account_balance_minor(
    session: AsyncSession, account_id: uuid.UUID
) -> int:
    balance_expr = func.coalesce(
        func.sum(
            case(
                (
                    LedgerEntry.direction == LedgerDirection.CREDIT,
                    LedgerEntry.amount_minor,
                ),
                else_=-LedgerEntry.amount_minor,
            )
        ),
        0,
    )
    stmt = select(balance_expr).where(LedgerEntry.account_id == account_id)
    result = await session.execute(stmt)
    return int(result.scalar_one())


def _build_transfer_response(tx: Transaction, replay: bool) -> TransferResponse:
    base = dict(tx.response_payload or {})
    base["idempotent_replay"] = replay
    return TransferResponse.model_validate(base)


async def _get_redis_cached_response(
    redis: Redis | None,
    idempotency_key: str,
    request_hash: str,
) -> TransferResponse | None:
    if redis is None:
        return None
    cache_key = f"idemp:resp:{idempotency_key}"
    raw = await redis.get(cache_key)
    if not raw:
        return None
    entry = json.loads(raw)
    if entry["request_hash"] != request_hash:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Idempotency-Key has already been used with a different request payload",
        )
    payload = dict(entry["response_payload"])
    payload["idempotent_replay"] = True
    return TransferResponse.model_validate(payload)


async def _set_redis_cached_response(
    redis: Redis | None,
    idempotency_key: str,
    request_hash: str,
    response_dict: dict,
) -> None:
    if redis is None:
        return
    cache_key = f"idemp:resp:{idempotency_key}"
    serialized = json.dumps(
        {
            "request_hash": request_hash,
            "response_payload": response_dict,
        },
        default=str,
    )
    await redis.set(cache_key, serialized, ex=settings.idempotency_cache_ttl_seconds)


async def _acquire_redis_lock(redis: Redis | None, idempotency_key: str) -> str | None:
    if redis is None:
        return None
    lock_key = f"idemp:lock:{idempotency_key}"
    token = str(uuid.uuid4())
    for _ in range(100):
        acquired = await redis.set(
            lock_key,
            token,
            nx=True,
            ex=settings.idempotency_lock_ttl_seconds,
        )
        if acquired:
            return token
        await asyncio.sleep(0.02)
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail="Concurrent request in progress for this Idempotency-Key",
    )


async def _release_redis_lock(
    redis: Redis | None, idempotency_key: str, token: str | None
) -> None:
    if redis is None or token is None:
        return
    lock_key = f"idemp:lock:{idempotency_key}"
    lua_release = """
    if redis.call("get", KEYS[1]) == ARGV[1] then
        return redis.call("del", KEYS[1])
    else
        return 0
    end
    """
    await redis.eval(lua_release, 1, lock_key, token)


async def execute_transfer(
    session: AsyncSession,
    redis: Redis | None,
    idempotency_key: str,
    payload: TransferRequest,
) -> TransferResponse:
    if payload.source_account_id == payload.destination_account_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="source_account_id and destination_account_id must be different",
        )

    request_hash = compute_transfer_request_hash(payload)

    cached = await _get_redis_cached_response(redis, idempotency_key, request_hash)
    if cached is not None:
        return cached

    lock_token = await _acquire_redis_lock(redis, idempotency_key)
    try:
        cached_after_lock = await _get_redis_cached_response(
            redis, idempotency_key, request_hash
        )
        if cached_after_lock is not None:
            return cached_after_lock

        existing_tx = await session.scalar(
            select(Transaction).where(Transaction.idempotency_key == idempotency_key)
        )
        if existing_tx is not None:
            if existing_tx.request_hash != request_hash:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail="Idempotency-Key has already been used with a different request payload",
                )
            if existing_tx.response_payload is not None:
                resp = _build_transfer_response(existing_tx, replay=True)
                await _set_redis_cached_response(
                    redis, idempotency_key, request_hash, existing_tx.response_payload
                )
                return resp

        ordered_ids = sorted(
            [payload.source_account_id, payload.destination_account_id],
            key=lambda uid: str(uid),
        )

        locked_rows = await session.execute(
            select(Account)
            .where(Account.id.in_(ordered_ids))
            .order_by(Account.id.asc())
            .with_for_update()
        )
        accounts_by_id = {acc.id: acc for acc in locked_rows.scalars().all()}

        source_account = accounts_by_id.get(payload.source_account_id)
        destination_account = accounts_by_id.get(payload.destination_account_id)

        if source_account is None or destination_account is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Source or destination account not found",
            )

        if source_account.status != AccountStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Source account is {source_account.status.value}",
            )

        if destination_account.status != AccountStatus.ACTIVE:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Destination account is {destination_account.status.value}",
            )

        if (
            source_account.currency != payload.currency
            or destination_account.currency != payload.currency
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Account currencies must match transfer currency",
            )

        source_balance = await compute_account_balance_minor(session, source_account.id)
        if source_balance < payload.amount_minor:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient funds",
            )

        tx_id = uuid.uuid4()
        debit_entry_id = uuid.uuid4()
        credit_entry_id = uuid.uuid4()

        response_dict = {
            "transaction_id": str(tx_id),
            "idempotency_key": idempotency_key,
            "type": TransactionType.TRANSFER.value,
            "status": TransactionStatus.COMPLETED.value,
            "source_account_id": str(source_account.id),
            "destination_account_id": str(destination_account.id),
            "amount_minor": payload.amount_minor,
            "currency": payload.currency,
            "idempotent_replay": False,
            "entries": [
                {
                    "id": str(debit_entry_id),
                    "account_id": str(source_account.id),
                    "direction": LedgerDirection.DEBIT.value,
                    "amount_minor": payload.amount_minor,
                },
                {
                    "id": str(credit_entry_id),
                    "account_id": str(destination_account.id),
                    "direction": LedgerDirection.CREDIT.value,
                    "amount_minor": payload.amount_minor,
                },
            ],
        }

        tx = Transaction(
            id=tx_id,
            idempotency_key=idempotency_key,
            request_hash=request_hash,
            type=TransactionType.TRANSFER,
            status=TransactionStatus.COMPLETED,
            response_payload=response_dict,
        )
        debit_entry = LedgerEntry(
            id=debit_entry_id,
            transaction_id=tx_id,
            account_id=source_account.id,
            direction=LedgerDirection.DEBIT,
            amount_minor=payload.amount_minor,
        )
        credit_entry = LedgerEntry(
            id=credit_entry_id,
            transaction_id=tx_id,
            account_id=destination_account.id,
            direction=LedgerDirection.CREDIT,
            amount_minor=payload.amount_minor,
        )

        session.add_all([tx, debit_entry, credit_entry])

        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            race_tx = await session.scalar(
                select(Transaction).where(
                    Transaction.idempotency_key == idempotency_key
                )
            )
            if race_tx is not None:
                if race_tx.request_hash != request_hash:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                        detail="Idempotency-Key has already been used with a different request payload",
                    ) from exc
                if race_tx.response_payload is not None:
                    return _build_transfer_response(race_tx, replay=True)
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Transaction conflict while committing ledger entries",
            ) from exc

        await _set_redis_cached_response(
            redis, idempotency_key, request_hash, response_dict
        )
        return TransferResponse.model_validate(response_dict)
    finally:
        await _release_redis_lock(redis, idempotency_key, lock_token)
