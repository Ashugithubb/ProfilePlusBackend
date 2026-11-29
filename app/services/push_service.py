"""Browser Web Push & Email Notification Delivery Service."""
import asyncio
from datetime import datetime, time, timezone
import json
from typing import Any, Optional
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pywebpush import WebPushException, webpush
import resend
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.notification import Notification, NotificationDelivery, PushSubscription
from app.models.user import User, UserSettings


DEFAULT_NOTIFICATION_PREFS: dict[str, Any] = {
    "in_app_enabled": True,
    "change_types": ["text", "image", "numeric", "boolean"],
    "platforms": ["instagram"],
}


def get_effective_preferences(user_settings: Optional[UserSettings]) -> dict[str, Any]:
    raw = (user_settings.notification_preferences if user_settings else None) or {}
    return {
        "in_app_enabled": bool(raw.get("in_app_enabled", True)),
        "change_types": list(raw.get("change_types") or DEFAULT_NOTIFICATION_PREFS["change_types"]),
        "platforms": list(raw.get("platforms") or DEFAULT_NOTIFICATION_PREFS["platforms"]),
    }


def _parse_hhmm(value: Optional[str]) -> Optional[time]:
    if not value:
        return None
    try:
        parts = value.strip().split(":")
        if len(parts) != 2:
            return None
        return time(hour=int(parts[0]), minute=int(parts[1]))
    except (ValueError, TypeError):
        return None


def is_within_quiet_hours(
    user_settings: Optional[UserSettings],
    now_utc: Optional[datetime] = None,
) -> bool:
    """Return True if current local user time falls inside configured quiet hours."""
    if user_settings is None:
        return False
    start_t = _parse_hhmm(user_settings.quiet_hours_start)
    end_t = _parse_hhmm(user_settings.quiet_hours_end)
    if start_t is None or end_t is None or start_t == end_t:
        return False

    ref = now_utc or datetime.now(timezone.utc)
    try:
        tz = ZoneInfo(user_settings.timezone or "UTC")
    except ZoneInfoNotFoundError:
        tz = timezone.utc
    local_t = ref.astimezone(tz).time()

    if start_t < end_t:
        return start_t <= local_t < end_t
    # Overnight quiet hours (e.g. 22:00 -> 07:00)
    return local_t >= start_t or local_t < end_t


def matches_notification_filters(
    user_settings: Optional[UserSettings],
    platform: Optional[str],
    change_type: Optional[str],
) -> bool:
    """Check whether platform and change_type are enabled in user preferences."""
    prefs = get_effective_preferences(user_settings)
    if platform and platform.lower() not in [p.lower() for p in prefs["platforms"]]:
        return False
    if change_type and change_type.lower() not in [c.lower() for c in prefs["change_types"]]:
        return False
    return True


async def upsert_push_subscription(
    db: AsyncSession,
    user_id: uuid.UUID,
    endpoint: str,
    p256dh_key: str,
    auth_key: str,
    user_agent: Optional[str] = None,
) -> PushSubscription:
    """Register or reactivate a Web Push subscription for a user."""
    res = await db.execute(select(PushSubscription).where(PushSubscription.endpoint == endpoint))
    sub = res.scalar_one_or_none()
    if sub is None:
        sub = PushSubscription(
            user_id=user_id,
            endpoint=endpoint,
            p256dh_key=p256dh_key,
            auth_key=auth_key,
            user_agent=user_agent,
            is_active=True,
        )
        db.add(sub)
    else:
        sub.user_id = user_id
        sub.p256dh_key = p256dh_key
        sub.auth_key = auth_key
        sub.user_agent = user_agent or sub.user_agent
        sub.is_active = True

    settings_res = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    user_settings = settings_res.scalar_one_or_none()
    if user_settings is not None:
        user_settings.push_enabled = True

    await db.commit()
    await db.refresh(sub)
    return sub


async def deactivate_push_subscription(
    db: AsyncSession,
    user_id: uuid.UUID,
    endpoint: Optional[str] = None,
) -> int:
    """Deactivate one (or all) Web Push subscriptions for user_id."""
    stmt = select(PushSubscription).where(
        PushSubscription.user_id == user_id,
        PushSubscription.is_active.is_(True),
    )
    if endpoint:
        stmt = stmt.where(PushSubscription.endpoint == endpoint)
    subs = (await db.execute(stmt)).scalars().all()
    for sub in subs:
        sub.is_active = False

    remaining_res = await db.execute(
        select(PushSubscription.id).where(
            PushSubscription.user_id == user_id,
            PushSubscription.is_active.is_(True),
        )
    )
    if remaining_res.first() is None:
        settings_res = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
        user_settings = settings_res.scalar_one_or_none()
        if user_settings is not None:
            user_settings.push_enabled = False

    await db.commit()
    return len(subs)


def _send_webpush_sync(subscription_info: dict, payload_json: str) -> None:
    webpush(
        subscription_info=subscription_info,
        data=payload_json,
        vapid_private_key=settings.VAPID_PRIVATE_KEY,
        vapid_claims={"sub": f"mailto:{settings.VAPID_CLAIMS_EMAIL}"},
    )


async def send_web_push(
    db: AsyncSession,
    user_id: uuid.UUID,
    title: str,
    body: str,
    url: str = "/notifications",
    notification_id: Optional[uuid.UUID] = None,
    push_sender=None,
) -> list[dict]:
    """Best-effort Web Push delivery to all active subscriptions for user_id."""
    subs = (
        await db.execute(
            select(PushSubscription).where(
                PushSubscription.user_id == user_id,
                PushSubscription.is_active.is_(True),
            )
        )
    ).scalars().all()

    if not subs:
        return []

    if not settings.VAPID_PRIVATE_KEY or not settings.VAPID_PUBLIC_KEY:
        delivery = NotificationDelivery(
            user_id=user_id,
            notification_id=notification_id,
            channel="web_push",
            status="unavailable",
            error_message="VAPID keys are not configured on the server.",
        )
        db.add(delivery)
        await db.flush()
        return [{"status": "unavailable", "reason": "VAPID keys not configured"}]

    payload = json.dumps({"title": title, "body": body, "url": url})
    sender = push_sender or _send_webpush_sync
    results: list[dict] = []

    for sub in subs:
        sub_info = {
            "endpoint": sub.endpoint,
            "keys": {"p256dh": sub.p256dh_key, "auth": sub.auth_key},
        }
        try:
            await asyncio.to_thread(sender, sub_info, payload)
            db.add(
                NotificationDelivery(
                    user_id=user_id,
                    notification_id=notification_id,
                    push_subscription_id=sub.id,
                    channel="web_push",
                    status="sent",
                )
            )
            results.append({"subscription_id": str(sub.id), "status": "sent"})
        except WebPushException as exc:
            status_code = getattr(exc.response, "status_code", None)
            if status_code in (404, 410):
                sub.is_active = False
                delivery_status = "expired"
            else:
                delivery_status = "failed"
            db.add(
                NotificationDelivery(
                    user_id=user_id,
                    notification_id=notification_id,
                    push_subscription_id=sub.id,
                    channel="web_push",
                    status=delivery_status,
                    error_message=str(exc)[:400],
                )
            )
            results.append({"subscription_id": str(sub.id), "status": delivery_status})
        except Exception as exc:
            db.add(
                NotificationDelivery(
                    user_id=user_id,
                    notification_id=notification_id,
                    push_subscription_id=sub.id,
                    channel="web_push",
                    status="failed",
                    error_message=str(exc)[:400],
                )
            )
            results.append({"subscription_id": str(sub.id), "status": "failed"})

    await db.flush()
    return results


async def send_email_alert(
    db: AsyncSession,
    user: User,
    title: str,
    body: str,
    notification_id: Optional[uuid.UUID] = None,
) -> dict:
    """Best-effort transactional email alert via Resend."""
    if not settings.RESEND_API_KEY:
        db.add(
            NotificationDelivery(
                user_id=user.id,
                notification_id=notification_id,
                channel="email",
                status="unavailable",
                error_message="RESEND_API_KEY is not configured.",
            )
        )
        await db.flush()
        return {"status": "unavailable"}

    try:
        resend.api_key = settings.RESEND_API_KEY
        await asyncio.to_thread(
            resend.Emails.send,
            {
                "from": settings.FROM_EMAIL,
                "to": [user.email],
                "subject": f"ProfilePulse: {title}",
                "text": f"{title}\n\n{body}\n\nOpen ProfilePulse to view details.",
            },
        )
        db.add(
            NotificationDelivery(
                user_id=user.id,
                notification_id=notification_id,
                channel="email",
                status="sent",
            )
        )
        await db.flush()
        return {"status": "sent"}
    except Exception as exc:
        db.add(
            NotificationDelivery(
                user_id=user.id,
                notification_id=notification_id,
                channel="email",
                status="failed",
                error_message=str(exc)[:400],
            )
        )
        await db.flush()
        return {"status": "failed", "error": str(exc)}


async def dispatch_external_notifications(
    db: AsyncSession,
    user_id: uuid.UUID,
    notifications: list[tuple[Notification, Optional[str], Optional[str], str]],
    now_utc: Optional[datetime] = None,
    push_sender=None,
) -> None:
    """Deliver browser push & email for newly created notifications respecting preferences & quiet hours.

    Each tuple is (Notification, platform, change_type, target_url).
    """
    if not notifications:
        return

    user_res = await db.execute(select(User).where(User.id == user_id))
    user = user_res.scalar_one_or_none()
    settings_res = await db.execute(select(UserSettings).where(UserSettings.user_id == user_id))
    user_settings = settings_res.scalar_one_or_none()

    if user_settings is None:
        return

    quiet = is_within_quiet_hours(user_settings, now_utc=now_utc)

    for notif, platform, change_type, target_url in notifications:
        if not matches_notification_filters(user_settings, platform, change_type):
            continue

        if quiet:
            if user_settings.push_enabled or user_settings.email_enabled:
                db.add(
                    NotificationDelivery(
                        user_id=user_id,
                        notification_id=notif.id,
                        channel="web_push" if user_settings.push_enabled else "email",
                        status="skipped_quiet_hours",
                    )
                )
            continue

        if user_settings.push_enabled:
            await send_web_push(
                db=db,
                user_id=user_id,
                title=notif.title,
                body=notif.message,
                url=target_url,
                notification_id=notif.id,
                push_sender=push_sender,
            )

        if user_settings.email_enabled and user is not None:
            await send_email_alert(
                db=db,
                user=user,
                title=notif.title,
                body=notif.message,
                notification_id=notif.id,
            )

    await db.flush()
