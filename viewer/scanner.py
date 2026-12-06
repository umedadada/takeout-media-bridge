"""R2 Bucket Scanner and Metadata Extractor.

Crawls Cloudflare R2 bucket for images and videos, matches Google Takeout
JSON metadata files, extracts EXIF info, and indexes them into SQLite.
"""

import io
import json
import logging
import mimetypes
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from PIL import ExifTags, Image

from viewer.db import get_sync_state, set_sync_state, upsert_photo
from viewer.r2_service import R2Service

logger = logging.getLogger("viewer.scanner")

# Supported extensions
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".bmp", ".tiff"}
VIDEO_EXTENSIONS = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}

# Pre-map EXIF tag numbers to human-readable names
TAG_MAP = {v: k for k, v in ExifTags.TAGS.items()}
GPS_TAG_MAP = {v: k for k, v in ExifTags.GPSTAGS.items()}


def parse_date_from_path_and_name(r2_key: str, filename: str, fallback_dt: Optional[datetime] = None) -> datetime:
    """Extract shooting date from filename, directory paths, or Takeout album names with high accuracy."""
    # 1. Full timestamp in filename: YYYY-MM-DD HH.MM.SS or YYYYMMDD_HHMMSS
    m = re.search(r"(\d{4})[-_](\d{2})[-_](\d{2})[^\d]+(\d{2})[.:_-](\d{2})[.:_-](\d{2})", filename)
    if m:
        try:
            g = [int(x) for x in m.groups()]
            if 1970 <= g[0] <= 2040 and 1 <= g[1] <= 12 and 1 <= g[2] <= 31:
                return datetime(g[0], g[1], g[2], g[3], g[4], g[5])
        except Exception:
            pass

    m = re.search(r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})[-_T ](\d{2})[-_:]?(\d{2})[-_:]?(\d{2})", filename)
    if m:
        try:
            g = [int(x) for x in m.groups()]
            if 1970 <= g[0] <= 2040 and 1 <= g[1] <= 12 and 1 <= g[2] <= 31:
                return datetime(g[0], g[1], g[2], g[3], g[4], g[5])
        except Exception:
            pass

    # 2. Date in path or album (e.g., 'BAR道 2019.03.31', '20220504-結婚式', '2020.11.14-16.湖畔キャンプ')
    m = re.search(r"(\d{4})[./-](\d{2})[./-](\d{2})", r2_key)
    if m:
        try:
            g = [int(x) for x in m.groups()]
            if 1970 <= g[0] <= 2040 and 1 <= g[1] <= 12 and 1 <= g[2] <= 31:
                return datetime(g[0], g[1], g[2], 12, 0, 0)
        except Exception:
            pass

    m = re.search(r"(\d{4})(\d{2})(\d{2})[-_@]", r2_key)
    if m:
        try:
            g = [int(x) for x in m.groups()]
            if 1970 <= g[0] <= 2040 and 1 <= g[1] <= 12 and 1 <= g[2] <= 31:
                return datetime(g[0], g[1], g[2], 12, 0, 0)
        except Exception:
            pass

    # 3. Year in folder name: '2018 年の写真', '2020 年の写真', 'Photos from 2018'
    m = re.search(r"(\d{4})\s*年の写真", r2_key)
    if m:
        try:
            y = int(m.group(1))
            if 1970 <= y <= 2040:
                # If filename contains month/day (e.g. 05-12 or 0512)
                sub_m = re.search(r"[-_](\d{2})[-_]?(\d{2})", filename)
                if sub_m:
                    try:
                        mo, da = int(sub_m.group(1)), int(sub_m.group(2))
                        if 1 <= mo <= 12 and 1 <= da <= 31:
                            return datetime(y, mo, da, 12, 0, 0)
                    except ValueError:
                        pass
                return datetime(y, 6, 15, 12, 0, 0)  # Mid-year fallback so it doesn't bunch on Jan 1
        except Exception:
            pass

    m = re.search(r"Photos from (\d{4})", r2_key, re.IGNORECASE)
    if m:
        try:
            y = int(m.group(1))
            if 1970 <= y <= 2040:
                return datetime(y, 6, 15, 12, 0, 0)
        except Exception:
            pass

    # 4. Simple date in filename (YYYY-MM-DD or YYYYMMDD)
    m = re.search(r"(\d{4})[-_](\d{2})[-_](\d{2})", filename)
    if m:
        try:
            g = [int(x) for x in m.groups()]
            if 1970 <= g[0] <= 2040 and 1 <= g[1] <= 12 and 1 <= g[2] <= 31:
                return datetime(g[0], g[1], g[2], 12, 0, 0)
        except Exception:
            pass

    m = re.search(r"(\d{4})(\d{2})(\d{2})", filename)
    if m:
        try:
            g = [int(x) for x in m.groups()]
            if 1970 <= g[0] <= 2040 and 1 <= g[1] <= 12 and 1 <= g[2] <= 31:
                return datetime(g[0], g[1], g[2], 12, 0, 0)
        except Exception:
            pass

    if fallback_dt:
        return fallback_dt.replace(tzinfo=None) if hasattr(fallback_dt, "replace") else fallback_dt
    return datetime.utcnow()


def parse_date_from_filename(filename: str) -> Optional[datetime]:
    """Attempt to extract timestamp from common photo filename patterns."""
    # Pattern: 20240501_143022 or 2024-05-01_14-30-22 or Screenshot 2022-08-15 at 10.05.30
    patterns = [
        # YYYY-MM-DD at HH.MM.SS or YYYY-MM-DD HH.MM.SS
        r"(\d{4})[-_](\d{2})[-_](\d{2})[^\d]+(\d{2})[.:_-](\d{2})[.:_-](\d{2})",
        # YYYYMMDD_HHMMSS or YYYY-MM-DD_HH-MM-SS
        r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})[-_T ](\d{2})[-_:]?(\d{2})[-_:]?(\d{2})",
        # YYYY-MM-DD or YYYYMMDD
        r"(\d{4})[-_]?(\d{2})[-_]?(\d{2})",
    ]
    for p in patterns:
        m = re.search(p, filename)
        if m:
            g = m.groups()
            try:
                year, month, day = int(g[0]), int(g[1]), int(g[2])
                if 1970 <= year <= 2050 and 1 <= month <= 12 and 1 <= day <= 31:
                    hour = int(g[3]) if len(g) >= 4 else 12
                    minute = int(g[4]) if len(g) >= 5 else 0
                    sec = int(g[5]) if len(g) >= 6 else 0
                    return datetime(year, month, day, hour, minute, sec)
            except Exception:
                continue
    return None


def extract_album_name_from_key(r2_key: str, prefix: str = "takeout/") -> Optional[str]:
    """Extract a meaningful album / directory name from R2 object key."""
    rel_key = r2_key
    if prefix and rel_key.startswith(prefix):
        rel_key = rel_key[len(prefix) :]

    parts = [p for p in Path(rel_key).parent.parts if p and p != "."]
    # Filter out common root Google Takeout folders
    ignored = {"takeout", "google takeout", "google フォト", "google photos"}
    meaningful = [p for p in parts if p.lower() not in ignored]

    if meaningful:
        # The immediate folder is usually the album name (e.g. "Photos from 2023", "Tokyo Trip 2024")
        return meaningful[-1]
    return None


def _convert_gps_coordinate(coord, ref) -> Optional[float]:
    """Convert EXIF GPS coordinates (degrees, minutes, seconds) to decimal."""
    try:
        deg = float(coord[0])
        minute = float(coord[1])
        sec = float(coord[2])
        dec = deg + (minute / 60.0) + (sec / 3600.0)
        if ref in ("S", "W"):
            dec = -dec
        return dec
    except Exception:
        return None


def parse_exif(image_bytes: bytes) -> Dict[str, Any]:
    """Extract camera and date metadata from image bytes using Pillow."""
    info: Dict[str, Any] = {}
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            info["width"], info["height"] = img.size
            raw_exif = getattr(img, "_getexif", lambda: None)()
            if not raw_exif:
                return info

            for tag_id, val in raw_exif.items():
                tag_name = ExifTags.TAGS.get(tag_id, str(tag_id))
                if tag_name == "DateTimeOriginal" or (tag_name == "DateTime" and "taken_at" not in info):
                    try:
                        # Exif date format: "YYYY:MM:DD HH:MM:SS"
                        info["taken_at"] = datetime.strptime(str(val).strip(), "%Y:%m:%d %H:%M:%S")
                    except Exception:
                        pass
                elif tag_name == "Make":
                    info["camera_make"] = str(val).strip()
                elif tag_name == "Model":
                    info["camera_model"] = str(val).strip()
                elif tag_name == "LensModel":
                    info["lens_model"] = str(val).strip()
                elif tag_name == "ISOSpeedRatings":
                    info["iso"] = int(val) if isinstance(val, (int, float)) else None
                elif tag_name == "FNumber":
                    try:
                        info["f_number"] = round(float(val), 1)
                    except Exception:
                        pass
                elif tag_name == "FocalLength":
                    try:
                        info["focal_length"] = round(float(val), 1)
                    except Exception:
                        pass
                elif tag_name == "ExposureTime":
                    info["exposure_time"] = str(val)
                elif tag_name == "GPSInfo":
                    gps_info = val
                    lat = gps_info.get(2)
                    lat_ref = gps_info.get(1)
                    lon = gps_info.get(4)
                    lon_ref = gps_info.get(3)
                    alt = gps_info.get(6)
                    if lat and lat_ref and lon and lon_ref:
                        info["latitude"] = _convert_gps_coordinate(lat, lat_ref)
                        info["longitude"] = _convert_gps_coordinate(lon, lon_ref)
                    if alt:
                        try:
                            info["altitude"] = round(float(alt), 1)
                        except Exception:
                            pass
    except Exception as e:
        logger.debug("EXIF parsing error: %s", e)
    return info


def scan_r2_bucket(
    r2_service: R2Service,
    prefix: Optional[str] = None,
    max_items: Optional[int] = None,
    on_progress=None,
) -> int:
    """Scan R2 bucket using streaming pagination for fast incremental indexing."""
    logger.info("Starting R2 bucket scan (streaming mode)...")
    set_sync_state("status", "running")
    set_sync_state("scanned_count", "0")
    set_sync_state("error_message", "")

    try:
        from viewer.db import record_r2_operation, upsert_photos_batch

        client = r2_service.get_client()
        bucket = r2_service.config["bucket"]
        pref = prefix if prefix is not None else r2_service.config.get("prefix", "takeout/")

        paginator = client.get_paginator("list_objects_v2")
        page_iterator = paginator.paginate(Bucket=bucket, Prefix=pref)

        indexed_count = 0
        batch: List[Dict[str, Any]] = []

        for page in page_iterator:
            record_r2_operation("A", count=1)
            items = page.get("Contents", [])
            for obj in items:
                key = obj["Key"]
                ext = Path(key).suffix.lower()

                if ext not in IMAGE_EXTENSIONS and ext not in VIDEO_EXTENSIONS:
                    continue

                size = obj.get("Size", 0)
                etag = obj.get("ETag", "").strip('"')
                last_mod = obj.get("LastModified")

                media_type = "video" if ext in VIDEO_EXTENSIONS else "image"
                mime_type = mimetypes.guess_type(key)[0] or ("image/jpeg" if media_type == "image" else "video/mp4")
                filename = Path(key).name
                album = extract_album_name_from_key(key, prefix=pref)

                taken_at_dt = parse_date_from_path_and_name(key, filename, fallback_dt=last_mod)

                record = {
                    "r2_key": key,
                    "filename": filename,
                    "media_type": media_type,
                    "mime_type": mime_type,
                    "size_bytes": size,
                    "etag": etag,
                    "taken_at": taken_at_dt.strftime("%Y-%m-%dT%H:%M:%S"),
                    "date_str": taken_at_dt.strftime("%Y-%m-%d"),
                    "year": taken_at_dt.year,
                    "month": taken_at_dt.month,
                    "day": taken_at_dt.day,
                    "width": None,
                    "height": None,
                    "duration_sec": None,
                    "latitude": None,
                    "longitude": None,
                    "altitude": None,
                    "location_name": None,
                    "camera_make": None,
                    "camera_model": None,
                    "lens_model": None,
                    "focal_length": None,
                    "iso": None,
                    "f_number": None,
                    "exposure_time": None,
                    "album": album,
                    "title": filename,
                    "description": None,
                    "is_favorite": 0,
                    "extra_json": None,
                }
                batch.append(record)
                indexed_count += 1

                if len(batch) >= 100:
                    upsert_photos_batch(batch)
                    batch = []
                    set_sync_state("scanned_count", str(indexed_count))
                    set_sync_state("total_media", str(indexed_count))
                    if on_progress:
                        on_progress(indexed_count)

                if max_items and indexed_count >= max_items:
                    break

            if max_items and indexed_count >= max_items:
                break

        if batch:
            upsert_photos_batch(batch)
            set_sync_state("scanned_count", str(indexed_count))
            set_sync_state("total_media", str(indexed_count))

        set_sync_state("status", "completed")
        set_sync_state("last_sync_time", datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"))
        logger.info("R2 scan completed: %d items indexed", indexed_count)
        return indexed_count

    except Exception as exc:
        logger.error("R2 scan failed with error: %s", exc, exc_info=True)
        set_sync_state("status", "error")
        set_sync_state("error_message", str(exc))
        raise
