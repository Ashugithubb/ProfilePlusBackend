"""Notification Centre Service — query, filter, mark read/unread, and delete."""
from datetime import datetime, timezone
from typing import Optional
import uuid

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.monitoring import MonitoredProfile, ProfileChange
from app.models.notification import Notification


def _build_notification_filters(
    user_id: uuid.UUID,
    unread_only: bool = False,
    platform: Optional[str] = None,
    notification_type: Optional[str] = None,
    change_type: Optional[str] = None,
) -> list:
    conditions = [Notification.user_id == user_id]
    if unread_only:
        conditions.append(Notification.is_read.is_(False))
    if notification_type:
        conditions.append(Notification.notification_type == notification_type.strip().lower())
    if platform:
        conditions.append(ProfileChange.platform == platform.strip().lower())
    if change_type:
        conditions.append(ProfileChange.change_type == change_type.strip().lower())
    return conditions


async def get_unread_count(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Return unread notification count for a user."""
    res = await db.execute(
        select(func.count())
        .select_from(Notification)
        .where(Notification.user_id == user_id, Notification.is_read.is_(False))
    )
    return int(res.scalar_one() or 0)


async def list_notifications(
    db: AsyncSession,
    user_id: uuid.UUID,
    unread_only: bool = False,
    platform: Optional[str] = None,
    notification_type: Optional[str] = None,
    change_type: Optional[str] = None,
    limit: int = 20,
    offset: int = 0,
) -> dict:
    """List user notifications joined with optional ProfileChange & MonitoredProfile metadata."""
    conditions = _build_notification_filters(
        user_id=user_id,
        unread_only=unread_only,
        platform=platform,
        notification_type=notification_type,
        change_type=change_type,
    )

    rows_stmt = (
        select(Notification, ProfileChange, MonitoredProfile)
        .outerjoin(ProfileChange, Notification.change_id == ProfileChange.id)
        .outerjoin(MonitoredProfile, ProfileChange.profile_id == MonitoredProfile.id)
        .where(and_(*conditions))
        .order_by(Notification.created_at.desc())
        .limit(limit)
        .offset(offset)
    )
    rows = (await db.execute(rows_stmt)).all()

    unread_subq = (
        select(func.count())
        .select_from(Notification)
        .where(Notification.user_id == user_id, Notification.is_read.is_(False))
        .scalar_subquery()
    )
    if offset == 0 and len(rows) < limit:
        total = len(rows)
        unread_count = int((await db.execute(select(unread_subq))).scalar_one() or 0)
    else:
        total_subq = (
            select(func.count())
            .select_from(Notification)
            .outerjoin(ProfileChange, Notification.change_id == ProfileChange.id)
            .where(and_(*conditions))
            .scalar_subquery()
        )
        counts_row = (await db.execute(select(total_subq.label("total"), unread_subq.label("unread")))).one()
        total = int(counts_row.total or 0)
        unread_count = int(counts_row.unread or 0)

    items = []
    for notif, change, profile in rows:
        items.append(
            {
                "id": str(notif.id),
                "notification_type": notif.notification_type,
                "title": notif.title,
                "message": notif.message,
                "is_read": bool(notif.is_read),
                "read_at": notif.read_at,
                "created_at": notif.created_at,
                "change_id": str(notif.change_id) if notif.change_id else None,
                "profile_id": str(change.profile_id) if change else None,
                "platform": change.platform if change else None,
                "username": profile.username if profile else None,
                "profile_pic_url": profile.profile_pic_url if profile else None,
                "change_type": change.change_type if change else None,
                "field_name": change.field_name if change else None,
            }
        )

    return {
        "items": items,
        "total": total,
        "unread_count": unread_count,
        "limit": limit,
        "offset": offset,
    }


async def set_notification_read_status(
    db: AsyncSession,
    user_id: uuid.UUID,
    notification_id: uuid.UUID,
    is_read: bool,
) -> Optional[Notification]:
    """Update read/unread state on a notification owned by user_id."""
    res = await db.execute(
        select(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == user_id,
        )
    )
    notif = res.scalar_one_or_none()
    if notif is None:
        return None
    notif.is_read = is_read
    notif.read_at = datetime.now(timezone.utc) if is_read else None
    await db.commit()
    await db.refresh(notif)
    return notif


async def mark_all_notifications_read(db: AsyncSession, user_id: uuid.UUID) -> int:
    """Mark all unread notifications for user_id as read."""
    now = datetime.now(timezone.utc)
    res = await db.execute(
        update(Notification)
        .where(Notification.user_id == user_id, Notification.is_read.is_(False))
        .values(is_read=True, read_at=now)
    )
    await db.commit()
    return int(res.rowcount or 0)


async def delete_notification(
    db: AsyncSession,
    user_id: uuid.UUID,
    notification_id: uuid.UUID,
) -> bool:
    """Delete a notification owned by user_id. Returns True if deleted."""
    res = await db.execute(
        delete(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == user_id,
        )
    )
    await db.commit()
    return bool(res.rowcount and res.rowcount > 0)
