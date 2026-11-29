"""ARQ Background Worker & Cron Scheduler for Profile Monitoring."""
from datetime import datetime, timezone
import uuid

from arq import cron
from arq.connections import RedisSettings
from sqlalchemy import select

from app.core.config import settings
from app.core.database import async_session_factory
from app.models.monitoring import MonitoredProfile
from app.services.history_service import cleanup_expired_history
from app.services.monitoring_service import execute_monitoring_check


async def run_profile_check_job(ctx: dict, profile_id: str, idempotency_key: str | None = None) -> dict:
    """Execute a single monitored profile check inside an async DB session."""
    async with async_session_factory() as db:
        return await execute_monitoring_check(
            db=db,
            profile_id=uuid.UUID(profile_id),
            triggered_by="scheduler",
            idempotency_key=idempotency_key,
        )


async def dispatch_due_profile_checks(ctx: dict) -> int:
    """Cron task (every minute): enqueue all active profiles whose next_check_at <= now."""
    now = datetime.now(timezone.utc)
    redis_pool = ctx.get("redis")
    enqueued = 0

    async with async_session_factory() as db:
        result = await db.execute(
            select(MonitoredProfile.id)
            .where(
                MonitoredProfile.status == "active",
                MonitoredProfile.next_check_at <= now,
            )
            .order_by(MonitoredProfile.next_check_at.asc())
            .limit(100)
        )
        due_ids = result.scalars().all()

        for pid in due_ids:
            slot_key = f"scheduled:{pid}:{now.strftime('%Y%m%d%H%M')}"
            if redis_pool is not None:
                await redis_pool.enqueue_job(
                    "run_profile_check_job",
                    str(pid),
                    slot_key,
                    _job_id=slot_key,
                )
            else:
                await execute_monitoring_check(
                    db=db,
                    profile_id=pid,
                    triggered_by="scheduler",
                    idempotency_key=slot_key,
                )
            enqueued += 1

    return enqueued


async def run_history_retention_cleanup(ctx: dict) -> int:
    """Nightly cron task: purge profile_changes past each user's plan retention window."""
    async with async_session_factory() as db:
        return await cleanup_expired_history(db)


class WorkerSettings:
    """ARQ worker entrypoint: run via `arq app.workers.monitoring_worker.WorkerSettings`."""

    functions = [run_profile_check_job]
    cron_jobs = [
        cron(dispatch_due_profile_checks, second=0),
        cron(run_history_retention_cleanup, hour=3, minute=15, second=0),
    ]
    redis_settings = RedisSettings.from_dsn(settings.REDIS_URL)
    max_jobs = 20
    job_timeout = 120
