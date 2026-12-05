"""Private Media Vault, Folders & PIN Security API Routes."""
from typing import Optional
import uuid

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, Request, UploadFile, status
from fastapi.responses import FileResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.routes.auth import ensure_user_provisioned
from app.core.auth import get_current_user_claims, get_current_user_id
from app.core.database import get_db
from app.models.vault import VaultFile
from app.schemas.vault import (
    CreateFolderRequest,
    MoveVaultFileRequest,
    RenameFolderRequest,
    SaveMediaRequest,
    SavePreviewMediaRequest,
    SaveSnapshotRequest,
    UpdateVaultFileRequest,
    VaultFileListResponse,
    VaultFileResponse,
    VaultFolderResponse,
    VaultPinChangeRequest,
    VaultPinResetRequest,
    VaultPinSetupRequest,
    VaultPinStatusResponse,
    VaultPinVerifyRequest,
    VaultUnlockResponse,
    VaultUsageResponse,
)
from app.services.storage_service import storage_service, verify_media_signature
from app.services.vault_security_service import (
    AccountVerificationError,
    InvalidPinFormatError,
    PinAlreadyConfiguredError,
    PinIncorrectError,
    PinNotConfiguredError,
    VaultLockedOutError,
    VaultSessionRequiredError,
    assert_vault_unlocked,
    change_vault_pin,
    get_vault_pin_status,
    lock_vault,
    reset_vault_pin,
    setup_vault_pin,
    verify_vault_pin,
)
from app.services.vault_service import (
    VaultNotFoundError,
    VaultQuotaExceededError,
    VaultValidationError,
    create_folder,
    delete_folder,
    delete_vault_file,
    get_vault_file,
    get_vault_usage,
    list_folders,
    list_vault_files,
    rename_folder,
    save_change_media_to_vault,
    save_preview_media_to_vault,
    save_snapshot_media_to_vault,
    update_vault_file,
    upload_vault_media,
)

router = APIRouter()


def _parse_uuid(value: str, label: str = "ID") -> uuid.UUID:
    try:
        return uuid.UUID(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {label}.")


def _handle_vault_error(exc: Exception) -> HTTPException:
    if isinstance(exc, VaultQuotaExceededError):
        return HTTPException(status_code=status.HTTP_402_PAYMENT_REQUIRED, detail=str(exc))
    if isinstance(exc, (VaultValidationError, InvalidPinFormatError, PinNotConfiguredError)):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    if isinstance(exc, PinAlreadyConfiguredError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (PinIncorrectError, AccountVerificationError)):
        return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc))
    if isinstance(exc, VaultLockedOutError):
        return HTTPException(
            status_code=status.HTTP_423_LOCKED,
            detail=str(exc),
            headers={"X-Locked-Until": exc.locked_until.isoformat()},
        )
    if isinstance(exc, VaultSessionRequiredError):
        return HTTPException(status_code=status.HTTP_423_LOCKED, detail=str(exc))
    if isinstance(exc, VaultNotFoundError):
        return HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


async def _require_unlocked_vault(
    db: AsyncSession,
    user_id: uuid.UUID,
    x_vault_session: Optional[str],
) -> None:
    try:
        await assert_vault_unlocked(db, user_id, x_vault_session)
    except Exception as exc:
        raise _handle_vault_error(exc)


# ---- Vault PIN Security Routes ----

@router.get("/pin/status", response_model=VaultPinStatusResponse)
async def vault_pin_status(
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Return whether Vault PIN is configured, locked out, and unlocked for current session."""
    return await get_vault_pin_status(db, _parse_uuid(user_id, "user ID"), x_vault_session)


@router.post("/pin/setup", response_model=VaultUnlockResponse, status_code=status.HTTP_201_CREATED)
async def vault_pin_setup(
    payload: VaultPinSetupRequest,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Set initial 4-6 digit PIN to protect Private Vault."""
    try:
        return await setup_vault_pin(
            db,
            _parse_uuid(user_id, "user ID"),
            payload.pin,
            ip_address=request.client.host if request.client else None,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.post("/pin/verify", response_model=VaultUnlockResponse)
async def vault_pin_verify(
    payload: VaultPinVerifyRequest,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Verify Vault PIN and issue a short-lived vault session token."""
    try:
        return await verify_vault_pin(
            db,
            _parse_uuid(user_id, "user ID"),
            payload.pin,
            ip_address=request.client.host if request.client else None,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.post("/pin/change", response_model=VaultUnlockResponse)
async def vault_pin_change(
    payload: VaultPinChangeRequest,
    request: Request,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Change Vault PIN after verifying current PIN."""
    try:
        return await change_vault_pin(
            db,
            _parse_uuid(user_id, "user ID"),
            payload.current_pin,
            payload.new_pin,
            ip_address=request.client.host if request.client else None,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.post("/pin/reset", response_model=VaultUnlockResponse)
async def vault_pin_reset(
    payload: VaultPinResetRequest,
    request: Request,
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Reset Vault PIN after account ownership verification."""
    app_meta = claims.get("app_metadata") or {}
    provider = app_meta.get("provider", "email")
    oauth_verified = provider != "email"
    try:
        return await reset_vault_pin(
            db=db,
            user_id=_parse_uuid(str(claims["sub"]), "user ID"),
            new_pin=payload.new_pin,
            account_password=payload.account_password,
            oauth_verified=oauth_verified,
            ip_address=request.client.host if request.client else None,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.post("/lock")
async def vault_lock_route(
    request: Request,
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Lock the Private Vault immediately and invalidate existing vault session tokens."""
    locked = await lock_vault(
        db,
        _parse_uuid(user_id, "user ID"),
        ip_address=request.client.host if request.client else None,
    )
    return {"locked": locked}


# ---- Vault Storage & Media Routes ----

@router.get("/usage", response_model=VaultUsageResponse)
async def vault_usage(
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """Get cloud storage usage breakdown, largest files, and recent uploads."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    user = await ensure_user_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None or bool(user_meta.get("email_verified")),
        auth_provider=app_meta.get("provider", "email"),
    )
    return await get_vault_usage(db, user.id, include_lists=True)


@router.get("/files", response_model=VaultFileListResponse)
async def list_files(
    file_type: Optional[str] = Query(None),
    favourites_only: bool = Query(False),
    recent_only: bool = Query(False),
    folder_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    sort_by: str = Query("newest"),
    limit: int = Query(40, ge=1, le=100),
    offset: int = Query(0, ge=0),
    x_vault_session: Optional[str] = Header(None),
    claims: dict = Depends(get_current_user_claims),
    db: AsyncSession = Depends(get_db),
):
    """List vault files with filtering, sorting, and pagination (enforces Vault PIN if set)."""
    user_meta = claims.get("user_metadata") or {}
    app_meta = claims.get("app_metadata") or {}
    user = await ensure_user_provisioned(
        db=db,
        user_id=claims["sub"],
        email=claims.get("email", ""),
        full_name=user_meta.get("full_name") or user_meta.get("name"),
        avatar_url=user_meta.get("avatar_url") or user_meta.get("picture"),
        email_verified=claims.get("email_confirmed_at") is not None or bool(user_meta.get("email_verified")),
        auth_provider=app_meta.get("provider", "email"),
    )
    await _require_unlocked_vault(db, user.id, x_vault_session)
    try:
        return await list_vault_files(
            db=db,
            user_id=user.id,
            file_type=file_type,
            favourites_only=favourites_only,
            recent_only=recent_only,
            folder_id=folder_id,
            search=search,
            sort_by=sort_by,
            limit=limit,
            offset=offset,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.post("/upload", response_model=VaultFileResponse, status_code=status.HTTP_201_CREATED)
async def upload_file(
    file: UploadFile = File(...),
    folder_id: Optional[str] = Form(None),
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Upload a permitted image or video directly to the user's Private Vault."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    raw_bytes = await file.read()
    try:
        return await upload_vault_media(
            db=db,
            user_id=uid,
            raw_bytes=raw_bytes,
            file_name=file.filename or "upload",
            mime_type=file.content_type or "application/octet-stream",
            folder_id=folder_id,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.post("/save-media", response_model=VaultFileResponse, status_code=status.HTTP_201_CREATED)
async def save_media_from_history(
    payload: SaveMediaRequest,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Save an eligible historical/current image from a ProfileChange into Private Vault."""
    uid = _parse_uuid(user_id, "user ID")
    # Note: Saving from Activity History is permitted when vault is unlocked or no PIN set,
    # or when PIN-protected we require unlock to prevent unauthorized additions.
    await _require_unlocked_vault(db, uid, x_vault_session)
    try:
        return await save_change_media_to_vault(
            db=db,
            user_id=uid,
            change_id=_parse_uuid(payload.change_id, "change ID"),
            which=payload.which if payload.which in ("new", "old") else "new",
            folder_id=payload.folder_id,
            custom_name=payload.file_name,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.post("/save-snapshot", response_model=VaultFileResponse, status_code=status.HTTP_201_CREATED)
async def save_media_from_snapshot(
    payload: SaveSnapshotRequest,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Save the captured image from any owned ProfileSnapshot (including initial fetch) into Private Vault."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    try:
        return await save_snapshot_media_to_vault(
            db=db,
            user_id=uid,
            snapshot_id=_parse_uuid(payload.snapshot_id, "snapshot ID"),
            folder_id=payload.folder_id,
            custom_name=payload.file_name,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.post("/save-preview", response_model=VaultFileResponse, status_code=status.HTTP_201_CREATED)
async def save_media_from_preview(
    payload: SavePreviewMediaRequest,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Save a previewed profile picture directly into Private Vault on first fetch."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    try:
        return await save_preview_media_to_vault(
            db=db,
            user_id=uid,
            platform=payload.platform,
            username=payload.username,
            image_url=payload.image_url,
            folder_id=payload.folder_id,
            custom_name=payload.file_name,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.get("/files/{file_id}", response_model=VaultFileResponse)
async def get_file_detail(
    file_id: str,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Get metadata and short-lived signed URLs for a vault file."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    item = await get_vault_file(db, uid, _parse_uuid(file_id, "file ID"))
    if item is None:
        raise HTTPException(status_code=404, detail="Vault file not found.")
    return item


@router.patch("/files/{file_id}", response_model=VaultFileResponse)
async def update_file(
    file_id: str,
    payload: UpdateVaultFileRequest,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Rename, favourite/unfavourite, or move a vault file."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    data = payload.model_dump(exclude_unset=True)
    try:
        updated = await update_vault_file(
            db=db,
            user_id=uid,
            file_id=_parse_uuid(file_id, "file ID"),
            file_name=data.get("file_name"),
            is_favourite=data.get("is_favourite"),
            folder_id=data.get("folder_id"),
            folder_provided=("folder_id" in data),
        )
    except Exception as exc:
        raise _handle_vault_error(exc)
    if updated is None:
        raise HTTPException(status_code=404, detail="Vault file not found.")
    return updated


@router.post("/files/{file_id}/move", response_model=VaultFileResponse)
async def move_file(
    file_id: str,
    payload: MoveVaultFileRequest,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Move a vault file into a folder (or null for root)."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    try:
        updated = await update_vault_file(
            db=db,
            user_id=uid,
            file_id=_parse_uuid(file_id, "file ID"),
            folder_id=payload.folder_id,
            folder_provided=True,
        )
    except Exception as exc:
        raise _handle_vault_error(exc)
    if updated is None:
        raise HTTPException(status_code=404, detail="Vault file not found.")
    return updated


@router.delete("/files/{file_id}")
async def remove_file(
    file_id: str,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Delete a vault file from database and cloud storage."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    deleted = await delete_vault_file(db, uid, _parse_uuid(file_id, "file ID"))
    if not deleted:
        raise HTTPException(status_code=404, detail="Vault file not found.")
    return {"deleted": True}


@router.get("/media/{file_id}")
async def serve_signed_local_vault_media(
    file_id: str,
    uid: str = Query(...),
    kind: str = Query("file", pattern="^(file|thumb)$"),
    exp: int = Query(...),
    sig: str = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """Serve private vault media locally via short-lived HMAC signed URL."""
    if not verify_media_signature(f"{file_id}:{kind}", uid, exp, sig):
        raise HTTPException(status_code=403, detail="Signed media URL is invalid or expired.")

    vf = (
        await db.execute(
            select(VaultFile).where(
                VaultFile.id == _parse_uuid(file_id, "file ID"),
                VaultFile.user_id == _parse_uuid(uid, "user ID"),
            )
        )
    ).scalar_one_or_none()
    if vf is None:
        raise HTTPException(status_code=404, detail="Vault file not found.")

    key = vf.thumbnail_object_key if kind == "thumb" and vf.thumbnail_object_key else vf.storage_object_key
    local_path = storage_service.get_local_path(key)
    if local_path is None:
        raise HTTPException(status_code=404, detail="Media object missing from storage.")
    media_type = "image/jpeg" if kind == "thumb" else vf.mime_type
    return FileResponse(local_path, media_type=media_type, filename=vf.file_name)


@router.get("/folders", response_model=list[VaultFolderResponse])
async def list_vault_folders(
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """List user's vault folders with item counts."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    return await list_folders(db, uid)


@router.post("/folders", response_model=VaultFolderResponse, status_code=status.HTTP_201_CREATED)
async def create_vault_folder(
    payload: CreateFolderRequest,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Create a new vault folder."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    try:
        return await create_folder(db, uid, payload.folder_name)
    except Exception as exc:
        raise _handle_vault_error(exc)


@router.patch("/folders/{folder_id}", response_model=VaultFolderResponse)
async def rename_vault_folder(
    folder_id: str,
    payload: RenameFolderRequest,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Rename a vault folder."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    try:
        folder = await rename_folder(
            db, uid, _parse_uuid(folder_id, "folder ID"), payload.folder_name
        )
    except Exception as exc:
        raise _handle_vault_error(exc)
    if folder is None:
        raise HTTPException(status_code=404, detail="Folder not found.")
    return folder


@router.delete("/folders/{folder_id}")
async def remove_vault_folder(
    folder_id: str,
    x_vault_session: Optional[str] = Header(None),
    user_id: str = Depends(get_current_user_id),
    db: AsyncSession = Depends(get_db),
):
    """Delete a folder while keeping its files in root."""
    uid = _parse_uuid(user_id, "user ID")
    await _require_unlocked_vault(db, uid, x_vault_session)
    deleted = await delete_folder(db, uid, _parse_uuid(folder_id, "folder ID"))
    if not deleted:
        raise HTTPException(status_code=404, detail="Folder not found.")
    return {"deleted": True}
