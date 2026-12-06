#!/usr/bin/env python3
"""DSLR Staging Router: Cloudflare R2 (dslr-staging) -> Amazon Photos & YouTube.

Standalone module under `dslr_sync/` that integrates seamlessly with
`takeout-media-bridge` (both master and multi-channel yt_mirror branches).
"""

import argparse
from datetime import datetime, timezone
import hashlib
import inspect
import json
import logging
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
from typing import Any, Dict, List, Optional, Sequence, Tuple

# Ensure repository root is importable when executed as `python dslr_sync/dslr_router.py`
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from config import load_config
from r2_client import get_r2_client
from youtube_uploader import (
    _build_youtube_client,
    _get_youtube_credentials,
    upload_video_to_youtube,
)

# Optional integration with yt_mirror / enhanced youtube_uploader when present
try:
    from youtube_uploader import is_quota_or_limit_error
except ImportError:
    def is_quota_or_limit_error(exc: Exception) -> bool:
        err_str = str(exc)
        return any(
            token in err_str
            for token in (
                "quotaExceeded",
                "uploadLimitExceeded",
                "rateLimitExceeded",
                "Video Uploads per day",
            )
        )

try:
    from yt_mirror.api import (
        add_video_to_playlist,
        append_sync_id,
        create_playlist,
        fetch_all_playlists_and_items,
    )
except ImportError:
    SYNC_ID_PATTERN = re.compile(r"\[sync-id:\s*([A-Za-z0-9_\-:.]+)\]")

    def append_sync_id(description: Optional[str], sync_id: str) -> str:
        base = (description or "").strip()
        m = SYNC_ID_PATTERN.search(base)
        if m and m.group(1) == sync_id:
            return base
        tag = f"[sync-id: {sync_id}]"
        if not base:
            return tag
        max_base = 5000 - len(tag) - 2
        if len(base) > max_base:
            base = base[: max(0, max_base)]
        return f"{base}\n\n{tag}"

    def fetch_all_playlists_and_items(youtube) -> List[Dict[str, Any]]:
        playlists: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            resp = (
                youtube.playlists()
                .list(part="snippet,status", mine=True, maxResults=50, pageToken=page_token)
                .execute()
            )
            for pl in resp.get("items", []):
                playlists.append(
                    {
                        "playlist_id": pl["id"],
                        "title": pl.get("snippet", {}).get("title", ""),
                    }
                )
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        return playlists

    def create_playlist(youtube, title: str, description: str = "", privacy_status: str = "private") -> str:
        body = {
            "snippet": {"title": title[:150], "description": (description or "")[:5000]},
            "status": {"privacyStatus": privacy_status},
        }
        return youtube.playlists().insert(part="snippet,status", body=body).execute()["id"]

    def add_video_to_playlist(youtube, playlist_id: str, video_id: str, position: Optional[int] = None) -> str:
        snippet: Dict[str, Any] = {
            "playlistId": playlist_id,
            "resourceId": {"kind": "youtube#video", "videoId": video_id},
        }
        if position is not None and position >= 0:
            snippet["position"] = int(position)
        return youtube.playlistItems().insert(part="snippet", body={"snippet": snippet}).execute()["id"]


logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("dslr_router")

DEFAULT_DB_PATH = Path("data/dslr_router.db")
DEFAULT_MIRROR_DB_PATH = Path("data/yt_mirror.db")
DEFAULT_CONFIG_PATH = Path("config.json")
DEFAULT_STAGING_BUCKET = "dslr-staging"
DEFAULT_PREFIX = "inbox/"
DEFAULT_AMAZON_SYNC_DIR = Path("~/Pictures/Amazon Photos/DSLR_Inbox")

IMAGE_EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp",
    ".arw", ".cr2", ".cr3", ".nef", ".nrw", ".raf", ".orf",
    ".rw2", ".dng", ".pef", ".srw", ".tif", ".tiff",
}

VIDEO_EXTENSIONS = {
    ".mp4", ".mov", ".m4v", ".mts", ".m2ts", ".avi", ".mkv",
}

IGNORED_EXTENSIONS = {".thm", ".xml", ".xmp", ".lrf"}

CANDIDATE_PART_SIZES = (
    16 * 1024 * 1024,
    8 * 1024 * 1024,
    5 * 1024 * 1024,
    32 * 1024 * 1024,
)

DATE_DIR_RE = re.compile(r"(\d{4}-\d{2}-\d{2})")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_router_db(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Initialize and return the SQLite state ledger for DSLR routing."""
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    with conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS dslr_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                r2_key TEXT UNIQUE NOT NULL,
                sync_id TEXT NOT NULL,
                media_type TEXT NOT NULL,
                filename TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                etag TEXT,
                captured_at TEXT,
                status TEXT NOT NULL,
                dest_target TEXT NOT NULL,
                dest_external_id TEXT,
                playlist_ids TEXT,
                ch_b_synced INTEGER DEFAULT 0,
                retry_count INTEGER DEFAULT 0,
                error_msg TEXT,
                created_at TEXT NOT NULL,
                verified_at TEXT,
                deleted_from_r2_at TEXT
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dslr_status ON dslr_items(status);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dslr_media ON dslr_items(media_type, status);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_dslr_sync_id ON dslr_items(sync_id);")
    return conn


def classify_r2_key(key: str) -> Optional[str]:
    filename = Path(key).name
    if not filename or filename.startswith(".") or filename.startswith("._"):
        return None
    ext = Path(filename).suffix.lower()
    if ext in IGNORED_EXTENSIONS:
        return None
    if ext in IMAGE_EXTENSIONS:
        return "image"
    if ext in VIDEO_EXTENSIONS:
        return "video"
    parts = key.split("/")
    if "image" in parts:
        return "image"
    if "video" in parts:
        return "video"
    return None


def extract_date_from_key(key: str, fallback_iso: Optional[str] = None) -> str:
    m = DATE_DIR_RE.search(key)
    if m:
        return m.group(1)
    if fallback_iso:
        m2 = DATE_DIR_RE.search(fallback_iso)
        if m2:
            return m2.group(1)
    return datetime.now().strftime("%Y-%m-%d")


def compute_sync_id(r2_key: str, etag: str, size_bytes: int) -> str:
    payload = f"dslr:{r2_key}:{etag.strip(chr(34))}:{size_bytes}".encode("utf-8")
    return "dslr-" + hashlib.sha256(payload).hexdigest()[:16]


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
) -> Tuple[bool, str]:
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
    for sz in CANDIDATE_PART_SIZES:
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


def send_macos_notification(title: str, message: str) -> None:
    if sys.platform != "darwin":
        return
    safe_title = title.replace('"', '\\"')
    safe_msg = message.replace('"', '\\"')
    script = f'display notification "{safe_msg}" with title "{safe_title}"'
    try:
        subprocess.run(["osascript", "-e", script], check=False, timeout=5)
    except Exception as exc:
        logger.debug("macOS notification skipped: %s", exc)


def resolve_unique_dest_path(base_dir: Path, filename: str, r2_key: str) -> Path:
    dest = base_dir / filename
    if not dest.exists():
        return dest
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    short_hash = hashlib.sha1(r2_key.encode("utf-8")).hexdigest()[:6]
    return base_dir / f"{stem}_{short_hash}{suffix}"


def _fetch_object_metadata(bucket, r2_key: str) -> Dict[str, str]:
    try:
        obj = bucket.Object(r2_key)
        obj.load()
        meta = obj.metadata or {}
        return {k.lower(): str(v) for k, v in meta.items()}
    except Exception as exc:
        logger.warning("Failed to fetch metadata for %s: %s", r2_key, exc)
        return {}


def discover_new_r2_items(conn: sqlite3.Connection, bucket, prefix: str = DEFAULT_PREFIX) -> int:
    existing = {row["r2_key"] for row in conn.execute("SELECT r2_key FROM dslr_items").fetchall()}
    added = 0
    now = utcnow_iso()

    for obj in bucket.objects.filter(Prefix=prefix):
        key = obj.key
        if key.endswith("/") or key in existing:
            continue
        media_type = classify_r2_key(key)
        if media_type is None:
            continue

        etag = (obj.e_tag or "").strip('"')
        size_bytes = int(obj.size or 0)
        if size_bytes <= 0:
            continue

        filename = Path(key).name
        dest_target = "amazon_photos" if media_type == "image" else "youtube"
        sync_id = compute_sync_id(key, etag, size_bytes)
        captured_at = extract_date_from_key(
            key,
            obj.last_modified.isoformat() if getattr(obj, "last_modified", None) else None,
        )

        with conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO dslr_items (
                    r2_key, sync_id, media_type, filename, size_bytes, etag,
                    captured_at, status, dest_target, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (key, sync_id, media_type, filename, size_bytes, etag, captured_at, dest_target, now),
            )
        added += 1

    if added:
        logger.info("Discovered %d new media object(s) in R2 under '%s'", added, prefix)
    return added


def stage_images_to_amazon(
    conn: sqlite3.Connection,
    bucket,
    sync_dir: Path,
    limit: Optional[int] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    query = (
        "SELECT * FROM dslr_items "
        "WHERE media_type = 'image' AND status IN ('pending', 'failed') "
        "ORDER BY created_at ASC"
    )
    if limit and limit > 0:
        query += f" LIMIT {int(limit)}"
    rows = conn.execute(query).fetchall()

    stats = {"processed": 0, "succeeded": 0, "failed": 0, "bytes": 0}
    if not rows:
        return stats

    sync_root = Path(sync_dir).expanduser().resolve()
    if not dry_run:
        sync_root.mkdir(parents=True, exist_ok=True)

    for row in rows:
        r2_key = row["r2_key"]
        date_folder = extract_date_from_key(r2_key, row["captured_at"])
        dest_dir = sync_root / date_folder
        stats["processed"] += 1

        if dry_run:
            logger.info("[DRY-RUN] Would stage image %s -> %s/%s", r2_key, dest_dir, row["filename"])
            continue

        dest_dir.mkdir(parents=True, exist_ok=True)
        dest_path = resolve_unique_dest_path(dest_dir, row["filename"], r2_key)
        tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")

        try:
            meta = _fetch_object_metadata(bucket, r2_key)
            part_size_raw = meta.get("part-size") or meta.get("part_size")
            explicit_part_size = int(part_size_raw) if part_size_raw and part_size_raw.isdigit() else None

            bucket.download_file(r2_key, str(tmp_path))
            ok, reason = verify_local_against_etag(
                tmp_path,
                expected_size=int(row["size_bytes"]),
                remote_etag=row["etag"],
                explicit_part_size=explicit_part_size,
            )
            if not ok:
                raise ValueError(f"Integrity verification failed: {reason}")

            os.replace(tmp_path, dest_path)
            with conn:
                conn.execute(
                    """
                    UPDATE dslr_items
                    SET status = 'staged_amazon',
                        dest_external_id = ?,
                        error_msg = NULL
                    WHERE id = ?
                    """,
                    (str(dest_path), row["id"]),
                )
            stats["succeeded"] += 1
            stats["bytes"] += int(row["size_bytes"])
        except Exception as exc:
            if tmp_path.exists():
                tmp_path.unlink()
            with conn:
                conn.execute(
                    """
                    UPDATE dslr_items
                    SET status = 'failed',
                        retry_count = retry_count + 1,
                        error_msg = ?
                    WHERE id = ?
                    """,
                    (str(exc), row["id"]),
                )
            stats["failed"] += 1
            logger.error("Failed staging image %s: %s", r2_key, exc)

    if stats["succeeded"] > 0 and not dry_run:
        mb = stats["bytes"] / (1024 * 1024)
        send_macos_notification(
            "DSLR 写真ステージング完了",
            f"写真 {stats['succeeded']}枚 ({mb:.1f} MB) を Amazon Photos 監視フォルダに配置しました。",
        )

    return stats


def confirm_amazon_cleanup(
    conn: sqlite3.Connection,
    bucket,
    date_filter: Optional[str] = None,
    dry_run: bool = False,
) -> Dict[str, Any]:
    sql = "SELECT * FROM dslr_items WHERE media_type = 'image' AND status = 'staged_amazon'"
    params: List[Any] = []
    if date_filter:
        sql += " AND captured_at LIKE ?"
        params.append(f"{date_filter}%")
    sql += " ORDER BY created_at ASC"
    rows = conn.execute(sql, params).fetchall()

    stats = {"candidates": len(rows), "deleted": 0, "failed": 0, "bytes": 0}
    if not rows:
        return stats

    total_bytes = sum(int(r["size_bytes"]) for r in rows)
    stats["bytes"] = total_bytes

    if dry_run:
        logger.info(
            "[DRY-RUN] Would delete %d staged image(s) (%.2f MB) from R2 & local folder.",
            len(rows),
            total_bytes / (1024 * 1024),
        )
        return stats

    now = utcnow_iso()
    touched_dirs = set()

    for row in rows:
        r2_key = row["r2_key"]
        local_str = row["dest_external_id"]
        try:
            bucket.Object(r2_key).delete()
            if local_str:
                local_path = Path(local_str)
                if local_path.is_file():
                    local_path.unlink()
                    touched_dirs.add(local_path.parent)

            with conn:
                conn.execute(
                    """
                    UPDATE dslr_items
                    SET status = 'r2_deleted',
                        verified_at = ?,
                        deleted_from_r2_at = ?,
                        error_msg = NULL
                    WHERE id = ?
                    """,
                    (now, now, row["id"]),
                )
            stats["deleted"] += 1
        except Exception as exc:
            stats["failed"] += 1
            logger.error("Failed cleaning up %s: %s", r2_key, exc)

    for d in touched_dirs:
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        except OSError:
            pass

    return stats


def _ensure_playlists(youtube, playlist_cache: Dict[str, str], titles: Sequence[str]) -> List[str]:
    ids: List[str] = []
    for title in titles:
        if title not in playlist_cache:
            pl_id = create_playlist(
                youtube,
                title=title,
                description=f"Auto-created by dslr_router for {title}",
                privacy_status="private",
            )
            playlist_cache[title] = pl_id
        ids.append(playlist_cache[title])
    return ids


def _call_get_credentials(youtube_cfg: dict, interactive: bool):
    sig = inspect.signature(_get_youtube_credentials)
    if "interactive" in sig.parameters:
        return _get_youtube_credentials(youtube_cfg, interactive=interactive)
    return _get_youtube_credentials(youtube_cfg)


def _call_upload_video(creds, tmp_file: Path, title: str, description: str, tags: List[str]) -> str:
    sig = inspect.signature(upload_video_to_youtube)
    kwargs: Dict[str, Any] = {
        "credentials": creds,
        "file_path": tmp_file,
        "title": title,
        "description": description,
        "privacy_status": "private",
    }
    if "tags" in sig.parameters:
        kwargs["tags"] = tags
    return upload_video_to_youtube(**kwargs)


def upload_videos_to_youtube_ch_a(
    conn: sqlite3.Connection,
    bucket,
    youtube_cfg: dict,
    limit: Optional[int] = None,
    dry_run: bool = False,
    interactive: bool = False,
    playlist_extra: str = "DSLR",
) -> Dict[str, Any]:
    query = (
        "SELECT * FROM dslr_items "
        "WHERE media_type = 'video' AND status IN ('pending', 'quota_deferred', 'failed') "
        "ORDER BY created_at ASC"
    )
    if limit and limit > 0:
        query += f" LIMIT {int(limit)}"
    rows = conn.execute(query).fetchall()

    stats = {"processed": 0, "succeeded": 0, "failed": 0, "quota_hit": False}
    if not rows:
        return stats

    if dry_run:
        for row in rows:
            stats["processed"] += 1
        return stats

    creds = _call_get_credentials(youtube_cfg, interactive=interactive)
    youtube = _build_youtube_client(creds)

    existing_playlists = fetch_all_playlists_and_items(youtube)
    playlist_cache: Dict[str, str] = {
        pl["title"]: pl["playlist_id"] for pl in existing_playlists if pl.get("title")
    }

    for row in rows:
        r2_key = row["r2_key"]
        stats["processed"] += 1
        date_str = extract_date_from_key(r2_key, row["captured_at"])
        year = date_str[:4]
        stem = Path(row["filename"]).stem
        title = f"{date_str} {stem}"

        tmp_file: Optional[Path] = None
        try:
            meta = _fetch_object_metadata(bucket, r2_key)
            part_size_raw = meta.get("part-size") or meta.get("part_size")
            explicit_part_size = int(part_size_raw) if part_size_raw and part_size_raw.isdigit() else None
            orig_path = meta.get("original-path", r2_key)
            captured_meta = meta.get("captured-at", row["captured_at"] or date_str)

            with tempfile.NamedTemporaryFile(
                prefix="dslr_yt_",
                suffix=Path(row["filename"]).suffix,
                delete=False,
            ) as tf:
                tmp_file = Path(tf.name)

            bucket.download_file(r2_key, str(tmp_file))
            ok, reason = verify_local_against_etag(
                tmp_file,
                expected_size=int(row["size_bytes"]),
                remote_etag=row["etag"],
                explicit_part_size=explicit_part_size,
            )
            if not ok:
                raise ValueError(f"Integrity verification failed: {reason}")

            base_desc = (
                f"DSLR video backup\n"
                f"Captured: {captured_meta}\n"
                f"Source: {orig_path}\n"
                f"Size: {row['size_bytes']} bytes"
            )
            description = append_sync_id(base_desc, row["sync_id"])
            video_id = _call_upload_video(creds, tmp_file, title, description, tags=["DSLR", year])

            target_playlists = [f"{year} 年の動画"]
            if playlist_extra:
                target_playlists.append(playlist_extra)
            pl_ids = _ensure_playlists(youtube, playlist_cache, target_playlists)
            for pl_id in pl_ids:
                add_video_to_playlist(youtube, playlist_id=pl_id, video_id=video_id)

            with conn:
                conn.execute(
                    """
                    UPDATE dslr_items
                    SET status = 'yt_ch_a_done',
                        dest_external_id = ?,
                        playlist_ids = ?,
                        verified_at = ?,
                        error_msg = NULL
                    WHERE id = ?
                    """,
                    (video_id, json.dumps(pl_ids), utcnow_iso(), row["id"]),
                )
            stats["succeeded"] += 1
        except Exception as exc:
            if is_quota_or_limit_error(exc):
                with conn:
                    conn.execute(
                        "UPDATE dslr_items SET status = 'quota_deferred', error_msg = ? WHERE id = ?",
                        (str(exc), row["id"]),
                    )
                stats["quota_hit"] = True
                break
            with conn:
                conn.execute(
                    "UPDATE dslr_items SET status = 'failed', retry_count = retry_count + 1, error_msg = ? WHERE id = ?",
                    (str(exc), row["id"]),
                )
            stats["failed"] += 1
            logger.error("Failed uploading video %s: %s", r2_key, exc)
        finally:
            if tmp_file and tmp_file.exists():
                try:
                    tmp_file.unlink()
                except OSError:
                    pass

    return stats


def is_synced_to_ch_b(mirror_db_path: Path, sync_id: str, target_channel: str = "ch_b") -> bool:
    if not mirror_db_path.is_file():
        return False
    conn = sqlite3.connect(str(mirror_db_path), timeout=10.0)
    try:
        cur = conn.execute(
            "SELECT 1 FROM channel_videos WHERE channel_name = ? AND sync_id = ? AND status = 'synced' LIMIT 1",
            (target_channel, sync_id),
        )
        return cur.fetchone() is not None
    except sqlite3.OperationalError:
        return False
    finally:
        conn.close()


def cleanup_synced_videos_from_r2(
    conn: sqlite3.Connection,
    bucket,
    mirror_db_path: Path = DEFAULT_MIRROR_DB_PATH,
    allow_single_channel_delete: bool = False,
    dry_run: bool = False,
) -> Dict[str, Any]:
    rows = conn.execute(
        "SELECT * FROM dslr_items WHERE media_type = 'video' AND status = 'yt_ch_a_done' ORDER BY created_at ASC"
    ).fetchall()

    stats = {"checked": len(rows), "deleted": 0, "waiting_ch_b": 0, "failed": 0}
    now = utcnow_iso()

    for row in rows:
        synced_b = is_synced_to_ch_b(mirror_db_path, row["sync_id"])
        if not synced_b and not allow_single_channel_delete:
            stats["waiting_ch_b"] += 1
            continue

        if dry_run:
            stats["deleted"] += 1
            continue

        try:
            bucket.Object(row["r2_key"]).delete()
            with conn:
                conn.execute(
                    """
                    UPDATE dslr_items
                    SET status = 'r2_deleted',
                        ch_b_synced = ?,
                        deleted_from_r2_at = ?,
                        error_msg = NULL
                    WHERE id = ?
                    """,
                    (1 if synced_b else 0, now, row["id"]),
                )
            stats["deleted"] += 1
        except Exception as exc:
            stats["failed"] += 1
            logger.error("Failed deleting video %s from R2: %s", row["r2_key"], exc)

    return stats


def print_status(conn: sqlite3.Connection) -> None:
    rows = conn.execute(
        """
        SELECT media_type, status, COUNT(*) AS cnt, COALESCE(SUM(size_bytes), 0) AS total_bytes
        FROM dslr_items
        GROUP BY media_type, status
        ORDER BY media_type, status
        """
    ).fetchall()
    print("=== DSLR Staging Router Status ===")
    if not rows:
        print("  (no records yet)")
        return
    for r in rows:
        mb = r["total_bytes"] / (1024 * 1024)
        print(f"  [{r['media_type']:5s}] {r['status']:15s}: {r['cnt']:4d} files ({mb:8.2f} MB)")


def build_staging_r2_config(cfg: dict, bucket_override: Optional[str]) -> dict:
    r2_cfg = dict(cfg["r2"])
    staging_bucket = (
        bucket_override
        or os.getenv("R2_DSLR_BUCKET")
        or r2_cfg.get("dslr_staging_bucket")
        or DEFAULT_STAGING_BUCKET
    )
    r2_cfg["bucket"] = staging_bucket
    return r2_cfg


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Route DSLR media from Cloudflare R2 staging to Amazon Photos & YouTube."
    )
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG_PATH)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB_PATH)
    parser.add_argument("--mirror-db", type=Path, default=DEFAULT_MIRROR_DB_PATH)
    parser.add_argument("--bucket", type=str, default=None)
    parser.add_argument("--prefix", type=str, default=DEFAULT_PREFIX)
    parser.add_argument("--amazon-sync-dir", type=Path, default=DEFAULT_AMAZON_SYNC_DIR)
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--target", choices=["all", "image", "video"], default="all")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--confirm-amazon-cleanup", action="store_true")
    parser.add_argument("--date", type=str, default=None)
    parser.add_argument("--allow-single-channel-delete", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--interactive", action="store_true")

    args = parser.parse_args(argv)
    conn = init_router_db(args.db)

    try:
        if args.status and not args.run and not args.confirm_amazon_cleanup:
            print_status(conn)
            return 0

        cfg = load_config(args.config)
        r2_cfg = build_staging_r2_config(cfg, args.bucket)
        bucket = get_r2_client(r2_cfg)

        if args.confirm_amazon_cleanup:
            confirm_amazon_cleanup(conn, bucket, date_filter=args.date, dry_run=args.dry_run)
            return 0

        if args.run:
            discover_new_r2_items(conn, bucket, prefix=args.prefix)
            if args.target in ("all", "image"):
                stage_images_to_amazon(conn, bucket, sync_dir=args.amazon_sync_dir, limit=args.limit, dry_run=args.dry_run)
            if args.target in ("all", "video"):
                upload_videos_to_youtube_ch_a(
                    conn,
                    bucket,
                    youtube_cfg=cfg["youtube"],
                    limit=args.limit,
                    dry_run=args.dry_run,
                    interactive=args.interactive,
                )
                cleanup_synced_videos_from_r2(
                    conn,
                    bucket,
                    mirror_db_path=args.mirror_db,
                    allow_single_channel_delete=args.allow_single_channel_delete,
                    dry_run=args.dry_run,
                )
            print_status(conn)
            return 0

        parser.print_help()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
