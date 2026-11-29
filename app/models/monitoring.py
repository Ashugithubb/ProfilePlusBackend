"""SQLAlchemy Models — Monitoring, Snapshots, Changes, Jobs."""
import uuid
from datetime import datetime, timezone
from sqlalchemy import (
    Boolean, Column, DateTime, Integer, String, Text,
    ForeignKey, Index, JSON, UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.database import Base
from app.models.user import utcnow, new_uuid


class MonitoredProfile(Base):
    __tablename__ = "monitored_profiles"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String(30), default="instagram")
    username = Column(String(255), nullable=False)
    profile_url = Column(Text, nullable=True)
    display_name = Column(String(255), nullable=True)
    profile_pic_url = Column(Text, nullable=True)
    monitoring_frequency = Column(String(10), default="6h")  # 30m,1h,2h,4h,6h,12h,24h
    status = Column(String(30), default="active")  # active, paused, paused_no_credits, error, removed
    is_private = Column(Boolean, nullable=True)
    is_verified = Column(Boolean, nullable=True)
    last_checked_at = Column(DateTime(timezone=True), nullable=True)
    next_check_at = Column(DateTime(timezone=True), nullable=True)
    total_checks = Column(Integer, default=0)
    total_changes_detected = Column(Integer, default=0)
    field_statuses = Column(JSON, nullable=True)  # Per-field monitoring status map
    error_message = Column(Text, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    # Relationships
    user = relationship("User", back_populates="monitored_profiles")
    snapshots = relationship("ProfileSnapshot", back_populates="profile", cascade="all, delete-orphan", order_by="ProfileSnapshot.captured_at.desc()")
    changes = relationship("ProfileChange", back_populates="profile", cascade="all, delete-orphan", order_by="ProfileChange.detected_at.desc()")
    jobs = relationship("MonitoringJob", back_populates="profile", cascade="all, delete-orphan")

    __table_args__ = (
        Index("idx_profiles_next_check", "next_check_at", "status",
              postgresql_where=(status == "active")),
        Index("idx_profiles_user_platform", "user_id", "platform"),
    )


class ProfileSnapshot(Base):
    __tablename__ = "profile_snapshots"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    profile_id = Column(UUID(as_uuid=True), ForeignKey("monitored_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    display_name = Column(String(255), nullable=True)
    biography = Column(Text, nullable=True)
    profile_pic_url = Column(Text, nullable=True)
    profile_pic_hash = Column(String(64), nullable=True)  # pHash hex string
    profile_pic_storage_key = Column(Text, nullable=True)  # R2 object key
    followers_count = Column(Integer, nullable=True)
    following_count = Column(Integer, nullable=True)
    posts_count = Column(Integer, nullable=True)
    is_private = Column(Boolean, nullable=True)
    is_verified = Column(Boolean, nullable=True)
    external_url = Column(Text, nullable=True)
    raw_data = Column(JSON, nullable=True)
    captured_at = Column(DateTime(timezone=True), default=utcnow)

    profile = relationship("MonitoredProfile", back_populates="snapshots")

    __table_args__ = (
        Index("idx_snapshots_profile_time", "profile_id", "captured_at"),
    )


class ProfileChange(Base):
    __tablename__ = "profile_changes"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    profile_id = Column(UUID(as_uuid=True), ForeignKey("monitored_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    platform = Column(String(30), default="instagram")
    old_snapshot_id = Column(UUID(as_uuid=True), ForeignKey("profile_snapshots.id", ondelete="SET NULL"), nullable=True)
    new_snapshot_id = Column(UUID(as_uuid=True), ForeignKey("profile_snapshots.id", ondelete="SET NULL"), nullable=True)
    change_type = Column(String(30), nullable=False)  # text, image, numeric
    field_name = Column(String(50), nullable=False)    # biography, display_name, profile_pic, followers_count, etc.
    old_value = Column(Text, nullable=True)
    new_value = Column(Text, nullable=True)
    old_media_key = Column(Text, nullable=True)   # R2 key for old image
    new_media_key = Column(Text, nullable=True)   # R2 key for new image
    monitoring_job_id = Column(UUID(as_uuid=True), ForeignKey("monitoring_jobs.id", ondelete="SET NULL"), nullable=True)
    detected_at = Column(DateTime(timezone=True), default=utcnow)

    profile = relationship("MonitoredProfile", back_populates="changes")
    notifications = relationship("Notification", back_populates="change", cascade="all, delete-orphan")

    __table_args__ = (
        Index("idx_changes_user_time", "user_id", "detected_at"),
        Index("idx_changes_profile_time", "profile_id", "detected_at"),
    )


class MonitoringJob(Base):
    __tablename__ = "monitoring_jobs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    profile_id = Column(UUID(as_uuid=True), ForeignKey("monitored_profiles.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    status = Column(String(20), default="pending")  # pending, running, succeeded, failed, skipped
    idempotency_key = Column(String(255), unique=True, nullable=False)
    credits_charged = Column(Integer, default=0)
    error_message = Column(Text, nullable=True)
    duration_ms = Column(Integer, nullable=True)
    data_source = Column(String(30), nullable=True)  # hikerapi, apify
    changes_detected = Column(Integer, default=0)
    started_at = Column(DateTime(timezone=True), nullable=True)
    completed_at = Column(DateTime(timezone=True), nullable=True)

    profile = relationship("MonitoredProfile", back_populates="jobs")


class BlockedHandle(Base):
    __tablename__ = "blocked_handles"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    platform = Column(String(30), nullable=False, default="instagram")
    username = Column(String(255), nullable=False, index=True)
    reason = Column(Text, nullable=True)
    requested_by_email = Column(String(320), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        UniqueConstraint("platform", "username", name="uq_blocked_platform_username"),
    )
