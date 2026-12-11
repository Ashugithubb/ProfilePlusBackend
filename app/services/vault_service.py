"""Private Media Vault Service — upload, save from history, thumbnails, folders, and quota."""
from datetime import datetime, timedelta, timezone
from io import BytesIO
from typing import Optional
from urllib.parse import urlparse
import uuid

import httpx
from PIL import Image
from sqlalchemy import and_, case, func, literal, select, true
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.billing import Subscription
from app.models.monitoring import MonitoredProfile, ProfileChange, ProfileSnapshot
from app.models.user import Plan
from app.models.vault import VaultFile, VaultFolder
from app.services.storage_service import storage_service

ALLOWED_PREVIEW_HOST_SUFFIXES = (
    "cdninstagram.com",
    "instagram.com",
    "fbcdn.net",
    "fbsbx.com",
)

ALLOWED_IMAGE_MIMES = {
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
    "image/gif": "gif",
}
ALLOWED_VIDEO_MIMES = {
    "video/mp4": "mp4",
    "video/webm": "webm",
    "video/quicktime": "mov",
}
MAX_UPLOAD_BYTES = 50 * 1024 * 1024  # 50 MB per single file


class VaultError(Exception):
    """Base error for vault operations."""


class VaultQuotaExceededError(VaultError):
    """Raised when user's cloud storage quota is full."""


class VaultValidationError(VaultError):
    """Raised on unsupported file type, invalid image, or invalid size."""


class VaultNotFoundError(VaultError):
    """Raised when requested file, folder, or eligible media does not exist."""


async def get_storage_quota(db: AsyncSession, user_id: uuid.UUID) -> tuple[str, int]:
    """Return (storage_plan_name, quota_bytes) from active storage/backup subscription or Free."""
    res = await db.execute(
        select(Plan)
        .join(Subscription, Subscription.plan_id == Plan.id)
        .where(
            Subscription.user_id == user_id,
            Subscription.subscription_type.in_(["storage", "backup"]),
            Subscription.status == "active",
        )
        .order_by(Plan.storage_bytes.desc())
        .limit(1)
    )
    plan = res.scalar_one_or_none()
    if plan and plan.storage_bytes:
        return plan.display_name, int(plan.storage_bytes)
    return "Free (500 MB)", settings.FREE_STORAGE_BYTES


def _compute_warning_level(used: int, total: int) -> tuple[float, str, bool]:
    if total <= 0:
        return 100.0, "full_100", True
    pct = round((used / total) * 100.0, 2)
    if used >= total:
        return pct, "full_100", used > total
    if pct >= 95.0:
        return pct, "upgrade_95", False
    if pct >= 80.0:
        return pct, "info_80", False
    return pct, "ok", False


async def _resolve_vault_thumb_url(
    file_id: uuid.UUID,
    user_id: uuid.UUID,
    storage_key: str,
    thumb_key: Optional[str],
) -> Optional[str]:
    if thumb_key:
        return await storage_service.get_vault_signed_url(
            str(file_id), str(user_id), thumb_key, kind="thumb"
        )
    return await storage_service.get_vault_signed_url(
        str(file_id), str(user_id), storage_key, kind="file"
    )


async def _serialize_vault_file(vf: VaultFile) -> dict:
    signed_url = await storage_service.get_vault_signed_url(
        str(vf.id), str(vf.user_id), vf.storage_object_key, kind="file"
    )
    thumb_url = (
        await _resolve_vault_thumb_url(
            vf.id, vf.user_id, vf.storage_object_key, vf.thumbnail_object_key
        )
        if vf.thumbnail_object_key or vf.file_type == "image"
        else None
    )
    return {
        "id": str(vf.id),
        "folder_id": str(vf.folder_id) if vf.folder_id else None,
        "file_name": vf.file_name,
        "file_type": vf.file_type,
        "mime_type": vf.mime_type,
        "file_size_bytes": vf.file_size_bytes,
        "signed_url": signed_url,
        "thumbnail_url": thumb_url,
        "source_platform": vf.source_platform,
        "source_profile_id": str(vf.source_profile_id) if vf.source_profile_id else None,
        "source_change_id": str(vf.source_change_id) if vf.source_change_id else None,
        "is_favourite": bool(vf.is_favourite),
        "created_at": vf.created_at,
        "updated_at": vf.updated_at,
    }


async def get_vault_usage(db: AsyncSession, user_id: uuid.UUID, include_lists: bool = True) -> dict:
    """Calculate storage usage metrics, counts, largest files, and recent uploads."""
    plan_cte = (
        select(Plan.display_name, Plan.storage_bytes)
        .join(Subscription, Subscription.plan_id == Plan.id)
        .where(
            Subscription.user_id == user_id,
            Subscription.subscription_type.in_(["storage", "backup"]),
            Subscription.status == "active",
        )
        .order_by(Plan.storage_bytes.desc())
        .limit(1)
        .subquery()
    )
    usage_agg = (
        select(
            func.coalesce(func.sum(case((VaultFile.file_type == "image", 1), else_=0)), 0).label("image_count"),
            func.coalesce(func.sum(case((VaultFile.file_type == "video", 1), else_=0)), 0).label("video_count"),
            func.coalesce(
                func.sum(case((VaultFile.file_type == "image", VaultFile.file_size_bytes), else_=0)), 0
            ).label("image_bytes"),
            func.coalesce(
                func.sum(case((VaultFile.file_type == "video", VaultFile.file_size_bytes), else_=0)), 0
            ).label("video_bytes"),
        )
        .where(VaultFile.user_id == user_id)
        .subquery()
    )
    dummy = select(literal(1).label("one")).subquery()
    summary = (
        await db.execute(
            select(
                plan_cte.c.display_name,
                plan_cte.c.storage_bytes,
                usage_agg.c.image_count,
                usage_agg.c.video_count,
                usage_agg.c.image_bytes,
                usage_agg.c.video_bytes,
            )
            .select_from(dummy)
            .outerjoin(plan_cte, true())
            .outerjoin(usage_agg, true())
        )
    ).one()

    plan_name = (
        summary.display_name if summary.display_name and summary.storage_bytes else "Free (500 MB)"
    )
    total_bytes = int(summary.storage_bytes) if summary.storage_bytes else settings.FREE_STORAGE_BYTES
    image_count = int(summary.image_count or 0)
    video_count = int(summary.video_count or 0)
    image_bytes = int(summary.image_bytes or 0)
    video_bytes = int(summary.video_bytes or 0)

    used_bytes = image_bytes + video_bytes
    remaining_bytes = max(0, total_bytes - used_bytes)
    pct, warning_level, over_quota = _compute_warning_level(used_bytes, total_bytes)

    largest_files: list[dict] = []
    recent_uploads: list[dict] = []
    if include_lists:
        largest_rows = (
            await db.execute(
                select(VaultFile)
                .where(VaultFile.user_id == user_id)
                .order_by(VaultFile.file_size_bytes.desc())
                .limit(5)
            )
        ).scalars().all()
        largest_files = [await _serialize_vault_file(f) for f in largest_rows]

        recent_rows = (
            await db.execute(
                select(VaultFile)
                .where(VaultFile.user_id == user_id)
                .order_by(VaultFile.created_at.desc())
                .limit(5)
            )
        ).scalars().all()
        recent_uploads = [await _serialize_vault_file(f) for f in recent_rows]

    return {
        "plan_name": plan_name,
        "total_bytes": total_bytes,
        "used_bytes": used_bytes,
        "remaining_bytes": remaining_bytes,
        "usage_percent": pct,
        "warning_level": warning_level,
        "over_quota": over_quota,
        "image_count": image_count,
        "video_count": video_count,
        "image_bytes": image_bytes,
        "video_bytes": video_bytes,
        "largest_files": largest_files,
        "recent_uploads": recent_uploads,
    }


def _generate_image_thumbnail(raw_bytes: bytes) -> bytes:
    """Validate image bytes and produce a 320x320 JPEG thumbnail."""
    with Image.open(BytesIO(raw_bytes)) as img:
        img.verify()
    with Image.open(BytesIO(raw_bytes)) as img:
        rgb = img.convert("RGB")
        rgb.thumbnail((320, 320))
        out = BytesIO()
        rgb.save(out, format="JPEG", quality=82)
        return out.getvalue()


async def _validate_folder_ownership(
    db: AsyncSession,
    user_id: uuid.UUID,
    folder_id_str: Optional[str],
) -> Optional[uuid.UUID]:
    if not folder_id_str:
        return None
    try:
        fid = uuid.UUID(folder_id_str)
    except ValueError:
        raise VaultValidationError("Invalid folder ID.")
    res = await db.execute(
        select(VaultFolder.id).where(VaultFolder.id == fid, VaultFolder.user_id == user_id)
    )
    if res.scalar_one_or_none() is None:
        raise VaultNotFoundError("Target vault folder not found.")
    return fid


async def _persist_media_bytes(
    db: AsyncSession,
    user_id: uuid.UUID,
    raw_bytes: bytes,
    file_name: str,
    mime_type: str,
    folder_id: Optional[uuid.UUID] = None,
    source_platform: Optional[str] = None,
    source_profile_id: Optional[uuid.UUID] = None,
    source_change_id: Optional[uuid.UUID] = None,
) -> dict:
    clean_mime = (mime_type or "").split(";")[0].strip().lower()
    if clean_mime in ALLOWED_IMAGE_MIMES:
        file_type = "image"
        ext = ALLOWED_IMAGE_MIMES[clean_mime]
    elif clean_mime in ALLOWED_VIDEO_MIMES:
        file_type = "video"
        ext = ALLOWED_VIDEO_MIMES[clean_mime]
    else:
        raise VaultValidationError(f"Unsupported media MIME type: {mime_type}")

    size_bytes = len(raw_bytes)
    if size_bytes <= 0:
        raise VaultValidationError("Uploaded file is empty.")
    if size_bytes > MAX_UPLOAD_BYTES:
        raise VaultValidationError("File exceeds maximum single-upload limit of 50 MB.")

    # Check storage quota
    usage = await get_vault_usage(db, user_id, include_lists=False)
    if usage["used_bytes"] + size_bytes > usage["total_bytes"]:
        raise VaultQuotaExceededError(
            "Cloud storage limit reached. Delete existing files or upgrade your storage plan to save more media."
        )

    thumb_bytes: Optional[bytes] = None
    if file_type == "image":
        try:
            thumb_bytes = _generate_image_thumbnail(raw_bytes)
        except Exception:
            raise VaultValidationError("Invalid or corrupted image file.")

    file_id = uuid.uuid4()
    obj_key = f"vault/{user_id}/{file_id}.{ext}"
    thumb_key: Optional[str] = f"vault/{user_id}/thumbs/{file_id}.jpg" if thumb_bytes else None

    try:
        await storage_service.put_bytes(obj_key, raw_bytes, content_type=clean_mime)
        if thumb_bytes and thumb_key:
            await storage_service.put_bytes(thumb_key, thumb_bytes, content_type="image/jpeg")

        vf = VaultFile(
            id=file_id,
            user_id=user_id,
            folder_id=folder_id,
            file_name=file_name[:255] or f"media.{ext}",
            file_type=file_type,
            mime_type=clean_mime,
            file_size_bytes=size_bytes,
            storage_object_key=obj_key,
            thumbnail_object_key=thumb_key,
            source_platform=source_platform,
            source_profile_id=source_profile_id,
            source_change_id=source_change_id,
        )
        db.add(vf)
        await db.commit()
        await db.refresh(vf)
        return await _serialize_vault_file(vf)
    except Exception:
        await db.rollback()
        await storage_service.delete_object(obj_key)
        await storage_service.delete_object(thumb_key)
        raise


async def upload_vault_media(
    db: AsyncSession,
    user_id: uuid.UUID,
    raw_bytes: bytes,
    file_name: str,
    mime_type: str,
    folder_id: Optional[str] = None,
) -> dict:
    """Validate and upload user-provided image or video to Private Vault."""
    fid = await _validate_folder_ownership(db, user_id, folder_id)
    return await _persist_media_bytes(
        db=db,
        user_id=user_id,
        raw_bytes=raw_bytes,
        file_name=file_name,
        mime_type=mime_type,
        folder_id=fid,
        source_platform="upload",
    )


def _is_allowed_preview_image_url(image_url: str) -> bool:
    parsed = urlparse((image_url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower().rstrip(".")
    return any(host == suffix or host.endswith(f".{suffix}") for suffix in ALLOWED_PREVIEW_HOST_SUFFIXES)


async def _load_image_bytes(
    media_key: Optional[str],
    media_url: Optional[str],
    enforce_preview_allowlist: bool = False,
) -> tuple[bytes, str]:
    raw_bytes: Optional[bytes] = None
    mime_type = "image/jpeg"

    if media_key:
        raw_bytes = await storage_service.get_bytes(media_key)
        if media_key.lower().endswith(".png"):
            mime_type = "image/png"
        elif media_key.lower().endswith(".webp"):
            mime_type = "image/webp"

    if raw_bytes is None and media_url:
        if enforce_preview_allowlist and not _is_allowed_preview_image_url(media_url):
            raise VaultValidationError("Preview image URL must be a valid HTTPS Instagram CDN image.")
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                resp = await client.get(media_url)
                if resp.status_code == 200 and resp.content:
                    raw_bytes = resp.content
                    mime_type = resp.headers.get("content-type", "image/jpeg").split(";")[0].strip()
        except Exception:
            raw_bytes = None

    if not raw_bytes:
        raise VaultNotFoundError("Original media bytes are no longer available for retention.")

    return raw_bytes, mime_type


async def save_change_media_to_vault(
    db: AsyncSession,
    user_id: uuid.UUID,
    change_id: uuid.UUID,
    which: str = "new",
    folder_id: Optional[str] = None,
    custom_name: Optional[str] = None,
) -> dict:
    """Save eligible historical/current image from a ProfileChange into Private Vault."""
    fid = await _validate_folder_ownership(db, user_id, folder_id)

    row = (
        await db.execute(
            select(ProfileChange, MonitoredProfile)
            .join(MonitoredProfile, ProfileChange.profile_id == MonitoredProfile.id)
            .where(ProfileChange.id == change_id, ProfileChange.user_id == user_id)
        )
    ).first()
    if row is None:
        raise VaultNotFoundError("Activity history change event not found.")
    change, profile = row

    if change.change_type != "image":
        raise VaultValidationError("Only eligible image/media change events can be saved to the vault.")

    media_key = change.new_media_key if which == "new" else change.old_media_key
    media_url = change.new_value if which == "new" else change.old_value
    raw_bytes, mime_type = await _load_image_bytes(media_key, media_url)

    ext = ALLOWED_IMAGE_MIMES.get(mime_type.lower(), "jpg")
    default_name = f"{profile.username}_{change.detected_at.strftime('%Y%m%d_%H%M')}_{which}.{ext}"
    return await _persist_media_bytes(
        db=db,
        user_id=user_id,
        raw_bytes=raw_bytes,
        file_name=custom_name or default_name,
        mime_type=mime_type,
        folder_id=fid,
        source_platform=change.platform,
        source_profile_id=change.profile_id,
        source_change_id=change.id,
    )


async def save_snapshot_media_to_vault(
    db: AsyncSession,
    user_id: uuid.UUID,
    snapshot_id: uuid.UUID,
    folder_id: Optional[str] = None,
    custom_name: Optional[str] = None,
) -> dict:
    """Save the captured image from any owned ProfileSnapshot (including initial fetch) to Private Vault."""
    fid = await _validate_folder_ownership(db, user_id, folder_id)

    row = (
        await db.execute(
            select(ProfileSnapshot, MonitoredProfile)
            .join(MonitoredProfile, ProfileSnapshot.profile_id == MonitoredProfile.id)
            .where(ProfileSnapshot.id == snapshot_id, MonitoredProfile.user_id == user_id)
        )
    ).first()
    if row is None:
        raise VaultNotFoundError("Profile snapshot not found.")
    snap, profile = row

    raw_bytes, mime_type = await _load_image_bytes(snap.profile_pic_storage_key, snap.profile_pic_url)
    ext = ALLOWED_IMAGE_MIMES.get(mime_type.lower(), "jpg")
    default_name = f"{profile.username}_{snap.captured_at.strftime('%Y%m%d_%H%M')}_snapshot.{ext}"
    return await _persist_media_bytes(
        db=db,
        user_id=user_id,
        raw_bytes=raw_bytes,
        file_name=custom_name or default_name,
        mime_type=mime_type,
        folder_id=fid,
        source_platform=profile.platform,
        source_profile_id=profile.id,
    )


async def save_preview_media_to_vault(
    db: AsyncSession,
    user_id: uuid.UUID,
    platform: str,
    username: str,
    image_url: str,
    folder_id: Optional[str] = None,
    custom_name: Optional[str] = None,
) -> dict:
    """Save a first-time fetched Instagram CDN preview avatar directly into Private Vault."""
    fid = await _validate_folder_ownership(db, user_id, folder_id)
    clean_username = (username or "profile").strip().lstrip("@").lower() or "profile"
    raw_bytes, mime_type = await _load_image_bytes(None, image_url, enforce_preview_allowlist=True)
    ext = ALLOWED_IMAGE_MIMES.get(mime_type.lower(), "jpg")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M")
    default_name = f"{clean_username}_{stamp}_preview.{ext}"
    return await _persist_media_bytes(
        db=db,
        user_id=user_id,
        raw_bytes=raw_bytes,
        file_name=custom_name or default_name,
        mime_type=mime_type,
        folder_id=fid,
        source_platform=platform or "instagram",
    )


async def list_vault_files(
    db: AsyncSession,
    user_id: uuid.UUID,
    file_type: Optional[str] = None,
    favourites_only: bool = False,
    recent_only: bool = False,
    folder_id: Optional[str] = None,
    search: Optional[str] = None,
    sort_by: str = "newest",
    limit: int = 40,
    offset: int = 0,
) -> dict:
    """List, filter, and sort vault files owned by user_id."""
    conditions = [VaultFile.user_id == user_id]
    if file_type in ("image", "video"):
        conditions.append(VaultFile.file_type == file_type)
    if favourites_only:
        conditions.append(VaultFile.is_favourite.is_(True))
    if recent_only:
        conditions.append(VaultFile.created_at >= datetime.now(timezone.utc) - timedelta(days=7))
    if folder_id == "root":
        conditions.append(VaultFile.folder_id.is_(None))
    elif folder_id:
        try:
            conditions.append(VaultFile.folder_id == uuid.UUID(folder_id))
        except ValueError:
            raise VaultValidationError("Invalid folder_id filter.")
    if search and search.strip():
        conditions.append(VaultFile.file_name.ilike(f"%{search.strip()}%"))

    sort_map = {
        "newest": VaultFile.created_at.desc(),
        "oldest": VaultFile.created_at.asc(),
        "largest": VaultFile.file_size_bytes.desc(),
        "smallest": VaultFile.file_size_bytes.asc(),
        "name": VaultFile.file_name.asc(),
    }
    order_clause = sort_map.get(sort_by, VaultFile.created_at.desc())

    rows = (
        await db.execute(
            select(VaultFile)
            .where(and_(*conditions))
            .order_by(order_clause)
            .limit(limit)
            .offset(offset)
        )
    ).scalars().all()

    if offset == 0 and len(rows) < limit:
        total = len(rows)
    else:
        total = int(
            (await db.execute(select(func.count()).select_from(VaultFile).where(and_(*conditions)))).scalar_one()
            or 0
        )

    files = [await _serialize_vault_file(vf) for vf in rows]
    usage = await get_vault_usage(db, user_id, include_lists=False)
    return {"files": files, "total": total, "limit": limit, "offset": offset, "usage": usage}


async def get_vault_file(db: AsyncSession, user_id: uuid.UUID, file_id: uuid.UUID) -> Optional[dict]:
    vf = (
        await db.execute(select(VaultFile).where(VaultFile.id == file_id, VaultFile.user_id == user_id))
    ).scalar_one_or_none()
    return await _serialize_vault_file(vf) if vf else None


async def update_vault_file(
    db: AsyncSession,
    user_id: uuid.UUID,
    file_id: uuid.UUID,
    file_name: Optional[str] = None,
    is_favourite: Optional[bool] = None,
    folder_id: Optional[str] = None,
    folder_provided: bool = False,
) -> Optional[dict]:
    vf = (
        await db.execute(select(VaultFile).where(VaultFile.id == file_id, VaultFile.user_id == user_id))
    ).scalar_one_or_none()
    if vf is None:
        return None

    if file_name is not None and file_name.strip():
        vf.file_name = file_name.strip()[:255]
    if is_favourite is not None:
        vf.is_favourite = is_favourite
    if folder_provided:
        vf.folder_id = await _validate_folder_ownership(db, user_id, folder_id)

    await db.commit()
    await db.refresh(vf)
    return await _serialize_vault_file(vf)


async def delete_vault_file(db: AsyncSession, user_id: uuid.UUID, file_id: uuid.UUID) -> bool:
    vf = (
        await db.execute(select(VaultFile).where(VaultFile.id == file_id, VaultFile.user_id == user_id))
    ).scalar_one_or_none()
    if vf is None:
        return False

    obj_key = vf.storage_object_key
    thumb_key = vf.thumbnail_object_key
    await db.delete(vf)
    await db.commit()

    await storage_service.delete_object(obj_key)
    await storage_service.delete_object(thumb_key)
    return True


async def list_folders(db: AsyncSession, user_id: uuid.UUID) -> list[dict]:
    stats_subq = (
        select(
            VaultFile.folder_id.label("folder_id"),
            func.count(VaultFile.id).label("file_count"),
            func.coalesce(func.sum(VaultFile.file_size_bytes), 0).label("total_bytes"),
        )
        .where(VaultFile.user_id == user_id, VaultFile.folder_id.isnot(None))
        .group_by(VaultFile.folder_id)
        .subquery()
    )
    ranked_covers = (
        select(
            VaultFile.id.label("file_id"),
            VaultFile.user_id.label("file_user_id"),
            VaultFile.folder_id.label("folder_id"),
            VaultFile.file_type.label("file_type"),
            VaultFile.storage_object_key.label("storage_object_key"),
            VaultFile.thumbnail_object_key.label("thumbnail_object_key"),
            func.row_number()
            .over(partition_by=VaultFile.folder_id, order_by=VaultFile.created_at.desc())
            .label("rn"),
        )
        .where(VaultFile.user_id == user_id, VaultFile.folder_id.isnot(None))
        .subquery()
    )
    rows = (
        await db.execute(
            select(
                VaultFolder,
                func.coalesce(stats_subq.c.file_count, 0).label("file_count"),
                func.coalesce(stats_subq.c.total_bytes, 0).label("total_bytes"),
                ranked_covers.c.file_id,
                ranked_covers.c.file_user_id,
                ranked_covers.c.file_type,
                ranked_covers.c.storage_object_key,
                ranked_covers.c.thumbnail_object_key,
            )
            .outerjoin(stats_subq, VaultFolder.id == stats_subq.c.folder_id)
            .outerjoin(
                ranked_covers,
                and_(VaultFolder.id == ranked_covers.c.folder_id, ranked_covers.c.rn == 1),
            )
            .where(VaultFolder.user_id == user_id)
            .order_by(VaultFolder.sort_order.asc(), VaultFolder.created_at.asc())
        )
    ).all()

    items: list[dict] = []
    for folder, file_count, total_bytes, file_id, file_uid, ftype, storage_key, thumb_key in rows:
        cover_url: Optional[str] = None
        if file_id is not None and file_uid is not None and storage_key:
            cover_url = await _resolve_vault_thumb_url(file_id, file_uid, storage_key, thumb_key)
        items.append(
            {
                "id": str(folder.id),
                "folder_name": folder.folder_name,
                "sort_order": folder.sort_order,
                "file_count": int(file_count or 0),
                "total_bytes": int(total_bytes or 0),
                "cover_url": cover_url,
                "cover_type": ftype,
                "created_at": folder.created_at,
            }
        )
    return items


async def create_folder(db: AsyncSession, user_id: uuid.UUID, folder_name: str) -> dict:
    clean = folder_name.strip()
    if not clean:
        raise VaultValidationError("Folder name cannot be empty.")
    folder = VaultFolder(user_id=user_id, folder_name=clean[:255])
    db.add(folder)
    await db.commit()
    await db.refresh(folder)
    return {
        "id": str(folder.id),
        "folder_name": folder.folder_name,
        "sort_order": folder.sort_order,
        "file_count": 0,
        "total_bytes": 0,
        "cover_url": None,
        "cover_type": None,
        "created_at": folder.created_at,
    }


async def rename_folder(
    db: AsyncSession,
    user_id: uuid.UUID,
    folder_id: uuid.UUID,
    folder_name: str,
) -> Optional[dict]:
    clean = folder_name.strip()
    if not clean:
        raise VaultValidationError("Folder name cannot be empty.")
    folder = (
        await db.execute(select(VaultFolder).where(VaultFolder.id == folder_id, VaultFolder.user_id == user_id))
    ).scalar_one_or_none()
    if folder is None:
        return None
    folder.folder_name = clean[:255]
    await db.commit()
    await db.refresh(folder)
    folders = await list_folders(db, user_id)
    return next((item for item in folders if item["id"] == str(folder.id)), None)


async def delete_folder(db: AsyncSession, user_id: uuid.UUID, folder_id: uuid.UUID) -> bool:
    folder = (
        await db.execute(select(VaultFolder).where(VaultFolder.id == folder_id, VaultFolder.user_id == user_id))
    ).scalar_one_or_none()
    if folder is None:
        return False
    # VaultFile.folder_id has ON DELETE SET NULL, preserving user's files in root
    files_in_folder = (
        await db.execute(select(VaultFile).where(VaultFile.user_id == user_id, VaultFile.folder_id == folder_id))
    ).scalars().all()
    for vf in files_in_folder:
        vf.folder_id = None
    await db.delete(folder)
    await db.commit()
    return True
