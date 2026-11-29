"""Change Detection Engine — normalized text diffing and perceptual image hashing."""
from dataclasses import dataclass
from difflib import SequenceMatcher
from io import BytesIO
import re
from typing import Any, Optional

import imagehash
from PIL import Image

from app.models.monitoring import ProfileSnapshot
from app.services.platform_adapter import ProfileData

# Hamming distance >= 8 out of 64 bits indicates a visually distinct profile picture,
# filtering out JPEG recompression and Instagram CDN token rotation.
PHASH_CHANGE_THRESHOLD = 8


@dataclass
class DetectedChange:
    change_type: str  # text | image | numeric | boolean
    field_name: str
    old_value: Optional[str]
    new_value: Optional[str]
    old_media_key: Optional[str] = None
    new_media_key: Optional[str] = None


def normalize_text(value: Optional[str]) -> str:
    """Normalize whitespace without losing meaningful line breaks."""
    if value is None:
        return ""
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in value.replace("\r\n", "\n").split("\n")]
    return "\n".join(lines).strip()


def compute_text_diff(old_text: Optional[str], new_text: Optional[str]) -> list[dict[str, str]]:
    """Return structured diff segments (equal, delete, insert) between two strings."""
    a = normalize_text(old_text)
    b = normalize_text(new_text)
    matcher = SequenceMatcher(None, a, b)
    segments: list[dict[str, str]] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            segments.append({"op": "equal", "text": a[i1:i2]})
        elif tag == "delete":
            segments.append({"op": "delete", "text": a[i1:i2]})
        elif tag == "insert":
            segments.append({"op": "insert", "text": b[j1:j2]})
        elif tag == "replace":
            segments.append({"op": "delete", "text": a[i1:i2]})
            segments.append({"op": "insert", "text": b[j1:j2]})
    return segments


def compute_phash(image_bytes: bytes) -> str:
    """Compute 64-bit perceptual hash hex string for an image."""
    with Image.open(BytesIO(image_bytes)) as img:
        rgb = img.convert("RGB")
        return str(imagehash.phash(rgb))


def phash_distance(hash_a: str, hash_b: str) -> int:
    """Return Hamming distance between two hex pHash strings."""
    return imagehash.hex_to_hash(hash_a) - imagehash.hex_to_hash(hash_b)


def detect_snapshot_changes(
    previous: ProfileSnapshot,
    current: ProfileData,
    new_pic_hash: Optional[str] = None,
    new_pic_storage_key: Optional[str] = None,
) -> list[DetectedChange]:
    """Compare a previous snapshot against newly fetched ProfileData."""
    changes: list[DetectedChange] = []

    text_fields: list[tuple[str, Optional[str], Optional[str]]] = [
        ("display_name", previous.display_name, current.display_name),
        ("biography", previous.biography, current.biography),
        ("external_url", previous.external_url, current.external_url),
    ]
    for field_name, old_raw, new_raw in text_fields:
        old_norm = normalize_text(old_raw)
        new_norm = normalize_text(new_raw)
        if old_norm != new_norm:
            changes.append(
                DetectedChange(
                    change_type="text",
                    field_name=field_name,
                    old_value=old_raw,
                    new_value=new_raw,
                )
            )

    # Profile picture change via perceptual hash (never rely solely on expiring CDN URLs)
    if new_pic_hash and previous.profile_pic_hash:
        if phash_distance(previous.profile_pic_hash, new_pic_hash) >= PHASH_CHANGE_THRESHOLD:
            changes.append(
                DetectedChange(
                    change_type="image",
                    field_name="profile_pic",
                    old_value=previous.profile_pic_url,
                    new_value=current.profile_pic_url_hd or current.profile_pic_url,
                    old_media_key=previous.profile_pic_storage_key,
                    new_media_key=new_pic_storage_key,
                )
            )
    elif new_pic_hash and not previous.profile_pic_hash:
        changes.append(
            DetectedChange(
                change_type="image",
                field_name="profile_pic",
                old_value=previous.profile_pic_url,
                new_value=current.profile_pic_url_hd or current.profile_pic_url,
                old_media_key=previous.profile_pic_storage_key,
                new_media_key=new_pic_storage_key,
            )
        )

    numeric_fields: list[tuple[str, Optional[int], Optional[int]]] = [
        ("followers_count", previous.followers_count, current.followers_count),
        ("following_count", previous.following_count, current.following_count),
        ("posts_count", previous.posts_count, current.posts_count),
    ]
    for field_name, old_num, new_num in numeric_fields:
        if old_num is not None and new_num is not None and old_num != new_num:
            changes.append(
                DetectedChange(
                    change_type="numeric",
                    field_name=field_name,
                    old_value=str(old_num),
                    new_value=str(new_num),
                )
            )

    bool_fields: list[tuple[str, Optional[bool], Optional[bool]]] = [
        ("is_private", previous.is_private, current.is_private),
        ("is_verified", previous.is_verified, current.is_verified),
    ]
    for field_name, old_flag, new_flag in bool_fields:
        if old_flag is not None and new_flag is not None and old_flag != new_flag:
            changes.append(
                DetectedChange(
                    change_type="boolean",
                    field_name=field_name,
                    old_value=str(old_flag).lower(),
                    new_value=str(new_flag).lower(),
                )
            )

    return changes
