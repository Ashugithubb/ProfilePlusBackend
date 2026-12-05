"""Private object storage abstraction (Cloudflare R2 with local dev fallback & HMAC media tokens)."""
import asyncio
import hashlib
import hmac
from pathlib import Path
import time
from typing import Optional

import boto3
from botocore.client import Config as BotoConfig

from app.core.config import settings


def _signing_secret() -> bytes:
    secret = settings.SUPABASE_JWT_SECRET or settings.SUPABASE_SERVICE_ROLE_KEY or "dev-local-vault-secret"
    return secret.encode("utf-8")


def create_media_signature(file_id: str, user_id: str, expires_at: int) -> str:
    """Create a short-lived HMAC signature for local dev media playback/download."""
    msg = f"{file_id}:{user_id}:{expires_at}".encode("utf-8")
    return hmac.new(_signing_secret(), msg, hashlib.sha256).hexdigest()


def verify_media_signature(file_id: str, user_id: str, expires_at: int, signature: str) -> bool:
    """Verify HMAC signature and expiry for local dev media access."""
    if expires_at < int(time.time()):
        return False
    expected = create_media_signature(file_id, user_id, expires_at)
    return hmac.compare_digest(expected, signature or "")


class StorageService:
    """Stores profile snapshots and vault media in Cloudflare R2 or local dev folder."""

    def __init__(self, local_root: Optional[Path] = None):
        self.local_root = local_root or Path(__file__).resolve().parents[2] / "storage"
        endpoint_url = (settings.R2_ENDPOINT_URL or "").strip()
        access_key = (settings.R2_ACCESS_KEY_ID or "").strip()
        secret_key = (settings.R2_SECRET_ACCESS_KEY or "").strip()
        self.bucket_name = (settings.R2_BUCKET_NAME or "profilepulse-vault").strip()
        region_name = (settings.R2_REGION or "auto").strip()
        self.use_r2 = local_root is None and bool(endpoint_url and access_key and secret_key)
        self._client = None
        if self.use_r2:
            s3_cfg = {"addressing_style": "path"} if "supabase.co" in endpoint_url else {}
            self._client = boto3.client(
                "s3",
                endpoint_url=endpoint_url,
                aws_access_key_id=access_key,
                aws_secret_access_key=secret_key,
                config=BotoConfig(signature_version="s3v4", s3=s3_cfg),
                region_name=region_name,
            )

    async def put_bytes(self, object_key: str, data: bytes, content_type: str = "image/jpeg") -> str:
        """Upload raw bytes to private object storage and return the object key."""
        clean_key = object_key.lstrip("/")
        if self.use_r2 and self._client is not None:
            await asyncio.to_thread(
                self._client.put_object,
                Bucket=self.bucket_name,
                Key=clean_key,
                Body=data,
                ContentType=content_type,
            )
            return clean_key

        target_path = self.local_root / clean_key
        target_path.parent.mkdir(parents=True, exist_ok=True)
        await asyncio.to_thread(target_path.write_bytes, data)
        return clean_key

    async def get_bytes(self, object_key: str) -> Optional[bytes]:
        """Read bytes from R2 or local storage."""
        clean_key = object_key.lstrip("/")
        if self.use_r2 and self._client is not None:
            try:
                obj = await asyncio.to_thread(
                    self._client.get_object,
                    Bucket=self.bucket_name,
                    Key=clean_key,
                )
                return await asyncio.to_thread(obj["Body"].read)
            except Exception:
                return None

        local_path = self.get_local_path(clean_key)
        if local_path is None:
            return None
        return await asyncio.to_thread(local_path.read_bytes)

    async def delete_object(self, object_key: Optional[str]) -> None:
        """Delete an object from R2 or local storage (best effort)."""
        if not object_key:
            return
        clean_key = object_key.lstrip("/")
        if self.use_r2 and self._client is not None:
            try:
                await asyncio.to_thread(
                    self._client.delete_object,
                    Bucket=self.bucket_name,
                    Key=clean_key,
                )
            except Exception:
                pass
            return

        local_path = self.get_local_path(clean_key)
        if local_path is not None:
            try:
                await asyncio.to_thread(local_path.unlink, True)
            except Exception:
                pass

    async def get_signed_url(self, object_key: Optional[str], expires_in: int = 900) -> Optional[str]:
        """Generate a short-lived signed URL for profile snapshot media."""
        if not object_key:
            return None
        clean_key = object_key.lstrip("/")
        if self.use_r2 and self._client is not None:
            return await asyncio.to_thread(
                self._client.generate_presigned_url,
                "get_object",
                Params={"Bucket": self.bucket_name, "Key": clean_key},
                ExpiresIn=expires_in,
            )
        return f"{settings.API_PREFIX}/profiles/media/{clean_key}"

    async def get_vault_signed_url(
        self,
        file_id: str,
        user_id: str,
        object_key: Optional[str],
        kind: str = "file",
        expires_in: int = 900,
    ) -> Optional[str]:
        """Generate a short-lived signed URL for private vault media or thumbnail."""
        if not object_key:
            return None
        clean_key = object_key.lstrip("/")
        if self.use_r2 and self._client is not None:
            return await asyncio.to_thread(
                self._client.generate_presigned_url,
                "get_object",
                Params={"Bucket": self.bucket_name, "Key": clean_key},
                ExpiresIn=expires_in,
            )
        exp = int(time.time()) + expires_in
        sig = create_media_signature(f"{file_id}:{kind}", user_id, exp)
        return f"{settings.API_PREFIX}/vault/media/{file_id}?uid={user_id}&kind={kind}&exp={exp}&sig={sig}"

    def get_local_path(self, object_key: str) -> Optional[Path]:
        """Resolve local file path safely when running without R2."""
        clean_key = object_key.lstrip("/")
        resolved = (self.local_root / clean_key).resolve()
        root_resolved = self.local_root.resolve()
        if root_resolved not in resolved.parents and resolved != root_resolved:
            return None
        return resolved if resolved.is_file() else None


storage_service = StorageService()
