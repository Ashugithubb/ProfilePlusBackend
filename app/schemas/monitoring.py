"""Pydantic schemas for Profile Monitoring & Credit Calculator."""
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from pydantic import BaseModel, field_validator


class PreviewProfileRequest(BaseModel):
    platform: str = "instagram"
    input: str  # username or profile URL


class AddProfileRequest(BaseModel):
    platform: str = "instagram"
    input: str
    monitoring_frequency: str = "6h"


class UpdateProfileRequest(BaseModel):
    monitoring_frequency: Optional[str] = None


class SnapshotResponse(BaseModel):
    id: str
    display_name: Optional[str] = None
    biography: Optional[str] = None
    profile_pic_url: Optional[str] = None
    profile_pic_signed_url: Optional[str] = None
    followers_count: Optional[int] = None
    following_count: Optional[int] = None
    posts_count: Optional[int] = None
    is_private: Optional[bool] = None
    is_verified: Optional[bool] = None
    external_url: Optional[str] = None
    captured_at: datetime
    is_saved_to_vault: bool = False

    @field_validator("id", mode="before")
    @classmethod
    def coerce_id(cls, v: Any) -> str:
        return str(v)

    model_config = {"from_attributes": True}


class ChangeResponse(BaseModel):
    id: str
    monitoring_job_id: Optional[str] = None
    change_type: str
    field_name: str
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    old_media_url: Optional[str] = None
    new_media_url: Optional[str] = None
    diff_segments: Optional[list[dict[str, str]]] = None
    detected_at: datetime
    is_saved_to_vault: bool = False

    @field_validator("id", "monitoring_job_id", mode="before")
    @classmethod
    def coerce_id(cls, v: Any) -> Optional[str]:
        return str(v) if v is not None else None


class MonitoredProfileResponse(BaseModel):
    id: str
    platform: str
    username: str
    profile_url: Optional[str] = None
    display_name: Optional[str] = None
    profile_pic_url: Optional[str] = None
    monitoring_frequency: str
    status: str
    is_private: Optional[bool] = None
    is_verified: Optional[bool] = None
    last_checked_at: Optional[datetime] = None
    next_check_at: Optional[datetime] = None
    total_checks: int = 0
    total_changes_detected: int = 0
    field_statuses: Optional[dict[str, str]] = None
    error_message: Optional[str] = None
    created_at: datetime

    @field_validator("id", mode="before")
    @classmethod
    def coerce_id(cls, v: Any) -> str:
        return str(v)

    model_config = {"from_attributes": True}


class ProfileDetailResponse(BaseModel):
    profile: MonitoredProfileResponse
    latest_snapshot: Optional[SnapshotResponse] = None
    snapshots: list[SnapshotResponse] = []
    recent_changes: list[ChangeResponse] = []
    remaining_credits: int = 0
