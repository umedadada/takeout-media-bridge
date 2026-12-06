"""Shared R2 / S3 ETag (single-part MD5 & multipart) verification helpers."""

import hashlib
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

DEFAULT_CANDIDATE_PART_SIZES: Tuple[int, ...] = (
    16 * 1024 * 1024,  # 16 MB (Android SD2R2 route)
    8 * 1024 * 1024,   # 8 MB (Google Takeout route / r2_client)
    5 * 1024 * 1024,
    32 * 1024 * 1024,
)


def compute_md5(local_path: Path) -> str:
    h = hashlib.md5()
    with local_path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def compute_multipart_etag(local_path: Path, part_size: int) -> str:
    part_md5s: List[bytes] = []
    with local_path.open("rb") as f:
        while True:
            chunk = f.read(part_size)
            if not chunk:
                break
            part_md5s.append(hashlib.md5(chunk).digest())
    combined = b"".join(part_md5s)
    return f"{hashlib.md5(combined).hexdigest()}-{len(part_md5s)}"


def verify_local_against_etag(
    local_path: Path,
    expected_size: int,
    remote_etag: Optional[str],
    explicit_part_size: Optional[int] = None,
    candidate_part_sizes: Sequence[int] = DEFAULT_CANDIDATE_PART_SIZES,
) -> Tuple[bool, str]:
    """Verify local file size and S3/R2 ETag (single-part MD5 or multipart)."""
    if not local_path.is_file():
        return False, "local file missing"
    actual_size = local_path.stat().st_size
    if actual_size != expected_size:
        return False, f"size mismatch (local={actual_size}, remote={expected_size})"
    if not remote_etag:
        return True, "ok (size only)"

    clean_etag = remote_etag.strip('"')
    if "-" not in clean_etag:
        local_md5 = compute_md5(local_path)
        if local_md5 == clean_etag:
            return True, "ok (md5)"
        return False, f"md5 mismatch (local={local_md5}, remote={clean_etag})"

    try:
        expected_parts = int(clean_etag.split("-")[1])
    except (IndexError, ValueError):
        return False, f"invalid multipart etag: {clean_etag}"

    sizes_to_try: List[int] = []
    if explicit_part_size and explicit_part_size > 0:
        sizes_to_try.append(explicit_part_size)
    for sz in candidate_part_sizes:
        if sz not in sizes_to_try:
            sizes_to_try.append(sz)

    for part_size in sizes_to_try:
        calc_parts = max(1, (actual_size + part_size - 1) // part_size)
        if calc_parts != expected_parts:
            continue
        candidate_etag = compute_multipart_etag(local_path, part_size)
        if candidate_etag == clean_etag:
            return True, f"ok (multipart {part_size // (1024 * 1024)}MB)"

    return False, f"multipart etag mismatch (remote={clean_etag})"
