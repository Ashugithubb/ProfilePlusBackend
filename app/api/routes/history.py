"""Activity History API Routes."""
from datetime import datetime, timezone
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.auth import ensure_user_id_provisioned
from app.core.auth import get_current_user_claims, get_current_user_id
from app.core.database import get_db
from app.schemas.history import HistoryItemResponse, HistoryListResponse
from app.services.history_service import (
    format_history_export,
    get_history_item,
    list_activity_history,
)

router = APIRouter()


def _parse_optional_uuid(value: Optional[str]) -> Optional[uuid.UUID]:
    if not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid profile_id UUID.")


def _parse_optional_datetime(value: Optional[str], end_of_day: bool = False) -> Optional[datetime]:
    if not value:
        return None
    cleaned = value.strip()
    try:
        if len(cleaned) == 10:  # YYYY-MM-DD
            dt = datetime.fromisoformat(cleaned).replace(tzinfo=timezone.utc)
            if end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59, microsecond=999999)
            return dt
        dt = datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid date format: {value}")


@router.get("", response_model=HistoryListResponse)
async def list_history(
    platform: Optional[str] = Query(None),
    profile_id: Optional[str] = Query(None),
    change_type: Optional[str] = Query(None),
    field_name: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """List activity history events for the authenticated user."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    user_id = await ensure_user_id_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None or bool(user_meta.get("email_verified")),
        auth_provider=app_meta.get("provider", "email"),
    )
    return await list_activity_history(
        db=db,
        user_id=user_id,
        platform=platform,
        profile_id=_parse_optional_uuid(profile_id),
        change_type=change_type,
        field_name=field_name,
        date_from=_parse_optional_datetime(date_from, end_of_day=False),
        date_to=_parse_optional_datetime(date_to, end_of_day=True),
        search=search,
        limit=limit,
        offset=offset,
    )


@router.get("/export")
async def export_history(
    format: str = Query("csv", pattern="^(csv|json)$"),
    platform: Optional[str] = Query(None),
    profile_id: Optional[str] = Query(None),
    change_type: Optional[str] = Query(None),
    date_from: Optional[str] = Query(None),
    date_to: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Export activity history as CSV or JSON when supported by the user's plan."""
    uid = uuid.UUID(user_id)
    data = await list_activity_history(
        db=db,
        user_id=uid,
        platform=platform,
        profile_id=_parse_optional_uuid(profile_id),
        change_type=change_type,
        date_from=_parse_optional_datetime(date_from, end_of_day=False),
        date_to=_parse_optional_datetime(date_to, end_of_day=True),
        search=search,
        limit=1000,
        offset=0,
    )
    if not data["export_allowed"]:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="History export is available on Basic, Plus, and Pro plans. Upgrade to export.",
        )

    content, media_type, ext = format_history_export(data["items"], format)
    return Response(
        content=content,
        media_type=media_type,
        headers={
            "Content-Disposition": f'attachment; filename="profilepulse-history.{ext}"',
        },
    )


@router.get("/{change_id}", response_model=HistoryItemResponse)
async def get_history_detail(
    change_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Get a single change event detail with before/after diff and media URLs."""
    try:
        cid = uuid.UUID(change_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid history event ID.")

    item = await get_history_item(db, uuid.UUID(user_id), cid)
    if item is None:
        raise HTTPException(status_code=404, detail="Activity history record not found or expired.")
    return item
