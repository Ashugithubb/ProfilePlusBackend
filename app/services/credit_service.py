"""Transaction-safe Monitoring Credit Ledger and Usage Calculator."""
from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import func, literal, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.billing import CreditTransaction, Subscription
from app.models.monitoring import MonitoredProfile
from app.models.notification import Notification
from app.models.user import Plan


FREQUENCY_SECONDS: dict[str, int] = {
    "30m": 30 * 60,
    "1h": 60 * 60,
    "2h": 2 * 60 * 60,
    "4h": 4 * 60 * 60,
    "6h": 6 * 60 * 60,
    "12h": 12 * 60 * 60,
    "24h": 24 * 60 * 60,
}

FREQUENCY_LABELS: dict[str, str] = {
    "30m": "Every 30 minutes",
    "1h": "Every 1 hour",
    "2h": "Every 2 hours",
    "4h": "Every 4 hours",
    "6h": "Every 6 hours",
    "12h": "Every 12 hours",
    "24h": "Every 24 hours",
}


class InsufficientCreditsError(Exception):
    """Raised when a user does not have enough monitoring credits."""


def validate_frequency(frequency: str) -> str:
    freq = (frequency or "").strip().lower()
    if freq not in FREQUENCY_SECONDS:
        raise ValueError(
            f"Invalid monitoring frequency '{frequency}'. Allowed: {', '.join(FREQUENCY_SECONDS.keys())}"
        )
    return freq


def estimate_monthly_credits(frequency: str, profile_count: int = 1) -> dict[str, int]:
    """Calculate estimated checks per day and 30-day credit consumption."""
    freq = validate_frequency(frequency)
    checks_per_day = 86400 // FREQUENCY_SECONDS[freq]
    monthly_credits = checks_per_day * 30 * max(profile_count, 1)
    return {
        "checks_per_day": checks_per_day,
        "monthly_credits": monthly_credits,
    }


async def get_user_plan_limits(db: AsyncSession, user_id: uuid.UUID) -> dict[str, int | str]:
    """Return active monitoring plan limits, defaulting to Free plan."""
    result = await db.execute(
        select(Plan)
        .join(Subscription, Subscription.plan_id == Plan.id)
        .where(
            Subscription.user_id == user_id,
            Subscription.subscription_type == "monitoring",
            Subscription.status == "active",
        )
        .order_by(Subscription.created_at.desc())
        .limit(1)
    )
    plan = result.scalar_one_or_none()
    if plan:
        return {
            "plan_name": plan.display_name,
            "monthly_credits": plan.monthly_credits or settings.FREE_MONTHLY_CREDITS,
            "max_profiles": plan.max_profiles or settings.FREE_MAX_PROFILES,
            "history_retention_days": plan.history_retention_days or settings.FREE_HISTORY_RETENTION_DAYS,
        }
    return {
        "plan_name": "Free",
        "monthly_credits": settings.FREE_MONTHLY_CREDITS,
        "max_profiles": settings.FREE_MAX_PROFILES,
        "history_retention_days": settings.FREE_HISTORY_RETENTION_DAYS,
    }


async def get_credit_balance(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Return latest ledger balance for a user."""
    result = await db.execute(
        select(CreditTransaction.balance_after)
        .where(CreditTransaction.user_id == user_id)
        .order_by(CreditTransaction.created_at.desc(), CreditTransaction.id.desc())
        .limit(1)
    )
    balance = result.scalar_one_or_none()
    return balance if balance is not None else 0


async def get_credits_and_plan_limits(
    db: AsyncSession, user_id: uuid.UUID
) -> tuple[int, dict[str, int | str]]:
    """Fetch credit balance and active monitoring plan limits in one DB round-trip."""
    credit_subq = (
        select(CreditTransaction.balance_after)
        .where(CreditTransaction.user_id == user_id)
        .order_by(CreditTransaction.created_at.desc(), CreditTransaction.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    plan_cte = (
        select(
            Plan.display_name,
            Plan.monthly_credits,
            Plan.max_profiles,
            Plan.history_retention_days,
        )
        .join(Subscription, Subscription.plan_id == Plan.id)
        .where(
            Subscription.user_id == user_id,
            Subscription.subscription_type == "monitoring",
            Subscription.status == "active",
        )
        .order_by(Subscription.created_at.desc())
        .limit(1)
        .subquery()
    )
    dummy = select(literal(1).label("one")).subquery()
    row = (
        await db.execute(
            select(
                credit_subq.label("balance"),
                plan_cte.c.display_name,
                plan_cte.c.monthly_credits,
                plan_cte.c.max_profiles,
                plan_cte.c.history_retention_days,
            )
            .select_from(dummy)
            .outerjoin(plan_cte, true())
        )
    ).one()

    return (
        int(row.balance if row.balance is not None else 0),
        {
            "plan_name": row.display_name or "Free",
            "monthly_credits": row.monthly_credits or settings.FREE_MONTHLY_CREDITS,
            "max_profiles": row.max_profiles or settings.FREE_MAX_PROFILES,
            "history_retention_days": row.history_retention_days or settings.FREE_HISTORY_RETENTION_DAYS,
        },
    )


async def get_credit_summary(db: AsyncSession, user_id: uuid.UUID) -> dict[str, int | str]:
    """Return balance, monthly allocation, top-ups, and usage totals."""
    limits = await get_user_plan_limits(db, user_id)
    balance = await get_credit_balance(db, user_id)

    used_res = await db.execute(
        select(func.coalesce(func.sum(CreditTransaction.credits), 0)).where(
            CreditTransaction.user_id == user_id,
            CreditTransaction.transaction_type == "debit",
        )
    )
    used_total = abs(int(used_res.scalar_one() or 0))

    credited_res = await db.execute(
        select(func.coalesce(func.sum(CreditTransaction.credits), 0)).where(
            CreditTransaction.user_id == user_id,
            CreditTransaction.transaction_type == "credit",
        )
    )
    credited_total = int(credited_res.scalar_one() or 0)
    monthly_alloc = int(limits["monthly_credits"])
    topup = max(0, credited_total - monthly_alloc)

    return {
        "plan_name": str(limits["plan_name"]),
        "max_profiles": int(limits["max_profiles"]),
        "balance": balance,
        "monthly": monthly_alloc,
        "topup": topup,
        "used": used_total,
    }


async def _maybe_create_threshold_alert(
    db: AsyncSession,
    user_id: uuid.UUID,
    prev_balance: int,
    new_balance: int,
    allocated: int,
) -> None:
    """Create 50%, 80%, and 100% credit consumption notifications and pause on exhaustion."""
    if allocated <= 0:
        return

    thresholds = [
        (0.50, "50% of monitoring credits used", "You have used 50% of your monitoring credits."),
        (0.20, "80% of monitoring credits used", "Only 20% of your monitoring credits remain."),
    ]
    for remaining_ratio, title, message in thresholds:
        cutoff = max(1, int(allocated * remaining_ratio))
        if prev_balance > cutoff >= new_balance > 0:
            db.add(
                Notification(
                    user_id=user_id,
                    notification_type="credit_alert",
                    title=title,
                    message=message,
                )
            )

    if prev_balance > 0 and new_balance <= 0:
        db.add(
            Notification(
                user_id=user_id,
                notification_type="credit_alert",
                title="Monitoring credits exhausted",
                message="Your monitoring credits have reached 0. Active profiles have been paused until you top up or upgrade.",
            )
        )
        # Pause all active profiles when credits reach 0
        active_profiles = await db.execute(
            select(MonitoredProfile).where(
                MonitoredProfile.user_id == user_id,
                MonitoredProfile.status == "active",
            )
        )
        for profile in active_profiles.scalars():
            profile.status = "paused_no_credits"


async def grant_credits(
    db: AsyncSession,
    user_id: uuid.UUID,
    amount: int,
    description: str,
    idempotency_key: str,
    reference_id: Optional[uuid.UUID] = None,
) -> CreditTransaction:
    """Idempotently credit a user's ledger."""
    if amount <= 0:
        raise ValueError("Credit amount must be positive.")

    existing_res = await db.execute(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == idempotency_key)
    )
    existing = existing_res.scalar_one_or_none()
    if existing is not None:
        return existing

    current_res = await db.execute(
        select(CreditTransaction.balance_after)
        .where(CreditTransaction.user_id == user_id)
        .order_by(CreditTransaction.created_at.desc(), CreditTransaction.id.desc())
        .limit(1)
        .with_for_update()
    )
    prev_balance = current_res.scalar_one_or_none() or 0
    new_balance = prev_balance + amount

    tx = CreditTransaction(
        user_id=user_id,
        transaction_type="credit",
        credits=amount,
        balance_after=new_balance,
        description=description,
        reference_id=reference_id,
        idempotency_key=idempotency_key,
        created_at=datetime.now(timezone.utc),
    )
    db.add(tx)
    await db.flush()
    return tx


async def deduct_credit(
    db: AsyncSession,
    user_id: uuid.UUID,
    amount: int,
    description: str,
    idempotency_key: str,
    reference_id: Optional[uuid.UUID] = None,
) -> CreditTransaction:
    """Atomically and idempotently deduct monitoring credits."""
    if amount <= 0:
        raise ValueError("Deduction amount must be positive.")

    existing_res = await db.execute(
        select(CreditTransaction).where(CreditTransaction.idempotency_key == idempotency_key)
    )
    existing = existing_res.scalar_one_or_none()
    if existing is not None:
        return existing

    current_res = await db.execute(
        select(CreditTransaction.balance_after)
        .where(CreditTransaction.user_id == user_id)
        .order_by(CreditTransaction.created_at.desc(), CreditTransaction.id.desc())
        .limit(1)
        .with_for_update()
    )
    prev_balance = current_res.scalar_one_or_none() or 0
    if prev_balance < amount:
        raise InsufficientCreditsError("Insufficient monitoring credits.")

    new_balance = prev_balance - amount
    tx = CreditTransaction(
        user_id=user_id,
        transaction_type="debit",
        credits=-amount,
        balance_after=new_balance,
        description=description,
        reference_id=reference_id,
        idempotency_key=idempotency_key,
        created_at=datetime.now(timezone.utc),
    )
    db.add(tx)

    limits = await get_user_plan_limits(db, user_id)
    await _maybe_create_threshold_alert(
        db=db,
        user_id=user_id,
        prev_balance=prev_balance,
        new_balance=new_balance,
        allocated=int(limits["monthly_credits"]),
    )
    await db.flush()
    return tx
