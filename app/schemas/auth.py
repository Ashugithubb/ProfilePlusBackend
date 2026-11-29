"""Auth Pydantic Schemas."""
from pydantic import BaseModel, field_validator
from typing import Optional
from datetime import datetime
from uuid import UUID


class RegisterRequest(BaseModel):
    email: str
    password: str
    full_name: Optional[str] = None


class LoginRequest(BaseModel):
    email: str
    password: str


class ForgotPasswordRequest(BaseModel):
    email: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


class UserResponse(BaseModel):
    id: str
    email: str
    full_name: Optional[str] = None
    avatar_url: Optional[str] = None
    email_verified: bool = False
    auth_provider: str = "email"
    created_at: datetime

    @field_validator("id", mode="before")
    @classmethod
    def coerce_uuid_to_str(cls, v: object) -> str:
        if isinstance(v, UUID):
            return str(v)
        return str(v)

    model_config = {"from_attributes": True}


class AuthResponse(BaseModel):
    user: UserResponse
    access_token: str
    refresh_token: Optional[str] = None
    token_type: str = "bearer"


class DashboardStats(BaseModel):
    active_profiles: int = 0
    changes_this_month: int = 0
    unread_notifications: int = 0
    remaining_credits: int = 0
    storage_used_bytes: int = 0
    current_plan: str = "Free"
