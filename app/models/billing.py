"""SQLAlchemy Models — Subscriptions, Credits, Billing."""
import uuid
from datetime import datetime, timezone
from sqlalchemy import (
    Boolean, Column, DateTime, Integer, BigInteger, String, Text,
    ForeignKey, Index, JSON,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import relationship

from app.core.database import Base
from app.models.user import utcnow, new_uuid


class Subscription(Base):
    __tablename__ = "subscriptions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    plan_id = Column(UUID(as_uuid=True), ForeignKey("plans.id"), nullable=False)
    subscription_type = Column(String(20), nullable=False)  # monitoring, backup
    provider = Column(String(20), nullable=True)  # razorpay, stripe, free
    provider_subscription_id = Column(String(255), nullable=True, unique=True)
    status = Column(String(20), default="active")  # active, cancelled, past_due, expired
    current_period_start = Column(DateTime(timezone=True), nullable=True)
    current_period_end = Column(DateTime(timezone=True), nullable=True)
    cancelled_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)

    user = relationship("User", back_populates="subscriptions")
    plan = relationship("Plan", back_populates="subscriptions")

    __table_args__ = (
        Index("idx_subscriptions_user_type", "user_id", "subscription_type"),
    )


class CreditTransaction(Base):
    __tablename__ = "credit_transactions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    transaction_type = Column(String(20), nullable=False)  # credit, debit
    credits = Column(Integer, nullable=False)  # positive for credit, negative for debit
    balance_after = Column(Integer, nullable=False)
    description = Column(Text, nullable=True)
    reference_id = Column(UUID(as_uuid=True), nullable=True)  # monitoring_job.id or subscription.id
    idempotency_key = Column(String(255), unique=True, nullable=False)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    user = relationship("User", back_populates="credit_transactions")

    __table_args__ = (
        Index("idx_credit_tx_user_time", "user_id", "created_at"),
    )


class WebhookEvent(Base):
    __tablename__ = "webhook_events"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    provider = Column(String(20), nullable=False)  # razorpay, stripe
    event_type = Column(String(100), nullable=False)
    provider_event_id = Column(String(255), nullable=False)
    payload = Column(JSON, nullable=True)
    processing_status = Column(String(20), default="pending")  # pending, processed, failed
    error_message = Column(Text, nullable=True)
    processed_at = Column(DateTime(timezone=True), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)

    __table_args__ = (
        Index("idx_webhook_provider_event", "provider", "provider_event_id", unique=True),
    )


class PaymentTransaction(Base):
    __tablename__ = "payment_transactions"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    purchase_type = Column(String(30), nullable=False)  # monitoring_plan | storage_plan | credit_topup
    reference_code = Column(String(80), nullable=False)  # plan_name or topup pack key
    provider = Column(String(20), nullable=False)  # razorpay | stripe
    provider_order_id = Column(String(255), nullable=True, index=True)
    provider_payment_id = Column(String(255), nullable=True, unique=True)
    amount_minor = Column(Integer, nullable=False)  # paise or cents
    currency = Column(String(3), nullable=False, default="INR")
    status = Column(String(20), nullable=False, default="pending")  # pending | succeeded | failed | refunded
    invoice_number = Column(String(64), nullable=True, unique=True)
    extra_metadata = Column(JSON, nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
    updated_at = Column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id = Column(UUID(as_uuid=True), primary_key=True, default=new_uuid)
    user_id = Column(UUID(as_uuid=True), ForeignKey("users.id", ondelete="SET NULL"), nullable=True, index=True)
    action = Column(String(100), nullable=False)
    resource_type = Column(String(50), nullable=True)
    resource_id = Column(UUID(as_uuid=True), nullable=True)
    details = Column(JSON, nullable=True)
    ip_address = Column(String(45), nullable=True)
    created_at = Column(DateTime(timezone=True), default=utcnow)
