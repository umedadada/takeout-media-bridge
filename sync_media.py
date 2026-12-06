#!/usr/bin/env python3
"""Sync media from R2 organized folders to YouTube and Amazon Photos.

Usage:
  # Check current sync status and credentials
  python sync_media.py --status

  # Stage images to Amazon Photos desktop sync folder
  python sync_media.py --target amazon --sync-dir "~/Pictures/Amazon Photos" --limit 100
  python sync_media.py --target amazon --year 2024

  # Upload videos to YouTube
  python sync_media.py --target youtube --limit 5 --privacy private
  python sync_media.py --target youtube --dry-run
"""

import argparse
import json
import logging
import os
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from tqdm import tqdm

from amazon_photos import upload_to_amazon_photos
from config import load_config
from viewer.db import get_db_connection
from viewer.r2_service import R2Service

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("sync_media")

HISTORY_DB_PATH = Path("data/sync_history.db")
ROLLBACK_MANIFEST_PATH = Path("rollback_manifest.json")


def load_organized_key_map() -> Dict[str, str]:
    """Load original_key -> organized_key mapping from rollback_manifest.json if present."""
    if not ROLLBACK_MANIFEST_PATH.is_file():
        return {}
    try:
        with open(ROLLBACK_MANIFEST_PATH, "r", encoding="utf-8") as f:
            manifest = json.load(f)
        return {
            item["original_key"]: item["organized_key"]
            for item in manifest.get("mappings", [])
            if item.get("original_key") and item.get("organized_key")
        }
    except Exception as e:
        logger.warning("Failed to load %s: %s", ROLLBACK_MANIFEST_PATH, e)
        return {}


def init_history_db() -> sqlite3.Connection:
    """Initialize sync history tracking database."""
    HISTORY_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(HISTORY_DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    with conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sync_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                r2_key TEXT UNIQUE NOT NULL,
                target TEXT NOT NULL,
                filename TEXT NOT NULL,
                media_type TEXT NOT NULL,
                status TEXT NOT NULL,
                external_id TEXT,
                synced_at TEXT NOT NULL,
                error_msg TEXT
            )
            """
        )
    return conn


def get_synced_keys(conn: Optional[sqlite3.Connection], target: str) -> set:
    """Return set of R2 keys that have already been successfully synced to target."""
    close_after = False
    if conn is None:
        conn = sqlite3.connect(HISTORY_DB_PATH, timeout=30.0)
        conn.row_factory = sqlite3.Row
        close_after = True

    try:
        cur = conn.cursor()
        cur.execute("SELECT r2_key FROM sync_history WHERE target = ? AND status = 'success'", (target,))
        return {row["r2_key"] for row in cur.fetchall()}
    finally:
        if close_after:
            conn.close()


def record_sync_result(
    conn: Optional[sqlite3.Connection],
    r2_key: str,
    target: str,
    filename: str,
    media_type: str,
    status: str,
    external_id: Optional[str] = None,
    error_msg: Optional[str] = None,
):
    """Record upload/sync outcome in history DB."""
    close_after = False
    if conn is None:
        conn = sqlite3.connect(HISTORY_DB_PATH, timeout=30.0)
        close_after = True

    try:
        with conn:
            conn.execute(
                """
                INSERT INTO sync_history (r2_key, target, filename, media_type, status, external_id, synced_at, error_msg)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(r2_key) DO UPDATE SET
                    target = excluded.target,
                    status = excluded.status,
                    external_id = excluded.external_id,
                    synced_at = excluded.synced_at,
                    error_msg = excluded.error_msg
                """,
                (
                    r2_key,
                    target,
                    filename,
                    media_type,
                    status,
                    external_id,
                    datetime.utcnow().isoformat(),
                    error_msg,
                ),
            )
    finally:
        if close_after:
            conn.close()


def query_candidates(
    media_type: str,
    year: Optional[int] = None,
    album: Optional[str] = None,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """Query photos DB for candidates matching filters."""
    conn = get_db_connection()
    cur = conn.cursor()
    query = "SELECT id, r2_key, filename, media_type, size_bytes, album, year, month, taken_at FROM photos WHERE media_type = ?"
    params: List[Any] = [media_type]

    if media_type == "video":
        query += " AND (filename LIKE '%.mp4' OR filename LIKE '%.mov' OR filename LIKE '%.MP4' OR filename LIKE '%.MOV' OR filename LIKE '%.m4v' OR filename LIKE '%.avi' OR filename LIKE '%.3gp' OR filename LIKE '%.mkv')"

    if year:
        query += " AND year = ?"
        params.append(year)
    if album:
        query += " AND album LIKE ?"
        params.append(f"%{album}%")

    query += " ORDER BY taken_at DESC"
    if limit:
        query += f" LIMIT {int(limit)}"

    cur.execute(query, params)
    return [dict(r) for r in cur.fetchall()]


def sync_videos_to_youtube(
    config: dict,
    limit: Optional[int] = None,
    year: Optional[int] = None,
    album: Optional[str] = None,
    privacy_status: str = "private",
    dry_run: bool = False,
):
    """Upload videos from R2 to YouTube."""
    from youtube_uploader import _get_youtube_credentials, upload_video_to_youtube

    hist_conn = init_history_db()
    synced = get_synced_keys(hist_conn, "youtube")

    candidates = query_candidates("video", year=year, album=album)
    pending = [c for c in candidates if c["r2_key"] not in synced]
    if limit:
        pending = pending[: int(limit)]

    logger.info("=== YouTube Video Sync ===")
    logger.info("Total video candidates: %d | Already synced: %d | Pending: %d", len(candidates), len(candidates) - len(pending), len(pending))

    if not pending:
        logger.info("No pending videos to upload to YouTube.")
        return

    if dry_run:
        print("\n[Dry-run YouTube Upload Preview]:")
        for item in pending[:10]:
            print(f"  • {item['filename']} ({item['size_bytes'] / (1024*1024):.1f} MB) - Year: {item.get('year')} Album: {item.get('album')}")
        print(f"\nDry-run complete. {len(pending)} videos ready for upload.")
        return

    youtube_cfg = config.get("youtube", {})
    client_secrets = youtube_cfg.get("client_secrets_file", "client_secret.json")
    if not Path(client_secrets).is_file() and not Path(youtube_cfg.get("credentials_file", "youtube_credentials.json")).is_file():
        logger.error(
            "YouTube credentials not found (%s). Please obtain OAuth 2.0 Client ID credentials from Google Cloud Console.",
            client_secrets,
        )
        sys.exit(1)

    creds = _get_youtube_credentials(youtube_cfg)
    r2 = R2Service()
    s3_client = r2.get_client()
    bucket = r2.config["bucket"]
    organized_map = load_organized_key_map()

    temp_dir = Path(tempfile.mkdtemp(prefix="yt_upload_"))
    successes = 0

    try:
        for item in tqdm(pending, desc="Uploading to YouTube", unit="video"):
            key = item["r2_key"]
            filename = item["filename"]
            local_file = temp_dir / filename

            try:
                # 1. Download single video from R2 (fallback to organized_key if original_key is 404)
                try:
                    s3_client.download_file(Bucket=bucket, Key=key, Filename=str(local_file))
                except Exception as dl_err:
                    alt_key = organized_map.get(key)
                    if alt_key and ("404" in str(dl_err) or "NoSuchKey" in str(dl_err) or "Not Found" in str(dl_err)):
                        logger.info("Original key 404 (%s); falling back to organized key: %s", key, alt_key)
                        s3_client.download_file(Bucket=bucket, Key=alt_key, Filename=str(local_file))
                    else:
                        raise

                # 2. Upload to YouTube
                title = Path(filename).stem
                desc = f"Taken on {item.get('taken_at', '')} (Album: {item.get('album', 'None')})"
                video_id = upload_video_to_youtube(
                    creds,
                    local_file,
                    title=title,
                    description=desc,
                    privacy_status=privacy_status,
                )

                record_sync_result(
                    hist_conn,
                    r2_key=key,
                    target="youtube",
                    filename=filename,
                    media_type="video",
                    status="success",
                    external_id=video_id,
                )
                successes += 1
            except Exception as e:
                err_str = str(e)
                logger.error("Failed uploading %s to YouTube: %s", filename, e)
                record_sync_result(
                    hist_conn,
                    r2_key=key,
                    target="youtube",
                    filename=filename,
                    media_type="video",
                    status="failed",
                    error_msg=err_str,
                )
                if "quotaExceeded" in err_str or "uploadLimitExceeded" in err_str:
                    logger.warning("YouTube API daily upload quota reached. Pausing uploads until quota resets tomorrow.")
                    break
            finally:
                # 3. Clean up downloaded video immediately to keep disk free
                if local_file.exists():
                    local_file.unlink(missing_ok=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    logger.info("YouTube sync finished: %d/%d successfully uploaded.", successes, len(pending))


def sync_images_to_amazon(
    config: dict,
    sync_dir: Optional[str] = None,
    limit: Optional[int] = None,
    year: Optional[int] = None,
    album: Optional[str] = None,
    dry_run: bool = False,
):
    """Sync images from R2 to Amazon Photos (staging to sync folder or HTTP API)."""
    hist_conn = init_history_db()
    synced = get_synced_keys(hist_conn, "amazon")

    candidates = query_candidates("image", year=year, album=album)
    pending = [c for c in candidates if c["r2_key"] not in synced]
    if limit:
        pending = pending[: int(limit)]

    logger.info("=== Amazon Photos Image Sync ===")
    logger.info("Total image candidates: %d | Already synced: %d | Pending: %d", len(candidates), len(candidates) - len(pending), len(pending))

    if not pending:
        logger.info("No pending images to sync to Amazon Photos.")
        return

    amazon_cfg = config.get("amazon_photos", {})
    resolved_sync_dir = sync_dir or amazon_cfg.get("sync_dir")

    if dry_run:
        print("\n[Dry-run Amazon Photos Sync Preview]:")
        print(f"  Target Sync Dir: {resolved_sync_dir or 'API Endpoint'}")
        for item in pending[:10]:
            print(f"  • {item['filename']} ({item['size_bytes'] / 1024:.1f} KB) - Year: {item.get('year')} Album: {item.get('album')}")
        print(f"\nDry-run complete. {len(pending)} images ready for staging/upload.")
        return

    r2 = R2Service()
    s3_client = r2.get_client()
    bucket = r2.config["bucket"]

    if resolved_sync_dir:
        # Mode 1: Stage to Amazon Photos desktop sync directory
        dest_folder = Path(resolved_sync_dir).expanduser().resolve()
        dest_folder.mkdir(parents=True, exist_ok=True)
        logger.info("Staging images into Amazon Photos sync folder: %s", dest_folder)

        import concurrent.futures

        staged_count = 0

        def _stage_single(item):
            key = item["r2_key"]
            filename = item["filename"]
            dest_file = dest_folder / filename
            try:
                s3_client.download_file(Bucket=bucket, Key=key, Filename=str(dest_file))
                taken_at_str = item.get("taken_at")
                if taken_at_str:
                    try:
                        dt = datetime.fromisoformat(taken_at_str)
                        ts = dt.timestamp()
                        os.utime(dest_file, (ts, ts))
                    except Exception:
                        pass

                record_sync_result(
                    None,
                    r2_key=key,
                    target="amazon",
                    filename=filename,
                    media_type="image",
                    status="success",
                    external_id=str(dest_file),
                )
                return True
            except Exception as e:
                logger.error("Failed staging %s: %s", filename, e)
                record_sync_result(
                    None,
                    r2_key=key,
                    target="amazon",
                    filename=filename,
                    media_type="image",
                    status="failed",
                    error_msg=str(e),
                )
                return False

        with concurrent.futures.ThreadPoolExecutor(max_workers=16) as executor:
            futures = [executor.submit(_stage_single, item) for item in pending]
            with tqdm(total=len(pending), desc="Staging for Amazon Photos", unit="image") as pbar:
                for future in concurrent.futures.as_completed(futures):
                    if future.result():
                        staged_count += 1
                    pbar.update(1)

        logger.info("Successfully staged %d/%d images for Amazon Photos.", staged_count, len(pending))
    else:
        # Mode 2: HTTP API upload
        token = amazon_cfg.get("access_token", "")
        endpoint = amazon_cfg.get("upload_endpoint", "")
        if not token or token == "<AMAZON_PHOTOS_OAUTH_TOKEN>":
            logger.error("Amazon Photos sync folder or access token not configured in config.json or --sync-dir.")
            print("\n💡 Tips:")
            print("  Specify an Amazon Photos desktop sync folder: python sync_media.py --target amazon --sync-dir '~/Pictures/Amazon Photos'")
            print("  Or configure 'sync_dir' under 'amazon_photos' in config.json.")
            sys.exit(1)

        temp_dir = Path(tempfile.mkdtemp(prefix="amz_upload_"))
        successes = 0
        try:
            for item in tqdm(pending, desc="Uploading to Amazon Photos", unit="image"):
                key = item["r2_key"]
                filename = item["filename"]
                local_file = temp_dir / filename
                try:
                    s3_client.download_file(Bucket=bucket, Key=key, Filename=str(local_file))
                    upload_to_amazon_photos([local_file], token=token, endpoint=endpoint)
                    record_sync_result(
                        hist_conn,
                        r2_key=key,
                        target="amazon",
                        filename=filename,
                        media_type="image",
                        status="success",
                    )
                    successes += 1
                except Exception as e:
                    logger.error("Failed uploading %s to Amazon: %s", filename, e)
                    record_sync_result(
                        hist_conn,
                        r2_key=key,
                        target="amazon",
                        filename=filename,
                        media_type="image",
                        status="failed",
                        error_msg=str(e),
                    )
                finally:
                    if local_file.exists():
                        local_file.unlink(missing_ok=True)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)
        logger.info("Amazon Photos upload finished: %d/%d succeeded.", successes, len(pending))


def show_status(config: dict):
    """Show library and sync status report."""
    hist_conn = init_history_db()
    cur = hist_conn.cursor()

    cur.execute("SELECT target, status, count(*) FROM sync_history GROUP BY target, status")
    history_stats = cur.fetchall()

    conn = get_db_connection()
    c = conn.cursor()
    c.execute("SELECT media_type, count(*), sum(size_bytes) FROM photos GROUP BY media_type")
    library_stats = c.fetchall()

    print("\n" + "=" * 60)
    print("📊 Takeout Media Bridge - Library & Sync Status")
    print("=" * 60)

    print("\n📁 R2 Library Breakdown:")
    for mtype, count, size in library_stats:
        gb = (size or 0) / (1024**3)
        jp_name = "動画 (Videos)" if mtype == "video" else "画像 (Images)"
        print(f"  • {jp_name:18s}: {count:6d} files ({gb:6.2f} GB)")

    print("\n🚀 Sync History (to YouTube / Amazon Photos):")
    if not history_stats:
        print("  (No uploads executed yet)")
    else:
        for target, status, count in history_stats:
            print(f"  • Target: {target:10s} | Status: {status:8s} | Count: {count:6d}")

    print("\n🔑 Credentials & Endpoints:")
    yt_cfg = config.get("youtube", {})
    yt_secrets = yt_cfg.get("client_secrets_file", "client_secret.json")
    yt_ok = Path(yt_secrets).is_file() or Path(yt_cfg.get("credentials_file", "youtube_credentials.json")).is_file()
    print(f"  • YouTube API Credentials : {'✅ Configured' if yt_ok else '⚠️ Not configured (' + yt_secrets + ')'}")

    amz_cfg = config.get("amazon_photos", {})
    sync_dir = amz_cfg.get("sync_dir")
    token = amz_cfg.get("access_token", "")
    amz_ok = bool(sync_dir and Path(sync_dir).expanduser().exists()) or (bool(token) and token != "<AMAZON_PHOTOS_OAUTH_TOKEN>")
    amz_status = f"✅ Desktop Sync Dir: {sync_dir}" if (sync_dir and Path(sync_dir).expanduser().exists()) else ("✅ API Token Configured" if amz_ok else "⚠️ Sync dir or Token not configured")
    print(f"  • Amazon Photos Target     : {amz_status}")
    print("=" * 60 + "\n")


def main():
    parser = argparse.ArgumentParser(description="Sync R2 organized media to YouTube and Amazon Photos")
    parser.add_argument("--status", action="store_true", help="Display current sync and credentials status")
    parser.add_argument("--target", choices=["youtube", "amazon", "all"], help="Destination target service")
    parser.add_argument("--sync-dir", type=str, default=None, help="Amazon Photos desktop sync directory")
    parser.add_argument("--year", type=int, default=None, help="Filter media by year (e.g. 2024)")
    parser.add_argument("--album", type=str, default=None, help="Filter media by album name")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of items to process")
    parser.add_argument("--privacy", choices=["private", "unlisted", "public"], default="private", help="YouTube privacy status (default: private)")
    parser.add_argument("--dry-run", action="store_true", help="Preview items without uploading")
    parser.add_argument("--config", default="config.json", help="Path to configuration file")

    args = parser.parse_args()
    config = load_config(Path(args.config))

    if args.status or not args.target:
        show_status(config)
        if not args.target:
            return

    if args.target in ("youtube", "all"):
        sync_videos_to_youtube(
            config,
            limit=args.limit,
            year=args.year,
            album=args.album,
            privacy_status=args.privacy,
            dry_run=args.dry_run,
        )

    if args.target in ("amazon", "all"):
        sync_images_to_amazon(
            config,
            sync_dir=args.sync_dir,
            limit=args.limit,
            year=args.year,
            album=args.album,
            dry_run=args.dry_run,
        )


if __name__ == "__main__":
    main()
