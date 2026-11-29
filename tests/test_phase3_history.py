"""Phase 3 Activity History tests: filtering, diffs, retention expiration, export, and vault isolation."""
from datetime import datetime, timedelta, timezone
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.database import Base
from app.models.monitoring import MonitoredProfile, ProfileChange
from app.models.user import User, UserSettings
from app.models.vault import VaultFile
from app.services.history_service import (
    cleanup_expired_history,
    format_history_export,
    get_history_item,
    list_activity_history,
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
async def test_history_filtering_isolation_and_retention(db_session: AsyncSession):
    u1 = uuid.uuid4()
    u2 = uuid.uuid4()
    db_session.add_all([
        User(id=u1, email="u1@example.com"),
        UserSettings(user_id=u1),
        User(id=u2, email="u2@example.com"),
        UserSettings(user_id=u2),
    ])

    p1_id = uuid.uuid4()
    p2_id = uuid.uuid4()
    db_session.add_all([
        MonitoredProfile(id=p1_id, user_id=u1, platform="instagram", username="alice_pub", profile_url="https://www.instagram.com/alice_pub/"),
        MonitoredProfile(id=p2_id, user_id=u2, platform="instagram", username="bob_pub", profile_url="https://www.instagram.com/bob_pub/"),
    ])

    now = datetime.now(timezone.utc)
    recent_id = uuid.uuid4()
    expired_id = uuid.uuid4()
    other_user_change_id = uuid.uuid4()

    db_session.add_all([
        ProfileChange(
            id=recent_id,
            user_id=u1,
            profile_id=p1_id,
            platform="instagram",
            change_type="text",
            field_name="biography",
            old_value="Old bio text",
            new_value="New bio text!",
            detected_at=now - timedelta(days=2),
        ),
        ProfileChange(
            id=uuid.uuid4(),
            user_id=u1,
            profile_id=p1_id,
            platform="instagram",
            change_type="numeric",
            field_name="followers_count",
            old_value="100",
            new_value="125",
            detected_at=now - timedelta(days=1),
        ),
        ProfileChange(
            id=expired_id,
            user_id=u1,
            profile_id=p1_id,
            platform="instagram",
            change_type="text",
            field_name="display_name",
            old_value="Very Old",
            new_value="Still Expired",
            detected_at=now - timedelta(days=12),  # > Free 7-day retention
        ),
        ProfileChange(
            id=other_user_change_id,
            user_id=u2,
            profile_id=p2_id,
            platform="instagram",
            change_type="text",
            field_name="biography",
            old_value="Bob old",
            new_value="Bob new",
            detected_at=now - timedelta(hours=5),
        ),
    ])

    # Vault media linked to expired change should survive history cleanup
    vault_id = uuid.uuid4()
    db_session.add(
        VaultFile(
            id=vault_id,
            user_id=u1,
            file_name="saved_dp.jpg",
            file_type="image",
            mime_type="image/jpeg",
            file_size_bytes=2048,
            storage_object_key="vault/u1/saved_dp.jpg",
            source_change_id=expired_id,
        )
    )
    await db_session.commit()

    # Only 2 recent changes for u1 should appear (expired & u2's excluded)
    res = await list_activity_history(db_session, u1)
    assert res["total"] == 2
    assert res["retention_days"] == 7
    assert res["export_allowed"] is False

    # Filter by search and change_type
    filtered = await list_activity_history(db_session, u1, change_type="text", search="bio")
    assert filtered["total"] == 1
    assert filtered["items"][0]["diff_segments"] is not None

    # Cross-user access returns None
    assert await get_history_item(db_session, u1, other_user_change_id) is None
    assert await get_history_item(db_session, u1, recent_id) is not None

    # Export formatting (CSV & JSON)
    csv_body, csv_mime, csv_ext = format_history_export(res["items"], "csv")
    assert csv_ext == "csv" and "biography" in csv_body
    json_body, json_mime, json_ext = format_history_export(res["items"], "json")
    assert json_ext == "json" and "alice_pub" in json_body

    # Retention cleanup purges expired change while preserving VaultFile
    deleted_count = await cleanup_expired_history(db_session)
    assert deleted_count == 1
    vault_file = (await db_session.execute(select(VaultFile).where(VaultFile.id == vault_id))).scalar_one_or_none()
    assert vault_file is not None
