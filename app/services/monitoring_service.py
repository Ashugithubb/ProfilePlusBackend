"""Monitoring Service — preview, profile creation, scheduled check execution."""
from datetime import datetime, timedelta, timezone
import time
from typing import Optional
import uuid

import httpx
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.monitoring import (
    BlockedHandle,
    MonitoredProfile,
    MonitoringJob,
    ProfileChange,
    ProfileSnapshot,
)
from app.models.notification import Notification
from app.models.user import UserSettings
from app.services.change_detector import compute_phash, detect_snapshot_changes
from app.services.credit_service import (
    FREQUENCY_LABELS,
    FREQUENCY_SECONDS,
    InsufficientCreditsError,
    deduct_credit,
    estimate_monthly_credits,
    get_credit_balance,
    get_user_plan_limits,
    validate_frequency,
)
from app.services.platform_adapter import (
    AdapterError,
    AdapterNotConfiguredError,
    PlatformAdapter,
    ProfileData,
    compute_field_statuses,
    get_instagram_adapter,
    parse_profile_input,
)
from app.services.push_service import dispatch_external_notifications, matches_notification_filters
from app.services.storage_service import storage_service

FIELD_DISPLAY_NAMES: dict[str, str] = {
    "profile_pic": "Profile Picture",
    "biography": "Bio",
    "display_name": "Display Name",
    "external_url": "External Link",
    "followers_count": "Followers",
    "following_count": "Following",
    "posts_count": "Posts Count",
    "is_private": "Privacy Status",
    "is_verified": "Verification Badge",
}


def _format_label_list(labels: list[str]) -> str:
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return f"{labels[0]} and {labels[1]}"
    return ", ".join(labels[:-1]) + f", and {labels[-1]}"


class ProfileBlockedError(Exception):
    """Raised when a handle is on the opt-out blocklist."""


class PlanLimitError(Exception):
    """Raised when the user reached max monitored profiles for their plan."""


class DuplicateProfileError(Exception):
    """Raised when the user is already monitoring this handle."""


def _next_check_time(frequency: str, from_time: Optional[datetime] = None) -> datetime:
    base = from_time or datetime.now(timezone.utc)
    return base + timedelta(seconds=FREQUENCY_SECONDS[frequency])


async def _is_handle_blocked(db: AsyncSession, platform: str, username: str) -> bool:
    result = await db.execute(
        select(BlockedHandle.id).where(
            BlockedHandle.platform == platform,
            BlockedHandle.username == username,
        )
    )
    return result.scalar_one_or_none() is not None


async def _download_and_hash_image(
    image_url: Optional[str],
    profile_id: uuid.UUID,
    snapshot_id: uuid.UUID,
) -> tuple[Optional[str], Optional[str]]:
    """Download profile picture bytes, compute pHash, and store privately."""
    if not image_url:
        return None, None
    try:
        async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
            resp = await client.get(image_url)
            if resp.status_code != 200 or not resp.content:
                return None, None
            content_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
            ext = "png" if "png" in content_type else "webp" if "webp" in content_type else "jpg"
            phash = compute_phash(resp.content)
            object_key = f"snapshots/{profile_id}/{snapshot_id}.{ext}"
            stored_key = await storage_service.put_bytes(object_key, resp.content, content_type)
            return phash, stored_key
    except Exception:
        return None, None


def _build_frequency_options(current_balance: int) -> list[dict]:
    options = []
    for freq, label in FREQUENCY_LABELS.items():
        est = estimate_monthly_credits(freq, 1)
        options.append(
            {
                "frequency": freq,
                "label": label,
                "checks_per_day": est["checks_per_day"],
                "estimated_monthly_credits": est["monthly_credits"],
                "fits_current_balance": current_balance >= 1,
                "covers_full_month": current_balance >= est["monthly_credits"],
            }
        )
    return options


async def preview_profile(
    db: AsyncSession,
    user_id: uuid.UUID,
    platform: str,
    raw_input: str,
    adapter: Optional[PlatformAdapter] = None,
) -> dict:
    """Validate handle, check eligibility, and preview permitted public profile data."""
    norm_platform, username, profile_url = parse_profile_input(platform, raw_input)

    if await _is_handle_blocked(db, norm_platform, username):
        raise ProfileBlockedError(
            f"@{username} has opted out of monitoring on ProfilePulse."
        )

    balance = await get_credit_balance(db, user_id)
    freq_options = _build_frequency_options(balance)
    active_adapter = adapter or get_instagram_adapter()

    if not active_adapter.is_configured():
        return {
            "platform": norm_platform,
            "username": username,
            "profile_url": profile_url,
            "eligible": False,
            "eligibility_status": "provider_unavailable",
            "message": "Instagram data provider is not configured yet. Set HIKERAPI_API_KEY or APIFY_API_TOKEN in backend/.env.",
            "field_statuses": compute_field_statuses(None),
            "profile": None,
            "remaining_credits": balance,
            "frequency_options": freq_options,
        }

    data = await active_adapter.fetch_profile(username)
    return {
        "platform": norm_platform,
        "username": data.username,
        "profile_url": data.profile_url,
        "eligible": True,
        "eligibility_status": "eligible",
        "message": "Profile is eligible for public header monitoring.",
        "field_statuses": compute_field_statuses(data),
        "profile": {
            "username": data.username,
            "display_name": data.display_name,
            "biography": data.biography,
            "profile_pic_url": data.profile_pic_url_hd or data.profile_pic_url,
            "followers_count": data.followers_count,
            "following_count": data.following_count,
            "posts_count": data.posts_count,
            "is_private": data.is_private,
            "is_verified": data.is_verified,
            "external_url": data.external_url,
            "data_source": data.data_source,
        },
        "remaining_credits": balance,
        "frequency_options": freq_options,
    }


async def add_monitored_profile(
    db: AsyncSession,
    user_id: uuid.UUID,
    platform: str,
    raw_input: str,
    frequency: str,
    adapter: Optional[PlatformAdapter] = None,
) -> MonitoredProfile:
    """Validate eligibility, fetch initial snapshot, and activate profile monitoring."""
    norm_platform, username, profile_url = parse_profile_input(platform, raw_input)
    freq = validate_frequency(frequency)

    if await _is_handle_blocked(db, norm_platform, username):
        raise ProfileBlockedError(f"@{username} has opted out of monitoring on ProfilePulse.")

    # Check duplicate active/paused profile for this user
    dup_res = await db.execute(
        select(MonitoredProfile).where(
            MonitoredProfile.user_id == user_id,
            MonitoredProfile.platform == norm_platform,
            MonitoredProfile.username == username,
            MonitoredProfile.status != "removed",
        )
    )
    if dup_res.scalar_one_or_none() is not None:
        raise DuplicateProfileError(f"You are already monitoring @{username}.")

    # Check plan profile limit
    limits = await get_user_plan_limits(db, user_id)
    count_res = await db.execute(
        select(func.count())
        .select_from(MonitoredProfile)
        .where(
            MonitoredProfile.user_id == user_id,
            MonitoredProfile.status != "removed",
        )
    )
    current_profiles = int(count_res.scalar_one() or 0)
    if current_profiles >= int(limits["max_profiles"]):
        raise PlanLimitError(
            f"Your {limits['plan_name']} plan allows up to {limits['max_profiles']} monitored profile(s). Upgrade to add more."
        )

    balance = await get_credit_balance(db, user_id)
    if balance < 1:
        raise InsufficientCreditsError("You need at least 1 monitoring credit to add and initialize a profile.")

    active_adapter = adapter or get_instagram_adapter()
    if not active_adapter.is_configured():
        raise AdapterNotConfiguredError(
            "Instagram data provider is not configured. Add HIKERAPI_API_KEY or APIFY_API_TOKEN in backend/.env."
        )

    started = time.perf_counter()
    data: ProfileData = await active_adapter.fetch_profile(username)
    duration_ms = int((time.perf_counter() - started) * 1000)

    now = datetime.now(timezone.utc)
    profile_id = uuid.uuid4()
    snapshot_id = uuid.uuid4()
    job_id = uuid.uuid4()

    pic_url = data.profile_pic_url_hd or data.profile_pic_url
    pic_hash, pic_key = await _download_and_hash_image(pic_url, profile_id, snapshot_id)

    profile = MonitoredProfile(
        id=profile_id,
        user_id=user_id,
        platform=norm_platform,
        username=data.username,
        profile_url=data.profile_url or profile_url,
        display_name=data.display_name,
        profile_pic_url=pic_url,
        monitoring_frequency=freq,
        status="active",
        is_private=data.is_private,
        is_verified=data.is_verified,
        last_checked_at=now,
        next_check_at=_next_check_time(freq, now),
        total_checks=1,
        total_changes_detected=0,
        field_statuses=compute_field_statuses(data),
    )
    db.add(profile)

    snapshot = ProfileSnapshot(
        id=snapshot_id,
        profile_id=profile_id,
        display_name=data.display_name,
        biography=data.biography,
        profile_pic_url=pic_url,
        profile_pic_hash=pic_hash,
        profile_pic_storage_key=pic_key,
        followers_count=data.followers_count,
        following_count=data.following_count,
        posts_count=data.posts_count,
        is_private=data.is_private,
        is_verified=data.is_verified,
        external_url=data.external_url,
        raw_data=data.raw_data,
        captured_at=now,
    )
    db.add(snapshot)

    job = MonitoringJob(
        id=job_id,
        profile_id=profile_id,
        user_id=user_id,
        status="succeeded",
        idempotency_key=f"init:{profile_id}",
        credits_charged=1,
        duration_ms=duration_ms,
        data_source=data.data_source,
        changes_detected=0,
        started_at=now,
        completed_at=now,
    )
    db.add(job)
    await db.flush()

    await deduct_credit(
        db=db,
        user_id=user_id,
        amount=1,
        description=f"Initial snapshot for @{data.username}",
        reference_id=job_id,
        idempotency_key=f"check:{job_id}",
    )

    await db.commit()
    await db.refresh(profile)
    return profile


async def execute_monitoring_check(
    db: AsyncSession,
    profile_id: uuid.UUID,
    triggered_by: str = "scheduler",
    idempotency_key: Optional[str] = None,
    adapter: Optional[PlatformAdapter] = None,
) -> dict:
    """Run an idempotent monitoring check, detect changes, and bill 1 credit on success."""
    prof_res = await db.execute(select(MonitoredProfile).where(MonitoredProfile.id == profile_id))
    profile = prof_res.scalar_one_or_none()
    if profile is None or profile.status == "removed":
        return {"status": "skipped", "reason": "profile_not_found"}

    if triggered_by == "scheduler" and profile.status != "active":
        return {"status": "skipped", "reason": f"profile_status_{profile.status}"}

    # Blocklist check
    if await _is_handle_blocked(db, profile.platform, profile.username):
        profile.status = "paused"
        profile.error_message = "Handle opted out of monitoring."
        await db.commit()
        return {"status": "skipped", "reason": "handle_blocked"}

    # Check credits BEFORE performing billable fetch
    balance = await get_credit_balance(db, profile.user_id)
    if balance < 1:
        profile.status = "paused_no_credits"
        db.add(
            Notification(
                user_id=profile.user_id,
                notification_type="credit_alert",
                title="Monitoring paused — insufficient credits",
                message=f"@{profile.username} was paused because your monitoring credits reached 0.",
            )
        )
        await db.commit()
        return {"status": "paused_no_credits", "changes_detected": 0}

    now = datetime.now(timezone.utc)
    idem_key = idempotency_key or f"scheduled:{profile.id}:{now.strftime('%Y%m%d%H%M')}"
    existing_job_res = await db.execute(
        select(MonitoringJob).where(MonitoringJob.idempotency_key == idem_key)
    )
    existing_job = existing_job_res.scalar_one_or_none()
    if existing_job is not None:
        return {"status": "duplicate_skipped", "job_id": str(existing_job.id)}

    job_id = uuid.uuid4()
    job = MonitoringJob(
        id=job_id,
        profile_id=profile.id,
        user_id=profile.user_id,
        status="running",
        idempotency_key=idem_key,
        credits_charged=0,
        started_at=now,
    )
    db.add(job)
    await db.flush()

    active_adapter = adapter or get_instagram_adapter()
    started = time.perf_counter()
    try:
        data = await active_adapter.fetch_profile(profile.username)
    except AdapterError as exc:
        # Provider/internal failure: DO NOT deduct credits!
        job.status = "failed"
        job.error_message = str(exc)
        job.duration_ms = int((time.perf_counter() - started) * 1000)
        job.completed_at = datetime.now(timezone.utc)
        profile.error_message = str(exc)
        profile.next_check_at = _next_check_time(profile.monitoring_frequency, now)
        await db.commit()
        return {"status": "failed", "error": str(exc), "credits_charged": 0}

    duration_ms = int((time.perf_counter() - started) * 1000)
    prev_res = await db.execute(
        select(ProfileSnapshot)
        .where(ProfileSnapshot.profile_id == profile.id)
        .order_by(ProfileSnapshot.captured_at.desc())
        .limit(1)
    )
    prev_snapshot = prev_res.scalar_one_or_none()

    snapshot_id = uuid.uuid4()
    pic_url = data.profile_pic_url_hd or data.profile_pic_url
    pic_hash, pic_key = await _download_and_hash_image(pic_url, profile.id, snapshot_id)

    new_snapshot = ProfileSnapshot(
        id=snapshot_id,
        profile_id=profile.id,
        display_name=data.display_name,
        biography=data.biography,
        profile_pic_url=pic_url,
        profile_pic_hash=pic_hash,
        profile_pic_storage_key=pic_key,
        followers_count=data.followers_count,
        following_count=data.following_count,
        posts_count=data.posts_count,
        is_private=data.is_private,
        is_verified=data.is_verified,
        external_url=data.external_url,
        raw_data=data.raw_data,
        captured_at=now,
    )
    db.add(new_snapshot)
    await db.flush()

    detected = (
        detect_snapshot_changes(
            previous=prev_snapshot,
            current=data,
            new_pic_hash=pic_hash,
            new_pic_storage_key=pic_key,
        )
        if prev_snapshot is not None
        else []
    )

    created_changes: list[ProfileChange] = []
    for item in detected:
        change = ProfileChange(
            user_id=profile.user_id,
            profile_id=profile.id,
            platform=profile.platform,
            old_snapshot_id=prev_snapshot.id if prev_snapshot else None,
            new_snapshot_id=new_snapshot.id,
            change_type=item.change_type,
            field_name=item.field_name,
            old_value=item.old_value,
            new_value=item.new_value,
            old_media_key=item.old_media_key,
            new_media_key=item.new_media_key,
            monitoring_job_id=job_id,
            detected_at=now,
        )
        db.add(change)
        created_changes.append(change)

    if created_changes:
        await db.flush()

        settings_res = await db.execute(select(UserSettings).where(UserSettings.user_id == profile.user_id))
        user_settings = settings_res.scalar_one_or_none()
        notify_changes = [
            c for c in created_changes if matches_notification_filters(user_settings, profile.platform, c.change_type)
        ]

        if notify_changes:
            # Prefer image or text change as the primary reference for this grouped alert
            primary = next(
                (c for c in notify_changes if c.change_type == "image"),
                next((c for c in notify_changes if c.change_type == "text"), notify_changes[0]),
            )
            labels = [
                FIELD_DISPLAY_NAMES.get(c.field_name, c.field_name.replace("_", " ").title())
                for c in notify_changes
            ]
            if len(notify_changes) == 1:
                title = f"{labels[0]} changed on @{profile.username}"
                message = f"{profile.platform.title()} profile @{profile.username} updated its {labels[0].lower()}."
            else:
                title = f"{len(notify_changes)} updates detected on @{profile.username}"
                message = f"{profile.platform.title()} profile @{profile.username} updated: {_format_label_list(labels)}."

            notif = Notification(
                user_id=profile.user_id,
                change_id=primary.id,
                notification_type="profile_change",
                title=title,
                message=message,
                created_at=now,
            )
            db.add(notif)
            await db.flush()
            await dispatch_external_notifications(
                db,
                profile.user_id,
                [(notif, profile.platform, primary.change_type, f"/profiles/{profile.id}")],
                now_utc=now,
            )

    profile.display_name = data.display_name
    profile.profile_pic_url = pic_url
    profile.is_private = data.is_private
    profile.is_verified = data.is_verified
    profile.field_statuses = compute_field_statuses(data)
    profile.error_message = None
    profile.last_checked_at = now
    profile.next_check_at = _next_check_time(profile.monitoring_frequency, now)
    profile.total_checks = (profile.total_checks or 0) + 1
    profile.total_changes_detected = (profile.total_changes_detected or 0) + len(detected)

    await deduct_credit(
        db=db,
        user_id=profile.user_id,
        amount=1,
        description=f"Scheduled check for @{profile.username}" if triggered_by == "scheduler" else f"Manual check for @{profile.username}",
        reference_id=job_id,
        idempotency_key=f"check:{job_id}",
    )

    job.status = "succeeded"
    job.credits_charged = 1
    job.duration_ms = duration_ms
    job.data_source = data.data_source
    job.changes_detected = len(detected)
    job.completed_at = datetime.now(timezone.utc)

    await db.commit()
    return {
        "status": "succeeded",
        "job_id": str(job_id),
        "changes_detected": len(detected),
        "credits_charged": 1,
    }
