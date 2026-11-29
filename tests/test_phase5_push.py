"""Phase 5 Browser Push & Notification Preferences tests."""
from datetime import datetime, timezone
from types import SimpleNamespace
import uuid

from pywebpush import WebPushException
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.config import settings
from app.core.database import Base
from app.models.notification import Notification, NotificationDelivery, PushSubscription
from app.models.user import User, UserSettings
from app.services.push_service import (
    deactivate_push_subscription,
    dispatch_external_notifications,
    is_within_quiet_hours,
    matches_notification_filters,
    send_web_push,
    upsert_push_subscription,
)


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_for_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session
    await engine.dispose()


def test_quiet_hours_and_filters():
    # Overnight quiet hours: 22:00 - 07:00 UTC
    s = UserSettings(
        user_id=uuid.uuid4(),
        quiet_hours_start="22:00",
        quiet_hours_end="07:00",
        timezone="UTC",
        notification_preferences={
            "in_app_enabled": True,
            "change_types": ["image", "text"],
            "platforms": ["instagram"],
        },
    )
    assert is_within_quiet_hours(s, datetime(2026, 11, 29, 23, 30, tzinfo=timezone.utc)) is True
    assert is_within_quiet_hours(s, datetime(2026, 11, 29, 5, 15, tzinfo=timezone.utc)) is True
    assert is_within_quiet_hours(s, datetime(2026, 11, 29, 14, 0, tzinfo=timezone.utc)) is False

    assert matches_notification_filters(s, "instagram", "image") is True
    assert matches_notification_filters(s, "instagram", "numeric") is False
    assert matches_notification_filters(s, "snapchat", "image") is False


@pytest.mark.asyncio
async def test_push_subscription_lifecycle_and_expired_handling(db_session: AsyncSession, monkeypatch):
    uid = uuid.uuid4()
    db_session.add(User(id=uid, email="push@example.com"))
    db_session.add(UserSettings(user_id=uid, email_enabled=False))
    await db_session.commit()

    sub = await upsert_push_subscription(
        db=db_session,
        user_id=uid,
        endpoint="https://fcm.googleapis.com/fcm/send/demo-endpoint",
        p256dh_key="demo-p256dh",
        auth_key="demo-auth",
        user_agent="pytest",
    )
    assert sub.is_active is True

    # Missing VAPID keys honestly logs 'unavailable'
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "")
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "")
    unavail = await send_web_push(db_session, uid, "Title", "Body")
    assert unavail[0]["status"] == "unavailable"

    # Configured VAPID + successful push
    monkeypatch.setattr(settings, "VAPID_PUBLIC_KEY", "test-pub")
    monkeypatch.setattr(settings, "VAPID_PRIVATE_KEY", "test-priv")
    sent_payloads = []
    ok = await send_web_push(
        db_session,
        uid,
        "Profile updated",
        "@demo changed DP",
        push_sender=lambda info, payload: sent_payloads.append((info, payload)),
    )
    assert ok[0]["status"] == "sent"
    assert len(sent_payloads) == 1

    # Expired subscription (HTTP 410) automatically deactivates subscription
    def raise_410(info, payload):
        raise WebPushException("Gone", response=SimpleNamespace(status_code=410))

    expired_res = await send_web_push(db_session, uid, "Title", "Body", push_sender=raise_410)
    assert expired_res[0]["status"] == "expired"
    await db_session.refresh(sub)
    assert sub.is_active is False

    # Re-subscribe and test quiet hours suppression
    sub2 = await upsert_push_subscription(db_session, uid, "https://push.example/2", "k2", "a2")
    s_row = (await db_session.execute(select(UserSettings).where(UserSettings.user_id == uid))).scalar_one()
    s_row.quiet_hours_start = "22:00"
    s_row.quiet_hours_end = "07:00"
    s_row.timezone = "UTC"
    notif = Notification(
        user_id=uid,
        notification_type="profile_change",
        title="Quiet test",
        message="Bio updated",
    )
    db_session.add(notif)
    await db_session.commit()

    await dispatch_external_notifications(
        db_session,
        uid,
        [(notif, "instagram", "text", "/profiles/1")],
        now_utc=datetime(2026, 11, 29, 23, 0, tzinfo=timezone.utc),
    )
    await db_session.commit()

    deliveries = (await db_session.execute(select(NotificationDelivery))).scalars().all()
    assert any(d.status == "skipped_quiet_hours" for d in deliveries)

    deactivated = await deactivate_push_subscription(db_session, uid, sub2.endpoint)
    assert deactivated == 1
