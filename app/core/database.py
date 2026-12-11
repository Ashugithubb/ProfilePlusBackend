"""Database engine and session management."""
from uuid import uuid4

from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase

from app.core.config import settings


def get_async_database_url(raw_url: str) -> str:
    """Normalize PostgreSQL URLs to use asyncpg driver and provide a safe fallback."""
    url = (raw_url or "").strip()
    if not url:
        return "postgresql+asyncpg://postgres:postgres@localhost:5432/profilepulse"
    if url.startswith("postgresql://"):
        return url.replace("postgresql://", "postgresql+asyncpg://", 1)
    if url.startswith("postgres://"):
        return url.replace("postgres://", "postgresql+asyncpg://", 1)
    return url


def get_async_connect_args(database_url: str) -> dict:
    """Disable prepared statement caching when using PgBouncer / Supabase pooler."""
    if not database_url.startswith("postgresql+asyncpg://"):
        return {}
    if "pooler.supabase.com" in database_url or ":6543" in database_url:
        return {
            "statement_cache_size": 0,
            "prepared_statement_cache_size": 0,
            "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__",
        }
    return {}


DATABASE_URL = get_async_database_url(settings.DATABASE_URL)

_engine_kwargs: dict = {
    "echo": settings.SQL_ECHO,
    "pool_pre_ping": True,
}
if DATABASE_URL.startswith("postgresql+asyncpg://"):
    _engine_kwargs.update(
        {
            # Keep local pool small so Session mode (max 15) and Transaction mode
            # are not exhausted across local dev, workers, and production.
            "pool_size": 5,
            "max_overflow": 5,
            "pool_recycle": 300,
            "pool_timeout": 30,
            "connect_args": get_async_connect_args(DATABASE_URL),
        }
    )

# Create async engine
engine = create_async_engine(DATABASE_URL, **_engine_kwargs)

# Session factory
async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


class Base(DeclarativeBase):
    """Base class for all SQLAlchemy models."""
    pass


async def get_db() -> AsyncSession:
    """Dependency that provides a database session."""
    async with async_session_factory() as session:
        try:
            yield session
        finally:
            await session.close()
