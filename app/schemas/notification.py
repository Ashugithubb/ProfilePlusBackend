"""Pydantic schemas for In-App Notification Centre."""
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, field_validator


class NotificationItemResponse(BaseModel):
    id: str
    notification_type: str
    title: str
    message: str
    is_read: bool
    read_at: Optional[datetime] = None
    created_at: datetime
    change_id: Optional[str] = None
    profile_id: Optional[str] = None
    platform: Optional[str] = None
    username: Optional[str] = None
    profile_pic_url: Optional[str] = None
    change_type: Optional[str] = None
    field_name: Optional[str] = None

    @field_validator("id", "change_id", "profile_id", mode="before")
    @classmethod
    def coerce_optional_uuid(cls, v: Any) -> Optional[str]:
        return str(v) if v is not None else None


class NotificationListResponse(BaseModel):
    items: list[NotificationItemResponse]
    total: int
    unread_count: int
    limit: int
    offset: int


class UnreadCountResponse(BaseModel):
    unread_count: int


class PushSubscriptionKeys(BaseModel):
    p256dh: str
    auth: str


class PushSubscriptionRequest(BaseModel):
    endpoint: str
    keys: PushSubscriptionKeys
    user_agent: Optional[str] = None


class PushUnsubscribeRequest(BaseModel):
    endpoint: Optional[str] = None


class DeliveryLogResponse(BaseModel):
    id: str
    notification_id: Optional[str] = None
    channel: str
    status: str
    error_message: Optional[str] = None
    created_at: datetime

    @field_validator("id", "notification_id", mode="before")
    @classmethod
    def coerce_delivery_ids(cls, v: Any) -> Optional[str]:
        return str(v) if v is not None else None
