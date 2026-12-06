"""Demo data generator for R2 Photos Viewer.

Generates realistic mock photo files and Takeout metadata for offline demo,
testing, and instant preview without requiring an active R2 connection.
"""

import io
import json
import logging
import math
from datetime import datetime, timedelta
from pathlib import Path
from typing import List

from PIL import Image, ImageDraw, ImageFont

from viewer.db import upsert_photo

logger = logging.getLogger("viewer.demo_generator")

DEMO_ALBUMS = [
    "Photos from 2024",
    "Tokyo Trip 2024",
    "Kyoto Autumn 2023",
    "Hokkaido Winter",
    "Family & Friends",
    "Food & Cafe",
]

SAMPLE_SCENES = [
    {"title": "Shibuya Sky Sunset", "album": "Tokyo Trip 2024", "colors": ("#ff7e5f", "#feb47b"), "lat": 35.6595, "lon": 139.7005, "camera": "Sony α7 IV", "lens": "FE 24-70mm F2.8 GM II"},
    {"title": "Fushimi Inari Torii Path", "album": "Kyoto Autumn 2023", "colors": ("#e65c00", "#f9d423"), "lat": 34.9671, "lon": 135.7727, "camera": "Canon EOS R6", "lens": "RF 24-105mm F4 L"},
    {"title": "Otaru Canal Snow Light", "album": "Hokkaido Winter", "colors": ("#2b5876", "#4e4376"), "lat": 43.1907, "lon": 140.9947, "camera": "Nikon Z6 II", "lens": "NIKKOR Z 35mm f/1.8 S"},
    {"title": "Matcha Latte & Souffle Pancake", "album": "Food & Cafe", "colors": ("#56ab2f", "#a8e063"), "lat": 35.6698, "lon": 139.7103, "camera": "iPhone 15 Pro", "lens": "Main Camera 24mm f/1.78"},
    {"title": "Mount Fuji Morning Glow", "album": "Photos from 2024", "colors": ("#2193b0", "#6dd5ed"), "lat": 35.3606, "lon": 138.7274, "camera": "Sony α7 IV", "lens": "FE 70-200mm F4 Macro G OSS II"},
    {"title": "Enoshima Beach Waves", "album": "Photos from 2024", "colors": ("#135058", "#f1f2b5"), "lat": 35.3013, "lon": 139.4811, "camera": "Fujifilm X-T5", "lens": "XF 16-80mm F4 R OIS WR"},
    {"title": "Arashiyama Bamboo Grove", "album": "Kyoto Autumn 2023", "colors": ("#134e5e", "#71b280"), "lat": 35.0170, "lon": 135.6713, "camera": "Canon EOS R6", "lens": "RF 15-35mm F2.8 L"},
    {"title": "Sapporo Beer Garden Feast", "album": "Food & Cafe", "colors": ("#f12711", "#f5af19"), "lat": 43.0713, "lon": 141.3688, "camera": "iPhone 15 Pro", "lens": "Ultra Wide 13mm f/2.2"},
    {"title": "Akihabara Neon Night Walk", "album": "Tokyo Trip 2024", "colors": ("#8a2387", "#e94057"), "lat": 35.6983, "lon": 139.7731, "camera": "Sony α7 IV", "lens": "FE 35mm F1.4 GM"},
    {"title": "Weekend Family Barbecue", "album": "Family & Friends", "colors": ("#ff4b1f", "#ff9068"), "lat": 35.6200, "lon": 139.6300, "camera": "iPhone 15 Pro", "lens": "Telephoto 77mm f/2.8"},
    {"title": "Kinkaku-ji Reflection", "album": "Kyoto Autumn 2023", "colors": ("#f7971e", "#ffd200"), "lat": 35.0394, "lon": 135.7292, "camera": "Canon EOS R6", "lens": "RF 24-105mm F4 L"},
    {"title": "Furano Lavender Fields", "album": "Hokkaido Winter", "colors": ("#654ea3", "#eaafc8"), "lat": 43.3420, "lon": 142.3832, "camera": "Fujifilm X-T5", "lens": "XF 23mm F1.4 R LM WR"},
    {"title": "Tokyo Tower Spring Sakura", "album": "Photos from 2024", "colors": ("#f857a6", "#ff5858"), "lat": 35.6586, "lon": 139.7454, "camera": "Sony α7 IV", "lens": "FE 50mm F1.2 GM"},
    {"title": "Handmade Artisan Sourdough", "album": "Food & Cafe", "colors": ("#ba8b02", "#181818"), "lat": 35.6421, "lon": 139.6980, "camera": "iPhone 15 Pro", "lens": "Main Camera 24mm"},
    {"title": "Birthday Celebration Cake", "album": "Family & Friends", "colors": ("#ee9ca7", "#ffdde1"), "lat": 35.6800, "lon": 139.7600, "camera": "iPhone 15 Pro", "lens": "Main Camera 24mm"},
    {"title": "Shinjuku Gyoen Autumn Leaves", "album": "Photos from 2024", "colors": ("#cb2d3e", "#ef473a"), "lat": 35.6852, "lon": 139.7101, "camera": "Canon EOS R6", "lens": "RF 70-200mm F2.8 L"},
]


def _create_mock_image_file(title: str, colors: tuple, dest_path: Path, width: int = 1200, height: int = 800) -> None:
    """Generate a high-res gradient aesthetic image and save it."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", (width, height), color="#1e293b")
    draw = ImageDraw.Draw(img)

    # Simple linear gradient
    c1 = Image.new("RGB", (1, 1), colors[0]).getpixel((0, 0))
    c2 = Image.new("RGB", (1, 1), colors[1]).getpixel((0, 0))

    for y in range(height):
        factor = y / height
        r = int(c1[0] * (1 - factor) + c2[0] * factor)
        g = int(c1[1] * (1 - factor) + c2[1] * factor)
        b = int(c1[2] * (1 - factor) + c2[2] * factor)
        draw.line([(0, y), (width, y)], fill=(r, g, b))

    # Add stylish card / photo frame in center
    cx, cy = width // 2, height // 2
    pad = 80
    draw.rectangle([pad, pad, width - pad, height - pad], outline=(255, 255, 255, 120), width=3)

    # Draw decorative circles
    draw.ellipse([cx - 140, cy - 140, cx + 140, cy + 140], outline=(255, 255, 255, 90), width=2)
    draw.ellipse([cx - 80, cy - 80, cx + 80, cy + 80], outline=(255, 255, 255, 150), width=3)

    # Title label at bottom center
    draw.text((cx - len(title) * 6, cy + 180), title, fill=(255, 255, 255))
    img.save(str(dest_path), format="JPEG", quality=88)


def generate_demo_library(dest_dir: Path = Path("data/demo_media")) -> int:
    """Generate sample photos and insert them into the database."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    base_date = datetime(2024, 10, 28, 14, 30)

    count = 0
    for idx, scene in enumerate(SAMPLE_SCENES):
        # Stagger dates backwards across multiple days and months
        dt = base_date - timedelta(days=idx * 2, hours=idx * 3, minutes=idx * 17)
        filename = f"IMG_{dt.strftime('%Y%m%d_%H%M%S')}_{idx+1:02d}.jpg"
        r2_key = f"takeout/{scene['album']}/{filename}"
        local_path = dest_dir / scene["album"] / filename

        _create_mock_image_file(scene["title"], scene["colors"], local_path)
        size_bytes = local_path.stat().st_size

        is_video = idx == 3  # Make one item a video for demo purposes
        media_type = "video" if is_video else "image"
        mime_type = "video/mp4" if is_video else "image/jpeg"

        cam_parts = scene["camera"].split(" ", 1)
        make = cam_parts[0]
        model = cam_parts[1] if len(cam_parts) > 1 else cam_parts[0]

        record = {
            "r2_key": r2_key,
            "filename": filename,
            "media_type": media_type,
            "mime_type": mime_type,
            "size_bytes": size_bytes,
            "etag": f"demo-etag-{idx}",
            "taken_at": dt.strftime("%Y-%m-%dT%H:%M:%S"),
            "date_str": dt.strftime("%Y-%m-%d"),
            "year": dt.year,
            "month": dt.month,
            "day": dt.day,
            "width": 1200,
            "height": 800,
            "duration_sec": 42.5 if is_video else None,
            "latitude": scene["lat"],
            "longitude": scene["lon"],
            "altitude": 15.0,
            "location_name": scene["title"],
            "camera_make": make,
            "camera_model": model,
            "lens_model": scene["lens"],
            "focal_length": 35.0,
            "iso": 100,
            "f_number": 2.8,
            "exposure_time": "1/250",
            "album": scene["album"],
            "title": scene["title"],
            "description": f"Captured during {scene['album']}",
            "is_favorite": 1 if idx in (0, 2, 5, 8) else 0,
            "extra_json": json.dumps({"source": "demo_generator", "scene": scene}),
        }

        upsert_photo(record)
        count += 1

    logger.info("Generated %d demo photos in %s", count, dest_dir)
    return count
