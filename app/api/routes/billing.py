"""Subscription, Billing, Credit Top-Up & Webhook API Routes."""
import uuid
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.auth import ensure_user_provisioned
from app.core.auth import get_current_user_claims, get_current_user_id
from app.core.database import get_db
from app.models.billing import PaymentTransaction
from app.services.billing_service import (
    InvalidBillingRequestError,
    PaymentProviderNotConfiguredError,
    WebhookSignatureError,
    cancel_user_subscription,
    create_checkout,
    get_user_subscriptions,
    list_billing_catalog,
    process_razorpay_webhook,
    process_stripe_webhook,
    verify_razorpay_payment,
)

router = APIRouter()


class CheckoutRequest(BaseModel):
    purchase_type: str  # monitoring_plan | storage_plan | credit_topup
    reference_code: str
    currency: str = "INR"
    success_url: str = "http://localhost:3000/billing?status=success"
    cancel_url: str = "http://localhost:3000/billing?status=cancelled"


class VerifyRazorpayRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str


def _parse_uuid(value: str, label: str = "ID") -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {label}.")


def _handle_billing_error(exc: Exception) -> HTTPException:
    if isinstance(exc, PaymentProviderNotConfiguredError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    if isinstance(exc, InvalidBillingRequestError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, WebhookSignatureError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.get("/plans")
async def get_billing_plans(db: AsyncSession = Depends(get_db)):
    """List available monitoring plans, storage plans, and credit top-up packs."""
    return await list_billing_catalog(db)


@router.get("/subscriptions")
async def get_subscriptions(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Get independent monitoring and storage subscriptions for the authenticated user."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    user = await ensure_user_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None or bool(user_meta.get("email_verified")),
        auth_provider=app_meta.get("provider", "email"),
    )
    return await get_user_subscriptions(db, user.id)


@router.post("/checkout")
async def start_checkout(
    payload: CheckoutRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Initiate Razorpay (INR) or Stripe (USD) checkout for plans or credit top-ups."""
    try:
        return await create_checkout(
            db=db,
            user_id=_parse_uuid(user_id, "user ID"),
            purchase_type=payload.purchase_type,
            reference_code=payload.reference_code,
            currency=payload.currency,
            success_url=payload.success_url,
            cancel_url=payload.cancel_url,
        )
    except Exception as exc:
        raise _handle_billing_error(exc)


@router.post("/verify-razorpay")
async def verify_razorpay_checkout(
    payload: VerifyRazorpayRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Verify Razorpay Checkout payment signature and fulfill purchase."""
    try:
        tx = await verify_razorpay_payment(
            db=db,
            user_id=_parse_uuid(user_id, "user ID"),
            razorpay_order_id=payload.razorpay_order_id,
            razorpay_payment_id=payload.razorpay_payment_id,
            razorpay_signature=payload.razorpay_signature,
        )
        return {
            "status": tx.status,
            "transaction_id": str(tx.id),
            "invoice_number": tx.invoice_number,
        }
    except Exception as exc:
        raise _handle_billing_error(exc)


@router.post("/subscriptions/{subscription_id}/cancel")
async def cancel_subscription_route(
    subscription_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Cancel an active monitoring or storage subscription."""
    res = await cancel_user_subscription(
        db, _parse_uuid(user_id, "user ID"), _parse_uuid(subscription_id, "subscription ID")
    )
    if res is None:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    return res


@router.get("/transactions")
async def list_payment_transactions(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """List user's payment transactions and invoice references."""
    uid = _parse_uuid(user_id, "user ID")
    rows = (
        await db.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.user_id == uid)
            .order_by(PaymentTransaction.created_at.desc())
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    return {
        "transactions": [
            {
                "id": str(tx.id),
                "purchase_type": tx.purchase_type,
                "reference_code": tx.reference_code,
                "provider": tx.provider,
                "amount_minor": tx.amount_minor,
                "currency": tx.currency,
                "status": tx.status,
                "invoice_number": tx.invoice_number,
                "created_at": tx.created_at,
            }
            for tx in rows
        ]
    }


@router.get("/invoices/{transaction_id}")
async def get_invoice_detail(
    transaction_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Get structured invoice details for a succeeded payment transaction."""
    tx = (
        await db.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.id == _parse_uuid(transaction_id, "transaction ID"),
                PaymentTransaction.user_id == _parse_uuid(user_id, "user ID"),
            )
        )
    ).scalar_one_or_none()
    if tx is None:
        raise HTTPException(status_code=404, detail="Invoice not found.")
    return {
        "invoice_number": tx.invoice_number or f"DRAFT-{str(tx.id)[:8].upper()}",
        "transaction_id": str(tx.id),
        "purchase_type": tx.purchase_type,
        "reference_code": tx.reference_code,
        "provider": tx.provider,
        "amount_minor": tx.amount_minor,
        "currency": tx.currency,
        "status": tx.status,
        "issued_at": tx.created_at,
    }


@router.post("/webhooks/razorpay")
async def razorpay_webhook(
    request: Request,
    x_razorpay_signature: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Receive and verify Razorpay webhooks idempotently."""
    raw_body = await request.body()
    try:
        return await process_razorpay_webhook(db, raw_body, x_razorpay_signature or "")
    except Exception as exc:
        raise _handle_billing_error(exc)


@router.post("/webhooks/stripe")
async def stripe_webhook(
    request: Request,
    stripe_signature: Optional[str] = Header(None),
    db: AsyncSession = Depends(get_db),
):
    """Receive and verify Stripe webhooks idempotently."""
    raw_body = await request.body()
    try:
        return await process_stripe_webhook(db, raw_body, stripe_signature or "")
    except Exception as exc:
        raise _handle_billing_error(exc)
