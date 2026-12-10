"""Pydantic schemas for Private Media Vault & Folders."""
from datetime import datetime
from typing import Any, Optional

from pydantic import BaseModel, field_validator


class SaveMediaRequest(BaseModel):
    change_id: str
    which: str = "new"  # new | old
    folder_id: Optional[str] = None
    file_name: Optional[str] = None


class SaveSnapshotRequest(BaseModel):
    snapshot_id: str
    folder_id: Optional[str] = None
    file_name: Optional[str] = None


class SavePreviewMediaRequest(BaseModel):
    platform: str = "instagram"
    username: str
    image_url: str
    folder_id: Optional[str] = None
    file_name: Optional[str] = None


class UpdateVaultFileRequest(BaseModel):
    file_name: Optional[str] = None
    is_favourite: Optional[bool] = None
    folder_id: Optional[str] = None


class MoveVaultFileRequest(BaseModel):
    folder_id: Optional[str] = None


class CreateFolderRequest(BaseModel):
    folder_name: str


class RenameFolderRequest(BaseModel):
    folder_name: str


class VaultFolderResponse(BaseModel):
    id: str
    folder_name: str
    sort_order: int = 0
    file_count: int = 0
    total_bytes: int = 0
    cover_url: Optional[str] = None
    cover_type: Optional[str] = None
    created_at: datetime

    @field_validator("id", mode="before")
    @classmethod
    def coerce_id(cls, v: Any) -> str:
        return str(v)


class VaultFileResponse(BaseModel):
    id: str
    folder_id: Optional[str] = None
    file_name: str
    file_type: str
    mime_type: str
    file_size_bytes: int
    signed_url: Optional[str] = None
    thumbnail_url: Optional[str] = None
    source_platform: Optional[str] = None
    source_profile_id: Optional[str] = None
    source_change_id: Optional[str] = None
    is_favourite: bool = False
    created_at: datetime
    updated_at: datetime

    @field_validator("id", "folder_id", "source_profile_id", "source_change_id", mode="before")
    @classmethod
    def coerce_uuids(cls, v: Any) -> Optional[str]:
        return str(v) if v is not None else None


class VaultUsageResponse(BaseModel):
    plan_name: str
    total_bytes: int
    used_bytes: int
    remaining_bytes: int
    usage_percent: float
    warning_level: str  # ok | info_80 | upgrade_95 | full_100
    over_quota: bool
    image_count: int
    video_count: int
    image_bytes: int
    video_bytes: int
    largest_files: list[VaultFileResponse] = []
    recent_uploads: list[VaultFileResponse] = []


class VaultFileListResponse(BaseModel):
    files: list[VaultFileResponse]
    total: int
    limit: int
    offset: int
    usage: VaultUsageResponse


class VaultPinSetupRequest(BaseModel):
    pin: str


class VaultPinVerifyRequest(BaseModel):
    pin: str


class VaultPinChangeRequest(BaseModel):
    current_pin: str
    new_pin: str


class VaultPinResetRequest(BaseModel):
    new_pin: str
    account_password: Optional[str] = None


class VaultPinStatusResponse(BaseModel):
    pin_configured: bool
    is_unlocked: bool
    locked_out: bool
    locked_until: Optional[datetime] = None
    failed_attempts: int = 0
    remaining_attempts: int = 5


class VaultUnlockResponse(BaseModel):
    verified: bool
    vault_session_token: str
    expires_at: datetime
