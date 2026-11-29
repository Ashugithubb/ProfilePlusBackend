"""Vault Security Service — Argon2id PIN hashing, brute-force lockout, session tokens, and audit logs."""
from datetime import datetime, timedelta, timezone
import re
from typing import Optional
import uuid

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
import httpx
import jwt
from jwt import PyJWTError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.billing import AuditLog
from app.models.user import User
from app.models.vault import VaultSecurity

PIN_RE = re.compile(r"^\d{4,6}$")
_hasher = PasswordHasher()


class VaultSecurityError(Exception):
    """Base error for Vault PIN security."""


class InvalidPinFormatError(VaultSecurityError):
    """Raised when PIN is not 4-6 numeric digits."""


class PinAlreadyConfiguredError(VaultSecurityError):
    """Raised when attempting setup when PIN already exists."""


class PinNotConfiguredError(VaultSecurityError):
    """Raised when attempting verify/change without an existing PIN."""


class PinIncorrectError(VaultSecurityError):
    """Raised when an entered PIN is incorrect."""

    def __init__(self, message: str, attempts_remaining: int):
        super().__init__(message)
        self.attempts_remaining = attempts_remaining


class VaultLockedOutError(VaultSecurityError):
    """Raised when too many failed PIN attempts triggered temporary lockout."""

    def __init__(self, message: str, locked_until: datetime):
        super().__init__(message)
        self.locked_until = locked_until


class VaultSessionRequiredError(VaultSecurityError):
    """Raised when vault is PIN-protected and session token is missing/invalid/expired."""


class AccountVerificationError(VaultSecurityError):
    """Raised when account password verification fails during PIN reset."""


def _vault_token_secret() -> str:
    return settings.SUPABASE_JWT_SECRET or settings.SUPABASE_SERVICE_ROLE_KEY or "dev-vault-session-secret"


def validate_pin_format(pin: str) -> str:
    cleaned = (pin or "").strip()
    if not PIN_RE.match(cleaned):
        raise InvalidPinFormatError("Vault PIN must be 4 to 6 numeric digits.")
    return cleaned


def hash_pin(pin: str) -> str:
    return _hasher.hash(validate_pin_format(pin))


def verify_pin_hash(pin_hash: str, candidate_pin: str) -> bool:
    try:
        return _hasher.verify(pin_hash, (candidate_pin or "").strip())
    except (VerifyMismatchError, InvalidHashError):
        return False


def _issue_vault_session_token(user_id: uuid.UUID, verified_at: datetime) -> tuple[str, datetime]:
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=settings.VAULT_SESSION_EXPIRE_MINUTES)
    payload = {
        "sub": str(user_id),
        "scope": "vault",
        "ver": verified_at.isoformat(),
        "exp": expires_at,
    }
    token = jwt.encode(payload, _vault_token_secret(), algorithm="HS256")
    return token, expires_at


def decode_vault_session_token(token: str) -> Optional[dict]:
    try:
        payload = jwt.decode(token, _vault_token_secret(), algorithms=["HS256"])
        if payload.get("scope") != "vault":
            return None
        return payload
    except PyJWTError:
        return None


async def _log_security_event(
    db: AsyncSession,
    user_id: uuid.UUID,
    action: str,
    details: Optional[dict] = None,
    ip_address: Optional[str] = None,
) -> None:
    db.add(
        AuditLog(
            user_id=user_id,
            action=action,
            resource_type="vault_security",
            resource_id=user_id,
            details=details or {},
            ip_address=ip_address,
        )
    )


async def get_vault_pin_status(
    db: AsyncSession,
    user_id: uuid.UUID,
    vault_session_token: Optional[str] = None,
) -> dict:
    """Return whether PIN is configured, locked out, and whether current session is unlocked."""
    sec = (
        await db.execute(select(VaultSecurity).where(VaultSecurity.user_id == user_id))
    ).scalar_one_or_none()
    if sec is None:
        return {
            "pin_configured": False,
            "is_unlocked": True,
            "locked_out": False,
            "locked_until": None,
            "failed_attempts": 0,
            "remaining_attempts": settings.VAULT_MAX_PIN_ATTEMPTS,
        }

    now = datetime.now(timezone.utc)
    locked_until = sec.locked_until
    if locked_until and locked_until.tzinfo is None:
        locked_until = locked_until.replace(tzinfo=timezone.utc)
    locked_out = bool(locked_until and locked_until > now)

    is_unlocked = False
    if not locked_out and vault_session_token and sec.last_verified_at is not None:
        claims = decode_vault_session_token(vault_session_token)
        last_ver = sec.last_verified_at
        if last_ver.tzinfo is None:
            last_ver = last_ver.replace(tzinfo=timezone.utc)
        if claims and claims.get("sub") == str(user_id) and claims.get("ver") == last_ver.isoformat():
            is_unlocked = True

    remaining = max(0, settings.VAULT_MAX_PIN_ATTEMPTS - (sec.failed_attempts or 0))
    return {
        "pin_configured": True,
        "is_unlocked": is_unlocked,
        "locked_out": locked_out,
        "locked_until": locked_until if locked_out else None,
        "failed_attempts": sec.failed_attempts or 0,
        "remaining_attempts": remaining,
    }


async def assert_vault_unlocked(
    db: AsyncSession,
    user_id: uuid.UUID,
    vault_session_token: Optional[str],
) -> None:
    """Enforce backend authorization for protected vault operations when PIN is configured."""
    status = await get_vault_pin_status(db, user_id, vault_session_token)
    if not status["pin_configured"]:
        return
    if status["locked_out"]:
        raise VaultLockedOutError(
            "Vault is temporarily locked due to repeated failed PIN attempts.",
            status["locked_until"],
        )
    if not status["is_unlocked"]:
        raise VaultSessionRequiredError("Vault is locked. Verify your PIN to continue.")


async def setup_vault_pin(
    db: AsyncSession,
    user_id: uuid.UUID,
    pin: str,
    ip_address: Optional[str] = None,
) -> dict:
    """Configure an initial 4-6 digit Argon2id-hashed Vault PIN and unlock session."""
    existing = (
        await db.execute(select(VaultSecurity).where(VaultSecurity.user_id == user_id))
    ).scalar_one_or_none()
    if existing is not None:
        raise PinAlreadyConfiguredError("Vault PIN is already set. Use Change PIN instead.")

    now = datetime.now(timezone.utc)
    sec = VaultSecurity(
        user_id=user_id,
        pin_hash=hash_pin(pin),
        failed_attempts=0,
        locked_until=None,
        last_verified_at=now,
    )
    db.add(sec)
    await _log_security_event(db, user_id, "vault_pin_setup", ip_address=ip_address)
    await db.commit()

    token, expires_at = _issue_vault_session_token(user_id, now)
    return {"verified": True, "vault_session_token": token, "expires_at": expires_at}


async def verify_vault_pin(
    db: AsyncSession,
    user_id: uuid.UUID,
    pin: str,
    ip_address: Optional[str] = None,
) -> dict:
    """Verify Vault PIN, enforce brute-force lockout, and return a Vault session token."""
    sec = (
        await db.execute(select(VaultSecurity).where(VaultSecurity.user_id == user_id))
    ).scalar_one_or_none()
    if sec is None:
        raise PinNotConfiguredError("Vault PIN is not configured yet.")

    now = datetime.now(timezone.utc)
    locked_until = sec.locked_until
    if locked_until and locked_until.tzinfo is None:
        locked_until = locked_until.replace(tzinfo=timezone.utc)
    if locked_until and locked_until > now:
        raise VaultLockedOutError(
            "Too many failed attempts. Please wait before trying again.",
            locked_until,
        )

    if not verify_pin_hash(sec.pin_hash, pin):
        attempts = (sec.failed_attempts or 0) + 1
        sec.failed_attempts = attempts
        if attempts >= settings.VAULT_MAX_PIN_ATTEMPTS:
            lock_end = now + timedelta(minutes=settings.VAULT_LOCKOUT_MINUTES)
            sec.locked_until = lock_end
            sec.last_verified_at = None
            await _log_security_event(
                db, user_id, "vault_pin_locked", {"attempts": attempts}, ip_address=ip_address
            )
            await db.commit()
            raise VaultLockedOutError(
                f"Vault locked for {settings.VAULT_LOCKOUT_MINUTES} minutes after {attempts} failed attempts.",
                lock_end,
            )

        remaining = settings.VAULT_MAX_PIN_ATTEMPTS - attempts
        await _log_security_event(
            db, user_id, "vault_pin_failed", {"attempts": attempts}, ip_address=ip_address
        )
        await db.commit()
        raise PinIncorrectError(
            f"Incorrect PIN. {remaining} attempt(s) remaining.",
            attempts_remaining=remaining,
        )

    sec.failed_attempts = 0
    sec.locked_until = None
    sec.last_verified_at = now
    await _log_security_event(db, user_id, "vault_pin_verified", ip_address=ip_address)
    await db.commit()

    token, expires_at = _issue_vault_session_token(user_id, now)
    return {"verified": True, "vault_session_token": token, "expires_at": expires_at}


async def change_vault_pin(
    db: AsyncSession,
    user_id: uuid.UUID,
    current_pin: str,
    new_pin: str,
    ip_address: Optional[str] = None,
) -> dict:
    """Verify current PIN and update to a new Argon2id-hashed PIN."""
    sec = (
        await db.execute(select(VaultSecurity).where(VaultSecurity.user_id == user_id))
    ).scalar_one_or_none()
    if sec is None:
        raise PinNotConfiguredError("Vault PIN is not configured yet.")

    # Reuse verify_vault_pin lockout & checking rules
    await verify_vault_pin(db, user_id, current_pin, ip_address=ip_address)

    validated_new = validate_pin_format(new_pin)
    if (current_pin or "").strip() == validated_new:
        raise InvalidPinFormatError("New PIN must be different from your current PIN.")

    now = datetime.now(timezone.utc)
    sec.pin_hash = hash_pin(validated_new)
    sec.last_verified_at = now
    await _log_security_event(db, user_id, "vault_pin_changed", ip_address=ip_address)
    await db.commit()

    token, expires_at = _issue_vault_session_token(user_id, now)
    return {"verified": True, "vault_session_token": token, "expires_at": expires_at}


async def lock_vault(
    db: AsyncSession,
    user_id: uuid.UUID,
    ip_address: Optional[str] = None,
) -> bool:
    """Invalidate active vault session server-side."""
    sec = (
        await db.execute(select(VaultSecurity).where(VaultSecurity.user_id == user_id))
    ).scalar_one_or_none()
    if sec is None:
        return False
    sec.last_verified_at = None
    await _log_security_event(db, user_id, "vault_locked", ip_address=ip_address)
    await db.commit()
    return True


async def _verify_supabase_password(email: str, password: str) -> bool:
    if not settings.SUPABASE_URL or not settings.SUPABASE_ANON_KEY:
        return False
    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.post(
            f"{settings.SUPABASE_URL}/auth/v1/token?grant_type=password",
            json={"email": email, "password": password},
            headers={
                "apikey": settings.SUPABASE_ANON_KEY,
                "Content-Type": "application/json",
            },
        )
    return resp.status_code == 200


async def reset_vault_pin(
    db: AsyncSession,
    user_id: uuid.UUID,
    new_pin: str,
    account_password: Optional[str] = None,
    oauth_verified: bool = False,
    password_verifier=None,
    ip_address: Optional[str] = None,
) -> dict:
    """Reset Vault PIN after verifying account ownership (password or verified OAuth)."""
    user = (await db.execute(select(User).where(User.id == user_id))).scalar_one_or_none()
    if user is None:
        raise AccountVerificationError("Account not found.")

    if user.auth_provider == "email":
        if not account_password:
            raise AccountVerificationError("Enter your account password to reset your Vault PIN.")
        verifier = password_verifier or _verify_supabase_password
        ok = await verifier(user.email, account_password)
        if not ok:
            await _log_security_event(
                db, user_id, "vault_pin_reset_failed", ip_address=ip_address
            )
            await db.commit()
            raise AccountVerificationError("Account password verification failed.")
    else:
        if not oauth_verified:
            raise AccountVerificationError("Verified OAuth account session is required to reset Vault PIN.")

    validated_new = validate_pin_format(new_pin)
    now = datetime.now(timezone.utc)
    sec = (
        await db.execute(select(VaultSecurity).where(VaultSecurity.user_id == user_id))
    ).scalar_one_or_none()
    if sec is None:
        sec = VaultSecurity(
            user_id=user_id,
            pin_hash=hash_pin(validated_new),
            failed_attempts=0,
            locked_until=None,
            last_verified_at=now,
        )
        db.add(sec)
    else:
        sec.pin_hash = hash_pin(validated_new)
        sec.failed_attempts = 0
        sec.locked_until = None
        sec.last_verified_at = now

    await _log_security_event(db, user_id, "vault_pin_reset", ip_address=ip_address)
    await db.commit()

    token, expires_at = _issue_vault_session_token(user_id, now)
    return {"verified": True, "vault_session_token": token, "expires_at": expires_at}
