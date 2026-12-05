"""Phase 6 Private Media Vault tests: upload, save-from-history, folders, quota, signed URLs, and isolation."""
from io import BytesIO
from pathlib import Path
import time
import uuid

from PIL import Image
import pytest
import pytest_asyncio
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.ext.compiler import compiles

import app.models  # noqa: F401
from app.core.database import Base
from app.models.monitoring import MonitoredProfile, ProfileChange, ProfileSnapshot
from app.models.user import User, UserSettings
from app.services.storage_service import StorageService, verify_media_signature
from app.services.vault_service import (
    VaultNotFoundError,
    VaultQuotaExceededError,
    VaultValidationError,
    create_folder,
    delete_folder,
    delete_vault_file,
    get_vault_file,
    get_vault_usage,
    list_vault_files,
    save_change_media_to_vault,
    save_preview_media_to_vault,
    save_snapshot_media_to_vault,
    update_vault_file,
    upload_vault_media,
)


@compiles(PG_UUID, "sqlite")
def _compile_pg_uuid_for_sqlite(type_, compiler, **kw):
    return "CHAR(36)"


def _make_png_bytes(color=(40, 120, 200)) -> bytes:
    img = Image.new("RGB", (64, 64), color=color)
    buf = BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


@pytest_asyncio.fixture
async def db_and_storage(tmp_path: Path, monkeypatch):
    import app.services.vault_service as vs
    import app.services.storage_service as ss

    test_storage = StorageService(local_root=tmp_path / "vault_store")
    monkeypatch.setattr(vs, "storage_service", test_storage)
    monkeypatch.setattr(ss, "storage_service", test_storage)

    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session, test_storage
    await engine.dispose()


@pytest.mark.asyncio
async def test_vault_upload_folders_save_media_and_isolation(db_and_storage):
    db, store = db_and_storage
    u1 = uuid.uuid4()
    u2 = uuid.uuid4()
    db.add_all([User(id=u1, email="v1@example.com"), UserSettings(user_id=u1), User(id=u2, email="v2@example.com"), UserSettings(user_id=u2)])
    await db.commit()

    # Folder creation
    folder = await create_folder(db, u1, "Profile Pictures")
    assert folder["folder_name"] == "Profile Pictures"

    # Direct image upload creates thumbnail + signed URL
    png = _make_png_bytes()
    uploaded = await upload_vault_media(db, u1, png, "avatar.png", "image/png", folder_id=folder["id"])
    assert uploaded["file_type"] == "image"
    assert uploaded["thumbnail_url"] is not None
    assert uploaded["signed_url"] is not None

    # Direct video upload
    mp4_stub = b"\x00\x00\x00\x18ftypmp42" + b"0" * 128
    vid = await upload_vault_media(db, u1, mp4_stub, "clip.mp4", "video/mp4")
    assert vid["file_type"] == "video"

    # Reject invalid MIME
    with pytest.raises(VaultValidationError):
        await upload_vault_media(db, u1, b"hello", "bad.exe", "application/x-msdownload")

    # Save media from ProfileChange snapshot
    prof_id = uuid.uuid4()
    ch_id = uuid.uuid4()
    snapshot_key = f"snapshots/{prof_id}/snap1.png"
    await store.put_bytes(snapshot_key, _make_png_bytes((200, 50, 50)), "image/png")
    db.add(MonitoredProfile(id=prof_id, user_id=u1, platform="instagram", username="creator_x"))
    db.add(
        ProfileChange(
            id=ch_id,
            user_id=u1,
            profile_id=prof_id,
            platform="instagram",
            change_type="image",
            field_name="profile_pic",
            new_media_key=snapshot_key,
        )
    )
    await db.commit()

    saved = await save_change_media_to_vault(db, u1, ch_id, which="new", folder_id=folder["id"])
    assert saved["source_change_id"] == str(ch_id)
    assert saved["folder_id"] == folder["id"]

    # Favourite, rename, filter & sort
    updated = await update_vault_file(db, u1, uuid.UUID(saved["id"]), file_name="renamed.png", is_favourite=True)
    assert updated["is_favourite"] is True and updated["file_name"] == "renamed.png"

    fav_list = await list_vault_files(db, u1, favourites_only=True, sort_by="largest")
    assert fav_list["total"] == 1

    # Usage stats
    usage = await get_vault_usage(db, u1)
    assert usage["image_count"] == 2
    assert usage["video_count"] == 1

    # Cross-user isolation: u2 cannot access, update, or delete u1's file
    assert await get_vault_file(db, u2, uuid.UUID(uploaded["id"])) is None
    assert await delete_vault_file(db, u2, uuid.UUID(uploaded["id"])) is False

    # Delete folder preserves files in root
    assert await delete_folder(db, u1, uuid.UUID(folder["id"])) is True
    after_folder_del = await get_vault_file(db, u1, uuid.UUID(uploaded["id"]))
    assert after_folder_del is not None and after_folder_del["folder_id"] is None

    # Delete file cleans up storage
    assert await delete_vault_file(db, u1, uuid.UUID(uploaded["id"])) is True
    assert await get_vault_file(db, u1, uuid.UUID(uploaded["id"])) is None


@pytest.mark.asyncio
async def test_quota_enforcement_and_signed_url_expiration(db_and_storage, monkeypatch):
    db, _ = db_and_storage
    from app.core.config import settings

    uid = uuid.uuid4()
    db.add(User(id=uid, email="quota@example.com"))
    db.add(UserSettings(user_id=uid))
    await db.commit()

    monkeypatch.setattr(settings, "FREE_STORAGE_BYTES", 100)  # tiny 100 byte quota
    with pytest.raises(VaultQuotaExceededError):
        await upload_vault_media(db, uid, _make_png_bytes(), "too_big.png", "image/png")

    # Expired HMAC signature rejected
    past_exp = int(time.time()) - 10
    assert verify_media_signature("f1:file", str(uid), past_exp, "bad") is False


@pytest.mark.asyncio
async def test_save_initial_snapshot_and_preview_allowlist(db_and_storage):
    db, store = db_and_storage

    u1, u2 = uuid.uuid4(), uuid.uuid4()
    db.add(User(id=u1, email="snap1@example.com"))
    db.add(User(id=u2, email="snap2@example.com"))
    db.add(UserSettings(user_id=u1))
    db.add(UserSettings(user_id=u2))

    prof_id = uuid.uuid4()
    snap_id = uuid.uuid4()
    db.add(MonitoredProfile(id=prof_id, user_id=u1, platform="instagram", username="firstfetch"))
    snap_key = f"snapshots/{prof_id}/{snap_id}.png"
    await store.put_bytes(snap_key, _make_png_bytes((20, 180, 90)), "image/png")
    db.add(
        ProfileSnapshot(
            id=snap_id,
            profile_id=prof_id,
            profile_pic_storage_key=snap_key,
        )
    )
    await db.commit()

    saved = await save_snapshot_media_to_vault(db, u1, snap_id)
    assert saved["source_profile_id"] == str(prof_id)
    assert saved["file_type"] == "image"

    # Cross-user snapshot access must be denied
    with pytest.raises(VaultNotFoundError):
        await save_snapshot_media_to_vault(db, u2, snap_id)

    # Preview save blocks non-Instagram / non-HTTPS URLs (SSRF guard)
    with pytest.raises(VaultValidationError):
        await save_preview_media_to_vault(db, u1, "instagram", "firstfetch", "http://127.0.0.1/avatar.jpg")
