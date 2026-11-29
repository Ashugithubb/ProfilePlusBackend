"""Subscription & Billing Service — Monitoring Plans, Storage Plans, Credit Top-Ups, Razorpay & Stripe."""
import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
from typing import Any, Optional
import uuid

import razorpay
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
import stripe

from app.core.config import settings
from app.models.billing import CreditTransaction, PaymentTransaction, Subscription, WebhookEvent
from app.models.monitoring import MonitoredProfile
from app.models.notification import Notification
from app.models.user import Plan, User
from app.services.credit_service import grant_credits
from app.services.vault_service import get_vault_usage

CREDIT_TOPUP_PACKS: dict[str, dict[str, Any]] = {
    "small": {
        "code": "small",
        "display_name": "Small Credit Pack",
        "credits": 500,
        "price_inr_paise": 4900,
        "price_usd_cents": 199,
        "validity_days": 365,
    },
    "medium": {
        "code": "medium",
        "display_name": "Medium Credit Pack",
        "credits": 2000,
        "price_inr_paise": 14900,
        "price_usd_cents": 499,
        "validity_days": 365,
    },
    "large": {
        "code": "large",
        "display_name": "Large Credit Pack",
        "credits": 5000,
        "price_inr_paise": 29900,
        "price_usd_cents": 999,
        "validity_days": 365,
    },
}


class BillingError(Exception):
    """Base exception for billing operations."""


class PaymentProviderNotConfiguredError(BillingError):
    """Raised when Razorpay or Stripe credentials are not configured."""


class InvalidBillingRequestError(BillingError):
    """Raised on unknown plan, free-plan checkout, or invalid currency."""


class WebhookSignatureError(BillingError):
    """Raised when Razorpay or Stripe webhook signature verification fails."""


def is_razorpay_configured() -> bool:
    return bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET)


def is_stripe_configured() -> bool:
    return bool(settings.STRIPE_SECRET_KEY)


async def list_billing_catalog(db: AsyncSession) -> dict:
    """Return active monitoring plans, storage plans, top-up packs, and gateway status."""
    plans = (
        await db.execute(
            select(Plan).where(Plan.is_active.is_(True)).order_by(Plan.plan_type, Plan.sort_order)
        )
    ).scalars().all()

    monitoring_plans = []
    storage_plans = []
    for p in plans:
        dto = {
            "id": str(p.id),
            "plan_type": p.plan_type,
            "plan_name": p.plan_name,
            "display_name": p.display_name,
            "monthly_credits": p.monthly_credits,
            "max_profiles": p.max_profiles,
            "history_retention_days": p.history_retention_days,
            "storage_bytes": p.storage_bytes,
            "price_inr_paise": p.price_inr_paise,
            "price_usd_cents": p.price_usd_cents,
            "billing_interval": p.billing_interval,
        }
        if p.plan_type == "monitoring":
            monitoring_plans.append(dto)
        elif p.plan_type in ("storage", "backup"):
            storage_plans.append(dto)

    return {
        "monitoring_plans": monitoring_plans,
        "storage_plans": storage_plans,
        "topup_packs": list(CREDIT_TOPUP_PACKS.values()),
        "razorpay_configured": is_razorpay_configured(),
        "stripe_configured": is_stripe_configured(),
        "credit_policy": "Monthly subscription credits are consumed first, followed by purchased top-up credits (valid for 12 months).",
    }


async def get_user_subscriptions(db: AsyncSession, user_id: uuid.UUID) -> dict:
    """Return active independent monitoring and storage subscriptions plus full list."""
    rows = (
        await db.execute(
            select(Subscription, Plan)
            .join(Plan, Subscription.plan_id == Plan.id)
            .where(Subscription.user_id == user_id)
            .order_by(Subscription.created_at.desc())
        )
    ).all()

    items = []
    active_monitoring = None
    active_storage = None
    for sub, plan in rows:
        dto = {
            "id": str(sub.id),
            "subscription_type": sub.subscription_type,
            "plan_id": str(plan.id),
            "plan_name": plan.plan_name,
            "display_name": plan.display_name,
            "provider": sub.provider,
            "status": sub.status,
            "current_period_start": sub.current_period_start,
            "current_period_end": sub.current_period_end,
            "cancelled_at": sub.cancelled_at,
            "price_inr_paise": plan.price_inr_paise,
            "price_usd_cents": plan.price_usd_cents,
            "monthly_credits": plan.monthly_credits,
            "max_profiles": plan.max_profiles,
            "history_retention_days": plan.history_retention_days,
            "storage_bytes": plan.storage_bytes,
        }
        items.append(dto)
        if sub.status in ("active", "past_due"):
            if sub.subscription_type == "monitoring" and active_monitoring is None:
                active_monitoring = dto
            elif sub.subscription_type in ("storage", "backup") and active_storage is None:
                active_storage = dto

    usage = await get_vault_usage(db, user_id, include_lists=False)
    return {
        "active_monitoring": active_monitoring,
        "active_storage": active_storage,
        "subscriptions": items,
        "storage_over_quota": usage["over_quota"],
    }


async def _resume_paused_profiles_if_eligible(db: AsyncSession, user_id: uuid.UUID) -> int:
    paused = (
        await db.execute(
            select(MonitoredProfile).where(
                MonitoredProfile.user_id == user_id,
                MonitoredProfile.status == "paused_no_credits",
            )
        )
    ).scalars().all()
    now = datetime.now(timezone.utc)
    count = 0
    for prof in paused:
        prof.status = "active"
        if not prof.next_check_at or prof.next_check_at < now:
            prof.next_check_at = now
        count += 1
    return count


async def _activate_plan_subscription(
    db: AsyncSession,
    user_id: uuid.UUID,
    plan: Plan,
    provider: str,
    provider_subscription_id: Optional[str] = None,
    period_key: Optional[str] = None,
) -> Subscription:
    sub_type = "storage" if plan.plan_type in ("storage", "backup") else "monitoring"
    now = datetime.now(timezone.utc)
    period_end = now + timedelta(days=365 if plan.billing_interval == "yearly" else 30)

    # Cancel any previous active subscription of the SAME independent type only
    prev_rows = (
        await db.execute(
            select(Subscription).where(
                Subscription.user_id == user_id,
                Subscription.subscription_type == sub_type,
                Subscription.status.in_(["active", "past_due"]),
            )
        )
    ).scalars().all()
    for prev in prev_rows:
        prev.status = "cancelled"
        prev.cancelled_at = now

    sub = Subscription(
        user_id=user_id,
        plan_id=plan.id,
        subscription_type=sub_type,
        provider=provider,
        provider_subscription_id=provider_subscription_id,
        status="active",
        current_period_start=now,
        current_period_end=period_end,
    )
    db.add(sub)
    await db.flush()

    if sub_type == "monitoring" and plan.monthly_credits:
        idem = f"sub_credits:{sub.id}:{period_key or now.strftime('%Y%m')}"
        await grant_credits(
            db=db,
            user_id=user_id,
            amount=int(plan.monthly_credits),
            description=f"{plan.display_name} plan monthly credits",
            reference_id=sub.id,
            idempotency_key=idem,
        )
        await _resume_paused_profiles_if_eligible(db, user_id)

    db.add(
        Notification(
            user_id=user_id,
            notification_type="system",
            title=f"{plan.display_name} activated",
            message=f"Your {sub_type} subscription ({plan.display_name}) is now active.",
        )
    )
    return sub


async def fulfill_payment_transaction(
    db: AsyncSession,
    tx: PaymentTransaction,
    provider_payment_id: str,
) -> PaymentTransaction:
    """Idempotently mark a payment transaction succeeded and apply entitlements."""
    if tx.status == "succeeded":
        return tx

    now = datetime.now(timezone.utc)
    tx.status = "succeeded"
    tx.provider_payment_id = provider_payment_id
    if not tx.invoice_number:
        tx.invoice_number = f"INV-{now.strftime('%Y%m%d')}-{str(tx.id)[:8].upper()}"

    if tx.purchase_type == "credit_topup":
        pack = CREDIT_TOPUP_PACKS.get(tx.reference_code)
        if not pack:
            raise InvalidBillingRequestError(f"Unknown credit top-up pack: {tx.reference_code}")
        await grant_credits(
            db=db,
            user_id=tx.user_id,
            amount=int(pack["credits"]),
            description=f"Purchased {pack['display_name']} ({pack['credits']} credits)",
            reference_id=tx.id,
            idempotency_key=f"topup:{tx.id}",
        )
        await _resume_paused_profiles_if_eligible(db, tx.user_id)
        db.add(
            Notification(
                user_id=tx.user_id,
                notification_type="system",
                title="Monitoring credits added",
                message=f"{pack['credits']} top-up credits have been added to your account.",
            )
        )
    elif tx.purchase_type in ("monitoring_plan", "storage_plan"):
        plan_types = ["monitoring"] if tx.purchase_type == "monitoring_plan" else ["storage", "backup"]
        plan = (
            await db.execute(
                select(Plan).where(
                    Plan.plan_type.in_(plan_types),
                    Plan.plan_name == tx.reference_code,
                    Plan.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if plan is None:
            raise InvalidBillingRequestError(f"Plan not found: {tx.reference_code}")
        await _activate_plan_subscription(
            db=db,
            user_id=tx.user_id,
            plan=plan,
            provider=tx.provider,
            provider_subscription_id=f"{tx.provider}:{tx.id}",
        )

    await db.commit()
    await db.refresh(tx)
    return tx


async def create_checkout(
    db: AsyncSession,
    user_id: uuid.UUID,
    purchase_type: str,
    reference_code: str,
    currency: str = "INR",
    success_url: str = "http://localhost:3000/billing?status=success",
    cancel_url: str = "http://localhost:3000/billing?status=cancelled",
) -> dict:
    """Create a pending PaymentTransaction and initiate Razorpay (INR) or Stripe (USD) checkout."""
    norm_currency = (currency or "INR").strip().upper()
    if norm_currency not in ("INR", "USD"):
        raise InvalidBillingRequestError("Currency must be INR or USD.")

    # Resolve item & price
    if purchase_type == "credit_topup":
        pack = CREDIT_TOPUP_PACKS.get(reference_code)
        if not pack:
            raise InvalidBillingRequestError(f"Unknown credit top-up pack: {reference_code}")
        item_title = pack["display_name"]
        amount_minor = pack["price_inr_paise"] if norm_currency == "INR" else pack["price_usd_cents"]
    elif purchase_type in ("monitoring_plan", "storage_plan"):
        plan_types = ["monitoring"] if purchase_type == "monitoring_plan" else ["storage", "backup"]
        plan = (
            await db.execute(
                select(Plan).where(
                    Plan.plan_type.in_(plan_types),
                    Plan.plan_name == reference_code,
                    Plan.is_active.is_(True),
                )
            )
        ).scalar_one_or_none()
        if plan is None:
            raise InvalidBillingRequestError(f"Unknown plan: {reference_code}")
        item_title = plan.display_name
        amount_minor = plan.price_inr_paise if norm_currency == "INR" else plan.price_usd_cents
        if amount_minor <= 0:
            raise InvalidBillingRequestError("Free plan does not require payment checkout.")
    else:
        raise InvalidBillingRequestError(f"Unsupported purchase_type: {purchase_type}")

    provider = "razorpay" if norm_currency == "INR" else "stripe"
    if provider == "razorpay" and not is_razorpay_configured():
        raise PaymentProviderNotConfiguredError(
            "Razorpay is not configured. Add RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET in backend/.env."
        )
    if provider == "stripe" and not is_stripe_configured():
        raise PaymentProviderNotConfiguredError(
            "Stripe is not configured. Add STRIPE_SECRET_KEY in backend/.env."
        )

    tx = PaymentTransaction(
        user_id=user_id,
        purchase_type=purchase_type,
        reference_code=reference_code,
        provider=provider,
        amount_minor=amount_minor,
        currency=norm_currency,
        status="pending",
    )
    db.add(tx)
    await db.flush()

    if provider == "razorpay":
        client = razorpay.Client(auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET))
        order = await asyncio.to_thread(
            client.order.create,
            {
                "amount": amount_minor,
                "currency": "INR",
                "receipt": str(tx.id),
                "notes": {
                    "transaction_id": str(tx.id),
                    "user_id": str(user_id),
                    "purchase_type": purchase_type,
                    "reference_code": reference_code,
                },
            },
        )
        tx.provider_order_id = order["id"]
        await db.commit()
        return {
            "provider": "razorpay",
            "transaction_id": str(tx.id),
            "order_id": order["id"],
            "amount_minor": amount_minor,
            "currency": "INR",
            "key_id": settings.RAZORPAY_KEY_ID,
            "item_title": item_title,
        }

    # Stripe Checkout Session
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    stripe.api_key = settings.STRIPE_SECRET_KEY
    session = await asyncio.to_thread(
        stripe.checkout.Session.create,
        mode="payment",
        customer_email=user.email if user else None,
        line_items=[
            {
                "price_data": {
                    "currency": norm_currency.lower(),
                    "product_data": {"name": f"ProfilePulse — {item_title}"},
                    "unit_amount": amount_minor,
                },
                "quantity": 1,
            }
        ],
        metadata={
            "transaction_id": str(tx.id),
            "user_id": str(user_id),
            "purchase_type": purchase_type,
            "reference_code": reference_code,
        },
        success_url=success_url,
        cancel_url=cancel_url,
    )
    tx.provider_order_id = session["id"]
    await db.commit()
    return {
        "provider": "stripe",
        "transaction_id": str(tx.id),
        "session_id": session["id"],
        "checkout_url": session["url"],
        "amount_minor": amount_minor,
        "currency": norm_currency,
        "item_title": item_title,
    }


async def verify_razorpay_payment(
    db: AsyncSession,
    user_id: uuid.UUID,
    razorpay_order_id: str,
    razorpay_payment_id: str,
    razorpay_signature: str,
) -> PaymentTransaction:
    """Verify Razorpay Checkout HMAC signature and fulfill the purchase idempotently."""
    if not is_razorpay_configured():
        raise PaymentProviderNotConfiguredError("Razorpay is not configured.")

    expected = hmac.new(
        settings.RAZORPAY_KEY_SECRET.encode("utf-8"),
        f"{razorpay_order_id}|{razorpay_payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, razorpay_signature or ""):
        raise WebhookSignatureError("Invalid Razorpay payment signature.")

    tx = (
        await db.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.provider_order_id == razorpay_order_id,
                PaymentTransaction.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if tx is None:
        raise InvalidBillingRequestError("Matching payment order was not found.")

    return await fulfill_payment_transaction(db, tx, razorpay_payment_id)


async def process_razorpay_webhook(db: AsyncSession, raw_body: bytes, signature: str) -> dict:
    """Verify and idempotently process a Razorpay webhook payload."""
    secret = settings.RAZORPAY_WEBHOOK_SECRET or settings.RAZORPAY_KEY_SECRET
    if not secret:
        raise PaymentProviderNotConfiguredError("RAZORPAY_WEBHOOK_SECRET is not configured.")

    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, signature or ""):
        raise WebhookSignatureError("Invalid Razorpay webhook signature.")

    payload = json.loads(raw_body.decode("utf-8"))
    event_type = payload.get("event", "unknown")
    payment_entity = (payload.get("payload") or {}).get("payment", {}).get("entity", {})
    event_id = payload.get("event_id") or f"{event_type}:{payment_entity.get('id') or hashlib.sha256(raw_body).hexdigest()[:16]}"

    existing = (
        await db.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider == "razorpay",
                WebhookEvent.provider_event_id == event_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None and existing.processing_status == "processed":
        return {"status": "duplicate_ignored", "event_id": event_id}

    evt = existing or WebhookEvent(
        provider="razorpay",
        event_type=event_type,
        provider_event_id=event_id,
        payload=payload,
        processing_status="pending",
    )
    if existing is None:
        db.add(evt)
        await db.flush()

    order_id = payment_entity.get("order_id")
    payment_id = payment_entity.get("id") or event_id

    if event_type in ("payment.captured", "order.paid") and order_id:
        tx = (
            await db.execute(
                select(PaymentTransaction).where(PaymentTransaction.provider_order_id == order_id)
            )
        ).scalar_one_or_none()
        if tx is not None:
            await fulfill_payment_transaction(db, tx, payment_id)
    elif event_type == "payment.failed" and order_id:
        tx = (
            await db.execute(
                select(PaymentTransaction).where(PaymentTransaction.provider_order_id == order_id)
            )
        ).scalar_one_or_none()
        if tx is not None and tx.status == "pending":
            tx.status = "failed"
            db.add(
                Notification(
                    user_id=tx.user_id,
                    notification_type="system",
                    title="Payment failed",
                    message="Your Razorpay payment did not complete. Please retry from Billing.",
                )
            )

    evt.processing_status = "processed"
    evt.processed_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": "processed", "event_id": event_id}


async def process_stripe_webhook(
    db: AsyncSession,
    raw_body: bytes,
    signature: str,
    event_constructor=None,
) -> dict:
    """Verify and idempotently process a Stripe webhook payload."""
    if not settings.STRIPE_WEBHOOK_SECRET and event_constructor is None:
        raise PaymentProviderNotConfiguredError("STRIPE_WEBHOOK_SECRET is not configured.")

    try:
        if event_constructor is not None:
            event = event_constructor(raw_body, signature, settings.STRIPE_WEBHOOK_SECRET)
        else:
            event = stripe.Webhook.construct_event(
                raw_body, signature, settings.STRIPE_WEBHOOK_SECRET
            )
    except Exception as exc:
        raise WebhookSignatureError(f"Invalid Stripe webhook signature: {exc}")

    event_id = event["id"]
    event_type = event["type"]

    existing = (
        await db.execute(
            select(WebhookEvent).where(
                WebhookEvent.provider == "stripe",
                WebhookEvent.provider_event_id == event_id,
            )
        )
    ).scalar_one_or_none()
    if existing is not None and existing.processing_status == "processed":
        return {"status": "duplicate_ignored", "event_id": event_id}

    evt = existing or WebhookEvent(
        provider="stripe",
        event_type=event_type,
        provider_event_id=event_id,
        payload=dict(event) if not isinstance(event, dict) else event,
        processing_status="pending",
    )
    if existing is None:
        db.add(evt)
        await db.flush()

    data_obj = (event.get("data") or {}).get("object") or {}

    if event_type == "checkout.session.completed":
        tx_id_str = (data_obj.get("metadata") or {}).get("transaction_id")
        session_id = data_obj.get("id")
        payment_id = data_obj.get("payment_intent") or session_id or event_id
        tx = None
        if tx_id_str:
            tx = (
                await db.execute(
                    select(PaymentTransaction).where(PaymentTransaction.id == uuid.UUID(tx_id_str))
                )
            ).scalar_one_or_none()
        elif session_id:
            tx = (
                await db.execute(
                    select(PaymentTransaction).where(PaymentTransaction.provider_order_id == session_id)
                )
            ).scalar_one_or_none()
        if tx is not None:
            await fulfill_payment_transaction(db, tx, str(payment_id))
    elif event_type == "invoice.payment_failed":
        sub_ref = data_obj.get("subscription")
        if sub_ref:
            sub = (
                await db.execute(
                    select(Subscription).where(Subscription.provider_subscription_id == sub_ref)
                )
            ).scalar_one_or_none()
            if sub is not None:
                sub.status = "past_due"
                db.add(
                    Notification(
                        user_id=sub.user_id,
                        notification_type="system",
                        title="Subscription payment failed",
                        message="Your subscription renewal failed and is now past due. Please update your payment method.",
                    )
                )
    elif event_type == "customer.subscription.deleted":
        sub_ref = data_obj.get("id")
        if sub_ref:
            sub = (
                await db.execute(
                    select(Subscription).where(Subscription.provider_subscription_id == sub_ref)
                )
            ).scalar_one_or_none()
            if sub is not None:
                sub.status = "cancelled"
                sub.cancelled_at = datetime.now(timezone.utc)

    evt.processing_status = "processed"
    evt.processed_at = datetime.now(timezone.utc)
    await db.commit()
    return {"status": "processed", "event_id": event_id}


async def cancel_user_subscription(
    db: AsyncSession,
    user_id: uuid.UUID,
    subscription_id: uuid.UUID,
) -> Optional[dict]:
    """Cancel an active subscription owned by user_id while preserving vault media."""
    sub = (
        await db.execute(
            select(Subscription).where(
                Subscription.id == subscription_id,
                Subscription.user_id == user_id,
            )
        )
    ).scalar_one_or_none()
    if sub is None:
        return None

    sub.status = "cancelled"
    sub.cancelled_at = datetime.now(timezone.utc)
    await db.commit()
    await db.refresh(sub)

    usage = await get_vault_usage(db, user_id, include_lists=False)
    over_quota = bool(sub.subscription_type in ("storage", "backup") and usage["over_quota"])
    if over_quota:
        db.add(
            Notification(
                user_id=user_id,
                notification_type="system",
                title="Storage over free quota",
                message="Your storage plan was cancelled. Existing files stay accessible and downloadable, but new uploads are paused until you upgrade or free up space.",
            )
        )
        await db.commit()

    return {
        "id": str(sub.id),
        "status": sub.status,
        "cancelled_at": sub.cancelled_at,
        "storage_over_quota": over_quota,
    }


async def process_monthly_credit_reset(
    db: AsyncSession,
    user_id: uuid.UUID,
    subscription_id: uuid.UUID,
    period_key: str,
) -> Optional[CreditTransaction]:
    """Idempotently credit monthly subscription allocation on renewal."""
    row = (
        await db.execute(
            select(Subscription, Plan)
            .join(Plan, Subscription.plan_id == Plan.id)
            .where(
                Subscription.id == subscription_id,
                Subscription.user_id == user_id,
                Subscription.status == "active",
                Subscription.subscription_type == "monitoring",
            )
        )
    ).first()
    if row is None:
        return None
    sub, plan = row
    if not plan.monthly_credits:
        return None

    tx = await grant_credits(
        db=db,
        user_id=user_id,
        amount=int(plan.monthly_credits),
        description=f"{plan.display_name} monthly renewal ({period_key})",
        reference_id=sub.id,
        idempotency_key=f"renewal:{sub.id}:{period_key}",
    )
    await db.commit()
    return tx
