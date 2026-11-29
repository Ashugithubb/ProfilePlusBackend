"""SQLAlchemy Models — Vault Files, Folders, Security."""
import uuid
from datetime import datetime, timezone
from sqlalchemy import (
    Boolean, Column, DateTime, Integer, BigInteger, String, Text,
    ForeignKey, Index,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.database import Base
from app.models.user import utcnow, new_uuid


class VaultFolder(Base):
    __tablename__ = "vault_folders"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    folder_name = Column(String(255), nullable=False)
    sort_order = Column(Integer, default=0)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="vault_folders")
    files = relationship("VaultFile", back_populates="folder")


class VaultFile(Base):
    __tablename__ = "vault_files"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    folder_id = Column(UUID(as_uuid=True), ForeignKey("vault_folders.id", ondelete="SET NULL"), nullable=True)
    file_name = Column(String(255), nullable=False)
    file_type = Column(String(20), nullable=False)  # image, video
    mime_type = Column(String(100), nullable=False)
    file_size_bytes = Column(BigInteger, nullable=False)
    storage_object_key = Column(Text, nullable=False)
    thumbnail_object_key = Column(Text, nullable=True)
    source_platform = Column(String(30), nullable=True)
    source_profile_id = Column(UUID(as_uuid=True), nullable=True)
    source_change_id = Column(UUID(as_uuid=True), ForeignKey("profile_changes.id", ondelete="SET NULL"), nullable=True)
    is_favourite = Column(Boolean, default=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="vault_files")
    folder = relationship("VaultFolder", back_populates="files")

    __table_args__ = (
        Index("idx_vault_files_user_folder", "user_id", "folder_id", "created_at"),
        Index("idx_vault_files_user_fav", "user_id", "is_favourite"),
    )


class VaultSecurity(Base):
    __tablename__ = "vault_security"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), unique=True, nullable=False)
    pin_hash = Column(Text, nullable=False)
    failed_attempts = Column(Integer, default=0)
    locked_until = Column(DateTime(timezone=True), nullable=True)
    last_verified_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="vault_security")
