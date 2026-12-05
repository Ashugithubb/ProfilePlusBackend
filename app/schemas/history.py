"""Pydantic schemas for Activity History and Before/After Comparison."""
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, field_validator


class HistoryItemResponse(BaseModel):
    id: str
    monitoring_job_id: Optional[str] = None
    profile_id: str
    platform: str
    username: str
    profile_display_name: Optional[str] = None
    profile_pic_url: Optional[str] = None
    profile_url: Optional[str] = None
    change_type: str
    field_name: str
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    old_media_url: Optional[str] = None
    new_media_url: Optional[str] = None
    diff_segments: Optional[list[dict[str, str]]] = None
    detected_at: datetime
    expires_at: datetime
    is_saved_to_vault: bool = False

    @field_validator("id", "profile_id", mode="before")
    @classmethod
    def coerce_ids(cls, v: Any) -> str:
        return str(v)


class HistoryListResponse(BaseModel):
    items: list[HistoryItemResponse]
    total: int
    limit: int
    offset: int
    retention_days: int
    plan_name: str
    export_allowed: bool
