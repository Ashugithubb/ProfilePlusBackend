"""Cloud Storage Subscription & Usage API Routes."""
from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.auth import ensure_user_provisioned
from app.core.auth import get_current_user_claims
from app.core.database import get_db
from app.services.billing_service import list_billing_catalog
from app.services.vault_service import get_vault_usage

router = APIRouter()


@router.get("/plans")
async def list_storage_plans(db: AsyncSession = Depends(get_db)):
    """List independent cloud storage plans."""
    catalog = await list_billing_catalog(db)
    return {"plans": catalog["storage_plans"]}


@router.get("/usage")
async def get_storage_usage_route(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Get cloud storage usage and quota status."""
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
    return await get_vault_usage(db, user.id, include_lists=True)
