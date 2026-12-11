"""Profile Monitoring API Routes."""
from datetime import datetime, timedelta, timezone
import uuid
from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.auth import get_current_user_claims, get_current_user_id
from app.core.database import get_db
from app.api.routes.auth import ensure_user_id_provisioned, ensure_user_provisioned
from app.models.monitoring import MonitoredProfile, ProfileChange, ProfileSnapshot
from app.models.vault import VaultFile
from app.schemas.monitoring import (
    AddProfileRequest,
    ChangeResponse,
    MonitoredProfileResponse,
    PreviewProfileRequest,
    ProfileDetailResponse,
    SnapshotResponse,
    UpdateProfileRequest,
)
from app.services.change_detector import compute_text_diff
from app.services.credit_service import (
    FREQUENCY_SECONDS,
    InsufficientCreditsError,
    estimate_monthly_credits,
    get_credit_balance,
    get_credits_and_plan_limits,
    get_user_plan_limits,
    validate_frequency,
)
from app.services.monitoring_service import (
    DuplicateProfileError,
    PlanLimitError,
    ProfileBlockedError,
    add_monitored_profile,
    execute_monitoring_check,
    preview_profile,
)
from app.services.platform_adapter import (
    AdapterError,
    AdapterNotConfiguredError,
    AdapterRateLimitError,
    InvalidProfileInputError,
    PlatformUnsupportedError,
    ProfileNotFoundError,
)
from app.services.storage_service import storage_service

router = APIRouter()


def _parse_uuid(value: str, label: str = "ID") -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {label}.")


def _handle_monitoring_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, (InvalidProfileInputError, ValueError)):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, PlatformUnsupportedError):
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    if isinstance(exc, ProfileBlockedError):
        return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc))
    if isinstance(exc, DuplicateProfileError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (PlanLimitError, InsufficientCreditsError)):
        return HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc))
    if isinstance(exc, ProfileNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    if isinstance(exc, AdapterRateLimitError):
        return HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc))
    if isinstance(exc, (AdapterNotConfiguredError, AdapterError)):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


@router.get("/estimate")
async def estimate_usage(
    frequency: str = Query("6h"),
    profiles: int = Query(1, ge=1, le=100),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Calculate estimated monthly credits for a frequency and profile count."""
    try:
        est = estimate_monthly_credits(frequency, profiles)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    balance = await get_credit_balance(db, _parse_uuid(user_id, "user ID"))
    return {
        "frequency": frequency.lower(),
        "profiles": profiles,
        "checks_per_day": est["checks_per_day"],
        "estimated_monthly_credits": est["monthly_credits"],
        "remaining_credits": balance,
        "covers_full_month": balance >= est["monthly_credits"],
    }


@router.post("/preview")
async def preview_monitored_profile(
    payload: PreviewProfileRequest,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Validate handle/URL, check eligibility, and preview public profile metadata."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    user = await ensure_user_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None,
        auth_provider=app_meta.get("provider", "email"),
    )
    try:
        return await preview_profile(
            db=db,
            user_id=user.id,
            platform=payload.platform,
            raw_input=payload.input,
        )
    except Exception as exc:
        raise _handle_monitoring_exception(exc)


@router.post("", response_model=MonitoredProfileResponse, status_code=status.HTTP_201_CREATED)
async def create_profile(
    payload: AddProfileRequest,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Add an eligible profile, capture initial snapshot, and start monitoring."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    user = await ensure_user_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None,
        auth_provider=app_meta.get("provider", "email"),
    )
    try:
        profile = await add_monitored_profile(
            db=db,
            user_id=user.id,
            platform=payload.platform,
            raw_input=payload.input,
            frequency=payload.monitoring_frequency,
        )
        return MonitoredProfileResponse.model_validate(profile)
    except Exception as exc:
        raise _handle_monitoring_exception(exc)


@router.get("")
async def list_profiles(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """List the authenticated user's monitored profiles and plan quotas."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    uid = await ensure_user_id_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None,
        auth_provider=app_meta.get("provider", "email"),
    )

    res = await db.execute(
        select(MonitoredProfile)
        .where(
            MonitoredProfile.user_id == uid,
            MonitoredProfile.status != "removed",
        )
        .order_by(MonitoredProfile.created_at.desc())
    )
    profiles = [MonitoredProfileResponse.model_validate(p) for p in res.scalars().all()]
    balance, limits = await get_credits_and_plan_limits(db, uid)
    return {
        "profiles": profiles,
        "remaining_credits": balance,
        "max_profiles": limits["max_profiles"],
        "plan_name": limits["plan_name"],
    }


@router.get("/media/{object_key:path}")
async def get_local_snapshot_media(object_key: str):
    """Serve locally stored snapshot images in development when R2 is not configured."""
    file_path = storage_service.get_local_path(object_key)
    if file_path is None:
        raise HTTPException(status_code=404, detail="Media object not found")
    return FileResponse(file_path)


async def _get_owned_profile(
    db: AsyncSession,
    profile_id: str,
    user_id: str,
) -> MonitoredProfile:
    pid = _parse_uuid(profile_id, "profile ID")
    uid = _parse_uuid(user_id, "user ID")
    res = await db.execute(
        select(MonitoredProfile).where(
            MonitoredProfile.id == pid,
            MonitoredProfile.user_id == uid,
            MonitoredProfile.status != "removed",
        )
    )
    profile = res.scalar_one_or_none()
    if profile is None:
        raise HTTPException(status_code=404, detail="Monitored profile not found")
    return profile


async def _get_profile_vault_saved_state(
    db: AsyncSession,
    uid: uuid.UUID,
    profile_id: uuid.UUID,
) -> tuple[set[uuid.UUID], set[str]]:
    res = await db.execute(
        select(VaultFile.source_change_id, VaultFile.file_name).where(
            VaultFile.user_id == uid,
            VaultFile.source_profile_id == profile_id,
        )
    )
    saved_change_ids: set[uuid.UUID] = set()
    saved_file_names: set[str] = set()
    for scid, fname in res.all():
        if scid is not None:
            saved_change_ids.add(scid)
        if fname:
            saved_file_names.add(fname)
    return saved_change_ids, saved_file_names


def _is_snapshot_saved(
    username: str,
    snap: ProfileSnapshot,
    saved_file_names: set[str],
    saved_snapshot_ids: set[uuid.UUID],
) -> bool:
    if snap.id in saved_snapshot_ids:
        return True
    prefix = f"{username}_{snap.captured_at.strftime('%Y%m%d_%H%M')}_"
    return any(fname.startswith(prefix) for fname in saved_file_names)


@router.get("/{profile_id}", response_model=ProfileDetailResponse)
async def get_profile_detail(
    profile_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Get profile details, latest snapshot, and recent detected changes."""
    profile = await _get_owned_profile(db, profile_id, user_id)
    uid = _parse_uuid(user_id, "user ID")
    saved_change_ids, saved_file_names = await _get_profile_vault_saved_state(db, uid, profile.id)

    changes_res = await db.execute(
        select(ProfileChange)
        .where(ProfileChange.profile_id == profile.id)
        .order_by(ProfileChange.detected_at.desc())
        .limit(25)
    )
    change_rows = changes_res.scalars().all()
    saved_snapshot_ids: set[uuid.UUID] = {
        ch.new_snapshot_id
        for ch in change_rows
        if ch.id in saved_change_ids and ch.new_snapshot_id is not None
    }

    snap_res = await db.execute(
        select(ProfileSnapshot)
        .where(ProfileSnapshot.profile_id == profile.id)
        .order_by(ProfileSnapshot.captured_at.desc())
        .limit(50)
    )
    snap_rows = snap_res.scalars().all()
    snapshots: list[SnapshotResponse] = []
    for snap in snap_rows:
        signed_pic = await storage_service.get_signed_url(snap.profile_pic_storage_key)
        snapshots.append(
            SnapshotResponse(
                id=str(snap.id),
                display_name=snap.display_name,
                biography=snap.biography,
                profile_pic_url=snap.profile_pic_url,
                profile_pic_signed_url=signed_pic,
                followers_count=snap.followers_count,
                following_count=snap.following_count,
                posts_count=snap.posts_count,
                is_private=snap.is_private,
                is_verified=snap.is_verified,
                external_url=snap.external_url,
                captured_at=snap.captured_at,
                is_saved_to_vault=_is_snapshot_saved(profile.username, snap, saved_file_names, saved_snapshot_ids),
            )
        )
    snap_dto = snapshots[0] if snapshots else None

    recent_changes: list[ChangeResponse] = []
    for ch in change_rows:
        diff_segments = compute_text_diff(ch.old_value, ch.new_value) if ch.change_type == "text" else None
        old_media_url = await storage_service.get_signed_url(ch.old_media_key)
        new_media_url = await storage_service.get_signed_url(ch.new_media_key)
        recent_changes.append(
            ChangeResponse(
                id=str(ch.id),
                monitoring_job_id=ch.monitoring_job_id,
                change_type=ch.change_type,
                field_name=ch.field_name,
                old_value=ch.old_value,
                new_value=ch.new_value,
                old_media_url=old_media_url,
                new_media_url=new_media_url,
                diff_segments=diff_segments,
                detected_at=ch.detected_at,
                is_saved_to_vault=ch.id in saved_change_ids,
            )
        )

    balance = await get_credit_balance(db, uid)
    return ProfileDetailResponse(
        profile=MonitoredProfileResponse.model_validate(profile),
        latest_snapshot=snap_dto,
        snapshots=snapshots,
        recent_changes=recent_changes,
        remaining_credits=balance,
    )


@router.patch("/{profile_id}", response_model=MonitoredProfileResponse)
async def update_profile(
    profile_id: str,
    payload: UpdateProfileRequest,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Update monitoring frequency for an existing profile."""
    profile = await _get_owned_profile(db, profile_id, user_id)
    if payload.monitoring_frequency is not None:
        try:
            freq = validate_frequency(payload.monitoring_frequency)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        profile.monitoring_frequency = freq
        base = profile.last_checked_at or datetime.now(timezone.utc)
        profile.next_check_at = base + timedelta(seconds=FREQUENCY_SECONDS[freq])

    await db.commit()
    await db.refresh(profile)
    return MonitoredProfileResponse.model_validate(profile)


@router.post("/{profile_id}/pause", response_model=MonitoredProfileResponse)
async def pause_profile(
    profile_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Pause monitoring for a profile."""
    profile = await _get_owned_profile(db, profile_id, user_id)
    profile.status = "paused"
    await db.commit()
    await db.refresh(profile)
    return MonitoredProfileResponse.model_validate(profile)


@router.post("/{profile_id}/resume", response_model=MonitoredProfileResponse)
async def resume_profile(
    profile_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Resume monitoring if the user has available credits."""
    profile = await _get_owned_profile(db, profile_id, user_id)
    balance = await get_credit_balance(db, _parse_uuid(user_id, "user ID"))
    if balance < 1:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail="Insufficient monitoring credits. Top up or upgrade to resume monitoring.",
        )
    profile.status = "active"
    profile.error_message = None
    now = datetime.now(timezone.utc)
    if not profile.next_check_at or profile.next_check_at < now:
        profile.next_check_at = now + timedelta(seconds=FREQUENCY_SECONDS.get(profile.monitoring_frequency, 21600))
    await db.commit()
    await db.refresh(profile)
    return MonitoredProfileResponse.model_validate(profile)


@router.post("/{profile_id}/check")
async def run_manual_check(
    profile_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Run an immediate on-demand monitoring check for a profile."""
    profile = await _get_owned_profile(db, profile_id, user_id)
    idem_key = f"manual:{profile.id}:{uuid.uuid4()}"
    result = await execute_monitoring_check(
        db=db,
        profile_id=profile.id,
        triggered_by="manual",
        idempotency_key=idem_key,
    )
    if result["status"] == "paused_no_credits":
        raise HTTPException(status_code=402, detail="Insufficient monitoring credits.")
    if result["status"] == "failed":
        raise HTTPException(status_code=503, detail=result.get("error", "Upstream check failed."))
    return result


@router.get("/{profile_id}/snapshots", response_model=list[SnapshotResponse])
async def list_profile_snapshots(
    profile_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """List captured snapshots for a monitored profile."""
    profile = await _get_owned_profile(db, profile_id, user_id)
    uid = _parse_uuid(user_id, "user ID")
    saved_change_ids, saved_file_names = await _get_profile_vault_saved_state(db, uid, profile.id)
    saved_snapshot_ids: set[uuid.UUID] = set()
    if saved_change_ids:
        ch_res = await db.execute(
            select(ProfileChange.new_snapshot_id).where(ProfileChange.id.in_(saved_change_ids))
        )
        saved_snapshot_ids = {sid for sid in ch_res.scalars().all() if sid is not None}

    res = await db.execute(
        select(ProfileSnapshot)
        .where(ProfileSnapshot.profile_id == profile.id)
        .order_by(ProfileSnapshot.captured_at.desc())
        .limit(50)
    )
    snapshots = []
    for snap in res.scalars().all():
        signed_pic = await storage_service.get_signed_url(snap.profile_pic_storage_key)
        snapshots.append(
            SnapshotResponse(
                id=str(snap.id),
                display_name=snap.display_name,
                biography=snap.biography,
                profile_pic_url=snap.profile_pic_url,
                profile_pic_signed_url=signed_pic,
                followers_count=snap.followers_count,
                following_count=snap.following_count,
                posts_count=snap.posts_count,
                is_private=snap.is_private,
                is_verified=snap.is_verified,
                external_url=snap.external_url,
                captured_at=snap.captured_at,
                is_saved_to_vault=_is_snapshot_saved(profile.username, snap, saved_file_names, saved_snapshot_ids),
            )
        )
    return snapshots


@router.delete("/{profile_id}")
async def remove_profile(
    profile_id: str,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Remove a profile from active monitoring."""
    profile = await _get_owned_profile(db, profile_id, user_id)
    profile.status = "removed"
    await db.commit()
    return {"message": f"Stopped monitoring @{profile.username}."}
