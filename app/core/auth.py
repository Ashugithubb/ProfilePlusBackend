"""Supabase client and authentication helpers (supports ES256/RS256 JWKS, HS256, and API fallback)."""
from functools import lru_cache
import httpx
import jwt
from jwt import PyJWKClient, PyJWTError
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.core.config import settings

security = HTTPBearer()
ASYMMETRIC_ALGS = {"ES256", "ES384", "RS256", "RS384", "EdDSA"}


@lru_cache(maxsize=4)
def _get_jwks_client(jwks_url: str) -> PyJWKClient:
    return PyJWKClient(jwks_url, cache_keys=True, lifespan=3600)


async def _verify_via_supabase_api(token: str) -> dict:
    if not settings.SUPABASE_URL or not settings.SUPABASE_ANON_KEY:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Supabase authentication is not configured on the server",
        )

    async with httpx.AsyncClient(timeout=10.0) as client:
        resp = await client.get(
            f"{settings.SUPABASE_URL}/auth/v1/user",
            headers={
                "apikey": settings.SUPABASE_ANON_KEY,
                "Authorization": f"Bearer {token}",
            },
        )

    if resp.status_code != 200:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired authentication token",
            headers={"WWW-Authenticate": "Bearer"},
        )

    user_data = resp.json()
    return {
        "sub": user_data.get("id"),
        "email": user_data.get("email"),
        "user_metadata": user_data.get("user_metadata") or {},
        "app_metadata": user_data.get("app_metadata") or {},
        "email_confirmed_at": user_data.get("email_confirmed_at"),
    }


async def verify_supabase_token(token: str) -> dict:
    """Verify a Supabase JWT via JWKS (ES256/RS256), HS256 secret, or Supabase Auth API."""
    try:
        header = jwt.get_unverified_header(token)
    except PyJWTError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Invalid authentication token: {str(e)}",
            headers={"WWW-Authenticate": "Bearer"},
        )

    alg = header.get("alg", "")

    if alg == "HS256" and settings.SUPABASE_JWT_SECRET:
        try:
            return jwt.decode(
                token,
                settings.SUPABASE_JWT_SECRET,
                algorithms=["HS256"],
                audience="authenticated",
            )
        except PyJWTError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid authentication token: {str(e)}",
                headers={"WWW-Authenticate": "Bearer"},
            )

    if alg in ASYMMETRIC_ALGS and settings.SUPABASE_URL:
        jwks_url = f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
        try:
            jwks_client = _get_jwks_client(jwks_url)
            signing_key = jwks_client.get_signing_key_from_jwt(token)
            return jwt.decode(
                token,
                signing_key.key,
                algorithms=[alg],
                audience="authenticated",
            )
        except PyJWTError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Invalid authentication token: {str(e)}",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except Exception:
            # Fallback to Supabase /auth/v1/user if JWKS endpoint is temporarily unreachable
            return await _verify_via_supabase_api(token)

    return await _verify_via_supabase_api(token)


async def get_current_user_claims(
    credentials: HTTPAuthorizationCredentials = Depends(security),
) -> dict:
    """Return verified claims for the authenticated user."""
    claims = await verify_supabase_token(credentials.credentials)
    if not claims.get("sub"):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid token: missing user ID",
        )
    return claims


async def get_current_user_id(
    claims: dict = Depends(get_current_user_claims),
) -> str:
    """Extract the authenticated user's ID from the JWT token."""
    return str(claims["sub"])


def get_supabase_admin_client() -> httpx.AsyncClient:
    """Get an httpx client configured with Supabase service role key."""
    return httpx.AsyncClient(
        base_url=settings.SUPABASE_URL,
        headers={
            "apikey": settings.SUPABASE_SERVICE_ROLE_KEY,
            "Authorization": f"Bearer {settings.SUPABASE_SERVICE_ROLE_KEY}",
            "Content-Type": "application/json",
        },
    )
