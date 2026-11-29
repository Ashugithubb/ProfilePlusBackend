"""Phase 7 Vault Security tests: Argon2id PIN hashing, brute-force lockout, backend enforcement, change & reset."""
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.database import Base
from app.models.billing import AuditLog
from app.models.user import User, UserSettings
from app.models.vault import VaultSecurity
from app.services.vault_security_service import (
    AccountVerificationError,
    InvalidPinFormatError,
    PinAlreadyConfiguredError,
    PinIncorrectError,
    VaultLockedOutError,
    VaultSessionRequiredError,
    assert_vault_unlocked,
    change_vault_pin,
    get_vault_pin_status,
    lock_vault,
    reset_vault_pin,
    setup_vault_pin,
    verify_vault_pin,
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
async def test_pin_setup_argon2_verify_lock_and_lockout(db_session: AsyncSession):
    uid = uuid.uuid4()
    db_session.add(User(id=uid, email="pin@example.com", auth_provider="email"))
    db_session.add(UserSettings(user_id=uid))
    await db_session.commit()

    # Before setup, vault is unlocked and pin_configured=False
    st0 = await get_vault_pin_status(db_session, uid)
    assert st0["pin_configured"] is False
    await assert_vault_unlocked(db_session, uid, None)

    # Reject invalid PIN formats
    with pytest.raises(InvalidPinFormatError):
        await setup_vault_pin(db_session, uid, "12a4")
    with pytest.raises(InvalidPinFormatError):
        await setup_vault_pin(db_session, uid, "123")

    # Setup 4-6 digit PIN -> stored as Argon2id hash (never plaintext)
    res = await setup_vault_pin(db_session, uid, "246810")
    assert res["verified"] is True
    token = res["vault_session_token"]

    sec_row = (await db_session.execute(select(VaultSecurity).where(VaultSecurity.user_id == uid))).scalar_one()
    assert sec_row.pin_hash.startswith("$argon2id$")
    assert "246810" not in sec_row.pin_hash

    # Duplicate setup rejected
    with pytest.raises(PinAlreadyConfiguredError):
        await setup_vault_pin(db_session, uid, "1111")

    # Backend enforcement succeeds with valid session token, fails without it
    await assert_vault_unlocked(db_session, uid, token)
    with pytest.raises(VaultSessionRequiredError):
        await assert_vault_unlocked(db_session, uid, None)

    # Locking vault invalidates old session token server-side
    assert await lock_vault(db_session, uid) is True
    with pytest.raises(VaultSessionRequiredError):
        await assert_vault_unlocked(db_session, uid, token)

    # 4 failed attempts decrement remaining_attempts, 5th locks out
    for i in range(4):
        with pytest.raises(PinIncorrectError) as exc_info:
            await verify_vault_pin(db_session, uid, "000000")
        assert exc_info.value.attempts_remaining == 4 - i

    with pytest.raises(VaultLockedOutError):
        await verify_vault_pin(db_session, uid, "000000")

    # Even correct PIN is rejected during lockout
    with pytest.raises(VaultLockedOutError):
        await verify_vault_pin(db_session, uid, "246810")

    # Reset PIN requires valid account password
    async def bad_pw(email: str, pw: str) -> bool:
        return False

    with pytest.raises(AccountVerificationError):
        await reset_vault_pin(
            db_session,
            uid,
            "9753",
            account_password="wrong",
            password_verifier=bad_pw,
        )

    async def ok_pw(email: str, pw: str) -> bool:
        return pw == "MyStrongPass!"

    reset_res = await reset_vault_pin(
        db_session,
        uid,
        "9753",
        account_password="MyStrongPass!",
        password_verifier=ok_pw,
    )
    assert reset_res["verified"] is True

    # Change PIN works with current PIN
    changed = await change_vault_pin(db_session, uid, "9753", "13579")
    assert changed["verified"] is True
    await assert_vault_unlocked(db_session, uid, changed["vault_session_token"])

    # Security events logged in audit_logs
    logs = (await db_session.execute(select(AuditLog.action).where(AuditLog.user_id == uid))).scalars().all()
    assert "vault_pin_setup" in logs
    assert "vault_pin_locked" in logs
    assert "vault_pin_reset" in logs
    assert "vault_pin_changed" in logs
