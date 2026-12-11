"""Activity History Service — querying, filtering, exporting, and retention cleanup."""
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
import json
from typing import Optional
import uuid

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.monitoring import MonitoredProfile, ProfileChange
from app.models.user import User
from app.models.vault import VaultFile
from app.services.change_detector import compute_text_diff
from app.services.credit_service import get_user_plan_limits
from app.services.storage_service import storage_service


def _build_history_filters(
    user_id: uuid.UUID,
    retention_cutoff: datetime,
    platform: Optional[str] = None,
    profile_id: Optional[uuid.UUID] = None,
    change_type: Optional[str] = None,
    field_name: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    search: Optional[str] = None,
) -> list:
    conditions = [
        ProfileChange.user_id == user_id,
        ProfileChange.detected_at >= retention_cutoff,
    ]
    if platform:
        conditions.append(ProfileChange.platform == platform.strip().lower())
    if profile_id:
        conditions.append(ProfileChange.profile_id == profile_id)
    if change_type:
        conditions.append(ProfileChange.change_type == change_type.strip().lower())
    if field_name:
        conditions.append(ProfileChange.field_name == field_name.strip().lower())
    if date_from:
        conditions.append(ProfileChange.detected_at >= date_from)
    if date_to:
        conditions.append(ProfileChange.detected_at <= date_to)
    if search and search.strip():
        term = f"%{search.strip()}%"
        conditions.append(
            or_(
                MonitoredProfile.username.ilike(term),
                MonitoredProfile.display_name.ilike(term),
                ProfileChange.field_name.ilike(term),
                ProfileChange.old_value.ilike(term),
                ProfileChange.new_value.ilike(term),
            )
        )
    return conditions


async def _serialize_change_row(
    change: ProfileChange,
    profile: MonitoredProfile,
    retention_days: int,
    saved_change_ids: set[uuid.UUID],
) -> dict:
    diff_segments = compute_text_diff(change.old_value, change.new_value) if change.change_type == "text" else None
    old_media_url = await storage_service.get_signed_url(change.old_media_key)
    new_media_url = await storage_service.get_signed_url(change.new_media_key)
    detected_at = change.detected_at
    if detected_at.tzinfo is None:
        detected_at = detected_at.replace(tzinfo=timezone.utc)
    expires_at = detected_at + timedelta(days=retention_days)

    return {
        "id": str(change.id),
        "monitoring_job_id": str(change.monitoring_job_id) if change.monitoring_job_id else None,
        "profile_id": str(change.profile_id),
        "platform": change.platform,
        "username": profile.username,
        "profile_display_name": profile.display_name,
        "profile_pic_url": profile.profile_pic_url,
        "profile_url": profile.profile_url,
        "change_type": change.change_type,
        "field_name": change.field_name,
        "old_value": change.old_value,
        "new_value": change.new_value,
        "old_media_url": old_media_url,
        "new_media_url": new_media_url,
        "diff_segments": diff_segments,
        "detected_at": detected_at,
        "expires_at": expires_at,
        "is_saved_to_vault": change.id in saved_change_ids,
    }


async def list_activity_history(
    db: AsyncSession,
    user_id: uuid.UUID,
    platform: Optional[str] = None,
    profile_id: Optional[uuid.UUID] = None,
    change_type: Optional[str] = None,
    field_name: Optional[str] = None,
    date_from: Optional[datetime] = None,
    date_to: Optional[datetime] = None,
    search: Optional[str] = None,
    limit: int = 30,
    offset: int = 0,
) -> dict:
    """List user's activity history within their plan's retention window."""
    limits = await get_user_plan_limits(db, user_id)
    retention_days = int(limits["history_retention_days"])
    plan_name = str(limits["plan_name"])
    export_allowed = plan_name.lower() != "free"

    now = datetime.now(timezone.utc)
    retention_cutoff = now - timedelta(days=retention_days)

    conditions = _build_history_filters(
        user_id=user_id,
        retention_cutoff=retention_cutoff,
        platform=platform,
        profile_id=profile_id,
        change_type=change_type,
        field_name=field_name,
        date_from=date_from,
        date_to=date_to,
        search=search,
    )

    rows_stmt = (
        select(ProfileChange, MonitoredProfile)
        .join(MonitoredProfile, ProfileChange.profile_id == MonitoredProfile.id)
        .where(and_(*conditions))
        .order_by(ProfileChange.detected_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await db.execute(rows_stmt)).all()

    if offset == 0 and len(rows) < limit:
        total = len(rows)
    else:
        total_stmt = (
            select(func.count())
            .select_from(ProfileChange)
            .join(MonitoredProfile, ProfileChange.profile_id == MonitoredProfile.id)
            .where(and_(*conditions))
        )
        total = int((await db.execute(total_stmt)).scalar_one() or 0)

    change_ids = [ch.id for ch, _ in rows]
    saved_ids: set[uuid.UUID] = set()
    if change_ids:
        saved_res = await db.execute(
            select(VaultFile.source_change_id).where(
                VaultFile.user_id == user_id,
                VaultFile.source_change_id.in_(change_ids),
            )
        )
        saved_ids = {cid for cid in saved_res.scalars().all() if cid is not None}

    items = [
        await _serialize_change_row(ch, prof, retention_days, saved_ids)
        for ch, prof in rows
    ]

    return {
        "items": items,
        "total": total,
        "limit": limit,
        "offset": offset,
        "retention_days": retention_days,
        "plan_name": plan_name,
        "export_allowed": export_allowed,
    }


async def get_history_item(
    db: AsyncSession,
    user_id: uuid.UUID,
    change_id: uuid.UUID,
) -> Optional[dict]:
    """Fetch a single activity history item owned by the user."""
    limits = await get_user_plan_limits(db, user_id)
    retention_days = int(limits["history_retention_days"])
    retention_cutoff = datetime.now(timezone.utc) - timedelta(days=retention_days)

    res = await db.execute(
        select(ProfileChange, MonitoredProfile)
        .join(MonitoredProfile, ProfileChange.profile_id == MonitoredProfile.id)
        .where(
            ProfileChange.id == change_id,
            ProfileChange.user_id == user_id,
            ProfileChange.detected_at >= retention_cutoff,
        )
    )
    row = res.first()
    if row is None:
        return None
    ch, prof = row
    saved_res = await db.execute(
        select(VaultFile.id).where(
            VaultFile.user_id == user_id,
            VaultFile.source_change_id == ch.id,
        ).limit(1)
    )
    saved_ids = {ch.id} if saved_res.scalar_one_or_none() is not None else set()
    return await _serialize_change_row(ch, prof, retention_days, saved_ids)


def format_history_export(items: list[dict], export_format: str) -> tuple[str, str, str]:
    """Serialize history items into CSV or JSON. Returns (content, media_type, extension)."""
    fmt = export_format.strip().lower()
    if fmt == "json":
        serializable = [
            {
                "id": item["id"],
                "platform": item["platform"],
                "username": item["username"],
                "field_name": item["field_name"],
                "change_type": item["change_type"],
                "old_value": item["old_value"],
                "new_value": item["new_value"],
                "detected_at": item["detected_at"].isoformat(),
                "expires_at": item["expires_at"].isoformat(),
            }
            for item in items
        ]
        return json.dumps({"history": serializable}, indent=2), "application/json", "json"

    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(
        ["ID", "Platform", "Username", "Field", "Change Type", "Previous Value", "Updated Value", "Detected At", "Expires At"]
    )
    for item in items:
        writer.writerow([
            item["id"],
            item["platform"],
            item["username"],
            item["field_name"],
            item["change_type"],
            item["old_value"] or "",
            item["new_value"] or "",
            item["detected_at"].isoformat(),
            item["expires_at"].isoformat(),
        ])
    return output.getvalue(), "text/csv; charset=utf-8", "csv"


async def cleanup_expired_history(db: AsyncSession) -> int:
    """Delete expired profile_changes per each user's plan retention policy.

    Saved vault_files remain intact (their source_change_id FK is SET NULL).
    """
    user_ids = (await db.execute(select(User.id))).scalars().all()
    total_deleted = 0
    now = datetime.now(timezone.utc)

    for uid in user_ids:
        limits = await get_user_plan_limits(db, uid)
        retention_days = int(limits["history_retention_days"])
        cutoff = now - timedelta(days=retention_days)
        res = await db.execute(
            delete(ProfileChange).where(
                ProfileChange.user_id == uid,
                ProfileChange.detected_at < cutoff,
            )
        )
        total_deleted += int(res.rowcount or 0)

    await db.commit()
    return total_deleted
