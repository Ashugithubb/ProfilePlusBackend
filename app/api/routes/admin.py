"""Admin Dashboard & Public Handle Opt-Out API Routes."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user_id
from app.core.database import get_db
from app.models.monitoring import BlockedHandle
from app.models.user import User
from app.services.admin_service import (
    get_admin_metrics,
    get_system_health_status,
    list_admin_jobs,
    list_admin_transactions,
    list_admin_users,
    register_handle_opt_out,
)
from app.services.platform_adapter import InvalidProfileInputError, PlatformUnsupportedError

admin_router = APIRouter()
public_router = APIRouter()


class OptOutRequest(BaseModel):
    platform: str = "instagram"
    username: str
    reason: Optional[str] = None
    requested_by_email: Optional[str] = None


async def require_admin_user(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
) -> User:
    """Verify the authenticated user has is_admin=True."""
    uid = uuid.UUID(user_id)
    user = (await db.execute(select(User).where(User.id == uid))).scalar_one_or_none()
    if user is None or not user.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Administrator access required.",
        )
    return user


@public_router.post("/opt-out", status_code=status.HTTP_201_CREATED)
async def public_opt_out(
    payload: OptOutRequest,
    db: AsyncSession = Depends(get_db),
):
    """Public GDPR/privacy endpoint allowing any handle owner to opt out of monitoring."""
    try:
        return await register_handle_opt_out(
            db=db,
            platform=payload.platform,
            raw_handle=payload.username,
            reason=payload.reason,
            requested_by_email=payload.requested_by_email,
        )
    except (InvalidProfileInputError, PlatformUnsupportedError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@admin_router.get("/metrics")
async def admin_metrics(
    _admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Aggregate platform KPIs, MRR, job health, and storage stats."""
    return await get_admin_metrics(db)


@admin_router.get("/users")
async def admin_users(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    _admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """List registered users with aggregate counts (no private media)."""
    return {"users": await list_admin_users(db, limit=limit, offset=offset)}


@admin_router.get("/jobs")
async def admin_jobs(
    status_filter: Optional[str] = Query("all"),
    limit: int = Query(50, ge=1, le=200),
    _admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """List recent monitoring jobs and platform errors."""
    return {"jobs": await list_admin_jobs(db, status_filter=status_filter, limit=limit)}


@admin_router.get("/transactions")
async def admin_transactions(
    limit: int = Query(50, ge=1, le=200),
    _admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """List recent payment transactions."""
    return {"transactions": await list_admin_transactions(db, limit=limit)}


@admin_router.get("/health")
async def admin_system_health(
    _admin: User = Depends(require_admin_user),
):
    """Return integration & external service readiness status."""
    return await get_system_health_status()


@admin_router.get("/blocklist")
async def admin_list_blocklist(
    _admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """List all opted-out / blocked handles."""
    rows = (
        await db.execute(select(BlockedHandle).order_by(BlockedHandle.created_at.desc()))
    ).scalars().all()
    return {
        "handles": [
            {
                "id": str(h.id),
                "platform": h.platform,
                "username": h.username,
                "reason": h.reason,
                "requested_by_email": h.requested_by_email,
                "created_at": h.created_at,
            }
            for h in rows
        ]
    }


@admin_router.post("/blocklist", status_code=status.HTTP_201_CREATED)
async def admin_add_blocklist(
    payload: OptOutRequest,
    admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Block a handle from monitoring as an administrator."""
    try:
        return await register_handle_opt_out(
            db=db,
            platform=payload.platform,
            raw_handle=payload.username,
            reason=payload.reason,
            requested_by_email=payload.requested_by_email,
            actor_user_id=admin.id,
        )
    except (InvalidProfileInputError, PlatformUnsupportedError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@admin_router.delete("/blocklist/{handle_id}")
async def admin_remove_blocklist(
    handle_id: str,
    _admin: User = Depends(require_admin_user),
    db: AsyncSession = Depends(get_db),
):
    """Remove a handle from the blocklist."""
    try:
        hid = uuid.UUID(handle_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid blocklist ID.")
    res = await db.execute(delete(BlockedHandle).where(BlockedHandle.id == hid))
    await db.commit()
    if not res.rowcount:
        raise HTTPException(status_code=404, detail="Blocked handle not found.")
    return {"deleted": True}
