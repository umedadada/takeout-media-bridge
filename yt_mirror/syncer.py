"""Sync, original-import, and unified ingest execution engine for N-channel YouTube mirroring."""

import hashlib
import logging
from pathlib import Path
import shutil
import sqlite3
import tempfile
import time
from typing import Any, Dict, List, Optional

import boto3
from boto3.s3.transfer import TransferConfig
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import ClientError
from google.oauth2.credentials import Credentials

from youtube_uploader import (
    _build_youtube_client,
    is_quota_or_limit_error,
    upload_video_to_youtube,
)

from .api import add_video_to_playlist, append_sync_id, create_playlist
from .db import (
    upsert_channel_video,
    upsert_playlist_master,
    upsert_playlist_video,
    upsert_video_master,
)
from .matcher import (
    VIDEO_EXT_RE,
    load_rollback_map,
    make_sync_id,
    normalize_playlist_key,
    normalize_title,
    refresh_pending_statuses,
)

logger = logging.getLogger("yt_mirror.syncer")

MIN_FREE_DISK_MARGIN_BYTES = 2 * 1024 * 1024 * 1024  # keep at least 2 GB free


def get_s3_client(r2_cfg: dict):
    session = boto3.session.Session()
    return session.client(
        service_name="s3",
        endpoint_url=r2_cfg["endpoint_url"],
        aws_access_key_id=r2_cfg["access_key_id"],
        aws_secret_access_key=r2_cfg["secret_access_key"],
        config=BotocoreConfig(
            max_pool_connections=32,
            retries={"max_attempts": 5, "mode": "standard"},
            read_timeout=300,
            connect_timeout=30,
        ),
    )


def _upload_file_to_r2_verified(s3_client, bucket: str, local_path: Path, r2_key: str) -> str:
    """Upload a local file to R2 with multipart support and size verification."""
    expected_size = local_path.stat().st_size
    try:
        head = s3_client.head_object(Bucket=bucket, Key=r2_key)
        if int(head.get("ContentLength", -1)) == expected_size:
            logger.info("Already exists on R2 with matching size: %s", r2_key)
            return head.get("ETag", "").strip('"')
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code not in ("404", "NoSuchKey", "NotFound"):
            raise

    chunk = 64 * 1024 * 1024 if expected_size >= 500 * 1024 * 1024 else 16 * 1024 * 1024
    tcfg = TransferConfig(
        multipart_threshold=chunk,
        multipart_chunksize=chunk,
        max_concurrency=4,
        use_threads=True,
    )
    s3_client.upload_file(str(local_path), bucket, r2_key, Config=tcfg)
    head = s3_client.head_object(Bucket=bucket, Key=r2_key)
    actual_size = int(head.get("ContentLength", -1))
    if actual_size != expected_size:
        raise RuntimeError(f"R2 size mismatch for {r2_key}: actual={actual_size}, expected={expected_size}")
    return head.get("ETag", "").strip('"')


def _download_from_r2_with_fallback(
    s3_client,
    bucket: str,
    r2_key: str,
    dest_path: Path,
    rollback_map: Dict[str, str],
) -> None:
    """Download *r2_key* from R2, falling back to organized_key on 404."""
    try:
        s3_client.download_file(Bucket=bucket, Key=r2_key, Filename=str(dest_path))
    except Exception as dl_err:
        alt_key = rollback_map.get(r2_key)
        if alt_key and ("404" in str(dl_err) or "NoSuchKey" in str(dl_err) or "Not Found" in str(dl_err)):
            logger.info("Original R2 key 404 (%s); falling back to %s", r2_key, alt_key)
            s3_client.download_file(Bucket=bucket, Key=alt_key, Filename=str(dest_path))
        else:
            raise


def _check_disk_space(temp_dir: Path, required_bytes: Optional[int]) -> None:
    if not required_bytes or required_bytes <= 0:
        return
    free = shutil.disk_usage(temp_dir).free
    if free < required_bytes + MIN_FREE_DISK_MARGIN_BYTES:
        raise RuntimeError(
            f"Insufficient free disk space for temporary video download: "
            f"free={free / 1024**3:.2f} GB, needed={(required_bytes + MIN_FREE_DISK_MARGIN_BYTES) / 1024**3:.2f} GB"
        )


def import_local_originals(
    conn: sqlite3.Connection,
    source_dir: Path,
    r2_cfg: dict,
    r2_prefix: str = "youtube_originals/",
    dry_run: bool = False,
) -> Dict[str, int]:
    """Phase 3: Upload recovered local original videos (e.g. Takeout) to R2 and link to yt_mirror.db."""
    source_dir = Path(source_dir).expanduser().resolve()
    if not source_dir.exists():
        raise FileNotFoundError(f"Source directory not found: {source_dir}")

    prefix = r2_prefix if not r2_prefix or r2_prefix.endswith("/") else f"{r2_prefix}/"
    video_files = sorted(
        p for p in source_dir.rglob("*")
        if p.is_file() and not p.name.startswith("._") and VIDEO_EXT_RE.search(p.name)
    )

    cur = conn.cursor()
    cur.execute("SELECT sync_id, canonical_title, r2_key FROM videos_master WHERE r2_key IS NULL OR r2_key = ''")
    unlinked_by_norm: Dict[str, List[dict]] = {}
    for r in cur.fetchall():
        norm = normalize_title(r["canonical_title"])
        if norm:
            unlinked_by_norm.setdefault(norm, []).append(dict(r))

    s3_client = None if dry_run else get_s3_client(r2_cfg)
    bucket = r2_cfg["bucket"]

    stats = {"scanned": len(video_files), "uploaded_r2": 0, "linked_existing": 0, "created_new": 0, "failed": 0}
    for vf in video_files:
        rel = vf.relative_to(source_dir).as_posix()
        r2_key = f"{prefix}{rel}"
        size_bytes = vf.stat().st_size
        norm = normalize_title(vf.name, strip_ext=True)

        cands = unlinked_by_norm.get(norm, [])
        matched_sync_id = cands[0]["sync_id"] if len(cands) == 1 else None

        if dry_run:
            logger.info(
                "[DRY-RUN] %s (%.1f MB) -> r2://%s/%s | match=%s",
                vf.name,
                size_bytes / 1024**2,
                bucket,
                r2_key,
                matched_sync_id or "NEW_MASTER",
            )
            if matched_sync_id:
                stats["linked_existing"] += 1
            else:
                stats["created_new"] += 1
            continue

        try:
            _upload_file_to_r2_verified(s3_client, bucket, vf, r2_key)
            stats["uploaded_r2"] += 1

            if matched_sync_id:
                upsert_video_master(
                    conn,
                    sync_id=matched_sync_id,
                    canonical_title=vf.stem,
                    size_bytes=size_bytes,
                    r2_key=r2_key,
                )
                unlinked_by_norm[norm] = []
                stats["linked_existing"] += 1
            else:
                new_sid = make_sync_id(f"r2:{r2_key}")
                upsert_video_master(
                    conn,
                    sync_id=new_sid,
                    canonical_title=vf.stem,
                    size_bytes=size_bytes,
                    r2_key=r2_key,
                    source_origin="r2_import",
                )
                stats["created_new"] += 1
        except Exception as exc:
            logger.error("Failed importing %s: %s", vf, exc)
            stats["failed"] += 1

    if not dry_run:
        refresh_pending_statuses(conn)

    return stats


def sync_missing_playlists(
    conn: sqlite3.Connection,
    channel_name: str,
    youtube,
    dry_run: bool = False,
) -> Dict[str, int]:
    """Create playlists that exist in peer channels but not yet in *channel_name*."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT pm.*
        FROM playlists_master pm
        LEFT JOIN channel_playlists cp
            ON pm.playlist_key = cp.playlist_key AND cp.channel_name = ?
        WHERE cp.youtube_playlist_id IS NULL
        ORDER BY pm.title ASC
        """,
        (channel_name,),
    )
    missing = [dict(r) for r in cur.fetchall()]

    stats = {"created": 0, "failed": 0, "quota_hit": 0}
    for pl in missing:
        if dry_run:
            logger.info("[DRY-RUN] Would create playlist on %s: '%s' (%s)", channel_name, pl["title"], pl["privacy_status"])
            stats["created"] += 1
            continue
        try:
            pl_id = create_playlist(
                youtube,
                title=pl["title"],
                description=pl.get("description") or "",
                privacy_status=pl.get("privacy_status") or "private",
            )
            upsert_playlist_master(
                conn,
                playlist_key=pl["playlist_key"],
                title=pl["title"],
                description=pl.get("description") or "",
                privacy_status=pl.get("privacy_status") or "private",
                channel_name=channel_name,
                youtube_playlist_id=pl_id,
            )
            stats["created"] += 1
        except Exception as exc:
            logger.error("Failed creating playlist '%s' on %s: %s", pl["title"], channel_name, exc)
            stats["failed"] += 1
            if is_quota_or_limit_error(exc):
                stats["quota_hit"] = 1
                break
    return stats


def sync_playlist_items(
    conn: sqlite3.Connection,
    channel_name: str,
    youtube,
    limit: Optional[int] = None,
    dry_run: bool = False,
) -> Dict[str, int]:
    """Non-destructively add synced videos into their mirrored playlists in sort_order."""
    cur = conn.cursor()
    sql = """
        SELECT
            m.playlist_key,
            m.sync_id,
            m.sort_order,
            pm.title AS playlist_title,
            cp.youtube_playlist_id AS target_playlist_id,
            cv.youtube_video_id AS target_video_id,
            vm.canonical_title AS video_title
        FROM playlist_video_map m
        JOIN playlists_master pm ON m.playlist_key = pm.playlist_key
        JOIN channel_playlists cp
            ON m.playlist_key = cp.playlist_key AND cp.channel_name = ?
        JOIN channel_videos cv
            ON m.sync_id = cv.sync_id AND cv.channel_name = ?
        JOIN videos_master vm ON m.sync_id = vm.sync_id
        LEFT JOIN channel_playlist_items cpi
            ON m.playlist_key = cpi.playlist_key
           AND m.sync_id = cpi.sync_id
           AND cpi.channel_name = ?
        WHERE cpi.youtube_item_id IS NULL
          AND cv.status = 'synced'
          AND cv.youtube_video_id IS NOT NULL
        ORDER BY m.playlist_key ASC, m.sort_order ASC
    """
    if limit is not None:
        sql += f" LIMIT {int(limit)}"
    cur.execute(sql, (channel_name, channel_name, channel_name))
    rows = [dict(r) for r in cur.fetchall()]

    stats = {"added": 0, "failed": 0, "quota_hit": 0}
    for r in rows:
        if dry_run:
            logger.info(
                "[DRY-RUN] Would add '%s' (%s) to playlist '%s' on %s",
                r["video_title"],
                r["target_video_id"],
                r["playlist_title"],
                channel_name,
            )
            stats["added"] += 1
            continue
        try:
            item_id = add_video_to_playlist(
                youtube,
                playlist_id=r["target_playlist_id"],
                video_id=r["target_video_id"],
            )
            upsert_playlist_video(
                conn,
                playlist_key=r["playlist_key"],
                sync_id=r["sync_id"],
                sort_order=int(r["sort_order"]),
                channel_name=channel_name,
                youtube_item_id=item_id,
            )
            stats["added"] += 1
        except Exception as exc:
            logger.error(
                "Failed adding %s to playlist '%s' on %s: %s",
                r["target_video_id"],
                r["playlist_title"],
                channel_name,
                exc,
            )
            stats["failed"] += 1
            if is_quota_or_limit_error(exc):
                stats["quota_hit"] = 1
                break
    return stats


def sync_channel_videos(
    conn: sqlite3.Connection,
    channel_name: str,
    credentials: Credentials,
    r2_cfg: dict,
    limit: int = 85,
    delay_sec: float = 15.0,
    privacy_status: str = "private",
    dry_run: bool = False,
    rollback_manifest_path: Path = Path("rollback_manifest.json"),
) -> Dict[str, int]:
    """Upload pending R2-backed videos to *channel_name* with [sync-id] metadata."""
    cur = conn.cursor()
    cur.execute(
        """
        SELECT vm.sync_id, vm.canonical_title, vm.canonical_description, vm.size_bytes, vm.r2_key
        FROM videos_master vm
        JOIN channel_videos cv ON vm.sync_id = cv.sync_id AND cv.channel_name = ?
        WHERE cv.status IN ('pending', 'failed')
          AND vm.r2_key IS NOT NULL AND vm.r2_key != ''
        ORDER BY COALESCE(vm.size_bytes, 0) ASC, vm.created_at ASC
        LIMIT ?
        """,
        (channel_name, int(limit)),
    )
    rows = [dict(r) for r in cur.fetchall()]
    stats = {"candidates": len(rows), "uploaded": 0, "failed": 0, "quota_hit": 0}
    if not rows:
        return stats

    if dry_run:
        for r in rows:
            sz_mb = (r["size_bytes"] or 0) / (1024 * 1024)
            logger.info(
                "[DRY-RUN] Would upload to %s: '%s' (%.1f MB) from %s",
                channel_name,
                r["canonical_title"],
                sz_mb,
                r["r2_key"],
            )
        stats["uploaded"] = len(rows)
        return stats

    s3_client = get_s3_client(r2_cfg)
    bucket = r2_cfg["bucket"]
    rollback_map = load_rollback_map(rollback_manifest_path)
    temp_dir = Path(tempfile.mkdtemp(prefix=f"yt_mirror_{channel_name}_"))

    try:
        for idx, r in enumerate(rows):
            sync_id = r["sync_id"]
            r2_key = r["r2_key"]
            title = r["canonical_title"] or Path(r2_key).stem
            desc = append_sync_id(r.get("canonical_description"), sync_id)
            suffix = Path(r2_key).suffix or ".mp4"
            local_file = temp_dir / f"{sync_id}{suffix}"

            try:
                _check_disk_space(temp_dir, r.get("size_bytes"))
                _download_from_r2_with_fallback(s3_client, bucket, r2_key, local_file, rollback_map)
                video_id = upload_video_to_youtube(
                    credentials,
                    local_file,
                    title=title,
                    description=desc,
                    privacy_status=privacy_status,
                )
                upsert_channel_video(
                    conn,
                    channel_name=channel_name,
                    sync_id=sync_id,
                    status="synced",
                    youtube_video_id=video_id,
                    title=title,
                    description=desc,
                    privacy_status=privacy_status,
                    error_msg=None,
                )
                stats["uploaded"] += 1
                if delay_sec > 0 and idx < len(rows) - 1:
                    time.sleep(delay_sec)
            except Exception as exc:
                err_str = str(exc)
                logger.error("Upload failed for %s -> %s: %s", sync_id, channel_name, err_str)
                upsert_channel_video(
                    conn,
                    channel_name=channel_name,
                    sync_id=sync_id,
                    status="failed",
                    error_msg=err_str[:500],
                )
                stats["failed"] += 1
                if is_quota_or_limit_error(exc):
                    logger.warning("Quota/limit hit on %s; stopping remaining uploads.", channel_name)
                    stats["quota_hit"] = 1
                    break
            finally:
                if local_file.exists():
                    local_file.unlink(missing_ok=True)
    finally:
        shutil.rmtree(temp_dir, ignore_errors=True)

    return stats


def _compute_per_channel_limits(
    targets: List[str],
    limit_per_project: int,
    project_key_by_channel: Optional[Dict[str, str]] = None,
) -> Dict[str, int]:
    """Allocate upload budget per channel, splitting only among channels sharing a GCP project."""
    groups: Dict[str, List[str]] = {}
    for ch in targets:
        proj = (project_key_by_channel or {}).get(ch, "default")
        groups.setdefault(proj, []).append(ch)
    limits: Dict[str, int] = {}
    for proj_channels in groups.values():
        per_ch = max(1, int(limit_per_project) // len(proj_channels))
        for ch in proj_channels:
            limits[ch] = per_ch
    return limits


def sync_channels(
    conn: sqlite3.Connection,
    r2_cfg: dict,
    credentials_by_channel: Dict[str, Credentials],
    targets: Optional[List[str]] = None,
    limit: int = 85,
    delay_sec: float = 15.0,
    playlists_only: bool = False,
    privacy_status: str = "private",
    dry_run: bool = False,
    project_key_by_channel: Optional[Dict[str, str]] = None,
) -> Dict[str, Dict[str, Any]]:
    """Run Phase 4 sync (playlists -> videos -> playlist items) across N target channels."""
    selected = targets or sorted(credentials_by_channel.keys())
    refresh_pending_statuses(conn, channel_names=selected)
    per_ch_limits = _compute_per_channel_limits(selected, limit, project_key_by_channel)

    results: Dict[str, Dict[str, Any]] = {}
    for ch in selected:
        creds = credentials_by_channel.get(ch)
        if creds is None:
            logger.warning("Skipping %s: credentials not configured.", ch)
            continue

        youtube = None if dry_run else _build_youtube_client(creds)
        pl_res = sync_missing_playlists(conn, ch, youtube, dry_run=dry_run)

        if playlists_only or pl_res.get("quota_hit"):
            vid_res = {"candidates": 0, "uploaded": 0, "failed": 0, "quota_hit": pl_res.get("quota_hit", 0)}
        else:
            vid_res = sync_channel_videos(
                conn,
                channel_name=ch,
                credentials=creds,
                r2_cfg=r2_cfg,
                limit=per_ch_limits.get(ch, limit),
                delay_sec=delay_sec,
                privacy_status=privacy_status,
                dry_run=dry_run,
            )

        if vid_res.get("quota_hit"):
            item_res = {"added": 0, "failed": 0, "quota_hit": 1}
        else:
            item_res = sync_playlist_items(conn, ch, youtube, dry_run=dry_run)

        results[ch] = {
            "playlists_created": pl_res,
            "videos": vid_res,
            "playlist_items": item_res,
        }

    return results


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(8 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def ingest_new_videos(
    conn: sqlite3.Connection,
    input_path: Path,
    r2_cfg: dict,
    credentials_by_channel: Dict[str, Credentials],
    r2_prefix: str = "youtube_ingest/",
    playlist_title: Optional[str] = None,
    privacy_status: str = "private",
    dry_run: bool = False,
    project_key_by_channel: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Phase 5: Store new video(s) in R2 master and publish simultaneously to all configured channels."""
    input_path = Path(input_path).expanduser().resolve()
    if input_path.is_file():
        files = [input_path]
        base_dir = input_path.parent
    elif input_path.is_dir():
        files = sorted(
            p for p in input_path.rglob("*")
            if p.is_file() and not p.name.startswith("._") and VIDEO_EXT_RE.search(p.name)
        )
        base_dir = input_path
    else:
        raise FileNotFoundError(f"Input path not found: {input_path}")

    prefix = r2_prefix if not r2_prefix or r2_prefix.endswith("/") else f"{r2_prefix}/"
    s3_client = None if dry_run else get_s3_client(r2_cfg)
    bucket = r2_cfg["bucket"]

    pl_key: Optional[str] = None
    if playlist_title:
        pl_key = normalize_playlist_key(playlist_title)
        if not dry_run:
            upsert_playlist_master(conn, pl_key, title=playlist_title, privacy_status=privacy_status)

    ingested = 0
    for idx, vf in enumerate(files):
        rel = vf.relative_to(base_dir).as_posix()
        r2_key = f"{prefix}{rel}"
        size_bytes = vf.stat().st_size
        file_hash = _sha256_file(vf)
        sync_id = file_hash[:16]
        title = vf.stem

        if dry_run:
            logger.info("[DRY-RUN] Ingest %s (sync_id=%s) -> r2://%s/%s & %s", vf.name, sync_id, bucket, r2_key, sorted(credentials_by_channel.keys()))
            ingested += 1
            continue

        _upload_file_to_r2_verified(s3_client, bucket, vf, r2_key)
        upsert_video_master(
            conn,
            sync_id=sync_id,
            canonical_title=title,
            canonical_description=f"Ingested via youtube_mirror ({vf.name})",
            size_bytes=size_bytes,
            r2_key=r2_key,
            source_origin="ingest",
        )
        if pl_key:
            upsert_playlist_video(conn, pl_key, sync_id, sort_order=idx)
        ingested += 1

    sync_res = {}
    if not dry_run and ingested > 0 and credentials_by_channel:
        targets = sorted(credentials_by_channel.keys())
        sync_res = sync_channels(
            conn=conn,
            r2_cfg=r2_cfg,
            credentials_by_channel=credentials_by_channel,
            targets=targets,
            limit=max(len(files) * len(targets), 20),
            delay_sec=5.0,
            privacy_status=privacy_status,
            dry_run=False,
            project_key_by_channel=project_key_by_channel,
        )

    return {"ingested_to_r2": ingested, "sync_results": sync_res}
