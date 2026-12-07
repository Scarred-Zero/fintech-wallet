import asyncio
import hashlib
import hmac
import json
import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.core.config import get_settings
from app.core.database import get_db_session
from main import app, get_redis_client
from app.models.account import Base
from app.services.ledger import compute_global_ledger_imbalance_minor

settings = get_settings()


def sign_payload(raw_body: bytes, secret: str = settings.webhook_secret) -> str:
    return hmac.new(
        key=secret.encode("utf-8"),
        msg=raw_body,
        digestmod=hashlib.sha256,
    ).hexdigest()


@pytest.fixture
async def test_environment():
    engine = create_async_engine(settings.test_database_url, pool_pre_ping=True)
    redis: Redis | None = None
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.drop_all)
            await conn.run_sync(Base.metadata.create_all)

        session_factory = async_sessionmaker(
            bind=engine,
            class_=AsyncSession,
            expire_on_commit=False,
            autoflush=False,
        )
        redis = Redis.from_url(settings.redis_url, decode_responses=True)
        await redis.flushdb()

        async def override_get_db_session():
            async with session_factory() as session:
                try:
                    yield session
                except Exception:
                    await session.rollback()
                    raise

        def override_get_redis_client():
            return redis

        app.dependency_overrides[get_db_session] = override_get_db_session
        app.dependency_overrides[get_redis_client] = override_get_redis_client
        app.state.redis = redis

        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport,
            base_url="http://testserver",
        ) as client:
            yield client, redis
    finally:
        app.dependency_overrides.pop(get_db_session, None)
        app.dependency_overrides.pop(get_redis_client, None)
        if redis is not None and getattr(app.state, "redis", None) is redis:
            del app.state.redis
        try:
            if redis is not None:
                await redis.aclose()
        finally:
            await engine.dispose()


@pytest.mark.asyncio
async def test_idempotent_transfer_replay_and_payload_mismatch(test_environment):
    client, _ = test_environment

    alice_resp = await client.post(
        "/api/v1/accounts", json={"owner_id": "alice", "currency": "NGN"}
    )
    bob_resp = await client.post(
        "/api/v1/accounts", json={"owner_id": "bob", "currency": "NGN"}
    )
    assert alice_resp.status_code == 201
    assert bob_resp.status_code == 201

    alice_id = alice_resp.json()["id"]
    bob_id = bob_resp.json()["id"]

    deposit_body = json.dumps(
        {
            "event_id": f"evt_{uuid.uuid4().hex}",
            "provider": "paystack",
            "account_id": alice_id,
            "amount_minor": 100_000,
            "currency": "NGN",
        }
    ).encode("utf-8")
    sig = sign_payload(deposit_body)
    deposit_res = await client.post(
        "/api/v1/webhooks/payments",
        content=deposit_body,
        headers={"X-Webhook-Signature": sig, "Content-Type": "application/json"},
    )
    assert deposit_res.status_code == 200

    idem_key = f"transfer_{uuid.uuid4().hex}"
    transfer_payload = {
        "source_account_id": alice_id,
        "destination_account_id": bob_id,
        "amount_minor": 25_000,
        "currency": "NGN",
    }

    first = await client.post(
        "/api/v1/transfers",
        json=transfer_payload,
        headers={"Idempotency-Key": idem_key},
    )
    second = await client.post(
        "/api/v1/transfers",
        json=transfer_payload,
        headers={"Idempotency-Key": idem_key},
    )

    assert first.status_code == 201
    assert second.status_code == 200
    assert first.json()["transaction_id"] == second.json()["transaction_id"]
    assert first.json()["idempotent_replay"] is False
    assert second.json()["idempotent_replay"] is True

    mismatched = await client.post(
        "/api/v1/transfers",
        json={**transfer_payload, "amount_minor": 40_000},
        headers={"Idempotency-Key": idem_key},
    )
    assert mismatched.status_code == 422

    alice_bal = (await client.get(f"/api/v1/accounts/{alice_id}/balance")).json()[
        "balance_minor"
    ]
    bob_bal = (await client.get(f"/api/v1/accounts/{bob_id}/balance")).json()[
        "balance_minor"
    ]
    assert alice_bal == 75_000
    assert bob_bal == 25_000

    settings = get_settings()
    audit_engine = create_async_engine(settings.database_url, future=True)
    AuditSession = async_sessionmaker(bind=audit_engine, expire_on_commit=False)
    try:
        async with AuditSession() as audit_session:
            assert await compute_global_ledger_imbalance_minor(audit_session) == 0
    finally:
        await audit_engine.dispose()


@pytest.mark.asyncio
async def test_ten_concurrent_transfers_cannot_overdraw(test_environment):
    client, _ = test_environment

    sender_resp = await client.post(
        "/api/v1/accounts", json={"owner_id": "sender", "currency": "NGN"}
    )
    receiver_resp = await client.post(
        "/api/v1/accounts", json={"owner_id": "receiver", "currency": "NGN"}
    )
    sender_id = sender_resp.json()["id"]
    receiver_id = receiver_resp.json()["id"]

    # Seed sender with 90,000 kobo; each transfer is 30,000 kobo -> max 3 succeed
    seed_body = json.dumps(
        {
            "event_id": f"evt_{uuid.uuid4().hex}",
            "provider": "stripe",
            "account_id": sender_id,
            "amount_minor": 90_000,
            "currency": "NGN",
        }
    ).encode("utf-8")
    seed_res = await client.post(
        "/api/v1/webhooks/payments",
        content=seed_body,
        headers={
            "X-Webhook-Signature": sign_payload(seed_body),
            "Content-Type": "application/json",
        },
    )
    assert seed_res.status_code == 200

    async def fire_transfer(index: int):
        return await client.post(
            "/api/v1/transfers",
            json={
                "source_account_id": sender_id,
                "destination_account_id": receiver_id,
                "amount_minor": 30_000,
                "currency": "NGN",
            },
            headers={"Idempotency-Key": f"race-key-{index}-{uuid.uuid4().hex}"},
        )

    responses = await asyncio.gather(*(fire_transfer(i) for i in range(10)))
    statuses = [r.status_code for r in responses]

    assert statuses.count(201) == 3
    assert statuses.count(400) == 7

    sender_balance = (await client.get(f"/api/v1/accounts/{sender_id}/balance")).json()[
        "balance_minor"
    ]
    receiver_balance = (
        await client.get(f"/api/v1/accounts/{receiver_id}/balance")
    ).json()["balance_minor"]

    assert sender_balance == 0
    assert sender_balance >= 0
    assert receiver_balance == 90_000

    settings = get_settings()
    audit_engine = create_async_engine(settings.database_url, future=True)
    AuditSession = async_sessionmaker(bind=audit_engine, expire_on_commit=False)
    try:
        async with AuditSession() as audit_session:
            assert await compute_global_ledger_imbalance_minor(audit_session) == 0
    finally:
        await audit_engine.dispose()


@pytest.mark.asyncio
async def test_webhook_hmac_signature_and_event_deduplication(test_environment):
    client, _ = test_environment

    wallet_resp = await client.post(
        "/api/v1/accounts", json={"owner_id": "merchant_1", "currency": "USD"}
    )
    wallet_id = wallet_resp.json()["id"]

    body = json.dumps(
        {
            "event_id": "evt_unique_payment_001",
            "provider": "paystack",
            "account_id": wallet_id,
            "amount_minor": 5000,
            "currency": "USD",
        }
    ).encode("utf-8")

    invalid_sig_res = await client.post(
        "/api/v1/webhooks/payments",
        content=body,
        headers={"X-Webhook-Signature": "0" * 64, "Content-Type": "application/json"},
    )
    assert invalid_sig_res.status_code == 401

    valid_sig = sign_payload(body)
    first_webhook = await client.post(
        "/api/v1/webhooks/payments",
        content=body,
        headers={"X-Webhook-Signature": valid_sig, "Content-Type": "application/json"},
    )
    second_webhook = await client.post(
        "/api/v1/webhooks/payments",
        content=body,
        headers={"X-Webhook-Signature": valid_sig, "Content-Type": "application/json"},
    )

    assert first_webhook.status_code == 200
    assert first_webhook.json()["duplicate"] is False
    assert second_webhook.status_code == 200
    assert second_webhook.json()["duplicate"] is True

    balance_minor = (await client.get(f"/api/v1/accounts/{wallet_id}/balance")).json()[
        "balance_minor"
    ]
    assert balance_minor == 5000

    settings = get_settings()
    audit_engine = create_async_engine(settings.database_url, future=True)
    AuditSession = async_sessionmaker(bind=audit_engine, expire_on_commit=False)
    try:
        async with AuditSession() as audit_session:
            assert await compute_global_ledger_imbalance_minor(audit_session) == 0
    finally:
        await audit_engine.dispose()
