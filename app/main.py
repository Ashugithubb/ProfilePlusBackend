"""FastAPI Application Entry Point."""
from fastapi import FastAPI, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text

from app.core.config import settings
from app.core.database import async_session_factory
from app.api.routes import (
    admin,
    auth,
    billing,
    credits,
    history,
    notifications,
    profiles,
    settings_routes,
    storage,
    vault,
)

app = FastAPI(
    title=settings.APP_NAME,
    version=settings.APP_VERSION,
    description="ProfilePulse API — Never miss a social profile change.",
    docs_url="/api/docs",
    redoc_url="/api/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    return response


PREFIX = settings.API_PREFIX

app.include_router(auth.router, prefix=f"{PREFIX}/auth", tags=["Authentication"])
app.include_router(profiles.router, prefix=f"{PREFIX}/profiles", tags=["Profiles"])
app.include_router(history.router, prefix=f"{PREFIX}/history", tags=["History"])
app.include_router(notifications.router, prefix=f"{PREFIX}/notifications", tags=["Notifications"])
app.include_router(vault.router, prefix=f"{PREFIX}/vault", tags=["Vault"])
app.include_router(credits.router, prefix=f"{PREFIX}/credits", tags=["Credits"])
app.include_router(billing.router, prefix=f"{PREFIX}/billing", tags=["Billing"])
app.include_router(storage.router, prefix=f"{PREFIX}/storage", tags=["Storage"])
app.include_router(settings_routes.router, prefix=f"{PREFIX}/settings", tags=["Settings"])
app.include_router(admin.admin_router, prefix=f"{PREFIX}/admin", tags=["Admin"])
app.include_router(admin.public_router, prefix=f"{PREFIX}", tags=["Compliance"])


@app.get("/api/health")
async def health_check(deep: bool = Query(False)):
    db_status = "skipped"
    if deep:
        try:
            async with async_session_factory() as session:
                await session.execute(text("SELECT 1"))
            db_status = "connected"
        except Exception as exc:
            db_status = f"error: {type(exc).__name__}"

    return {
        "status": "healthy" if db_status in ("skipped", "connected") else "degraded",
        "app": settings.APP_NAME,
        "version": settings.APP_VERSION,
        "database": db_status,
    }
