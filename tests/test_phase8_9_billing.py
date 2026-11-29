"""Phase 8 & 9 Billing tests: independent subscriptions, top-ups, webhooks, over-quota, and resets."""
import hashlib
import hmac
import json
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base
from app.core.seed import DEFAULT_PLANS
from app.models.billing import PaymentTransaction
from app.models.monitoring import MonitoredProfile
from app.models.user import Plan, User, UserSettings
from app.models.vault import VaultFile
from app.services.billing_service import (
    PaymentProviderNotConfiguredError,
    WebhookSignatureError,
    cancel_user_subscription,
    create_checkout,
    fulfill_payment_transaction,
    get_user_subscriptions,
    process_monthly_credit_reset,
    process_razorpay_webhook,
    process_stripe_webhook,
)
from app.services.credit_service import get_credit_balance
from app.services.vault_service import get_storage_quota, get_vault_usage


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_for_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


@pytest_asyncio.fixture
async def db_with_plans():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        for item in DEFAULT_PLANS:
            session.add(Plan(**item))
        await session.commit()
        yield session
    await engine.dispose()


@pytest.mark.asyncio
async def test_independent_subscriptions_topup_and_over_quota(db_with_plans: AsyncSession):
    db = db_with_plans
    uid = uuid.uuid4()
    db.add(User(id=uid, email="bill@example.com"))
    db.add(UserSettings(user_id=uid))

    # Paused profile waiting for credits
    prof = MonitoredProfile(
        user_id=uid,
        platform="instagram",
        username="resumable_acc",
        status="paused_no_credits",
    )
    db.add(prof)
    await db.commit()

    # 1. Missing payment keys honestly raises PaymentProviderNotConfiguredError
    with pytest.raises(PaymentProviderNotConfiguredError):
        await create_checkout(db, uid, "monitoring_plan", "basic", "INR")

    # 2. Purchase Storage Basic (5 GB) while staying on Free Monitoring!
    st_tx = PaymentTransaction(
        user_id=uid,
        purchase_type="storage_plan",
        reference_code="storage_basic",
        provider="razorpay",
        provider_order_id="order_storage_1",
        amount_minor=4900,
        currency="INR",
        status="pending",
    )
    db.add(st_tx)
    await db.commit()

    await fulfill_payment_transaction(db, st_tx, "pay_storage_1")
    assert st_tx.invoice_number is not None

    plan_name, quota_bytes = await get_storage_quota(db, uid)
    assert "5 GB" in plan_name
    assert quota_bytes == 5 * 1024 * 1024 * 1024

    subs = await get_user_subscriptions(db, uid)
    assert subs["active_monitoring"] is None  # still Free monitoring!
    assert subs["active_storage"]["plan_name"] == "storage_basic"

    # Store 600 MB file (exceeds Free 500 MB quota, fits in 5 GB)
    db.add(
        VaultFile(
            user_id=uid,
            file_name="big_video.mp4",
            file_type="video",
            mime_type="video/mp4",
            file_size_bytes=600 * 1024 * 1024,
            storage_object_key=f"vault/{uid}/big_video.mp4",
        )
    )
    await db.commit()

    # Cancel storage subscription -> user becomes over_quota, file remains intact!
    cancel_res = await cancel_user_subscription(db, uid, uuid.UUID(subs["active_storage"]["id"]))
    assert cancel_res["storage_over_quota"] is True
    usage_after_cancel = await get_vault_usage(db, uid)
    assert usage_after_cancel["over_quota"] is True
    assert usage_after_cancel["video_count"] == 1

    # 3. Purchase Credit Top-Up Pack -> grants 500 credits and auto-resumes paused profile!
    topup_tx = PaymentTransaction(
        user_id=uid,
        purchase_type="credit_topup",
        reference_code="small",
        provider="stripe",
        provider_order_id="cs_topup_1",
        amount_minor=199,
        currency="USD",
        status="pending",
    )
    db.add(topup_tx)
    await db.commit()

    await fulfill_payment_transaction(db, topup_tx, "pi_topup_1")
    assert await get_credit_balance(db, uid) == 500
    await db.refresh(prof)
    assert prof.status == "active"

    # 4. Activate Plus Monitoring Plan & verify monthly credit reset idempotency
    mon_tx = PaymentTransaction(
        user_id=uid,
        purchase_type="monitoring_plan",
        reference_code="plus",
        provider="razorpay",
        provider_order_id="order_mon_1",
        amount_minor=24900,
        currency="INR",
        status="pending",
    )
    db.add(mon_tx)
    await db.commit()
    await fulfill_payment_transaction(db, mon_tx, "pay_mon_1")
    assert await get_credit_balance(db, uid) == 2000  # 500 topup + 1500 plus

    subs2 = await get_user_subscriptions(db, uid)
    mon_sub_id = uuid.UUID(subs2["active_monitoring"]["id"])
    await process_monthly_credit_reset(db, uid, mon_sub_id, "2026-12")
    await process_monthly_credit_reset(db, uid, mon_sub_id, "2026-12")  # duplicate reset ignored
    assert await get_credit_balance(db, uid) == 3500


@pytest.mark.asyncio
async def test_razorpay_and_stripe_webhook_signatures_and_idempotency(db_with_plans: AsyncSession, monkeypatch):
    db = db_with_plans
    uid = uuid.uuid4()
    db.add(User(id=uid, email="wh@example.com"))
    db.add(UserSettings(user_id=uid))

    tx = PaymentTransaction(
        user_id=uid,
        purchase_type="credit_topup",
        reference_code="small",
        provider="razorpay",
        provider_order_id="order_rzp_123",
        amount_minor=4900,
        currency="INR",
        status="pending",
    )
    db.add(tx)
    await db.commit()

    monkeypatch.setattr(settings, "RAZORPAY_WEBHOOK_SECRET", "rzp_test_secret")
    body = json.dumps({
        "event": "payment.captured",
        "event_id": "evt_rzp_1",
        "payload": {"payment": {"entity": {"id": "pay_rzp_1", "order_id": "order_rzp_123"}}},
    }).encode("utf-8")

    with pytest.raises(WebhookSignatureError):
        await process_razorpay_webhook(db, body, "bad_sig")

    valid_sig = hmac.new(b"rzp_test_secret", body, hashlib.sha256).hexdigest()
    first = await process_razorpay_webhook(db, body, valid_sig)
    assert first["status"] == "processed"
    assert await get_credit_balance(db, uid) == 500

    # Duplicate webhook event does not double-grant credits
    second = await process_razorpay_webhook(db, body, valid_sig)
    assert second["status"] == "duplicate_ignored"
    assert await get_credit_balance(db, uid) == 500

    # Stripe webhook test with stub event constructor
    tx2 = PaymentTransaction(
        user_id=uid,
        purchase_type="credit_topup",
        reference_code="medium",
        provider="stripe",
        provider_order_id="cs_stripe_456",
        amount_minor=499,
        currency="USD",
        status="pending",
    )
    db.add(tx2)
    await db.commit()

    def stub_construct(raw, sig, secret):
        return {
            "id": "evt_stripe_1",
            "type": "checkout.session.completed",
            "data": {
                "object": {
                    "id": "cs_stripe_456",
                    "payment_intent": "pi_stripe_1",
                    "metadata": {"transaction_id": str(tx2.id)},
                }
            },
        }

    s1 = await process_stripe_webhook(db, b"{}", "sig", event_constructor=stub_construct)
    s2 = await process_stripe_webhook(db, b"{}", "sig", event_constructor=stub_construct)
    assert s1["status"] == "processed"
    assert s2["status"] == "duplicate_ignored"
    assert await get_credit_balance(db, uid) == 2500
