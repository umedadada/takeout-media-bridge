"""Database layer for R2 Photos Viewer.

Manages SQLite storage for indexed photos, metadata, albums, and favorites.
"""

import json
import logging
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("viewer.db")

DEFAULT_DB_PATH = Path("data/photos.db")


def get_db_connection(db_path: Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    """Open a SQLite database connection with row factory enabled."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path = DEFAULT_DB_PATH) -> None:
    """Initialize database tables and indexes."""
    with get_db_connection(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS photos (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                r2_key TEXT UNIQUE NOT NULL,
                filename TEXT NOT NULL,
                media_type TEXT NOT NULL DEFAULT 'image', -- 'image' or 'video'
                mime_type TEXT,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                etag TEXT,
                taken_at TEXT NOT NULL,                  -- ISO8601: YYYY-MM-DDTHH:MM:SS
                date_str TEXT NOT NULL,                  -- YYYY-MM-DD
                year INTEGER NOT NULL,
                month INTEGER NOT NULL,
                day INTEGER NOT NULL,
                width INTEGER,
                height INTEGER,
                duration_sec REAL,                       -- For videos
                latitude REAL,
                longitude REAL,
                altitude REAL,
                location_name TEXT,
                camera_make TEXT,
                camera_model TEXT,
                lens_model TEXT,
                focal_length REAL,
                iso INTEGER,
                f_number REAL,
                exposure_time TEXT,
                album TEXT,                              -- Folder or Takeout album name
                title TEXT,
                description TEXT,
                is_favorite INTEGER NOT NULL DEFAULT 0,
                extra_json TEXT,                         -- Raw Takeout JSON or extra metadata
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_photos_taken_at ON photos(taken_at DESC);
            CREATE INDEX IF NOT EXISTS idx_photos_date_str ON photos(date_str DESC);
            CREATE INDEX IF NOT EXISTS idx_photos_album ON photos(album);
            CREATE INDEX IF NOT EXISTS idx_photos_favorite ON photos(is_favorite);
            CREATE INDEX IF NOT EXISTS idx_photos_media_type ON photos(media_type);
            CREATE INDEX IF NOT EXISTS idx_photos_year_month ON photos(year DESC, month DESC);

            CREATE TABLE IF NOT EXISTS sync_state (
                key TEXT PRIMARY KEY,
                value TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS r2_usage_counter (
                year_month TEXT PRIMARY KEY, -- YYYY-MM
                class_a_count INTEGER NOT NULL DEFAULT 0, -- List, Put, Delete
                class_b_count INTEGER NOT NULL DEFAULT 0, -- Get, Head
                bytes_downloaded INTEGER NOT NULL DEFAULT 0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """
        )
        conn.commit()
    logger.info("Database initialized at %s", db_path)


def upsert_photo(photo_data: Dict[str, Any], db_path: Path = DEFAULT_DB_PATH) -> int:
    """Insert or update a photo record by r2_key. Returns photo id."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO photos (
                r2_key, filename, media_type, mime_type, size_bytes, etag,
                taken_at, date_str, year, month, day,
                width, height, duration_sec,
                latitude, longitude, altitude, location_name,
                camera_make, camera_model, lens_model, focal_length, iso, f_number, exposure_time,
                album, title, description, is_favorite, extra_json, updated_at
            ) VALUES (
                :r2_key, :filename, :media_type, :mime_type, :size_bytes, :etag,
                :taken_at, :date_str, :year, :month, :day,
                :width, :height, :duration_sec,
                :latitude, :longitude, :altitude, :location_name,
                :camera_make, :camera_model, :lens_model, :focal_length, :iso, :f_number, :exposure_time,
                :album, :title, :description, COALESCE(:is_favorite, 0), :extra_json, CURRENT_TIMESTAMP
            )
            ON CONFLICT(r2_key) DO UPDATE SET
                filename = excluded.filename,
                media_type = excluded.media_type,
                mime_type = excluded.mime_type,
                size_bytes = excluded.size_bytes,
                etag = excluded.etag,
                taken_at = excluded.taken_at,
                date_str = excluded.date_str,
                year = excluded.year,
                month = excluded.month,
                day = excluded.day,
                width = COALESCE(excluded.width, photos.width),
                height = COALESCE(excluded.height, photos.height),
                duration_sec = COALESCE(excluded.duration_sec, photos.duration_sec),
                latitude = COALESCE(excluded.latitude, photos.latitude),
                longitude = COALESCE(excluded.longitude, photos.longitude),
                altitude = COALESCE(excluded.altitude, photos.altitude),
                camera_make = COALESCE(excluded.camera_make, photos.camera_make),
                camera_model = COALESCE(excluded.camera_model, photos.camera_model),
                album = COALESCE(excluded.album, photos.album),
                title = COALESCE(excluded.title, photos.title),
                description = COALESCE(excluded.description, photos.description),
                extra_json = COALESCE(excluded.extra_json, photos.extra_json),
                updated_at = CURRENT_TIMESTAMP
            RETURNING id;
            """,
            photo_data,
        )
        row = cur.fetchone()
        conn.commit()
        return row["id"] if row else 0


def upsert_photos_batch(photos_data: List[Dict[str, Any]], db_path: Path = DEFAULT_DB_PATH) -> int:
    """Batch insert or update photo records for high throughput."""
    if not photos_data:
        return 0
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.executemany(
            """
            INSERT INTO photos (
                r2_key, filename, media_type, mime_type, size_bytes, etag,
                taken_at, date_str, year, month, day,
                width, height, duration_sec,
                latitude, longitude, altitude, location_name,
                camera_make, camera_model, lens_model, focal_length, iso, f_number, exposure_time,
                album, title, description, is_favorite, extra_json, updated_at
            ) VALUES (
                :r2_key, :filename, :media_type, :mime_type, :size_bytes, :etag,
                :taken_at, :date_str, :year, :month, :day,
                :width, :height, :duration_sec,
                :latitude, :longitude, :altitude, :location_name,
                :camera_make, :camera_model, :lens_model, :focal_length, :iso, :f_number, :exposure_time,
                :album, :title, :description, COALESCE(:is_favorite, 0), :extra_json, CURRENT_TIMESTAMP
            )
            ON CONFLICT(r2_key) DO UPDATE SET
                filename = excluded.filename,
                media_type = excluded.media_type,
                mime_type = excluded.mime_type,
                size_bytes = excluded.size_bytes,
                etag = excluded.etag,
                taken_at = excluded.taken_at,
                date_str = excluded.date_str,
                year = excluded.year,
                month = excluded.month,
                day = excluded.day,
                album = COALESCE(excluded.album, photos.album),
                title = COALESCE(excluded.title, photos.title),
                updated_at = CURRENT_TIMESTAMP;
            """,
            photos_data,
        )
        conn.commit()
        return len(photos_data)


def get_photo_by_id(photo_id: int, db_path: Path = DEFAULT_DB_PATH) -> Optional[Dict[str, Any]]:
    """Fetch single photo by id."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM photos WHERE id = ?", (photo_id,))
        row = cur.fetchone()
        return dict(row) if row else None


def get_photo_by_r2_key(r2_key: str, db_path: Path = DEFAULT_DB_PATH) -> Optional[Dict[str, Any]]:
    """Fetch single photo by R2 key."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT * FROM photos WHERE r2_key = ?", (r2_key,))
        row = cur.fetchone()
        return dict(row) if row else None


def toggle_favorite(photo_id: int, db_path: Path = DEFAULT_DB_PATH) -> Optional[bool]:
    """Toggle is_favorite flag for a photo. Returns new status or None if not found."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            UPDATE photos
            SET is_favorite = CASE WHEN is_favorite = 1 THEN 0 ELSE 1 END,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            RETURNING is_favorite;
            """,
            (photo_id,),
        )
        row = cur.fetchone()
        conn.commit()
        return bool(row["is_favorite"]) if row else None


def query_photos(
    page: int = 1,
    limit: int = 100,
    album: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    date_str: Optional[str] = None,
    favorites_only: bool = False,
    media_type: Optional[str] = None,
    search: Optional[str] = None,
    db_path: Path = DEFAULT_DB_PATH,
) -> Tuple[List[Dict[str, Any]], int]:
    """Search and paginate photos. Returns (items, total_count)."""
    offset = max(0, (page - 1) * limit)
    conditions = []
    params: List[Any] = []

    if album:
        conditions.append("album = ?")
        params.append(album)

    if year:
        conditions.append("year = ?")
        params.append(year)

    if month:
        conditions.append("month = ?")
        params.append(month)

    if date_str:
        conditions.append("date_str = ?")
        params.append(date_str)

    if favorites_only:
        conditions.append("is_favorite = 1")

    if media_type:
        conditions.append("media_type = ?")
        params.append(media_type)

    if search:
        search_pattern = f"%{search.strip()}%"
        conditions.append(
            "(filename LIKE ? OR title LIKE ? OR description LIKE ? OR album LIKE ?)"
        )
        params.extend([search_pattern, search_pattern, search_pattern, search_pattern])

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""

    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        count_sql = f"SELECT COUNT(*) AS total FROM photos {where_clause}"
        cur.execute(count_sql, params)
        total = cur.fetchone()["total"]

        sql = f"""
            SELECT * FROM photos
            {where_clause}
            ORDER BY taken_at DESC, id DESC
            LIMIT ? OFFSET ?
        """
        cur.execute(sql, params + [limit, offset])
        items = [dict(row) for row in cur.fetchall()]

    return items, total


def get_timeline_summary(db_path: Path = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    """Return count of photos aggregated by year and month for the timeline navigator."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT year, month, COUNT(*) as count
            FROM photos
            GROUP BY year, month
            ORDER BY year DESC, month DESC
            """
        )
        rows = cur.fetchall()
        return [dict(r) for r in rows]


def get_albums_summary(db_path: Path = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    """Return list of albums with count and cover photo."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                p.album,
                COUNT(*) as count,
                MAX(p.taken_at) as latest_taken_at,
                (
                    SELECT p2.id FROM photos p2
                    WHERE p2.album = p.album
                    ORDER BY p2.taken_at DESC LIMIT 1
                ) as cover_photo_id
            FROM photos p
            WHERE p.album IS NOT NULL AND p.album != ''
            GROUP BY p.album
            ORDER BY latest_taken_at DESC
            """
        )
        rows = cur.fetchall()
        return [dict(r) for r in rows]


def get_geo_photos(limit: int = 1000, db_path: Path = DEFAULT_DB_PATH) -> List[Dict[str, Any]]:
    """Return photos that have GPS coordinates for the map view."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT id, filename, media_type, taken_at, date_str, latitude, longitude, title, album
            FROM photos
            WHERE latitude IS NOT NULL AND longitude IS NOT NULL
              AND latitude != 0 AND longitude != 0
            ORDER BY taken_at DESC
            LIMIT ?
            """,
            (limit,),
        )
        rows = cur.fetchall()
        return [dict(r) for r in rows]


def get_stats(db_path: Path = DEFAULT_DB_PATH) -> Dict[str, Any]:
    """Get overall library statistics."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT
                COUNT(*) as total_count,
                COALESCE(SUM(CASE WHEN media_type = 'image' THEN 1 ELSE 0 END), 0) as image_count,
                COALESCE(SUM(CASE WHEN media_type = 'video' THEN 1 ELSE 0 END), 0) as video_count,
                COALESCE(SUM(is_favorite), 0) as favorite_count,
                COALESCE(SUM(size_bytes), 0) as total_bytes,
                MIN(taken_at) as earliest_date,
                MAX(taken_at) as latest_date,
                COUNT(DISTINCT album) as album_count
            FROM photos
            """
        )
        row = cur.fetchone()
        return dict(row) if row else {}


def get_sync_state(key: str, default: Optional[str] = None, db_path: Path = DEFAULT_DB_PATH) -> Optional[str]:
    """Get a sync state key value."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute("SELECT value FROM sync_state WHERE key = ?", (key,))
        row = cur.fetchone()
        return row["value"] if row else default


def set_sync_state(key: str, value: str, db_path: Path = DEFAULT_DB_PATH) -> None:
    """Set a sync state key value."""
    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            """
            INSERT INTO sync_state (key, value, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = CURRENT_TIMESTAMP
            """,
            (key, value),
        )
        conn.commit()


# Cloudflare R2 Free Tier limits (monthly)
R2_FREE_TIER_CLASS_A = 1_000_000      # 1 million Class A (List, Put, Copy, etc.)
R2_FREE_TIER_CLASS_B = 10_000_000     # 10 million Class B (Get, Head, etc.)
R2_FREE_TIER_STORAGE_BYTES = 10 * 1024 * 1024 * 1024  # 10 GB


def record_r2_operation(op_class: str, count: int = 1, bytes_count: int = 0, db_path: Path = DEFAULT_DB_PATH) -> None:
    """Record R2 operations (Class A or Class B) for the current month."""
    ym = datetime.utcnow().strftime("%Y-%m")
    col = "class_a_count" if op_class.upper() == "A" else "class_b_count"

    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            f"""
            INSERT INTO r2_usage_counter (year_month, {col}, bytes_downloaded, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(year_month) DO UPDATE SET
                {col} = {col} + excluded.{col},
                bytes_downloaded = bytes_downloaded + excluded.bytes_downloaded,
                updated_at = CURRENT_TIMESTAMP;
            """,
            (ym, count, bytes_count),
        )
        conn.commit()


def get_r2_usage(year_month: Optional[str] = None, db_path: Path = DEFAULT_DB_PATH) -> Dict[str, Any]:
    """Return R2 request usage, limits, and remaining counts for the specified or current month."""
    ym = year_month or datetime.utcnow().strftime("%Y-%m")

    with get_db_connection(db_path) as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT class_a_count, class_b_count, bytes_downloaded FROM r2_usage_counter WHERE year_month = ?",
            (ym,),
        )
        row = cur.fetchone()

    class_a_used = row["class_a_count"] if row else 0
    class_b_used = row["class_b_count"] if row else 0
    bytes_downloaded = row["bytes_downloaded"] if row else 0

    class_a_remaining = max(0, R2_FREE_TIER_CLASS_A - class_a_used)
    class_b_remaining = max(0, R2_FREE_TIER_CLASS_B - class_b_used)

    class_a_percent_used = round((class_a_used / R2_FREE_TIER_CLASS_A) * 100, 3)
    class_b_percent_used = round((class_b_used / R2_FREE_TIER_CLASS_B) * 100, 3)

    return {
        "year_month": ym,
        "limits": {
            "class_a": R2_FREE_TIER_CLASS_A,
            "class_b": R2_FREE_TIER_CLASS_B,
            "storage_bytes": R2_FREE_TIER_STORAGE_BYTES,
        },
        "used": {
            "class_a": class_a_used,
            "class_b": class_b_used,
            "bytes_downloaded": bytes_downloaded,
        },
        "remaining": {
            "class_a": class_a_remaining,
            "class_b": class_b_remaining,
        },
        "percent_used": {
            "class_a": class_a_percent_used,
            "class_b": class_b_percent_used,
        },
    }
