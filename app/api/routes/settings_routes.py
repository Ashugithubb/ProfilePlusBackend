"""User Settings API Routes."""
import re
import uuid
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user_id
from app.core.database import get_db
from app.models.user import User, UserSettings
from app.services.push_service import get_effective_preferences

router = APIRouter()

HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class NotificationPreferencesModel(BaseModel):
    in_app_enabled: bool = True
    change_types: list[str] = ["text", "image", "numeric", "boolean"]
    platforms: list[str] = ["instagram"]


class SettingsResponse(BaseModel):
    full_name: Optional[str] = None
    push_enabled: bool = False
    email_enabled: bool = True
    quiet_hours_start: Optional[str] = None
    quiet_hours_end: Optional[str] = None
    timezone: str = "Asia/Kolkata"
    preferred_currency: str = "INR"
    notification_preferences: NotificationPreferencesModel = NotificationPreferencesModel()

    model_config = {"from_attributes": True}


class UpdateSettingsRequest(BaseModel):
    full_name: Optional[str] = None
    push_enabled: Optional[bool] = None
    email_enabled: Optional[bool] = None
    quiet_hours_start: Optional[str] = None
    quiet_hours_end: Optional[str] = None
    timezone: Optional[str] = None
    preferred_currency: Optional[str] = None
    notification_preferences: Optional[NotificationPreferencesModel] = None

    @field_validator("quiet_hours_start", "quiet_hours_end", mode="before")
    @classmethod
    def validate_hhmm(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "":
            return None
        cleaned = v.strip()
        if not HHMM_RE.match(cleaned):
            raise ValueError("Quiet hours must be in HH:MM 24-hour format (e.g. 22:00).")
        return cleaned


def _serialize_settings(user: User, user_settings: UserSettings) -> SettingsResponse:
    prefs = get_effective_preferences(user_settings)
    return SettingsResponse(
        full_name=user.full_name,
        push_enabled=user_settings.push_enabled,
        email_enabled=user_settings.email_enabled,
        quiet_hours_start=user_settings.quiet_hours_start,
        quiet_hours_end=user_settings.quiet_hours_end,
        timezone=user_settings.timezone,
        preferred_currency=user_settings.preferred_currency,
        notification_preferences=NotificationPreferencesModel(**prefs),
    )


@router.get("", response_model=SettingsResponse)
async def get_settings(user_id: str = Depends(get_current_user_id), db: AsyncSession = Depends(get_db)):
    """Get user settings and notification preferences."""
    parsed_id = uuid.UUID(user_id)
    user_result = await db.execute(select(User).where(User.id == parsed_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    result = await db.execute(select(UserSettings).where(UserSettings.user_id == parsed_id))
    user_settings = result.scalar_one_or_none()
    if not user_settings:
        user_settings = UserSettings(user_id=parsed_id)
        db.add(user_settings)
        await db.commit()
        await db.refresh(user_settings)

    return _serialize_settings(user, user_settings)


@router.patch("", response_model=SettingsResponse)
async def update_settings(
    payload: UpdateSettingsRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Update user profile display name and notification preferences."""
    parsed_id = uuid.UUID(user_id)
    user_result = await db.execute(select(User).where(User.id == parsed_id))
    user = user_result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    result = await db.execute(select(UserSettings).where(UserSettings.user_id == parsed_id))
    user_settings = result.scalar_one_or_none()
    if not user_settings:
        user_settings = UserSettings(user_id=parsed_id)
        db.add(user_settings)

    update_data = payload.model_dump(exclude_unset=True)
    if "full_name" in update_data:
        user.full_name = update_data.pop("full_name")

    for field, value in update_data.items():
        setattr(user_settings, field, value)

    await db.commit()
    await db.refresh(user)
    await db.refresh(user_settings)

    return _serialize_settings(user, user_settings)
