"""Phase 10 tests: Admin authorization, aggregate metrics (no private media), opt-out, GDPR export, and security headers."""
import uuid

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.auth import get_current_user_id
from app.core.database import Base, get_db
from app.main import app as fastapi_app
from app.models.monitoring import MonitoredProfile, MonitoringJob
from app.models.user import User, UserSettings
from app.models.vault import VaultFile
from app.services.admin_service import get_admin_metrics, register_handle_opt_out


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
async def test_admin_metrics_opt_out_and_privacy(db_session: AsyncSession):
    regular_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    db_session.add_all([
        User(id=regular_id, email="user@example.com", is_admin=False),
        UserSettings(user_id=regular_id),
        User(id=admin_id, email="admin@example.com", is_admin=True),
        UserSettings(user_id=admin_id),
    ])

    prof = MonitoredProfile(
        user_id=regular_id,
        platform="instagram",
        username="public_creator",
        status="active",
    )
    db_session.add(prof)
    await db_session.flush()

    db_session.add(
        MonitoringJob(
            profile_id=prof.id,
            user_id=regular_id,
            status="succeeded",
            idempotency_key="job-1",
            credits_charged=1,
        )
    )
    db_session.add(
        VaultFile(
            user_id=regular_id,
            file_name="secret.jpg",
            file_type="image",
            mime_type="image/jpeg",
            file_size_bytes=4096,
            storage_object_key="vault/secret.jpg",
        )
    )
    await db_session.commit()

    # Metrics return aggregates without exposing private media keys/filenames
    metrics = await get_admin_metrics(db_session)
    assert metrics["total_users"] == 2
    assert metrics["total_checks"] == 1
    assert metrics["total_stored_bytes"] == 4096
    assert "secret.jpg" not in str(metrics)

    # Opt-out blocks handle and pauses active monitor
    opt = await register_handle_opt_out(db_session, "instagram", "@public_creator", reason="Privacy")
    assert opt["paused_profiles"] == 1
    await db_session.refresh(prof)
    assert prof.status == "paused"

    # Non-admin blocked (403) while admin allowed (200), and security headers set
    current_uid = str(regular_id)

    async def override_db():
        yield db_session

    fastapi_app.dependency_overrides[get_db] = override_db
    fastapi_app.dependency_overrides[get_current_user_id] = lambda: current_uid

    try:
        transport = httpx.ASGITransport(app=fastapi_app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            r_forbidden = await client.get("/api/v1/admin/metrics")
            assert r_forbidden.status_code == 403
            assert r_forbidden.headers["x-content-type-options"] == "nosniff"
            assert r_forbidden.headers["x-frame-options"] == "DENY"

            # GDPR export returns regular user's own data
            r_export = await client.get("/api/v1/auth/export")
            assert r_export.status_code == 200
            assert r_export.json()["account"]["email"] == "user@example.com"

            # Switch to admin
            current_uid = str(admin_id)
            r_ok = await client.get("/api/v1/admin/metrics")
            assert r_ok.status_code == 200
            assert r_ok.json()["total_users"] == 2
    finally:
        fastapi_app.dependency_overrides.clear()
