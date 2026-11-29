"""Phase 1 smoke tests: app import, health route, model registry, JWT verification, and DB URL normalization."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import uuid

from cryptography.hazmat.primitives.asymmetric import ec
import httpx
import jwt
import pytest

import app.models  # noqa: F401
from app.core import auth as auth_core
from app.core.config import settings
from app.core.database import Base, get_async_database_url
from app.main import app as fastapi_app


@pytest.mark.asyncio
async def test_health_endpoint():
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        resp = await client.get("/api/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "healthy"
    assert data["app"] == "ProfilePulse"


def test_all_tables_registered():
    expected_tables = {
        "users",
        "user_settings",
        "plans",
        "monitored_profiles",
        "profile_snapshots",
        "profile_changes",
        "monitoring_jobs",
        "notifications",
        "push_subscriptions",
        "vault_folders",
        "vault_files",
        "vault_security",
        "subscriptions",
        "credit_transactions",
        "webhook_events",
        "audit_logs",
    }
    assert expected_tables.issubset(set(Base.metadata.tables.keys()))


def test_database_url_normalization():
    assert get_async_database_url("") == "postgresql+asyncpg://postgres:postgres@localhost:5432/profilepulse"
    assert get_async_database_url("postgresql://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"
    assert get_async_database_url("postgres://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"
    assert get_async_database_url("postgresql+asyncpg://u:p@host:5432/db") == "postgresql+asyncpg://u:p@host:5432/db"


@pytest.mark.asyncio
async def test_protected_routes_require_auth():
    transport = httpx.ASGITransport(app=fastapi_app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        for path in ["/api/v1/auth/me", "/api/v1/auth/dashboard", "/api/v1/credits/balance", "/api/v1/settings"]:
            resp = await client.get(path)
            assert resp.status_code in (401, 403)


@pytest.mark.asyncio
async def test_verify_hs256_and_es256_tokens(monkeypatch):
    uid = str(uuid.uuid4())
    exp = datetime.now(timezone.utc) + timedelta(minutes=10)

    # HS256 verification
    monkeypatch.setattr(settings, "SUPABASE_JWT_SECRET", "test-hs256-secret-with-at-least-32-bytes")
    hs_token = jwt.encode(
        {"sub": uid, "aud": "authenticated", "exp": exp},
        settings.SUPABASE_JWT_SECRET,
        algorithm="HS256",
    )
    hs_claims = await auth_core.verify_supabase_token(hs_token)
    assert hs_claims["sub"] == uid

    # ES256 verification via JWKS client
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_key = private_key.public_key()
    es_token = jwt.encode(
        {"sub": uid, "aud": "authenticated", "exp": exp},
        private_key,
        algorithm="ES256",
        headers={"kid": "test-kid"},
    )

    class StubJWKClient:
        def get_signing_key_from_jwt(self, token):
            return SimpleNamespace(key=public_key)

    monkeypatch.setattr(auth_core, "_get_jwks_client", lambda url: StubJWKClient())
    es_claims = await auth_core.verify_supabase_token(es_token)
    assert es_claims["sub"] == uid
