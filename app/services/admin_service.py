"""Admin Dashboard Service — aggregate metrics, job diagnostics, blocklist, and privacy-safe user listing."""
from datetime import datetime, timedelta, timezone
from typing import Optional
import uuid

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.billing import AuditLog, CreditTransaction, PaymentTransaction, Subscription
from app.models.monitoring import BlockedHandle, MonitoredProfile, MonitoringJob, ProfileChange
from app.models.notification import NotificationDelivery
from app.models.user import Plan, User
from app.models.vault import VaultFile
from app.services.billing_service import is_razorpay_configured, is_stripe_configured
from app.services.platform_adapter import get_instagram_adapter, parse_profile_input


async def get_admin_metrics(db: AsyncSession) -> dict:
    """Compute platform-wide KPIs without exposing any private user media."""
    now = datetime.now(timezone.utc)
    thirty_days_ago = now - timedelta(days=30)

    total_users = int((await db.execute(select(func.count()).select_from(User))).scalar_one() or 0)
    active_users = int(
        (
            await db.execute(
                select(func.count(func.distinct(MonitoringJob.user_id))).where(
                    MonitoringJob.started_at >= thirty_days_ago
                )
            )
        ).scalar_one()
        or 0
    )

    paid_rows = (
        await db.execute(
            select(Subscription.user_id, Plan.price_inr_paise, Plan.price_usd_cents)
            .join(Plan, Subscription.plan_id == Plan.id)
            .where(Subscription.status == "active", Plan.price_inr_paise > 0)
        )
    ).all()
    paid_users = len({row[0] for row in paid_rows})
    mrr_inr_paise = sum(int(row[1] or 0) for row in paid_rows)
    mrr_usd_cents = sum(int(row[2] or 0) for row in paid_rows)

    total_checks = int((await db.execute(select(func.count()).select_from(MonitoringJob))).scalar_one() or 0)
    succeeded_checks = int(
        (
            await db.execute(
                select(func.count()).select_from(MonitoringJob).where(MonitoringJob.status == "succeeded")
            )
        ).scalar_one()
        or 0
    )
    failed_checks = int(
        (
            await db.execute(
                select(func.count()).select_from(MonitoringJob).where(MonitoringJob.status == "failed")
            )
        ).scalar_one()
        or 0
    )
    changes_detected = int((await db.execute(select(func.count()).select_from(ProfileChange))).scalar_one() or 0)
    total_stored_bytes = int(
        (await db.execute(select(func.coalesce(func.sum(VaultFile.file_size_bytes), 0)))).scalar_one() or 0
    )
    total_vault_files = int((await db.execute(select(func.count()).select_from(VaultFile))).scalar_one() or 0)

    # Notification delivery breakdown
    delivery_rows = (
        await db.execute(
            select(NotificationDelivery.status, func.count(NotificationDelivery.id)).group_by(
                NotificationDelivery.status
            )
        )
    ).all()
    delivery_stats = {status_name: int(cnt) for status_name, cnt in delivery_rows}

    # Payment revenue totals
    revenue_rows = (
        await db.execute(
            select(PaymentTransaction.currency, func.coalesce(func.sum(PaymentTransaction.amount_minor), 0))
            .where(PaymentTransaction.status == "succeeded")
            .group_by(PaymentTransaction.currency)
        )
    ).all()
    revenue = {curr: int(amt) for curr, amt in revenue_rows}

    return {
        "total_users": total_users,
        "active_users_30d": active_users,
        "paid_users": paid_users,
        "mrr_inr_paise": mrr_inr_paise,
        "mrr_usd_cents": mrr_usd_cents,
        "total_checks": total_checks,
        "succeeded_checks": succeeded_checks,
        "failed_checks": failed_checks,
        "changes_detected": changes_detected,
        "total_stored_bytes": total_stored_bytes,
        "total_vault_files": total_vault_files,
        "delivery_stats": delivery_stats,
        "revenue_by_currency": revenue,
    }


async def list_admin_users(db: AsyncSession, limit: int = 50, offset: int = 0) -> list[dict]:
    """List users with aggregate resource counts (no private media exposure)."""
    users = (
        await db.execute(select(User).order_by(User.created_at.desc()).limit(limit).offset(offset))
    ).scalars().all()

    results = []
    for u in users:
        prof_cnt = int(
            (
                await db.execute(
                    select(func.count())
                    .select_from(MonitoredProfile)
                    .where(MonitoredProfile.user_id == u.id, MonitoredProfile.status != "removed")
                )
            ).scalar_one()
            or 0
        )
        storage_bytes = int(
            (
                await db.execute(
                    select(func.coalesce(func.sum(VaultFile.file_size_bytes), 0)).where(VaultFile.user_id == u.id)
                )
            ).scalar_one()
            or 0
        )
        bal = (
            await db.execute(
                select(CreditTransaction.balance_after)
                .where(CreditTransaction.user_id == u.id)
                .order_by(CreditTransaction.created_at.desc(), CreditTransaction.id.desc())
                .limit(1)
            )
        ).scalar_one_or_none() or 0

        results.append(
            {
                "id": str(u.id),
                "email": u.email,
                "full_name": u.full_name,
                "is_admin": bool(u.is_admin),
                "email_verified": bool(u.email_verified),
                "auth_provider": u.auth_provider,
                "profile_count": prof_cnt,
                "credit_balance": int(bal),
                "storage_bytes": storage_bytes,
                "created_at": u.created_at,
            }
        )
    return results


async def list_admin_jobs(
    db: AsyncSession,
    status_filter: Optional[str] = None,
    limit: int = 50,
) -> list[dict]:
    """List recent monitoring jobs and platform errors."""
    stmt = select(MonitoringJob, MonitoredProfile).outerjoin(
        MonitoredProfile, MonitoringJob.profile_id == MonitoredProfile.id
    )
    if status_filter and status_filter != "all":
        stmt = stmt.where(MonitoringJob.status == status_filter)
    rows = (await db.execute(stmt.order_by(MonitoringJob.started_at.desc()).limit(limit))).all()

    return [
        {
            "id": str(job.id),
            "profile_id": str(job.profile_id),
            "username": prof.username if prof else "unknown",
            "status": job.status,
            "data_source": job.data_source,
            "credits_charged": job.credits_charged,
            "changes_detected": job.changes_detected,
            "duration_ms": job.duration_ms,
            "error_message": job.error_message,
            "started_at": job.started_at,
            "completed_at": job.completed_at,
        }
        for job, prof in rows
    ]


async def list_admin_transactions(db: AsyncSession, limit: int = 50) -> list[dict]:
    """List recent payment transactions for admin review."""
    rows = (
        await db.execute(
            select(PaymentTransaction, User)
            .join(User, PaymentTransaction.user_id == User.id)
            .order_by(PaymentTransaction.created_at.desc())
            .limit(limit)
        )
    ).all()
    return [
        {
            "id": str(tx.id),
            "user_email": user.email,
            "purchase_type": tx.purchase_type,
            "reference_code": tx.reference_code,
            "provider": tx.provider,
            "amount_minor": tx.amount_minor,
            "currency": tx.currency,
            "status": tx.status,
            "invoice_number": tx.invoice_number,
            "created_at": tx.created_at,
        }
        for tx, user in rows
    ]


async def register_handle_opt_out(
    db: AsyncSession,
    platform: str,
    raw_handle: str,
    reason: Optional[str] = None,
    requested_by_email: Optional[str] = None,
    actor_user_id: Optional[uuid.UUID] = None,
) -> dict:
    """Add a handle to blocked_handles and pause any active monitoring on it."""
    norm_platform, username, _ = parse_profile_input(platform, raw_handle)
    existing = (
        await db.execute(
            select(BlockedHandle).where(
                BlockedHandle.platform == norm_platform,
                BlockedHandle.username == username,
            )
        )
    ).scalar_one_or_none()

    if existing is None:
        existing = BlockedHandle(
            platform=norm_platform,
            username=username,
            reason=reason,
            requested_by_email=requested_by_email,
        )
        db.add(existing)
        await db.flush()

    # Pause any active monitored profiles for this handle
    matching = (
        await db.execute(
            select(MonitoredProfile).where(
                MonitoredProfile.platform == norm_platform,
                MonitoredProfile.username == username,
                MonitoredProfile.status == "active",
            )
        )
    ).scalars().all()
    paused_count = 0
    for prof in matching:
        prof.status = "paused"
        prof.error_message = "Handle opted out of monitoring."
        paused_count += 1

    db.add(
        AuditLog(
            user_id=actor_user_id,
            action="handle_opted_out",
            resource_type="blocked_handle",
            resource_id=existing.id,
            details={"platform": norm_platform, "username": username, "paused_profiles": paused_count},
        )
    )
    await db.commit()
    await db.refresh(existing)
    return {
        "id": str(existing.id),
        "platform": existing.platform,
        "username": existing.username,
        "reason": existing.reason,
        "paused_profiles": paused_count,
        "created_at": existing.created_at,
    }


async def get_system_health_status() -> dict:
    """Summarize backend integration readiness."""
    ig_adapter = get_instagram_adapter()
    return {
        "instagram_provider_configured": ig_adapter.is_configured(),
        "razorpay_configured": is_razorpay_configured(),
        "stripe_configured": is_stripe_configured(),
        "vapid_push_configured": bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY),
        "email_configured": bool(settings.RESEND_API_KEY),
        "r2_storage_configured": bool(settings.R2_ENDPOINT_URL and settings.R2_ACCESS_KEY_ID),
    }
