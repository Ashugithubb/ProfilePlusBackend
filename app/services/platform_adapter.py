"""Pluggable social media platform adapters and input validation."""
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
import asyncio
import re
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from app.core.config import settings


class FieldMonitoringStatus(str, Enum):
    SUPPORTED = "supported"
    UNSUPPORTED = "unsupported"
    TEMPORARILY_UNAVAILABLE = "temporarily_unavailable"
    PERMISSION_REQUIRED = "permission_required"
    MONITORING_ERROR = "monitoring_error"


class AdapterError(Exception):
    """Base exception for platform adapter errors."""


class PlatformUnsupportedError(AdapterError):
    """Raised when a platform is not yet supported."""


class InvalidProfileInputError(AdapterError):
    """Raised when username or profile URL is invalid."""


class AdapterNotConfiguredError(AdapterError):
    """Raised when no API credentials are configured for the provider."""


class ProfileNotFoundError(AdapterError):
    """Raised when the profile does not exist or is unreachable."""


class AdapterRateLimitError(AdapterError):
    """Raised when upstream provider hits a rate limit."""


@dataclass
class ProfileData:
    platform: str
    username: str
    profile_url: str
    display_name: Optional[str] = None
    biography: Optional[str] = None
    profile_pic_url: Optional[str] = None
    profile_pic_url_hd: Optional[str] = None
    followers_count: Optional[int] = None
    following_count: Optional[int] = None
    posts_count: Optional[int] = None
    is_private: Optional[bool] = None
    is_verified: Optional[bool] = None
    external_url: Optional[str] = None
    data_source: str = "unknown"
    raw_data: dict[str, Any] = field(default_factory=dict)


INSTAGRAM_USERNAME_RE = re.compile(r"^[a-zA-Z0-9._]{1,30}$")
RESERVED_INSTAGRAM_PATHS = {
    "p", "reel", "reels", "stories", "explore", "accounts", "direct", "tv", "about", "legal",
}
SUPPORTED_PLATFORMS = {"instagram"}
PLANNED_PLATFORMS = {"snapchat", "whatsapp_business"}


def parse_profile_input(platform: str, raw_input: str) -> tuple[str, str, str]:
    """Validate and normalize a username or profile URL.

    Returns (normalized_platform, normalized_username, canonical_profile_url).
    """
    norm_platform = (platform or "instagram").strip().lower()
    if norm_platform in PLANNED_PLATFORMS:
        raise PlatformUnsupportedError(
            f"{norm_platform.replace('_', ' ').title()} monitoring requires official platform API "
            "permissions and is not available yet."
        )
    if norm_platform not in SUPPORTED_PLATFORMS:
        raise InvalidProfileInputError(f"Unsupported platform: {platform}")

    cleaned = (raw_input or "").strip()
    if not cleaned:
        raise InvalidProfileInputError("Please enter a username or profile URL.")

    if cleaned.startswith("http://") or cleaned.startswith("https://") or "instagram.com/" in cleaned:
        url_str = cleaned if cleaned.startswith(("http://", "https://")) else f"https://{cleaned}"
        parsed = urlparse(url_str)
        host = parsed.netloc.lower().lstrip("www.")
        if host not in {"instagram.com", "instagr.am"}:
            raise InvalidProfileInputError("Please enter a valid Instagram profile URL.")
        segments = [seg for seg in parsed.path.split("/") if seg]
        if not segments or segments[0].lower() in RESERVED_INSTAGRAM_PATHS:
            raise InvalidProfileInputError("URL must point to an Instagram profile, not a post or reel.")
        username = segments[0].lstrip("@").lower()
    else:
        username = cleaned.lstrip("@").split("?")[0].strip("/").lower()

    if not INSTAGRAM_USERNAME_RE.match(username):
        raise InvalidProfileInputError(
            "Invalid Instagram username. Use 1–30 letters, numbers, periods, or underscores."
        )

    return norm_platform, username, f"https://www.instagram.com/{username}/"


def compute_field_statuses(data: Optional[ProfileData]) -> dict[str, str]:
    """Compute per-field monitoring eligibility status."""
    if data is None:
        return {
            "profile_pic": FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value,
            "biography": FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value,
            "username": FieldMonitoringStatus.SUPPORTED.value,
            "display_name": FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value,
            "followers_count": FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value,
            "following_count": FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value,
            "posts_count": FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value,
            "external_url": FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value,
            "posts_and_stories": FieldMonitoringStatus.UNSUPPORTED.value,
        }

    return {
        "profile_pic": (
            FieldMonitoringStatus.SUPPORTED.value
            if (data.profile_pic_url_hd or data.profile_pic_url)
            else FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value
        ),
        "biography": FieldMonitoringStatus.SUPPORTED.value,
        "username": FieldMonitoringStatus.SUPPORTED.value,
        "display_name": FieldMonitoringStatus.SUPPORTED.value,
        "followers_count": (
            FieldMonitoringStatus.SUPPORTED.value
            if data.followers_count is not None
            else FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value
        ),
        "following_count": (
            FieldMonitoringStatus.SUPPORTED.value
            if data.following_count is not None
            else FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value
        ),
        "posts_count": (
            FieldMonitoringStatus.SUPPORTED.value
            if data.posts_count is not None
            else FieldMonitoringStatus.TEMPORARILY_UNAVAILABLE.value
        ),
        "external_url": FieldMonitoringStatus.SUPPORTED.value,
        "posts_and_stories": (
            FieldMonitoringStatus.PERMISSION_REQUIRED.value
            if data.is_private
            else FieldMonitoringStatus.UNSUPPORTED.value
        ),
    }


class PlatformAdapter(ABC):
    """Abstract interface for social profile data providers."""

    name: str = "base"

    @abstractmethod
    def is_configured(self) -> bool:
        """Return True if credentials for this provider are configured."""

    @abstractmethod
    async def fetch_profile(self, username: str) -> ProfileData:
        """Fetch current public profile metadata for a username."""


class HikerAPIAdapter(PlatformAdapter):
    """Primary fast REST adapter using HikerAPI."""

    name = "hikerapi"
    BASE_URL = "https://api.hikerapi.com"

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key if api_key is not None else settings.HIKERAPI_API_KEY

    def is_configured(self) -> bool:
        return bool(self.api_key and self.api_key.strip())

    async def fetch_profile(self, username: str) -> ProfileData:
        if not self.is_configured():
            raise AdapterNotConfiguredError("HIKERAPI_API_KEY is not configured.")

        async with httpx.AsyncClient(timeout=15.0) as client:
            resp = await client.get(
                f"{self.BASE_URL}/v1/user/by/username",
                params={"username": username},
                headers={"x-access-key": self.api_key, "accept": "application/json"},
            )

        if resp.status_code == 404:
            raise ProfileNotFoundError(f"Instagram profile @{username} was not found.")
        if resp.status_code == 429:
            raise AdapterRateLimitError("HikerAPI rate limit reached.")
        if resp.status_code != 200:
            raise AdapterError(f"HikerAPI error {resp.status_code}: {resp.text[:200]}")

        payload = resp.json()
        user = payload.get("user", payload)
        if not user or not user.get("username"):
            raise ProfileNotFoundError(f"Instagram profile @{username} returned empty data.")

        hd_info = user.get("hd_profile_pic_url_info") or {}
        pic_hd = hd_info.get("url") or user.get("profile_pic_url_hd")
        pic_std = user.get("profile_pic_url") or pic_hd

        return ProfileData(
            platform="instagram",
            username=user.get("username", username).lower(),
            profile_url=f"https://www.instagram.com/{user.get('username', username).lower()}/",
            display_name=user.get("full_name"),
            biography=user.get("biography"),
            profile_pic_url=pic_std,
            profile_pic_url_hd=pic_hd or pic_std,
            followers_count=user.get("follower_count"),
            following_count=user.get("following_count"),
            posts_count=user.get("media_count"),
            is_private=user.get("is_private"),
            is_verified=user.get("is_verified"),
            external_url=user.get("external_url"),
            data_source=self.name,
            raw_data=user,
        )


class ApifyAdapter(PlatformAdapter):
    """Fallback adapter using Apify Instagram Profile Scraper."""

    name = "apify"
    BASE_URL = "https://api.apify.com/v2"

    def __init__(self, api_token: Optional[str] = None, actor_id: Optional[str] = None):
        self.api_token = api_token if api_token is not None else settings.APIFY_API_TOKEN
        self.actor_id = (actor_id or settings.APIFY_ACTOR_ID).replace("/", "~")

    def is_configured(self) -> bool:
        return bool(self.api_token and self.api_token.strip())

    async def fetch_profile(self, username: str) -> ProfileData:
        if not self.is_configured():
            raise AdapterNotConfiguredError("APIFY_API_TOKEN is not configured.")

        async with httpx.AsyncClient(timeout=45.0) as client:
            start_resp = await client.post(
                f"{self.BASE_URL}/acts/{self.actor_id}/runs",
                params={"token": self.api_token},
                json={"usernames": [username]},
            )
            if start_resp.status_code == 429:
                raise AdapterRateLimitError("Apify rate limit reached.")
            if start_resp.status_code not in (200, 201):
                raise AdapterError(f"Apify run start failed ({start_resp.status_code}).")

            run = start_resp.json().get("data", {})
            run_id = run.get("id")
            if not run_id:
                raise AdapterError("Apify response missing run ID.")

            dataset_id = run.get("defaultDatasetId")
            status_val = run.get("status")
            for _ in range(20):
                if status_val == "SUCCEEDED":
                    break
                if status_val in {"FAILED", "ABORTED", "TIMED-OUT"}:
                    raise AdapterError(f"Apify actor run ended with status: {status_val}")
                await asyncio.sleep(2.5)
                poll_resp = await client.get(
                    f"{self.BASE_URL}/actor-runs/{run_id}",
                    params={"token": self.api_token},
                )
                poll_resp.raise_for_status()
                run_data = poll_resp.json().get("data", {})
                status_val = run_data.get("status")
                dataset_id = run_data.get("defaultDatasetId") or dataset_id

            if status_val != "SUCCEEDED" or not dataset_id:
                raise AdapterError("Apify actor run timed out before finishing.")

            items_resp = await client.get(
                f"{self.BASE_URL}/datasets/{dataset_id}/items",
                params={"token": self.api_token},
            )
            items_resp.raise_for_status()
            items = items_resp.json()

        if not items:
            raise ProfileNotFoundError(f"Instagram profile @{username} was not found.")

        profile = items[0]
        if profile.get("error"):
            raise ProfileNotFoundError(str(profile.get("errorDescription") or profile.get("error")))

        external_urls = profile.get("externalUrls") or []
        ext_url = profile.get("externalUrl") or profile.get("external_url")
        if not ext_url and external_urls and isinstance(external_urls[0], dict):
            ext_url = external_urls[0].get("url")

        return ProfileData(
            platform="instagram",
            username=(profile.get("username") or username).lower(),
            profile_url=profile.get("url") or f"https://www.instagram.com/{username}/",
            display_name=profile.get("fullName") or profile.get("full_name"),
            biography=profile.get("biography"),
            profile_pic_url=profile.get("profilePicUrl") or profile.get("profile_pic_url"),
            profile_pic_url_hd=profile.get("profilePicUrlHD") or profile.get("profilePicUrl"),
            followers_count=profile.get("followersCount") if profile.get("followersCount") is not None else profile.get("follower_count"),
            following_count=profile.get("followsCount") if profile.get("followsCount") is not None else profile.get("following_count"),
            posts_count=profile.get("postsCount") if profile.get("postsCount") is not None else profile.get("media_count"),
            is_private=profile.get("private") if profile.get("private") is not None else profile.get("is_private"),
            is_verified=profile.get("verified") if profile.get("verified") is not None else profile.get("is_verified"),
            external_url=ext_url,
            data_source=self.name,
            raw_data=profile,
        )


class FallbackChainAdapter(PlatformAdapter):
    """Tries configured adapters in priority order, stopping immediately on 404."""

    name = "chain"

    def __init__(self, adapters: list[PlatformAdapter]):
        self.adapters = adapters

    def is_configured(self) -> bool:
        return any(adapter.is_configured() for adapter in self.adapters)

    async def fetch_profile(self, username: str) -> ProfileData:
        configured = [a for a in self.adapters if a.is_configured()]
        if not configured:
            raise AdapterNotConfiguredError(
                "No Instagram data provider is configured. Set HIKERAPI_API_KEY or APIFY_API_TOKEN in backend/.env."
            )

        last_error: Optional[Exception] = None
        for adapter in configured:
            try:
                return await adapter.fetch_profile(username)
            except ProfileNotFoundError:
                raise
            except AdapterError as exc:
                last_error = exc

        raise AdapterError(f"All configured Instagram providers failed: {last_error}")


def get_instagram_adapter() -> FallbackChainAdapter:
    """Build primary -> fallback adapter chain from environment settings."""
    registry: dict[str, PlatformAdapter] = {
        "hikerapi": HikerAPIAdapter(),
        "apify": ApifyAdapter(),
    }
    ordered: list[PlatformAdapter] = []
    for name in [settings.INSTAGRAM_PRIMARY_ADAPTER, settings.INSTAGRAM_FALLBACK_ADAPTER]:
        adapter = registry.get((name or "").lower())
        if adapter and adapter not in ordered:
            ordered.append(adapter)
    for adapter in registry.values():
        if adapter not in ordered:
            ordered.append(adapter)
    return FallbackChainAdapter(ordered)
