"""Credits Balance and Ledger API Routes."""
import uuid
from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.auth import ensure_user_provisioned
from app.core.auth import get_current_user_claims
from app.core.database import get_db
from app.models.billing import CreditTransaction
from app.services.credit_service import get_credit_summary

router = APIRouter()


@router.get("/balance")
async def get_credit_balance_route(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Get current credit balance and allocation breakdown."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    user = await ensure_user_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None,
        auth_provider=app_meta.get("provider", "email"),
    )
    return await get_credit_summary(db, user.id)


@router.get("/ledger")
async def get_credit_ledger(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Get paginated credit transaction history for the authenticated user."""
    uid = uuid.UUID(str(claims["sub"]))
    res = await db.execute(
        select(CreditTransaction)
        .where(CreditTransaction.user_id == uid)
        .order_by(CreditTransaction.created_at.desc(), CreditTransaction.id.desc())
        .limit(limit)
        .offset(offset)
    )
    items = [
        {
            "id": str(tx.id),
            "transaction_type": tx.transaction_type,
            "credits": tx.credits,
            "balance_after": tx.balance_after,
            "description": tx.description,
            "created_at": tx.created_at,
        }
        for tx in res.scalars().all()
    ]
    return {"transactions": items, "limit": limit, "offset": offset}
