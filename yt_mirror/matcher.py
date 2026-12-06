"""Video & playlist matching engine for N-channel YouTube mirroring."""

import hashlib
import json
import logging
from pathlib import Path
import re
import sqlite3
import unicodedata
from typing import Any, Dict, List, Optional

from .api import extract_sync_id
from .db import (
    list_registered_channels,
    record_ambiguous_match,
    upsert_channel,
    upsert_channel_video,
    upsert_playlist_master,
    upsert_playlist_video,
    upsert_video_master,
)

logger = logging.getLogger("yt_mirror.matcher")

DURATION_TOLERANCE_SEC = 2.5
VIDEO_EXT_RE = re.compile(r"\.(mp4|mov|mkv|avi|webm|m4v|3gp|wmv|flv|ts)$", re.IGNORECASE)
WHITESPACE_RE = re.compile(r"\s+")


def normalize_title(title: Optional[str], strip_ext: bool = True) -> str:
    """Normalize a video title or filename stem for reliable matching."""
    if not title:
        return ""
    s = unicodedata.normalize("NFC", title).strip()
    if strip_ext:
        s = VIDEO_EXT_RE.sub("", s)
    s = WHITESPACE_RE.sub(" ", s).strip().lower()
    return s


def normalize_playlist_key(title: Optional[str]) -> str:
    """Normalize a playlist title to use as a canonical merge key."""
    if not title:
        return "untitled"
    s = unicodedata.normalize("NFC", title).strip()
    s = WHITESPACE_RE.sub(" ", s).lower()
    return s or "untitled"


def make_sync_id(seed: str) -> str:
    """Create a deterministic 16-char hex sync ID from *seed*."""
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def load_rollback_map(manifest_path: Path = Path("rollback_manifest.json")) -> Dict[str, str]:
    """Load original_key -> organized_key map if rollback_manifest.json exists."""
    if not manifest_path.is_file():
        return {}
    try:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        return {
            m["original_key"]: m["organized_key"]
            for m in data.get("mappings", [])
            if m.get("original_key") and m.get("organized_key")
        }
    except Exception as exc:
        logger.warning("Failed to load %s: %s", manifest_path, exc)
        return {}


def load_existing_takeout_links(
    sync_history_db: Path = Path("data/sync_history.db"),
    photos_db: Path = Path("data/photos.db"),
) -> Dict[str, Dict[str, Any]]:
    """Map YouTube video_id -> R2 metadata from existing takeout-media-bridge DBs."""
    links: Dict[str, Dict[str, Any]] = {}
    if not sync_history_db.is_file():
        return links

    photo_meta: Dict[str, Dict[str, Any]] = {}
    if photos_db.is_file():
        try:
            pconn = sqlite3.connect(str(photos_db))
            pconn.row_factory = sqlite3.Row
            for r in pconn.execute(
                "SELECT r2_key, filename, size_bytes, duration_sec, album, taken_at FROM photos WHERE media_type='video'"
            ):
                photo_meta[r["r2_key"]] = dict(r)
            pconn.close()
        except Exception as exc:
            logger.warning("Could not read %s: %s", photos_db, exc)

    try:
        hconn = sqlite3.connect(str(sync_history_db))
        hconn.row_factory = sqlite3.Row
        for r in hconn.execute(
            "SELECT r2_key, filename, external_id FROM sync_history "
            "WHERE target='youtube' AND status='success' AND external_id IS NOT NULL AND external_id != ''"
        ):
            vid = r["external_id"]
            key = r["r2_key"]
            pm = photo_meta.get(key, {})
            links[vid] = {
                "r2_key": key,
                "filename": r["filename"],
                "size_bytes": pm.get("size_bytes"),
                "duration_sec": pm.get("duration_sec"),
                "album": pm.get("album"),
                "taken_at": pm.get("taken_at"),
            }
        hconn.close()
    except Exception as exc:
        logger.warning("Could not read %s: %s", sync_history_db, exc)

    return links


def load_r2_title_index(
    photos_db: Path = Path("data/photos.db"),
    asus_db: Path = Path("data/asus_migration.db"),
) -> Dict[str, List[Dict[str, Any]]]:
    """Build normalized_stem -> list of R2 video objects from known local DBs."""
    index: Dict[str, List[Dict[str, Any]]] = {}

    if photos_db.is_file():
        try:
            pconn = sqlite3.connect(str(photos_db))
            pconn.row_factory = sqlite3.Row
            for r in pconn.execute(
                "SELECT r2_key, filename, size_bytes, duration_sec FROM photos WHERE media_type='video'"
            ):
                if VIDEO_EXT_RE.search(r["filename"] or ""):
                    norm = normalize_title(r["filename"], strip_ext=True)
                    if norm:
                        index.setdefault(norm, []).append(
                            {
                                "r2_key": r["r2_key"],
                                "size_bytes": r["size_bytes"],
                                "duration_sec": r["duration_sec"],
                                "source_origin": "r2_takeout",
                            }
                        )
            pconn.close()
        except Exception as exc:
            logger.warning("Failed indexing photos_db: %s", exc)

    if asus_db.is_file():
        try:
            aconn = sqlite3.connect(str(asus_db))
            aconn.row_factory = sqlite3.Row
            for r in aconn.execute(
                "SELECT r2_key, filename, size_bytes FROM asus_files WHERE status='done'"
            ):
                if VIDEO_EXT_RE.search(r["filename"] or ""):
                    norm = normalize_title(r["filename"], strip_ext=True)
                    if norm:
                        index.setdefault(norm, []).append(
                            {
                                "r2_key": r["r2_key"],
                                "size_bytes": r["size_bytes"],
                                "duration_sec": None,
                                "source_origin": "r2_asus",
                            }
                        )
            aconn.close()
        except Exception as exc:
            logger.warning("Failed indexing asus_db: %s", exc)

    return index


def _durations_match(d1: Optional[float], d2: Optional[float]) -> bool:
    if d1 is None or d2 is None:
        return True
    return abs(float(d1) - float(d2)) <= DURATION_TOLERANCE_SEC


def reconcile_channel_scan(
    conn: sqlite3.Connection,
    channel_name: str,
    channel_info: Dict[str, Any],
    videos: List[Dict[str, Any]],
    playlists: List[Dict[str, Any]],
    sync_history_db: Path = Path("data/sync_history.db"),
    photos_db: Path = Path("data/photos.db"),
    asus_db: Path = Path("data/asus_migration.db"),
    all_channel_names: Optional[List[str]] = None,
) -> Dict[str, int]:
    """Reconcile scanned videos and playlists for any *channel_name* into yt_mirror.db."""
    if not channel_name or not re.match(r"^[A-Za-z0-9_\-]+$", channel_name):
        raise ValueError(f"Invalid channel_name: {channel_name!r}")

    upsert_channel(conn, channel_name, channel_info)

    takeout_links = load_existing_takeout_links(sync_history_db, photos_db)
    r2_title_index = load_r2_title_index(photos_db, asus_db)

    cur = conn.cursor()
    cur.execute(
        "SELECT youtube_video_id, sync_id FROM channel_videos WHERE channel_name = ? AND youtube_video_id IS NOT NULL",
        (channel_name,),
    )
    existing_yt_to_sync = {r["youtube_video_id"]: r["sync_id"] for r in cur.fetchall()}

    # Load all master videos and whether this channel already has a youtube_video_id linked
    cur.execute(
        """
        SELECT vm.sync_id, vm.canonical_title, vm.duration_sec, vm.r2_key,
               cv_self.youtube_video_id AS self_yt_id
        FROM videos_master vm
        LEFT JOIN channel_videos cv_self
            ON vm.sync_id = cv_self.sync_id AND cv_self.channel_name = ?
        """,
        (channel_name,),
    )
    master_by_norm_title: Dict[str, List[Dict[str, Any]]] = {}
    master_by_r2_key: Dict[str, str] = {}
    for r in cur.fetchall():
        d = dict(r)
        norm = normalize_title(d["canonical_title"])
        if norm:
            master_by_norm_title.setdefault(norm, []).append(d)
        if d["r2_key"]:
            master_by_r2_key[d["r2_key"]] = d["sync_id"]

    yt_id_to_sync_id: Dict[str, str] = dict(existing_yt_to_sync)
    stats = {
        "scanned_videos": len(videos),
        "matched_existing": 0,
        "new_master": 0,
        "ambiguous": 0,
        "playlists": len(playlists),
    }

    for v in videos:
        yt_id = v["video_id"]
        title = v.get("title", "")
        desc = v.get("description", "")
        dur = v.get("duration_sec")
        norm_title = normalize_title(title)

        sync_id: Optional[str] = None
        r2_key: Optional[str] = None
        size_bytes: Optional[int] = None
        source_origin: Optional[str] = channel_name

        # Priority 1: Already linked in channel_videos for this channel
        if yt_id in existing_yt_to_sync:
            sync_id = existing_yt_to_sync[yt_id]
            stats["matched_existing"] += 1

        # Priority 2: Embedded [sync-id: ...] tag in description
        if not sync_id:
            tag_id = extract_sync_id(desc)
            if tag_id:
                sync_id = tag_id
                stats["matched_existing"] += 1

        # Priority 3: Known link from takeout-media-bridge sync_history.db
        if yt_id in takeout_links:
            tl = takeout_links[yt_id]
            r2_key = tl["r2_key"]
            size_bytes = tl.get("size_bytes")
            source_origin = "r2_takeout"
            if not sync_id:
                sync_id = master_by_r2_key.get(r2_key) or make_sync_id(f"r2:{r2_key}")
                if r2_key in master_by_r2_key:
                    stats["matched_existing"] += 1
                else:
                    stats["new_master"] += 1

        # Priority 4: Title + duration composite match against master records not yet linked on this channel
        if not sync_id and norm_title and norm_title in master_by_norm_title:
            candidates = [c for c in master_by_norm_title[norm_title] if not c.get("self_yt_id")]
            exact_dur = [c for c in candidates if _durations_match(dur, c.get("duration_sec"))]
            if len(exact_dur) == 1:
                chosen = exact_dur[0]
                sync_id = chosen["sync_id"]
                chosen["self_yt_id"] = yt_id
                stats["matched_existing"] += 1
            elif len(candidates) > 0:
                cand_ids = [c["sync_id"] for c in (exact_dur or candidates)]
                reason = (
                    f"multiple duration-matching candidates ({len(exact_dur)})"
                    if len(exact_dur) > 1
                    else f"same title but duration mismatch (video={dur}s)"
                )
                record_ambiguous_match(conn, channel_name, yt_id, title, dur, cand_ids, reason)
                stats["ambiguous"] += 1

        # Fallback: Create new master sync_id
        if not sync_id:
            sync_id = make_sync_id(f"yt:{channel_name}:{yt_id}")
            stats["new_master"] += 1

        # Attach R2 original if missing and unique filename+duration match exists
        if not r2_key and norm_title and norm_title in r2_title_index:
            r2_cands = r2_title_index[norm_title]
            dur_cands = [c for c in r2_cands if _durations_match(dur, c.get("duration_sec"))]
            if len(dur_cands) == 1:
                r2_key = dur_cands[0]["r2_key"]
                size_bytes = dur_cands[0].get("size_bytes")
                source_origin = dur_cands[0].get("source_origin")

        upsert_video_master(
            conn,
            sync_id=sync_id,
            canonical_title=title,
            canonical_description=desc,
            duration_sec=dur,
            size_bytes=size_bytes,
            r2_key=r2_key,
            source_origin=source_origin,
        )
        upsert_channel_video(
            conn,
            channel_name=channel_name,
            sync_id=sync_id,
            status="synced",
            youtube_video_id=yt_id,
            title=title,
            description=desc,
            duration_sec=dur,
            privacy_status=v.get("privacy_status", "private"),
            published_at=v.get("published_at", ""),
        )
        yt_id_to_sync_id[yt_id] = sync_id

        if r2_key:
            master_by_r2_key[r2_key] = sync_id

    # Reconcile playlists into normalized N-channel tables
    for pl in playlists:
        pl_key = normalize_playlist_key(pl["title"])
        upsert_playlist_master(
            conn,
            playlist_key=pl_key,
            title=pl["title"],
            description=pl.get("description", ""),
            privacy_status=pl.get("privacy_status", "private"),
            channel_name=channel_name,
            youtube_playlist_id=pl["playlist_id"],
        )
        for item in pl.get("items", []):
            vid = item["video_id"]
            sid = yt_id_to_sync_id.get(vid)
            if not sid:
                continue
            upsert_playlist_video(
                conn,
                playlist_key=pl_key,
                sync_id=sid,
                sort_order=int(item.get("position", 0)),
                channel_name=channel_name,
                youtube_item_id=item["item_id"],
            )

    refresh_pending_statuses(conn, channel_names=all_channel_names)
    return stats


def refresh_pending_statuses(
    conn: sqlite3.Connection,
    channel_names: Optional[List[str]] = None,
) -> None:
    """Ensure every videos_master entry has a channel_videos row for every registered channel."""
    targets = sorted(set(channel_names or []) | set(list_registered_channels(conn)))
    if not targets:
        return

    cur = conn.cursor()
    cur.execute("SELECT sync_id, canonical_title, r2_key FROM videos_master")
    masters = cur.fetchall()

    for ch in targets:
        cur.execute("SELECT sync_id, status FROM channel_videos WHERE channel_name = ?", (ch,))
        existing = {r["sync_id"]: r["status"] for r in cur.fetchall()}

        for m in masters:
            sid = m["sync_id"]
            has_r2 = bool(m["r2_key"])
            desired = "pending" if has_r2 else "needs_rescue"
            cur_st = existing.get(sid)
            if cur_st is None:
                upsert_channel_video(
                    conn,
                    channel_name=ch,
                    sync_id=sid,
                    status=desired,
                    title=m["canonical_title"],
                )
            elif cur_st == "needs_rescue" and has_r2:
                upsert_channel_video(
                    conn,
                    channel_name=ch,
                    sync_id=sid,
                    status="pending",
                )
