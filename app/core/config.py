"""ProfilePulse Backend Configuration"""
from pydantic_settings import BaseSettings
from typing import Optional


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    # App
    APP_NAME: str = "ProfilePulse"
    APP_VERSION: str = "1.0.0"
    DEBUG: bool = False
    SQL_ECHO: bool = False
    API_PREFIX: str = "/api/v1"
    CORS_ORIGINS: list[str] = ["http://localhost:3000"]

    # Supabase
    SUPABASE_URL: str = ""
    SUPABASE_ANON_KEY: str = ""
    SUPABASE_SERVICE_ROLE_KEY: str = ""
    SUPABASE_JWT_SECRET: str = ""

    # Database (Supabase PostgreSQL)
    DATABASE_URL: str = ""

    # Redis
    REDIS_URL: str = "redis://localhost:6379"

    # Cloudflare R2 / S3-Compatible Storage (e.g. R2 or Supabase Storage S3)
    R2_ACCOUNT_ID: str = ""
    R2_ACCESS_KEY_ID: str = ""
    R2_SECRET_ACCESS_KEY: str = ""
    R2_BUCKET_NAME: str = "profilepulse-vault"
    R2_ENDPOINT_URL: str = ""  # https://<account_id>.r2.cloudflarestorage.com
    R2_REGION: str = "auto"

    # Instagram Data Adapters
    INSTAGRAM_PRIMARY_ADAPTER: str = "hikerapi"  # hikerapi | apify
    INSTAGRAM_FALLBACK_ADAPTER: str = "apify"
    HIKERAPI_API_KEY: str = ""
    APIFY_API_TOKEN: str = ""
    APIFY_ACTOR_ID: str = "apify/instagram-profile-scraper"

    # Payments
    RAZORPAY_KEY_ID: str = ""
    RAZORPAY_KEY_SECRET: str = ""
    RAZORPAY_WEBHOOK_SECRET: str = ""
    STRIPE_SECRET_KEY: str = ""
    STRIPE_WEBHOOK_SECRET: str = ""
    STRIPE_PUBLISHABLE_KEY: str = ""

    # Email (Resend)
    RESEND_API_KEY: str = ""
    FROM_EMAIL: str = "notifications@profilepulse.com"

    # Web Push (VAPID)
    VAPID_PUBLIC_KEY: str = ""
    VAPID_PRIVATE_KEY: str = ""
    VAPID_CLAIMS_EMAIL: str = "admin@profilepulse.com"

    # Security
    JWT_ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 60
    VAULT_SESSION_EXPIRE_MINUTES: int = 30
    VAULT_MAX_PIN_ATTEMPTS: int = 5
    VAULT_LOCKOUT_MINUTES: int = 15

    # Monitoring Defaults
    FREE_MONTHLY_CREDITS: int = 10
    FREE_HISTORY_RETENTION_DAYS: int = 7
    FREE_STORAGE_BYTES: int = 524_288_000  # 500 MB
    FREE_MAX_PROFILES: int = 1

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True,
    }


settings = Settings()
