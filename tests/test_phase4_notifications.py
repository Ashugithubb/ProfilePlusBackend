"""Phase 4 Notification Centre tests: creation, filtering, read/unread toggles, delete, and isolation."""
from datetime import datetime, timezone
import uuid

import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.database import Base
from app.models.monitoring import MonitoredProfile, ProfileChange
from app.models.notification import Notification
from app.models.user import User, UserSettings
from app.services.notification_service import (
    delete_notification,
    get_unread_count,
    list_notifications,
    mark_all_notifications_read,
    set_notification_read_status,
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


@pytest.mark.asyncio
async def test_notification_centre_crud_filters_and_isolation(db_session: AsyncSession):
    u1 = uuid.uuid4()
    u2 = uuid.uuid4()
    db_session.add_all([
        User(id=u1, email="n1@example.com"),
        UserSettings(user_id=u1),
        User(id=u2, email="n2@example.com"),
        UserSettings(user_id=u2),
    ])

    prof_id = uuid.uuid4()
    db_session.add(
        MonitoredProfile(
            id=prof_id,
            user_id=u1,
            platform="instagram",
            username="target_acc",
            profile_pic_url="https://example.com/dp.jpg",
        )
    )

    ch_id = uuid.uuid4()
    db_session.add(
        ProfileChange(
            id=ch_id,
            user_id=u1,
            profile_id=prof_id,
            platform="instagram",
            change_type="image",
            field_name="profile_pic",
            detected_at=datetime.now(timezone.utc),
        )
    )

    n1_id = uuid.uuid4()
    n2_id = uuid.uuid4()
    u2_notif_id = uuid.uuid4()
    db_session.add_all([
        Notification(
            id=n1_id,
            user_id=u1,
            change_id=ch_id,
            notification_type="profile_change",
            title="Profile picture changed",
            message="Instagram profile @target_acc updated its profile picture.",
            is_read=False,
        ),
        Notification(
            id=n2_id,
            user_id=u1,
            notification_type="credit_alert",
            title="80% of credits used",
            message="Only 20% remaining.",
            is_read=False,
        ),
        Notification(
            id=u2_notif_id,
            user_id=u2,
            notification_type="system",
            title="Private to u2",
            message="User 2 notification",
            is_read=False,
        ),
    ])
    await db_session.commit()

    # Initial unread count & joined profile metadata
    assert await get_unread_count(db_session, u1) == 2
    res = await list_notifications(db_session, u1)
    assert res["total"] == 2
    assert res["unread_count"] == 2
    change_notif = next(item for item in res["items"] if item["id"] == str(n1_id))
    assert change_notif["username"] == "target_acc"
    assert change_notif["platform"] == "instagram"
    assert change_notif["change_type"] == "image"

    # Filter by notification_type and unread_only
    credit_only = await list_notifications(db_session, u1, notification_type="credit_alert")
    assert credit_only["total"] == 1

    # Mark single notification read and back to unread
    updated = await set_notification_read_status(db_session, u1, n1_id, True)
    assert updated is not None and updated.is_read is True and updated.read_at is not None
    assert await get_unread_count(db_session, u1) == 1

    unread_filtered = await list_notifications(db_session, u1, unread_only=True)
    assert unread_filtered["total"] == 1

    reverted = await set_notification_read_status(db_session, u1, n1_id, False)
    assert reverted is not None and reverted.is_read is False and reverted.read_at is None
    assert await get_unread_count(db_session, u1) == 2

    # Mark all read
    marked = await mark_all_notifications_read(db_session, u1)
    assert marked == 2
    assert await get_unread_count(db_session, u1) == 0

    # Cross-user isolation: u1 cannot modify or delete u2's notification
    assert await set_notification_read_status(db_session, u1, u2_notif_id, True) is None
    assert await delete_notification(db_session, u1, u2_notif_id) is False
    assert await get_unread_count(db_session, u2) == 1

    # Delete u1's own notification
    assert await delete_notification(db_session, u1, n2_id) is True
    assert (await list_notifications(db_session, u1))["total"] == 1
