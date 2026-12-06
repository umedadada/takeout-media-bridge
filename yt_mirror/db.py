"""SQLite ledger for N-channel YouTube mirroring (videos + playlists)."""

from datetime import datetime, timezone
from pathlib import Path
import sqlite3
from typing import Any, Dict, List, Optional

DEFAULT_DB_PATH = Path("data/yt_mirror.db")


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def init_mirror_db(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Initialize and return a SQLite connection to the YouTube mirror ledger.

    Supports any number of channels (e.g. ch_a, ch_b, ch_c, ...) and
    automatically migrates legacy 2-channel playlist columns if present.
    """
    db_path = Path(db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    with conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS channels (
                channel_name TEXT PRIMARY KEY,      -- e.g. 'ch_a', 'ch_b', 'ch_c'
                channel_id TEXT NOT NULL,
                title TEXT NOT NULL,
                custom_url TEXT,
                uploads_playlist_id TEXT,
                video_count INTEGER DEFAULT 0,
                account_label TEXT DEFAULT '',
                gcp_project_id TEXT DEFAULT '',
                last_scanned_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS videos_master (
                sync_id TEXT PRIMARY KEY,
                canonical_title TEXT NOT NULL,
                canonical_description TEXT,
                duration_sec REAL,
                size_bytes INTEGER,
                r2_key TEXT,
                source_origin TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_vm_r2_key ON videos_master(r2_key);")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS channel_videos (
                channel_name TEXT NOT NULL,
                sync_id TEXT NOT NULL,
                youtube_video_id TEXT,
                title TEXT,
                description TEXT,
                duration_sec REAL,
                privacy_status TEXT,
                published_at TEXT,
                status TEXT NOT NULL,               -- 'synced' / 'pending' / 'failed' / 'needs_rescue'
                error_msg TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (channel_name, sync_id)
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cv_yt_id ON channel_videos(channel_name, youtube_video_id);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_cv_status ON channel_videos(channel_name, status);")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS playlists_master (
                playlist_key TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                description TEXT,
                privacy_status TEXT NOT NULL DEFAULT 'private',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS channel_playlists (
                channel_name TEXT NOT NULL,
                playlist_key TEXT NOT NULL,
                youtube_playlist_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (channel_name, playlist_key)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS playlist_video_map (
                playlist_key TEXT NOT NULL,
                sync_id TEXT NOT NULL,
                sort_order INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (playlist_key, sync_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS channel_playlist_items (
                channel_name TEXT NOT NULL,
                playlist_key TEXT NOT NULL,
                sync_id TEXT NOT NULL,
                youtube_item_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (channel_name, playlist_key, sync_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ambiguous_matches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_name TEXT NOT NULL,
                youtube_video_id TEXT NOT NULL,
                title TEXT NOT NULL,
                duration_sec REAL,
                candidate_sync_ids TEXT NOT NULL,
                reason TEXT NOT NULL,
                detected_at TEXT NOT NULL,
                UNIQUE(channel_name, youtube_video_id)
            )
            """
        )

    _migrate_legacy_playlist_columns(conn)
    _migrate_channels_metadata_columns(conn)
    return conn


def _migrate_channels_metadata_columns(conn: sqlite3.Connection) -> None:
    """Add multi-account metadata columns to existing ``channels`` tables if missing."""
    cur = conn.cursor()
    cols = {r[1] for r in cur.execute("PRAGMA table_info(channels)").fetchall()}
    with conn:
        if "account_label" not in cols:
            conn.execute("ALTER TABLE channels ADD COLUMN account_label TEXT DEFAULT ''")
        if "gcp_project_id" not in cols:
            conn.execute("ALTER TABLE channels ADD COLUMN gcp_project_id TEXT DEFAULT ''")


def _migrate_legacy_playlist_columns(conn: sqlite3.Connection) -> None:
    """Migrate ch_a_playlist_id/ch_b_playlist_id columns from v1 schema into normalized tables."""
    now = utcnow_iso()
    cur = conn.cursor()
    pl_cols = {r[1] for r in cur.execute("PRAGMA table_info(playlists_master)").fetchall()}
    if "ch_a_playlist_id" in pl_cols:
        for ch, col in (("ch_a", "ch_a_playlist_id"), ("ch_b", "ch_b_playlist_id")):
            if col in pl_cols:
                rows = cur.execute(
                    f"SELECT playlist_key, {col} FROM playlists_master WHERE {col} IS NOT NULL"
                ).fetchall()
                with conn:
                    for r in rows:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO channel_playlists (channel_name, playlist_key, youtube_playlist_id, updated_at)
                            VALUES (?, ?, ?, ?)
                            """,
                            (ch, r[0], r[1], now),
                        )

    pvm_cols = {r[1] for r in cur.execute("PRAGMA table_info(playlist_video_map)").fetchall()}
    if "ch_a_item_id" in pvm_cols:
        for ch, col in (("ch_a", "ch_a_item_id"), ("ch_b", "ch_b_item_id")):
            if col in pvm_cols:
                rows = cur.execute(
                    f"SELECT playlist_key, sync_id, {col} FROM playlist_video_map WHERE {col} IS NOT NULL"
                ).fetchall()
                with conn:
                    for r in rows:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO channel_playlist_items (channel_name, playlist_key, sync_id, youtube_item_id, updated_at)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (ch, r[0], r[1], r[2], now),
                        )


def list_registered_channels(conn: sqlite3.Connection) -> List[str]:
    """Return sorted list of channel names present in the ledger."""
    cur = conn.cursor()
    names = {r[0] for r in cur.execute("SELECT channel_name FROM channels").fetchall()}
    names.update(r[0] for r in cur.execute("SELECT DISTINCT channel_name FROM channel_videos").fetchall())
    return sorted(names)


def upsert_channel(
    conn: sqlite3.Connection,
    channel_name: str,
    info: Dict[str, Any],
    account_label: Optional[str] = None,
    gcp_project_id: Optional[str] = None,
) -> None:
    label_val = account_label if account_label is not None else str(info.get("account_label") or "")
    proj_val = gcp_project_id if gcp_project_id is not None else str(info.get("gcp_project_id") or "")
    with conn:
        conn.execute(
            """
            INSERT INTO channels (
                channel_name, channel_id, title, custom_url,
                uploads_playlist_id, video_count, account_label, gcp_project_id, last_scanned_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_name) DO UPDATE SET
                channel_id=excluded.channel_id,
                title=excluded.title,
                custom_url=excluded.custom_url,
                uploads_playlist_id=excluded.uploads_playlist_id,
                video_count=excluded.video_count,
                account_label=COALESCE(NULLIF(excluded.account_label, ''), channels.account_label),
                gcp_project_id=COALESCE(NULLIF(excluded.gcp_project_id, ''), channels.gcp_project_id),
                last_scanned_at=excluded.last_scanned_at
            """,
            (
                channel_name,
                info["channel_id"],
                info.get("title", ""),
                info.get("custom_url", ""),
                info.get("uploads_playlist_id", ""),
                int(info.get("video_count", 0)),
                label_val,
                proj_val,
                utcnow_iso(),
            ),
        )


def delete_channel(conn: sqlite3.Connection, channel_name: str) -> Dict[str, int]:
    """Remove all per-channel ledger records for *channel_name* without touching master records."""
    counts: Dict[str, int] = {}
    with conn:
        for table in (
            "channel_playlist_items",
            "channel_playlists",
            "channel_videos",
            "ambiguous_matches",
            "channels",
        ):
            cur = conn.execute(f"DELETE FROM {table} WHERE channel_name = ?", (channel_name,))
            counts[table] = cur.rowcount
    return counts


def upsert_video_master(
    conn: sqlite3.Connection,
    sync_id: str,
    canonical_title: str,
    canonical_description: Optional[str] = None,
    duration_sec: Optional[float] = None,
    size_bytes: Optional[int] = None,
    r2_key: Optional[str] = None,
    source_origin: Optional[str] = None,
) -> None:
    now = utcnow_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO videos_master (
                sync_id, canonical_title, canonical_description, duration_sec,
                size_bytes, r2_key, source_origin, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(sync_id) DO UPDATE SET
                canonical_title=COALESCE(NULLIF(excluded.canonical_title, ''), videos_master.canonical_title),
                canonical_description=COALESCE(NULLIF(excluded.canonical_description, ''), videos_master.canonical_description),
                duration_sec=COALESCE(excluded.duration_sec, videos_master.duration_sec),
                size_bytes=COALESCE(excluded.size_bytes, videos_master.size_bytes),
                r2_key=COALESCE(excluded.r2_key, videos_master.r2_key),
                source_origin=COALESCE(videos_master.source_origin, excluded.source_origin),
                updated_at=excluded.updated_at
            """,
            (
                sync_id,
                canonical_title,
                canonical_description,
                duration_sec,
                size_bytes,
                r2_key,
                source_origin,
                now,
                now,
            ),
        )


def upsert_channel_video(
    conn: sqlite3.Connection,
    channel_name: str,
    sync_id: str,
    status: str,
    youtube_video_id: Optional[str] = None,
    title: Optional[str] = None,
    description: Optional[str] = None,
    duration_sec: Optional[float] = None,
    privacy_status: Optional[str] = None,
    published_at: Optional[str] = None,
    error_msg: Optional[str] = None,
) -> None:
    now = utcnow_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO channel_videos (
                channel_name, sync_id, youtube_video_id, title, description,
                duration_sec, privacy_status, published_at, status, error_msg, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(channel_name, sync_id) DO UPDATE SET
                youtube_video_id=COALESCE(excluded.youtube_video_id, channel_videos.youtube_video_id),
                title=COALESCE(excluded.title, channel_videos.title),
                description=COALESCE(excluded.description, channel_videos.description),
                duration_sec=COALESCE(excluded.duration_sec, channel_videos.duration_sec),
                privacy_status=COALESCE(excluded.privacy_status, channel_videos.privacy_status),
                published_at=COALESCE(excluded.published_at, channel_videos.published_at),
                status=excluded.status,
                error_msg=excluded.error_msg,
                updated_at=excluded.updated_at
            """,
            (
                channel_name,
                sync_id,
                youtube_video_id,
                title,
                description,
                duration_sec,
                privacy_status,
                published_at,
                status,
                error_msg,
                now,
            ),
        )


def upsert_playlist_master(
    conn: sqlite3.Connection,
    playlist_key: str,
    title: str,
    description: str = "",
    privacy_status: str = "private",
    channel_name: Optional[str] = None,
    youtube_playlist_id: Optional[str] = None,
) -> None:
    now = utcnow_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO playlists_master (
                playlist_key, title, description, privacy_status, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(playlist_key) DO UPDATE SET
                title=COALESCE(NULLIF(excluded.title, ''), playlists_master.title),
                description=COALESCE(NULLIF(excluded.description, ''), playlists_master.description),
                updated_at=excluded.updated_at
            """,
            (playlist_key, title, description, privacy_status, now),
        )
        if channel_name and youtube_playlist_id:
            conn.execute(
                """
                INSERT INTO channel_playlists (
                    channel_name, playlist_key, youtube_playlist_id, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(channel_name, playlist_key) DO UPDATE SET
                    youtube_playlist_id=excluded.youtube_playlist_id,
                    updated_at=excluded.updated_at
                """,
                (channel_name, playlist_key, youtube_playlist_id, now),
            )


def upsert_playlist_video(
    conn: sqlite3.Connection,
    playlist_key: str,
    sync_id: str,
    sort_order: int = 0,
    channel_name: Optional[str] = None,
    youtube_item_id: Optional[str] = None,
) -> None:
    now = utcnow_iso()
    with conn:
        conn.execute(
            """
            INSERT INTO playlist_video_map (
                playlist_key, sync_id, sort_order, updated_at
            ) VALUES (?, ?, ?, ?)
            ON CONFLICT(playlist_key, sync_id) DO UPDATE SET
                sort_order=MIN(playlist_video_map.sort_order, excluded.sort_order),
                updated_at=excluded.updated_at
            """,
            (playlist_key, sync_id, sort_order, now),
        )
        if channel_name and youtube_item_id:
            conn.execute(
                """
                INSERT INTO channel_playlist_items (
                    channel_name, playlist_key, sync_id, youtube_item_id, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(channel_name, playlist_key, sync_id) DO UPDATE SET
                    youtube_item_id=excluded.youtube_item_id,
                    updated_at=excluded.updated_at
                """,
                (channel_name, playlist_key, sync_id, youtube_item_id, now),
            )


def record_ambiguous_match(
    conn: sqlite3.Connection,
    channel_name: str,
    youtube_video_id: str,
    title: str,
    duration_sec: Optional[float],
    candidate_sync_ids: List[str],
    reason: str,
) -> None:
    with conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO ambiguous_matches (
                channel_name, youtube_video_id, title, duration_sec,
                candidate_sync_ids, reason, detected_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                channel_name,
                youtube_video_id,
                title,
                duration_sec,
                ",".join(candidate_sync_ids),
                reason,
                utcnow_iso(),
            ),
        )


def get_mirror_summary(conn: sqlite3.Connection, channel_names: Optional[List[str]] = None) -> Dict[str, Any]:
    """Compute a complete N-channel summary of union sync status and playlists."""
    cur = conn.cursor()

    cur.execute("SELECT * FROM channels ORDER BY channel_name")
    channels = [dict(r) for r in cur.fetchall()]
    active_names = sorted(set(channel_names or []) | set(list_registered_channels(conn)))

    cur.execute("SELECT COUNT(*) FROM videos_master")
    total_master = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM videos_master WHERE r2_key IS NOT NULL AND r2_key != ''")
    with_r2 = cur.fetchone()[0]

    # Count videos synced on ALL active channels
    if active_names:
        placeholders = ",".join("?" for _ in active_names)
        cur.execute(
            f"""
            SELECT COUNT(*) FROM (
                SELECT sync_id
                FROM channel_videos
                WHERE status = 'synced' AND channel_name IN ({placeholders})
                GROUP BY sync_id
                HAVING COUNT(DISTINCT channel_name) = ?
            )
            """,
            (*active_names, len(active_names)),
        )
        all_synced = cur.fetchone()[0]
    else:
        all_synced = 0

    cur.execute("SELECT COUNT(*) FROM playlists_master")
    total_playlists = cur.fetchone()[0]

    cur.execute("SELECT COUNT(*) FROM playlist_video_map")
    total_entries = cur.fetchone()[0]

    if active_names:
        placeholders = ",".join("?" for _ in active_names)
        cur.execute(
            f"""
            SELECT COUNT(*) FROM (
                SELECT playlist_key
                FROM channel_playlists
                WHERE channel_name IN ({placeholders})
                GROUP BY playlist_key
                HAVING COUNT(DISTINCT channel_name) = ?
            )
            """,
            (*active_names, len(active_names)),
        )
        all_playlists = cur.fetchone()[0]
    else:
        all_playlists = 0

    per_channel: Dict[str, Dict[str, int]] = {}
    for ch in active_names:
        cur.execute(
            """
            SELECT
                SUM(CASE WHEN cv.status = 'synced' THEN 1 ELSE 0 END) AS synced,
                SUM(CASE WHEN (cv.status IS NULL OR cv.status != 'synced') AND vm.r2_key IS NOT NULL AND vm.r2_key != '' THEN 1 ELSE 0 END) AS ready,
                SUM(CASE WHEN (cv.status IS NULL OR cv.status != 'synced') AND (vm.r2_key IS NULL OR vm.r2_key = '') THEN 1 ELSE 0 END) AS needs_rescue,
                SUM(CASE WHEN cv.status = 'failed' THEN 1 ELSE 0 END) AS failed
            FROM videos_master vm
            LEFT JOIN channel_videos cv ON vm.sync_id = cv.sync_id AND cv.channel_name = ?
            """,
            (ch,),
        )
        r = cur.fetchone()
        synced_c = (r["synced"] or 0) if r else 0
        ready_c = (r["ready"] or 0) if r else 0
        rescue_c = (r["needs_rescue"] or 0) if r else 0
        failed_c = (r["failed"] or 0) if r else 0

        cur.execute("SELECT COUNT(*) FROM channel_playlists WHERE channel_name = ?", (ch,))
        has_pl = cur.fetchone()[0]

        cur.execute("SELECT COUNT(*) FROM channel_playlist_items WHERE channel_name = ?", (ch,))
        has_items = cur.fetchone()[0]

        per_channel[ch] = {
            "synced": synced_c,
            "ready": ready_c,
            "needs_rescue": rescue_c,
            "failed": failed_c,
            "playlists_present": has_pl,
            "playlists_missing": max(0, total_playlists - has_pl),
            "playlist_items_present": has_items,
            "playlist_items_missing": max(0, total_entries - has_items),
        }

    cur.execute("SELECT COUNT(*) FROM ambiguous_matches")
    ambiguous_count = cur.fetchone()[0]

    return {
        "channels": channels,
        "channel_names": active_names,
        "total_master": total_master,
        "all_synced": all_synced,
        "with_r2_original": with_r2,
        "without_r2_original": total_master - with_r2,
        "per_channel": per_channel,
        "playlists": {
            "total_playlists": total_playlists,
            "all_playlists": all_playlists,
            "total_entries": total_entries,
        },
        "ambiguous_count": ambiguous_count,
    }
