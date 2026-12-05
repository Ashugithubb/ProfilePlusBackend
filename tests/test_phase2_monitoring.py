"""Phase 2 Monitoring Engine tests: adapters, pHash, change diffing, credits, and worker checks."""
from io import BytesIO
import uuid
import pytest
import pytest_asyncio
from PIL import Image, ImageDraw
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.dialects.postgresql import UUID as PG_UUID

import app.models  # noqa: F401
from app.core.database import Base
from app.models.billing import CreditTransaction
from app.models.monitoring import BlockedHandle, MonitoredProfile, MonitoringJob, ProfileChange, ProfileSnapshot
from app.models.notification import Notification
from app.models.user import User, UserSettings
from app.services.change_detector import (
    PHASH_CHANGE_THRESHOLD,
    compute_phash,
    compute_text_diff,
    detect_snapshot_changes,
    normalize_text,
    phash_distance,
)
from app.services.credit_service import (
    InsufficientCreditsError,
    deduct_credit,
    estimate_monthly_credits,
    get_credit_balance,
    grant_credits,
)
from app.services.monitoring_service import (
    DuplicateProfileError,
    PlanLimitError,
    ProfileBlockedError,
    add_monitored_profile,
    execute_monitoring_check,
    preview_profile,
)
from app.services.platform_adapter import (
    AdapterError,
    AdapterNotConfiguredError,
    FallbackChainAdapter,
    InvalidProfileInputError,
    PlatformAdapter,
    PlatformUnsupportedError,
    ProfileData,
    ProfileNotFoundError,
    parse_profile_input,
)


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_for_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


def _make_image_bytes(color: tuple[int, int, int], pattern: str = "circle") -> bytes:
    img = Image.new("RGB", (128, 128), color=color)
    draw = ImageDraw.Draw(img)
    if pattern == "circle":
        draw.ellipse((24, 24, 104, 104), fill=(255, 255, 255))
    elif pattern == "diagonal":
        draw.line((0, 0, 128, 128), fill=(10, 10, 10), width=18)
        draw.rectangle((10, 80, 60, 120), fill=(240, 240, 20))
    buf = BytesIO()
    img.save(buf, format="JPEG", quality=90)
    return buf.getvalue()


class FakeAdapter(PlatformAdapter):
    name = "fake_test"

    def __init__(self, profile_data: ProfileData | None = None, fail_with: Exception | None = None):
        self._data = profile_data
        self._fail_with = fail_with

    def is_configured(self) -> bool:
        return True

    async def fetch_profile(self, username: str) -> ProfileData:
        if self._fail_with:
            raise self._fail_with
        assert self._data is not None
        return self._data


class UnconfiguredAdapter(PlatformAdapter):
    name = "unconfigured"

    def is_configured(self) -> bool:
        return False

    async def fetch_profile(self, username: str) -> ProfileData:
        raise AdapterNotConfiguredError("Not configured")


@pytest_asyncio.fixture
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


def test_parse_profile_input_variants():
    p, u, url = parse_profile_input("instagram", "@Sania_Dhanda_00")
    assert (p, u, url) == ("instagram", "sania_dhanda_00", "https://www.instagram.com/sania_dhanda_00/")

    p2, u2, _ = parse_profile_input("instagram", "https://www.instagram.com/Example.User/?hl=en")
    assert (p2, u2) == ("instagram", "example.user")

    with pytest.raises(PlatformUnsupportedError):
        parse_profile_input("snapchat", "someone")

    with pytest.raises(PlatformUnsupportedError):
        parse_profile_input("whatsapp_business", "someone")

    with pytest.raises(InvalidProfileInputError):
        parse_profile_input("instagram", "https://instagram.com/p/ABC123/")

    with pytest.raises(InvalidProfileInputError):
        parse_profile_input("instagram", "bad handle with spaces")


def test_text_normalization_and_diff():
    assert normalize_text("  Hello   world \r\n Line   two  ") == "Hello world\nLine two"
    segments = compute_text_diff("Founder @ OldCo", "Founder @ NewCo")
    ops = {s["op"] for s in segments}
    assert "delete" in ops and "insert" in ops


def test_perceptual_hash_compression_tolerance_and_change():
    circle_bytes = _make_image_bytes((30, 100, 220), pattern="circle")
    # Re-compress at lower JPEG quality -> visually same image
    with Image.open(BytesIO(circle_bytes)) as img:
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=45)
        recompressed = buf.getvalue()

    h1 = compute_phash(circle_bytes)
    h2 = compute_phash(recompressed)
    assert phash_distance(h1, h2) < PHASH_CHANGE_THRESHOLD

    different_bytes = _make_image_bytes((220, 40, 40), pattern="diagonal")
    h3 = compute_phash(different_bytes)
    assert phash_distance(h1, h3) >= PHASH_CHANGE_THRESHOLD


def test_credit_estimator():
    assert estimate_monthly_credits("6h", 1) == {"checks_per_day": 4, "monthly_credits": 120}
    assert estimate_monthly_credits("4h", 2) == {"checks_per_day": 6, "monthly_credits": 360}
    assert estimate_monthly_credits("30m", 1) == {"checks_per_day": 48, "monthly_credits": 1440}


@pytest.mark.asyncio
async def test_fallback_chain_adapter():
    data = ProfileData(platform="instagram", username="demo", profile_url="https://www.instagram.com/demo/", data_source="fallback")
    chain = FallbackChainAdapter([
        FakeAdapter(fail_with=AdapterError("primary down")),
        FakeAdapter(profile_data=data),
    ])
    res = await chain.fetch_profile("demo")
    assert res.data_source == "fallback"

    # Stops immediately on 404 without calling fallback
    chain_404 = FallbackChainAdapter([
        FakeAdapter(fail_with=ProfileNotFoundError("not found")),
        FakeAdapter(profile_data=data),
    ])
    with pytest.raises(ProfileNotFoundError):
        await chain_404.fetch_profile("missing")


@pytest.mark.asyncio
async def test_end_to_end_monitoring_changes_credits_and_idempotency(db_session: AsyncSession):
    user_id = uuid.uuid4()
    db_session.add(User(id=user_id, email="user@example.com", email_verified=True))
    db_session.add(UserSettings(user_id=user_id))
    await grant_credits(db_session, user_id, 3, "Initial credits", idempotency_key=f"init:{user_id}")
    await db_session.commit()

    # Unconfigured provider returns honest unavailable status, not fake profile data
    unconf = await preview_profile(db_session, user_id, "instagram", "@demo_user", adapter=UnconfiguredAdapter())
    assert unconf["eligible"] is False
    assert unconf["eligibility_status"] == "provider_unavailable"
    assert unconf["profile"] is None

    # Configured provider previews and adds profile (deducts 1 credit -> 2 left)
    initial_data = ProfileData(
        platform="instagram",
        username="demo_user",
        profile_url="https://www.instagram.com/demo_user/",
        display_name="Demo User",
        biography="Hello world",
        followers_count=100,
        following_count=50,
        posts_count=10,
        is_private=True,
        is_verified=False,
        data_source="fake_test",
    )
    prof = await add_monitored_profile(
        db_session,
        user_id,
        "instagram",
        "@demo_user",
        "6h",
        adapter=FakeAdapter(profile_data=initial_data),
    )
    assert prof.total_checks == 1
    assert await get_credit_balance(db_session, user_id) == 2

    # Duplicate profile blocked
    with pytest.raises(DuplicateProfileError):
        await add_monitored_profile(db_session, user_id, "instagram", "demo_user", "6h", adapter=FakeAdapter(profile_data=initial_data))

    # Plan limit (Free max_profiles = 1) enforced
    with pytest.raises(PlanLimitError):
        await add_monitored_profile(db_session, user_id, "instagram", "another_user", "6h", adapter=FakeAdapter(profile_data=initial_data))

    # Failed upstream check does NOT deduct credits
    fail_res = await execute_monitoring_check(
        db_session,
        prof.id,
        triggered_by="scheduler",
        idempotency_key="slot-fail",
        adapter=FakeAdapter(fail_with=AdapterError("rate limit")),
    )
    assert fail_res["status"] == "failed"
    assert fail_res["credits_charged"] == 0
    assert await get_credit_balance(db_session, user_id) == 2

    # Successful check with bio + follower changes detects 2 changes, emits 1 bundled notification, deducts 1 credit (1 left)
    updated_data = ProfileData(
        platform="instagram",
        username="demo_user",
        profile_url="https://www.instagram.com/demo_user/",
        display_name="Demo User",
        biography="Hello world — updated!",
        followers_count=105,
        following_count=50,
        posts_count=10,
        is_private=True,
        is_verified=False,
        data_source="fake_test",
    )
    ok_res = await execute_monitoring_check(
        db_session,
        prof.id,
        triggered_by="scheduler",
        idempotency_key="slot-1",
        adapter=FakeAdapter(profile_data=updated_data),
    )
    assert ok_res["status"] == "succeeded"
    assert ok_res["changes_detected"] == 2
    assert await get_credit_balance(db_session, user_id) == 1

    notif_rows = (
        await db_session.execute(
            select(Notification).where(
                Notification.user_id == user_id,
                Notification.notification_type == "profile_change",
            )
        )
    ).scalars().all()
    assert len(notif_rows) == 1
    assert "2 updates detected" in notif_rows[0].title

    # Duplicate idempotency key does not re-run or double charge
    dup_res = await execute_monitoring_check(
        db_session,
        prof.id,
        triggered_by="scheduler",
        idempotency_key="slot-1",
        adapter=FakeAdapter(profile_data=updated_data),
    )
    assert dup_res["status"] == "duplicate_skipped"
    assert await get_credit_balance(db_session, user_id) == 1

    # Next check uses final credit (0 left) -> auto-pauses active profile & emits credit alert
    final_res = await execute_monitoring_check(
        db_session,
        prof.id,
        triggered_by="scheduler",
        idempotency_key="slot-2",
        adapter=FakeAdapter(profile_data=updated_data),
    )
    assert final_res["status"] == "succeeded"
    assert await get_credit_balance(db_session, user_id) == 0

    await db_session.refresh(prof)
    assert prof.status == "paused_no_credits"

    # Subsequent manual check sees 0 credits
    with pytest.raises(InsufficientCreditsError):
        await deduct_credit(db_session, user_id, 1, "Should fail", idempotency_key="overdraft")


@pytest.mark.asyncio
async def test_blocked_handle_rejected(db_session: AsyncSession):
    user_id = uuid.uuid4()
    db_session.add(User(id=user_id, email="u2@example.com"))
    db_session.add(BlockedHandle(platform="instagram", username="private_optout", reason="User requested removal"))
    await db_session.commit()

    with pytest.raises(ProfileBlockedError):
        await preview_profile(db_session, user_id, "instagram", "@private_optout")
