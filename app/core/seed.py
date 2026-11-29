"""Idempotent seed script for default Monitoring and Cloud Storage/Backup plans."""
import asyncio
from sqlalchemy import select
from app.core.database import async_session_factory
from app.models.user import Plan


DEFAULT_PLANS = [
    # Monitoring Plans
    {
        "plan_type": "monitoring",
        "plan_name": "free",
        "display_name": "Free",
        "monthly_credits": 10,
        "max_profiles": 1,
        "history_retention_days": 7,
        "storage_bytes": 524_288_000,
        "price_inr_paise": 0,
        "price_usd_cents": 0,
        "billing_interval": "monthly",
        "sort_order": 1,
    },
    {
        "plan_type": "monitoring",
        "plan_name": "basic",
        "display_name": "Basic",
        "monthly_credits": 300,
        "max_profiles": 3,
        "history_retention_days": 30,
        "storage_bytes": 524_288_000,
        "price_inr_paise": 9900,
        "price_usd_cents": 299,
        "billing_interval": "monthly",
        "sort_order": 2,
    },
    {
        "plan_type": "monitoring",
        "plan_name": "plus",
        "display_name": "Plus",
        "monthly_credits": 1500,
        "max_profiles": 10,
        "history_retention_days": 90,
        "storage_bytes": 524_288_000,
        "price_inr_paise": 24900,
        "price_usd_cents": 499,
        "billing_interval": "monthly",
        "sort_order": 3,
    },
    {
        "plan_type": "monitoring",
        "plan_name": "pro",
        "display_name": "Pro",
        "monthly_credits": 5000,
        "max_profiles": 25,
        "history_retention_days": 365,
        "storage_bytes": 524_288_000,
        "price_inr_paise": 49900,
        "price_usd_cents": 999,
        "billing_interval": "monthly",
        "sort_order": 4,
    },
    # Cloud Storage & Backup Plans (Independent from Monitoring)
    {
        "plan_type": "storage",
        "plan_name": "free",
        "display_name": "Free Storage (500 MB)",
        "history_retention_days": 7,
        "storage_bytes": 524_288_000,
        "price_inr_paise": 0,
        "price_usd_cents": 0,
        "billing_interval": "monthly",
        "sort_order": 1,
    },
    {
        "plan_type": "storage",
        "plan_name": "storage_basic",
        "display_name": "Storage Basic (5 GB)",
        "history_retention_days": 36500,
        "storage_bytes": 5 * 1024 * 1024 * 1024,
        "price_inr_paise": 4900,
        "price_usd_cents": 199,
        "billing_interval": "monthly",
        "sort_order": 2,
    },
    {
        "plan_type": "storage",
        "plan_name": "storage_plus",
        "display_name": "Storage Plus (25 GB)",
        "history_retention_days": 36500,
        "storage_bytes": 25 * 1024 * 1024 * 1024,
        "price_inr_paise": 14900,
        "price_usd_cents": 499,
        "billing_interval": "monthly",
        "sort_order": 3,
    },
    {
        "plan_type": "storage",
        "plan_name": "storage_pro",
        "display_name": "Storage Pro (100 GB)",
        "history_retention_days": 36500,
        "storage_bytes": 100 * 1024 * 1024 * 1024,
        "price_inr_paise": 39900,
        "price_usd_cents": 999,
        "billing_interval": "monthly",
        "sort_order": 4,
    },
    # Backup Pass entries kept for backward compatibility
    {
        "plan_type": "backup",
        "plan_name": "free",
        "display_name": "7-Day Rolling",
        "history_retention_days": 7,
        "storage_bytes": 524_288_000,
        "price_inr_paise": 0,
        "price_usd_cents": 0,
        "billing_interval": "monthly",
        "sort_order": 1,
    },
    {
        "plan_type": "backup",
        "plan_name": "backup_pass",
        "display_name": "Permanent Backup Pass",
        "history_retention_days": 36500,
        "storage_bytes": 5_368_709_120,
        "price_inr_paise": 4900,
        "price_usd_cents": 199,
        "billing_interval": "monthly",
        "sort_order": 2,
    },
]


async def seed_plans() -> None:
    async with async_session_factory() as db:
        for item in DEFAULT_PLANS:
            result = await db.execute(
                select(Plan).where(
                    Plan.plan_type == item["plan_type"],
                    Plan.plan_name == item["plan_name"],
                    Plan.billing_interval == item["billing_interval"],
                )
            )
            if result.scalar_one_or_none() is None:
                db.add(Plan(**item))
        await db.commit()


if __name__ == "__main__":
    asyncio.run(seed_plans())
    print("Default plans seeded.")
