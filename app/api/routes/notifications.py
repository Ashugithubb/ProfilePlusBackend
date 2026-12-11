"""Notifications & Browser Push API Routes."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.auth import ensure_user_id_provisioned
from app.core.auth import get_current_user_claims, get_current_user_id
from app.core.config import settings
from app.core.database import get_db
from app.models.notification import NotificationDelivery, PushSubscription
from app.schemas.notification import (
    DeliveryLogResponse,
    NotificationListResponse,
    PushSubscriptionRequest,
    PushUnsubscribeRequest,
    UnreadCountResponse,
)
from app.services.notification_service import (
    delete_notification,
    get_unread_count,
    list_notifications,
    mark_all_notifications_read,
    set_notification_read_status,
)
from app.services.push_service import (
    deactivate_push_subscription,
    send_web_push,
    upsert_push_subscription,
)

router = APIRouter()


def _parse_uuid(value: str) -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid notification ID.")


@router.get("", response_model=NotificationListResponse)
async def list_notifications_route(
    unread_only: bool = Query(False),
    platform: Optional[str] = Query(None),
    notification_type: Optional[str] = Query(None),
    change_type: Optional[str] = Query(None),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """List persisted in-app notifications with filtering and pagination."""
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
    return await list_notifications(
        db=db,
        user_id=user_id,
        unread_only=unread_only,
        platform=platform,
        notification_type=notification_type,
        change_type=change_type,
        limit=limit,
        offset=offset,
    )


@router.get("/unread-count", response_model=UnreadCountResponse)
async def unread_count_route(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Get unread notification count for navigation bell badge."""
    count = await get_unread_count(db, uuid.UUID(user_id))
    return UnreadCountResponse(unread_count=count)


@router.get("/push/vapid-key")
async def get_vapid_public_key():
    """Return the VAPID public key needed to subscribe to Web Push."""
    configured = bool(settings.VAPID_PUBLIC_KEY and settings.VAPID_PRIVATE_KEY)
    return {
        "public_key": settings.VAPID_PUBLIC_KEY if configured else None,
        "configured": configured,
    }


@router.get("/push-subscription")
async def get_push_subscription_status(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Return active browser push subscription count for the current user."""
    uid = uuid.UUID(user_id)
    subs = (
        await db.execute(
            select(PushSubscription).where(
                PushSubscription.user_id == uid,
                PushSubscription.is_active.is_(True),
            )
        )
    ).scalars().all()
    return {"active_count": len(subs)}


@router.post("/push-subscription")
async def register_push_subscription(
    payload: PushSubscriptionRequest,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Save a Web Push subscription for the authenticated user."""
    sub = await upsert_push_subscription(
        db=db,
        user_id=uuid.UUID(user_id),
        endpoint=payload.endpoint,
        p256dh_key=payload.keys.p256dh,
        auth_key=payload.keys.auth,
        user_agent=payload.user_agent or request.headers.get("user-agent"),
    )
    return {"id": str(sub.id), "is_active": sub.is_active}


@router.delete("/push-subscription")
async def remove_push_subscription(
    payload: Optional[PushUnsubscribeRequest] = None,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Unsubscribe one or all active Web Push endpoints for the user."""
    count = await deactivate_push_subscription(
        db=db,
        user_id=uuid.UUID(user_id),
        endpoint=payload.endpoint if payload else None,
    )
    return {"deactivated": count}


@router.post("/push/test")
async def send_test_push(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Send a best-effort test browser push notification to the user's active devices."""
    uid = uuid.UUID(user_id)
    results = await send_web_push(
        db=db,
        user_id=uid,
        title="ProfilePulse Test Alert",
        body="Browser push notifications are active for your account.",
        url="/notifications",
    )
    await db.commit()
    if not results:
        raise HTTPException(status_code=400, detail="No active browser push subscriptions found.")
    return {"deliveries": results}


@router.get("/deliveries", response_model=list[DeliveryLogResponse])
async def list_delivery_logs(
    limit: int = Query(30, ge=1, le=100),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """List recent push and email delivery attempts for diagnostics."""
    uid = uuid.UUID(user_id)
    rows = (
        await db.execute(
            select(NotificationDelivery)
            .where(NotificationDelivery.user_id == uid)
            .order_by(NotificationDelivery.created_at.desc())
            .limit(limit)
        )
    ).scalars().all()
    return [DeliveryLogResponse.model_validate(r, from_attributes=True) for r in rows]


@router.patch("/read-all")
async def mark_all_read_route(
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Mark all notifications as read for the authenticated user."""
    updated = await mark_all_notifications_read(db, uuid.UUID(user_id))
    return {"marked_read": updated, "unread_count": 0}


@router.patch("/{notification_id}/read")
async def mark_read_route(
    notification_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Mark a single notification as read."""
    notif = await set_notification_read_status(db, uuid.UUID(user_id), _parse_uuid(notification_id), True)
    if notif is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"id": str(notif.id), "is_read": notif.is_read, "read_at": notif.read_at}


@router.patch("/{notification_id}/unread")
async def mark_unread_route(
    notification_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Mark a single notification as unread."""
    notif = await set_notification_read_status(db, uuid.UUID(user_id), _parse_uuid(notification_id), False)
    if notif is None:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"id": str(notif.id), "is_read": notif.is_read, "read_at": notif.read_at}


@router.delete("/{notification_id}")
async def delete_notification_route(
    notification_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Delete a notification owned by the authenticated user."""
    deleted = await delete_notification(db, uuid.UUID(user_id), _parse_uuid(notification_id))
    if not deleted:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"deleted": True}
