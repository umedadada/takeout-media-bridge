"""Unit and integration tests for R2 Photos Web Viewer."""

import json
from datetime import datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from viewer.app import app
from viewer.db import (
    get_albums_summary,
    get_geo_photos,
    get_photo_by_id,
    get_stats,
    get_timeline_summary,
    init_db,
    query_photos,
    toggle_favorite,
    upsert_photo,
)
from viewer.demo_generator import generate_demo_library
from viewer.scanner import extract_album_name_from_key, parse_date_from_filename, parse_exif
from viewer.thumbnail import create_image_thumbnail, get_cache_path


@pytest.fixture
def test_db_path(tmp_path):
    """Provide a fresh SQLite database path for testing."""
    db_file = tmp_path / "test_photos.db"
    init_db(db_file)
    return db_file


def test_db_upsert_and_query(test_db_path):
    """Test inserting and retrieving photo records."""
    photo_data = {
        "r2_key": "takeout/Trip/IMG_001.jpg",
        "filename": "IMG_001.jpg",
        "media_type": "image",
        "mime_type": "image/jpeg",
        "size_bytes": 1024 * 500,
        "etag": "etag123",
        "taken_at": "2024-05-12T14:30:00",
        "date_str": "2024-05-12",
        "year": 2024,
        "month": 5,
        "day": 12,
        "width": 1920,
        "height": 1080,
        "duration_sec": None,
        "latitude": 35.6895,
        "longitude": 139.6917,
        "altitude": 10.0,
        "location_name": "Tokyo",
        "camera_make": "Sony",
        "camera_model": "α7 IV",
        "lens_model": "FE 24-70mm",
        "focal_length": 35.0,
        "iso": 100,
        "f_number": 2.8,
        "exposure_time": "1/250",
        "album": "Tokyo 2024",
        "title": "Tokyo Sunset",
        "description": "Lovely evening",
        "is_favorite": 0,
        "extra_json": json.dumps({"note": "test"}),
    }

    photo_id = upsert_photo(photo_data, db_path=test_db_path)
    assert photo_id > 0

    fetched = get_photo_by_id(photo_id, db_path=test_db_path)
    assert fetched is not None
    assert fetched["filename"] == "IMG_001.jpg"
    assert fetched["album"] == "Tokyo 2024"
    assert fetched["is_favorite"] == 0

    # Test favorite toggle
    new_status = toggle_favorite(photo_id, db_path=test_db_path)
    assert new_status is True
    assert get_photo_by_id(photo_id, db_path=test_db_path)["is_favorite"] == 1

    # Test query
    items, total = query_photos(album="Tokyo 2024", db_path=test_db_path)
    assert total == 1
    assert len(items) == 1

    # Test stats
    stats = get_stats(db_path=test_db_path)
    assert stats["total_count"] == 1
    assert stats["favorite_count"] == 1
    assert stats["album_count"] == 1

    # Test geo photos
    geo_list = get_geo_photos(db_path=test_db_path)
    assert len(geo_list) == 1
    assert geo_list[0]["latitude"] == 35.6895

    # Test timeline summary
    timeline = get_timeline_summary(db_path=test_db_path)
    assert len(timeline) == 1
    assert timeline[0]["year"] == 2024
    assert timeline[0]["month"] == 5
    assert timeline[0]["count"] == 1


def test_filename_date_parser():
    """Verify regex date extraction from various photo naming formats."""
    dt1 = parse_date_from_filename("IMG_20240501_143022.jpg")
    assert dt1 == datetime(2024, 5, 1, 14, 30, 22)

    dt2 = parse_date_from_filename("2023-11-20_08-15-00_HDR.png")
    assert dt2 == datetime(2023, 11, 20, 8, 15, 0)

    dt3 = parse_date_from_filename("Screenshot 2022-08-15 at 10.05.30.png")
    assert dt3 == datetime(2022, 8, 15, 10, 5, 30)

    dt4 = parse_date_from_filename("random_file_name.jpg")
    assert dt4 is None


def test_album_extraction_from_key():
    """Verify extracting Google Takeout album names from paths."""
    assert (
        extract_album_name_from_key("takeout/Takeout/Google フォト/Photos from 2023/IMG_01.jpg")
        == "Photos from 2023"
    )
    assert (
        extract_album_name_from_key("takeout/Tokyo Vacation 2024/P10001.jpg")
        == "Tokyo Vacation 2024"
    )
    assert (
        extract_album_name_from_key("takeout/Google Photos/IMG_01.jpg")
        is None
    )


def test_thumbnail_generation(tmp_path):
    """Test image thumbnail creation with Pillow."""
    from PIL import Image

    # Create dummy source image
    src_img = Image.new("RGB", (600, 400), color="blue")
    import io

    buf = io.BytesIO()
    src_img.save(buf, format="JPEG")
    src_bytes = buf.getvalue()

    cache_file = tmp_path / "thumb.webp"
    result = create_image_thumbnail(src_bytes, cache_file, max_size=(200, 200))
    assert result is not None
    assert cache_file.is_file()

    # Verify generated thumbnail dimensions
    with Image.open(cache_file) as thumb:
        assert thumb.width <= 200
        assert thumb.height <= 200


def test_demo_generator(tmp_path):
    """Verify demo library generation."""
    dest_dir = tmp_path / "demo_media"
    count = generate_demo_library(dest_dir=dest_dir)
    assert count > 0
    assert len(list(dest_dir.rglob("*.jpg"))) == count


def test_api_endpoints():
    """Test FastAPI endpoints using TestClient."""
    client = TestClient(app)

    # 1. Root HTML endpoint
    res = client.get("/")
    assert res.status_code == 200
    assert "R2 Photos" in res.text

    # 2. Status endpoint
    res = client.get("/api/status")
    assert res.status_code == 200
    data = res.json()
    assert "r2" in data
    assert "stats" in data
    assert "sync" in data

    # 3. Config endpoint
    res = client.get("/api/config")
    assert res.status_code == 200
    cfg = res.json()
    assert "bucket" in cfg

    # 4. Generate demo data
    res = client.post("/api/demo/generate")
    assert res.status_code == 200
    demo_res = res.json()
    assert demo_res["success"] is True
    assert demo_res["count"] > 0

    # 5. List photos endpoint
    res = client.get("/api/photos?limit=10")
    assert res.status_code == 200
    photos_data = res.json()
    assert photos_data["total"] > 0
    assert len(photos_data["items"]) > 0
    assert len(photos_data["grouped"]) > 0

    # Pick first photo
    first_photo = photos_data["items"][0]
    photo_id = first_photo["id"]

    # 6. Single photo metadata
    res = client.get(f"/api/photos/{photo_id}")
    assert res.status_code == 200
    assert res.json()["id"] == photo_id

    # 7. Favorite toggle
    res = client.post(f"/api/photos/{photo_id}/favorite")
    assert res.status_code == 200
    assert "is_favorite" in res.json()

    # 8. Thumbnail endpoint
    res = client.get(f"/api/photos/{photo_id}/thumbnail")
    assert res.status_code == 200
    assert res.headers["content-type"] == "image/webp"

    # 9. Full file streaming endpoint
    res = client.get(f"/api/photos/{photo_id}/file")
    assert res.status_code == 200

    # 10. Timeline summary
    res = client.get("/api/timeline")
    assert res.status_code == 200
    assert isinstance(res.json(), list)

    # 11. Albums summary
    res = client.get("/api/albums")
    assert res.status_code == 200
    assert isinstance(res.json(), list)

    # 12. Geo photos
    res = client.get("/api/geo")
    assert res.status_code == 200
    assert isinstance(res.json(), list)

    # 13. R2 Usage endpoint
    res = client.get("/api/r2/usage")
    assert res.status_code == 200
    usage_data = res.json()
    assert "limits" in usage_data
    assert "remaining" in usage_data
    assert usage_data["limits"]["class_a"] == 1_000_000
    assert usage_data["limits"]["class_b"] == 10_000_000
    assert usage_data["remaining"]["class_a"] > 0
    assert usage_data["remaining"]["class_b"] > 0
