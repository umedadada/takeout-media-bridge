"""FastAPI Application for Google Photos-style R2 Media Viewer.

Serves the REST API, photo streaming, thumbnail generation, and static frontend.
"""

import asyncio
import json
import logging
import mimetypes
import os
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from viewer.db import (
    get_albums_summary,
    get_geo_photos,
    get_photo_by_id,
    get_r2_usage,
    get_stats,
    get_sync_state,
    get_timeline_summary,
    init_db,
    query_photos,
    set_sync_state,
    toggle_favorite,
    upsert_photo,
)
from viewer.demo_generator import generate_demo_library
from viewer.r2_service import R2Service
from viewer.scanner import scan_r2_bucket
from viewer.thumbnail import (
    create_fallback_thumbnail,
    create_image_thumbnail,
    create_video_thumbnail,
    get_cache_path,
    init_cache_dir,
)

logger = logging.getLogger("viewer.app")
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

# Ensure required directories and SQLite tables exist
init_db()
init_cache_dir()

app = FastAPI(
    title="R2 Photos",
    description="Google Photos-like media viewer backed by Cloudflare R2",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

STATIC_DIR = Path(__file__).parent / "static"
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

# Shared R2 Service instance
_r2_service = R2Service()

# Sync background task lock
_sync_lock = asyncio.Lock()


class ConfigUpdateModel(BaseModel):
    endpoint_url: str
    access_key_id: str
    secret_access_key: str
    bucket: str
    public_url: Optional[str] = ""
    prefix: Optional[str] = "takeout/"


@app.get("/", response_class=HTMLResponse)
async def serve_index():
    """Serve the single page application."""
    index_file = STATIC_DIR / "index.html"
    if not index_file.is_file():
        return HTMLResponse("<h1>index.html not found</h1>", status_code=404)
    return HTMLResponse(content=index_file.read_text(encoding="utf-8"))


@app.get("/api/status")
async def get_app_status():
    """Return R2 connectivity status, sync state, and library statistics."""
    r2_configured = _r2_service.is_configured()
    r2_connected = False
    r2_message = ""
    if r2_configured:
        r2_connected, r2_message = _r2_service.test_connection()
    else:
        r2_message = "R2 credentials are not configured or contain template values."

    stats = get_stats()
    r2_usage = get_r2_usage()
    sync_status = get_sync_state("status", "idle")
    scanned_count = int(get_sync_state("scanned_count", "0"))
    total_media = int(get_sync_state("total_media", "0"))
    last_sync = get_sync_state("last_sync_time")
    error_msg = get_sync_state("error_message")

    return {
        "r2": {
            "configured": r2_configured,
            "connected": r2_connected,
            "message": r2_message,
            "bucket": _r2_service.config.get("bucket", ""),
            "prefix": _r2_service.config.get("prefix", "takeout/"),
        },
        "r2_usage": r2_usage,
        "sync": {
            "status": sync_status,
            "scanned_count": scanned_count,
            "total_media": total_media,
            "last_sync": last_sync,
            "error_message": error_msg,
        },
        "stats": stats,
    }


@app.get("/api/r2/usage")
async def get_r2_usage_stats():
    """Return detailed Cloudflare R2 monthly free tier request usage and remaining counts."""
    return get_r2_usage()


@app.get("/api/config")
async def get_config():
    """Return R2 configuration with sensitive fields masked."""
    cfg = _r2_service.config
    key_id = cfg.get("access_key_id", "")
    masked_key_id = (key_id[:4] + "..." + key_id[-4:]) if len(key_id) > 8 else ("***" if key_id else "")
    secret = cfg.get("secret_access_key", "")
    masked_secret = "********" if secret else ""

    return {
        "endpoint_url": cfg.get("endpoint_url", ""),
        "access_key_id": masked_key_id,
        "secret_access_key": masked_secret,
        "bucket": cfg.get("bucket", ""),
        "public_url": cfg.get("public_url", ""),
        "prefix": cfg.get("prefix", "takeout/"),
        "is_configured": _r2_service.is_configured(),
    }


@app.post("/api/config")
async def update_config(payload: ConfigUpdateModel):
    """Update R2 configuration and persist to config.json."""
    config_path = Path("config.json")
    existing_config = {}
    if config_path.is_file():
        try:
            with config_path.open() as f:
                existing_config = json.load(f)
        except Exception:
            pass

    existing_config["r2"] = {
        "endpoint_url": payload.endpoint_url.strip(),
        "access_key_id": payload.access_key_id.strip(),
        "secret_access_key": payload.secret_access_key.strip(),
        "bucket": payload.bucket.strip(),
        "public_url": payload.public_url.strip() if payload.public_url else "",
        "prefix": payload.prefix.strip() if payload.prefix else "takeout/",
    }

    with config_path.open("w") as f:
        json.dump(existing_config, f, indent=2)

    global _r2_service
    _r2_service = R2Service(existing_config["r2"])
    connected, msg = _r2_service.test_connection()

    return {"success": True, "connected": connected, "message": msg}


def _run_sync_worker():
    """Worker function executed in background."""
    try:
        scan_r2_bucket(_r2_service)
        # Trigger background thumbnail prefetch for the newest photos
        _start_thumbnail_prefetch()
    except Exception as e:
        logger.error("Background sync failed: %s", e)


def _prefetch_thumbnails_worker(limit: int = 300):
    """Background worker to warm up thumbnail cache for latest media."""
    try:
        items, _ = query_photos(page=1, limit=limit)
        logger.info("Warming up thumbnail cache for %d photos...", len(items))
        for p in items:
            cache_path = get_cache_path(f"photo_{p['id']}_{p['etag']}")
            if cache_path.is_file() and cache_path.stat().st_size > 0:
                continue
            if p["media_type"] == "video":
                create_video_thumbnail(p["filename"], cache_path, p.get("duration_sec"))
            elif _r2_service.is_configured():
                try:
                    raw_bytes = _r2_service.get_object_bytes(p["r2_key"])
                    if raw_bytes:
                        create_image_thumbnail(raw_bytes, cache_path, filename=p["filename"])
                except Exception:
                    pass
        logger.info("Thumbnail warmup completed.")
    except Exception as exc:
        logger.debug("Thumbnail warmup error: %s", exc)


def _start_thumbnail_prefetch():
    """Start thumbnail prefetch in a separate daemon thread."""
    import threading
    t = threading.Thread(target=_prefetch_thumbnails_worker, daemon=True)
    t.start()


@app.post("/api/sync")
async def trigger_sync(background_tasks: BackgroundTasks):
    """Trigger background synchronization of R2 media files."""
    if not _r2_service.is_configured():
        raise HTTPException(
            status_code=400,
            detail="R2 is not configured. Please configure your R2 credentials before running sync.",
        )

    current_status = get_sync_state("status", "idle")
    if current_status == "running":
        return {"status": "running", "message": "Sync is already in progress."}

    background_tasks.add_task(_run_sync_worker)
    return {"status": "started", "message": "R2 sync job started in background."}


@app.get("/api/sync/status")
async def get_sync_status():
    """Check the status of ongoing or completed R2 sync."""
    return {
        "status": get_sync_state("status", "idle"),
        "scanned_count": int(get_sync_state("scanned_count", "0")),
        "total_media": int(get_sync_state("total_media", "0")),
        "last_sync": get_sync_state("last_sync_time"),
        "error_message": get_sync_state("error_message"),
    }


def _format_date_heading(date_str: str) -> str:
    """Format YYYY-MM-DD to localized date heading like '2024年10月28日 月曜日'."""
    try:
        dt = datetime.strptime(date_str, "%Y-%m-%d")
        weekdays_ja = ["月曜日", "火曜日", "水曜日", "木曜日", "金曜日", "土曜日", "日曜日"]
        return f"{dt.year}年{dt.month}月{dt.day}日 {weekdays_ja[dt.weekday()]}"
    except Exception:
        return date_str


@app.get("/api/photos")
async def list_photos(
    page: int = Query(1, ge=1),
    limit: int = Query(80, ge=1, le=500),
    album: Optional[str] = None,
    year: Optional[int] = None,
    month: Optional[int] = None,
    date: Optional[str] = None,
    favorites_only: bool = False,
    media_type: Optional[str] = None,
    search: Optional[str] = None,
):
    """List photos with pagination, filtering, and Google Photos-style date grouping."""
    items, total = query_photos(
        page=page,
        limit=limit,
        album=album,
        year=year,
        month=month,
        date_str=date,
        favorites_only=favorites_only,
        media_type=media_type,
        search=search,
    )

    # Group photos by date_str for Google Photos grid view
    grouped: List[Dict[str, Any]] = []
    current_date = None
    current_group: Optional[Dict[str, Any]] = None

    for item in items:
        d = item["date_str"]
        if d != current_date:
            current_date = d
            current_group = {
                "date": d,
                "formatted_date": _format_date_heading(d),
                "photos": [],
            }
            grouped.append(current_group)
        if current_group:
            current_group["photos"].append(item)

    pages = (total + limit - 1) // limit if limit > 0 else 1

    return {
        "items": items,
        "grouped": grouped,
        "total": total,
        "page": page,
        "pages": pages,
        "limit": limit,
    }


@app.get("/api/photos/{photo_id}")
async def get_photo(photo_id: int):
    """Get complete metadata for a photo."""
    photo = get_photo_by_id(photo_id)
    if not photo:
        raise HTTPException(status_code=404, detail="Photo not found")

    # Parse extra_json if available
    extra = {}
    if photo.get("extra_json"):
        try:
            extra = json.loads(photo["extra_json"])
        except Exception:
            pass

    return {**photo, "extra": extra}


@app.post("/api/photos/{photo_id}/favorite")
async def set_favorite(photo_id: int):
    """Toggle favorite status of a photo."""
    new_fav = toggle_favorite(photo_id)
    if new_fav is None:
        raise HTTPException(status_code=404, detail="Photo not found")
    return {"id": photo_id, "is_favorite": new_fav}


@app.get("/api/photos/{photo_id}/thumbnail")
def get_thumbnail(photo_id: int):
    """Serve resized WebP thumbnail with disk caching and fast worker execution."""
    photo = get_photo_by_id(photo_id)
    if not photo:
        raise HTTPException(status_code=404, detail="Photo not found")

    cache_path = get_cache_path(f"photo_{photo['id']}_{photo['etag']}")

    # 1. Fast cache hit
    if cache_path.is_file() and cache_path.stat().st_size > 0:
        return FileResponse(
            str(cache_path),
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=2592000, immutable"},
        )

    # 2. For video, instantly return a stylish video thumbnail without downloading heavy video from R2
    if photo["media_type"] == "video":
        thumb_path = create_video_thumbnail(photo["filename"], cache_path, photo.get("duration_sec"))
        return FileResponse(
            str(thumb_path),
            media_type="image/webp",
            headers={"Cache-Control": "public, max-age=2592000, immutable"},
        )

    # 3. Check if local demo file exists first
    demo_file = Path("data/demo_media") / (photo.get("album") or "") / photo["filename"]
    raw_bytes = None
    if demo_file.is_file():
        raw_bytes = demo_file.read_bytes()

    # 4. Otherwise fetch image bytes from R2
    if raw_bytes is None and _r2_service.is_configured():
        raw_bytes = _r2_service.get_object_bytes(photo["r2_key"])

    if not raw_bytes:
        thumb_path = create_fallback_thumbnail(cache_path, photo["filename"])
        return FileResponse(str(thumb_path), media_type="image/webp")

    thumb_path = create_image_thumbnail(raw_bytes, cache_path, filename=photo["filename"])
    if not thumb_path or not thumb_path.is_file():
        thumb_path = create_fallback_thumbnail(cache_path, photo["filename"])

    return FileResponse(
        str(thumb_path),
        media_type="image/webp",
        headers={"Cache-Control": "public, max-age=2592000, immutable"},
    )


@app.get("/api/photos/{photo_id}/file")
def get_file(
    photo_id: int,
    request: Request,
    range: Optional[str] = Header(None),
    redirect: bool = Query(False),
):
    """Stream media file or redirect to presigned URL with HTTP Range support."""
    photo = get_photo_by_id(photo_id)
    if not photo:
        raise HTTPException(status_code=404, detail="Photo not found")

    # If demo file exists locally, serve it directly
    demo_file = Path("data/demo_media") / (photo.get("album") or "") / photo["filename"]
    if demo_file.is_file():
        return FileResponse(
            str(demo_file),
            media_type=photo.get("mime_type") or "application/octet-stream",
            filename=photo["filename"],
        )

    if not _r2_service.is_configured():
        raise HTTPException(status_code=400, detail="R2 is not configured")

    # Option to redirect directly to Presigned URL
    if redirect:
        url = _r2_service.generate_presigned_url(photo["r2_key"])
        if url:
            return RedirectResponse(url)

    # Stream from R2 with Range support
    stream_iter, headers = _r2_service.get_object_stream(photo["r2_key"], range_header=range)
    if stream_iter is None:
        raise HTTPException(status_code=404, detail="Object not found in R2")

    status_code = 206 if "Content-Range" in headers else 200
    return StreamingResponse(
        stream_iter,
        status_code=status_code,
        headers=headers,
        media_type=headers.get("Content-Type", photo.get("mime_type", "application/octet-stream")),
    )


@app.get("/api/timeline")
async def get_timeline():
    """Return year/month distribution for quick timeline navigation."""
    return get_timeline_summary()


@app.get("/api/albums")
async def get_albums():
    """Return album list with count and cover photos."""
    return get_albums_summary()


@app.get("/api/geo")
async def get_geo(limit: int = Query(500, ge=1, le=2000)):
    """Return geo-located photos for interactive map view."""
    return get_geo_photos(limit=limit)


@app.post("/api/demo/generate")
async def generate_demo():
    """Generate demo photos and albums for instant test and preview."""
    count = generate_demo_library()
    return {"success": True, "count": count, "message": f"Generated {count} sample photos."}
