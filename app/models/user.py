"""SQLAlchemy Models — Users, Settings, Plans."""
import uuid
from datetime import datetime, timezone
from sqlalchemy import (
    Boolean, Column, DateTime, Integer, BigInteger, String, Text,
    ForeignKey, UniqueConstraint, Index, Enum as SAEnum,
    JSON,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.database import Base


def utcnow():
    return datetime.now(timezone.utc)


def new_uuid():
    return uuid.uuid4()


class User(Base):
    __tablename__ = "users"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    email = Column(String(320), unique=True, nullable=False, index=True)
    full_name = Column(String(255), nullable=True)
    avatar_url = Column(Text, nullable=True)
    email_verified = Column(Boolean, default=False)
    auth_provider = Column(String(50), default="email")  # email, google
    is_admin = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # Relationships
    settings = relationship("UserSettings", back_populates="user", uselist=False, cascade="all, delete-orphan")
    monitored_profiles = relationship("MonitoredProfile", back_populates="user", cascade="all, delete-orphan")
    notifications = relationship("Notification", back_populates="user", cascade="all, delete-orphan")
    vault_files = relationship("VaultFile", back_populates="user", cascade="all, delete-orphan")
    vault_folders = relationship("VaultFolder", back_populates="user", cascade="all, delete-orphan")
    vault_security = relationship("VaultSecurity", back_populates="user", uselist=False, cascade="all, delete-orphan")
    subscriptions = relationship("Subscription", back_populates="user", cascade="all, delete-orphan")
    credit_transactions = relationship("CreditTransaction", back_populates="user", cascade="all, delete-orphan")
    push_subscriptions = relationship("PushSubscription", back_populates="user", cascade="all, delete-orphan")


class UserSettings(Base):
    __tablename__ = "user_settings"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    push_enabled = Column(Boolean, default=False)
    email_enabled = Column(Boolean, default=True)
    quiet_hours_start = Column(String(5), nullable=True)  # "22:00"
    quiet_hours_end = Column(String(5), nullable=True)    # "07:00"
    timezone = Column(String(50), default="Asia/Kolkata")
    preferred_currency = Column(String(3), default="INR")
    notification_preferences = Column(JSON, nullable=True)  # {"in_app_enabled": True, "change_types": [...], "platforms": [...]}
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="settings")


class Plan(Base):
    __tablename__ = "plans"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    plan_type = Column(String(20), nullable=False)  # monitoring, storage, backup
    plan_name = Column(String(50), nullable=False)   # free, basic, plus, pro, business
    display_name = Column(String(100), nullable=False)
    monthly_credits = Column(Integer, nullable=True)
    max_profiles = Column(Integer, nullable=True)
    history_retention_days = Column(Integer, nullable=True)
    storage_bytes = Column(BigInteger, nullable=True)
    price_inr_paise = Column(Integer, default=0)  # Price in paise (₹99 = 9900)
    price_usd_cents = Column(Integer, default=0)   # Price in cents ($4.99 = 499)
    billing_interval = Column(String(10), default="monthly")  # monthly, yearly
    features = Column(JSON, nullable=True)  # Additional features as JSON
    is_active = Column(Boolean, default=True)
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    subscriptions = relationship("Subscription", back_populates="plan")

    __table_args__ = (
        UniqueConstraint("plan_type", "plan_name", "billing_interval", name="uq_plan_type_name_interval"),
    )
