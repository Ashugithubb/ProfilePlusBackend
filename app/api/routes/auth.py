"""Authentication API Routes — Supabase Auth wrapper and local DB provisioning."""
from datetime import datetime, timezone
import time
import uuid
import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user_claims, get_current_user_id, get_supabase_admin_client
from app.core.config import settings
from app.core.database import get_db
from app.models.billing import AuditLog, CreditTransaction, Subscription
from app.models.monitoring import MonitoredProfile, ProfileChange
from app.models.notification import Notification
from app.models.user import Plan, User, UserSettings
from app.models.vault import VaultFile
from app.schemas.auth import (
    AuthResponse,
    DashboardStats,
    ForgotPasswordRequest,
    LoginRequest,
    RegisterRequest,
    UserResponse,
)

router = APIRouter()

SUPABASE_AUTH_URL = f"{settings.SUPABASE_URL}/auth/v1"

# Short-lived, engine-scoped cache of already-provisioned user IDs so high-frequency
# GET endpoints skip redundant SELECT * FROM users round-trips across remote DB links.
_PROVISIONED_USER_CACHE: dict[tuple[int, uuid.UUID], float] = {}
_PROVISIONED_TTL_SECONDS = 300.0
_PROVISIONED_MAX_ENTRIES = 5000


def _engine_cache_key(db: AsyncSession, user_id: uuid.UUID) -> tuple[int, uuid.UUID]:
    try:
        bind_id = id(db.get_bind())
    except Exception:
        bind_id = 0
    return (bind_id, user_id)


def _mark_user_provisioned(db: AsyncSession, user_id: uuid.UUID) -> None:
    if len(_PROVISIONED_USER_CACHE) >= _PROVISIONED_MAX_ENTRIES:
        _PROVISIONED_USER_CACHE.clear()
    _PROVISIONED_USER_CACHE[_engine_cache_key(db, user_id)] = time.monotonic() + _PROVISIONED_TTL_SECONDS


def _evict_provisioned_user(db: AsyncSession, user_id: uuid.UUID) -> None:
    _PROVISIONED_USER_CACHE.pop(_engine_cache_key(db, user_id), None)


async def ensure_user_id_provisioned(
    db: AsyncSession,
    user_id: str,
    email: str,
    full_name: str | None = None,
    avatar_url: str | None = None,
    email_verified: bool = False,
    auth_provider: str = "email",
) -> uuid.UUID:
    """Ensure local user provisioning exists, skipping repeat SELECTs when recently verified."""
    parsed_id = uuid.UUID(str(user_id))
    expires = _PROVISIONED_USER_CACHE.get(_engine_cache_key(db, parsed_id))
    if expires and expires > time.monotonic():
        return parsed_id
    await ensure_user_provisioned(
        db=db,
        user_id=user_id,
        email=email,
        full_name=full_name,
        avatar_url=avatar_url,
        email_verified=email_verified,
        auth_provider=auth_provider,
    )
    return parsed_id


async def ensure_user_provisioned(
    db: AsyncSession,
    user_id: str,
    email: str,
    full_name: str | None = None,
    avatar_url: str | None = None,
    email_verified: bool = False,
    auth_provider: str = "email",
) -> User:
    """Idempotently ensure a Supabase user has local user, settings, and welcome credits."""
    parsed_id = uuid.UUID(str(user_id))
    result = await db.execute(select(User).where(User.id == parsed_id))
    user = result.scalar_one_or_none()

    if user is None:
        user = User(
            id=parsed_id,
            email=email,
            full_name=full_name,
            avatar_url=avatar_url,
            email_verified=email_verified,
            auth_provider=auth_provider,
        )
        db.add(user)
        db.add(UserSettings(user_id=parsed_id))
        db.add(
            CreditTransaction(
                user_id=parsed_id,
                transaction_type="credit",
                credits=settings.FREE_MONTHLY_CREDITS,
                balance_after=settings.FREE_MONTHLY_CREDITS,
                description="Welcome bonus — free trial credits",
                idempotency_key=f"welcome:{parsed_id}",
            )
        )
        try:
            await db.commit()
            await db.refresh(user)
        except IntegrityError:
            await db.rollback()
            existing = await db.execute(select(User).where(User.id == parsed_id))
            user = existing.scalar_one()
    else:
        changed = False
        if email_verified and not user.email_verified:
            user.email_verified = True
            changed = True
        if full_name and not user.full_name:
            user.full_name = full_name
            changed = True
        if avatar_url and not user.avatar_url:
            user.avatar_url = avatar_url
            changed = True
        if changed:
            await db.commit()
            await db.refresh(user)

    _mark_user_provisioned(db, parsed_id)
    return user


@router.post("/register", response_model=AuthResponse, status_code=status.HTTP_201_CREATED)
async def register(payload: RegisterRequest, db: AsyncSession = Depends(get_db)):
    """Register a new user via Supabase Auth and provision local account records."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{SUPABASE_AUTH_URL}/signup",
            json={
                "email": payload.email,
                "password": payload.password,
                "data": {"full_name": payload.full_name} if payload.full_name else {},
            },
            headers={
                "apikey": settings.SUPABASE_ANON_KEY,
                "Content-Type": "application/json",
            },
        )

    if resp.status_code not in (200, 201):
        body = resp.json()
        detail = body.get("msg") or body.get("error_description") or body.get("message") or "Registration failed"
        raise HTTPException(status_code=resp.status_code, detail=detail)

    data = resp.json()
    supabase_user = data.get("user", data)
    user = await ensure_user_provisioned(
        db=db,
        user_id=supabase_user["id"],
        email=payload.email,
        full_name=payload.full_name,
        email_verified=supabase_user.get("email_confirmed_at") is not None,
        auth_provider="email",
    )

    return AuthResponse(
        user=UserResponse.model_validate(user),
        access_token=data.get("access_token", ""),
        refresh_token=data.get("refresh_token"),
    )


@router.post("/login", response_model=AuthResponse)
async def login(payload: LoginRequest, db: AsyncSession = Depends(get_db)):
    """Login via Supabase Auth."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.post(
            f"{SUPABASE_AUTH_URL}/token?grant_type=password",
            json={"email": payload.email, "password": payload.password},
            headers={
                "apikey": settings.SUPABASE_ANON_KEY,
                "Content-Type": "application/json",
            },
        )

    if resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password",
        )

    data = resp.json()
    supabase_user = data.get("user", {})
    metadata = supabase_user.get("user_metadata") or {}
    user = await ensure_user_provisioned(
        db=db,
        user_id=supabase_user["id"],
        email=supabase_user.get("email", payload.email),
        full_name=metadata.get("full_name"),
        avatar_url=metadata.get("avatar_url"),
        email_verified=supabase_user.get("email_confirmed_at") is not None,
        auth_provider=supabase_user.get("app_metadata", {}).get("provider", "email"),
    )

    return AuthResponse(
        user=UserResponse.model_validate(user),
        access_token=data["access_token"],
        refresh_token=data.get("refresh_token"),
    )


@router.post("/sync", response_model=UserResponse)
async def sync_authenticated_user(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Sync a Supabase-authenticated user (including Google OAuth) into local PostgreSQL."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    email = claims.get("email") or user_meta.get("email")
    if not email:
        raise HTTPException(status_code=400, detail="Authenticated token missing email claim")

    user = await ensure_user_provisioned(
        db=db,
        user_id=claims["sub"],
        email=email,
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None or bool(user_meta.get("email_verified")),
        auth_provider=app_meta.get("provider", "email"),
    )
    return UserResponse.model_validate(user)


@router.post("/forgot-password")
async def forgot_password(payload: ForgotPasswordRequest):
    """Send password reset email via Supabase."""
    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.post(
            f"{SUPABASE_AUTH_URL}/recover",
            json={"email": payload.email},
            headers={
                "apikey": settings.SUPABASE_ANON_KEY,
                "Content-Type": "application/json",
            },
        )
    return {"message": "If an account exists with that email, a password reset link has been sent."}


@router.post("/logout")
async def logout():
    """Logout is handled client-side by clearing the token."""
    return {"message": "Logged out successfully"}


@router.get("/me", response_model=UserResponse)
async def get_me(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Get current authenticated user profile, provisioning locally if needed."""
    parsed_id = uuid.UUID(str(claims["sub"]))
    result = await db.execute(select(User).where(User.id == parsed_id))
    user = result.scalar_one_or_none()
    if not user:
        user_meta = claims.get("user_metadata") or {}
        app_meta = claims.get("app_metadata") or {}
        user = await ensure_user_provisioned(
            db=db,
            user_id=claims["sub"],
            email=claims.get("email", ""),
            full_name=user_meta.get("full_name") or user_meta.get("name"),
            avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
            email_verified=claims.get("email_confirmed_at") is not None,
            auth_provider=app_meta.get("provider", "email"),
        )
    return UserResponse.model_validate(user)


@router.get("/dashboard", response_model=DashboardStats)
async def get_dashboard_stats(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Get dashboard overview statistics in a single consolidated SQL query."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    parsed_id = await ensure_user_id_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None,
        auth_provider=app_meta.get("provider", "email"),
    )

    month_start = datetime.now(timezone.utc).replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    profiles_subq = (
        select(func.count())
        .select_from(MonitoredProfile)
        .where(MonitoredProfile.user_id == parsed_id, MonitoredProfile.status == "active")
        .scalar_subquery()
    )
    changes_subq = (
        select(func.count())
        .select_from(ProfileChange)
        .where(ProfileChange.user_id == parsed_id, ProfileChange.detected_at >= month_start)
        .scalar_subquery()
    )
    unread_subq = (
        select(func.count())
        .select_from(Notification)
        .where(Notification.user_id == parsed_id, Notification.is_read.is_(False))
        .scalar_subquery()
    )
    credit_subq = (
        select(CreditTransaction.balance_after)
        .where(CreditTransaction.user_id == parsed_id)
        .order_by(CreditTransaction.created_at.desc(), CreditTransaction.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    storage_subq = (
        select(func.coalesce(func.sum(VaultFile.file_size_bytes), 0))
        .where(VaultFile.user_id == parsed_id)
        .scalar_subquery()
    )
    plan_subq = (
        select(Plan.display_name)
        .join(Subscription, Subscription.plan_id == Plan.id)
        .where(
            Subscription.user_id == parsed_id,
            Subscription.subscription_type == "monitoring",
            Subscription.status == "active",
        )
        .order_by(Subscription.created_at.desc())
        .limit(1)
        .scalar_subquery()
    )

    row = (
        await db.execute(
            select(
                profiles_subq.label("active_profiles"),
                changes_subq.label("changes_this_month"),
                unread_subq.label("unread_notifications"),
                credit_subq.label("remaining_credits"),
                storage_subq.label("storage_used_bytes"),
                plan_subq.label("current_plan"),
            )
        )
    ).one()

    return DashboardStats(
        active_profiles=int(row.active_profiles or 0),
        changes_this_month=int(row.changes_this_month or 0),
        unread_notifications=int(row.unread_notifications or 0),
        remaining_credits=int(row.remaining_credits or 0),
        storage_used_bytes=int(row.storage_used_bytes or 0),
        current_plan=row.current_plan or "Free",
    )


@router.get("/export")
async def export_user_data(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """GDPR JSON export of all records owned by the authenticated user."""
    parsed_id = uuid.UUID(user_id)
    user = (await db.execute(select(User).where(User.id == parsed_id))).scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    profiles = (
        await db.execute(select(MonitoredProfile).where(MonitoredProfile.user_id == parsed_id))
    ).scalars().all()
    changes = (
        await db.execute(select(ProfileChange).where(ProfileChange.user_id == parsed_id))
    ).scalars().all()
    notifications = (
        await db.execute(select(Notification).where(Notification.user_id == parsed_id))
    ).scalars().all()
    vault_files = (
        await db.execute(select(VaultFile).where(VaultFile.user_id == parsed_id))
    ).scalars().all()
    credits = (
        await db.execute(select(CreditTransaction).where(CreditTransaction.user_id == parsed_id))
    ).scalars().all()

    return {
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "account": {
            "id": str(user.id),
            "email": user.email,
            "full_name": user.full_name,
            "auth_provider": user.auth_provider,
            "created_at": user.created_at.isoformat() if user.created_at else None,
        },
        "monitored_profiles": [
            {
                "id": str(p.id),
                "platform": p.platform,
                "username": p.username,
                "monitoring_frequency": p.monitoring_frequency,
                "status": p.status,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in profiles
        ],
        "activity_history": [
            {
                "id": str(c.id),
                "profile_id": str(c.profile_id),
                "change_type": c.change_type,
                "field_name": c.field_name,
                "old_value": c.old_value,
                "new_value": c.new_value,
                "detected_at": c.detected_at.isoformat() if c.detected_at else None,
            }
            for c in changes
        ],
        "notifications": [
            {
                "id": str(n.id),
                "notification_type": n.notification_type,
                "title": n.title,
                "message": n.message,
                "is_read": n.is_read,
                "created_at": n.created_at.isoformat() if n.created_at else None,
            }
            for n in notifications
        ],
        "vault_files_metadata": [
            {
                "id": str(v.id),
                "file_name": v.file_name,
                "file_type": v.file_type,
                "mime_type": v.mime_type,
                "file_size_bytes": v.file_size_bytes,
                "is_favourite": v.is_favourite,
                "created_at": v.created_at.isoformat() if v.created_at else None,
            }
            for v in vault_files
        ],
        "credit_transactions": [
            {
                "id": str(ct.id),
                "transaction_type": ct.transaction_type,
                "credits": ct.credits,
                "balance_after": ct.balance_after,
                "description": ct.description,
                "created_at": ct.created_at.isoformat() if ct.created_at else None,
            }
            for ct in credits
        ],
    }


@router.delete("/account")
async def delete_account(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Delete the user's account and cascade-remove local records."""
    parsed_id = uuid.UUID(user_id)
    result = await db.execute(select(User).where(User.id == parsed_id))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    db.add(
        AuditLog(
            user_id=None,
            action="account_deleted",
            resource_type="user",
            resource_id=parsed_id,
            details={"email": user.email},
        )
    )
    await db.delete(user)
    await db.commit()
    _evict_provisioned_user(db, parsed_id)

    if settings.SUPABASE_SERVICE_ROLE_KEY:
        async with get_supabase_admin_client() as client:
            await client.delete(f"/auth/v1/admin/users/{user_id}")

    return {"message": "Account permanently deleted"}
