"""Thumbnail generation and caching for R2 Photos Viewer.

Uses Pillow to generate optimized, resized WebP thumbnails with EXIF orientation correction.
"""

import hashlib
import io
import logging
from pathlib import Path
from typing import Optional, Tuple

from PIL import Image, ImageDraw, ImageFont, ImageOps

# Enable HEIC / HEIF support for Apple iPhone photos
try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:
    pass

logger = logging.getLogger("viewer.thumbnail")

CACHE_DIR = Path("data/cache/thumbnails")
THUMB_SIZE: Tuple[int, int] = (400, 400)
QUALITY = 78


def init_cache_dir(cache_dir: Path = CACHE_DIR) -> None:
    """Ensure the thumbnail cache directory exists."""
    cache_dir.mkdir(parents=True, exist_ok=True)


def get_cache_path(identifier: str, cache_dir: Path = CACHE_DIR) -> Path:
    """Return cache file path based on MD5 of identifier."""
    h = hashlib.md5(identifier.encode("utf-8")).hexdigest()
    # 2-level directory partitioning to avoid tens of thousands of files in one directory
    subdir = cache_dir / h[:2]
    subdir.mkdir(parents=True, exist_ok=True)
    return subdir / f"{h}.webp"


def create_fallback_thumbnail(cache_path: Path, filename: str = "") -> Path:
    """Generate and save a lightweight placeholder thumbnail for unsupported/corrupt formats."""
    try:
        img = Image.new("RGB", (320, 320), color="#2d3748")
        draw = ImageDraw.Draw(img)
        # Draw camera/image icon outline
        draw.rectangle([110, 120, 210, 200], outline="#718096", width=3)
        draw.ellipse([140, 140, 180, 180], outline="#718096", width=2)
        text = Path(filename).suffix.upper() or "IMAGE"
        draw.text((130, 215), text, fill="#a0aec0")
        img.save(str(cache_path), format="WEBP", quality=75)
        return cache_path
    except Exception:
        cache_path.write_bytes(b"")
        return cache_path


def create_image_thumbnail(
    image_bytes: bytes,
    cache_path: Path,
    filename: str = "",
    max_size: Tuple[int, int] = THUMB_SIZE,
    quality: int = QUALITY,
) -> Optional[Path]:
    """Resize image data to thumbnail, auto-orient, convert to WebP, and save to cache_path."""
    try:
        with Image.open(io.BytesIO(image_bytes)) as img:
            # Handle orientation tag
            try:
                img = ImageOps.exif_transpose(img)
            except Exception:
                pass

            # Convert RGBA / P / CMYK modes to RGB
            if img.mode in ("RGBA", "LA"):
                pass
            elif img.mode != "RGB":
                img = img.convert("RGB")

            # High-quality downsampling
            img.thumbnail(max_size, Image.Resampling.BILINEAR)
            img.save(str(cache_path), format="WEBP", quality=quality, method=2)
            return cache_path
    except Exception as e:
        logger.warning("Could not parse image bytes for %s (%s); writing fallback thumbnail", filename, e)
        return create_fallback_thumbnail(cache_path, filename)


def create_video_thumbnail(
    filename: str,
    cache_path: Path,
    duration_sec: Optional[float] = None,
    max_size: Tuple[int, int] = THUMB_SIZE,
) -> Path:
    """Create a stylized video thumbnail placeholder image."""
    try:
        w, h = max_size
        img = Image.new("RGB", (w, int(h * 0.75)), color="#1e293b")
        draw = ImageDraw.Draw(img)

        # Draw a sleek play button in center
        cx, cy = w // 2, int(h * 0.75) // 2
        r = 36
        draw.ellipse([cx - r, cy - r, cx + r, cy + r], fill="#0284c7")

        # Triangle inside play button
        tr = [
            (cx - 10, cy - 18),
            (cx - 10, cy + 18),
            (cx + 18, cy),
        ]
        draw.polygon(tr, fill="#ffffff")

        # Draw filename and duration at bottom
        text = filename[:30]
        if duration_sec:
            m = int(duration_sec // 60)
            s = int(duration_sec % 60)
            text += f" ({m}:{s:02d})"
        draw.text((16, int(h * 0.75) - 28), text, fill="#94a3b8")

        img.save(str(cache_path), format="WEBP", quality=85)
        return cache_path
    except Exception as e:
        logger.error("Failed to create video thumbnail: %s", e)
        # Fallback empty dummy file
        cache_path.write_bytes(b"")
        return cache_path
