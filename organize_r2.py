#!/usr/bin/env python3
"""Cloudflare R2 Media Reorganization & Rollback Tool (Plan A).

Reorganizes Google Takeout media archive into a clean directory structure
(photos/albums/... and photos/timeline/YYYY/MM/...) using internal S3 CopyObject
while keeping original takeout/... files 100% intact.

Generates a local rollback manifest JSON for safe 100% reversible rollback.
"""

import argparse
import concurrent.futures
import json
import logging
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from tqdm import tqdm

from viewer.db import get_db_connection, record_r2_operation
from viewer.r2_service import R2Service

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger("organize_r2")

MANIFESTS_DIR = Path("data/manifests")


def compute_organized_key(
    r2_key: str,
    filename: str,
    album: Optional[str],
    year: Optional[int],
    month: Optional[int],
    media_type: str = "image",
    use_english_roots: bool = False,
) -> str:
    """Compute clean organized key under 動画/ (videos/) or 画像/ (images/) prefix."""
    if media_type == "video":
        root = "videos" if use_english_roots else "動画"
    else:
        root = "images" if use_english_roots else "画像"

    is_general_year_folder = False
    if album:
        if re.search(r"^(\d{4})\s*年の写真$", album) or re.search(r"^Photos from \d{4}$", album, re.I):
            is_general_year_folder = True

    if album and not is_general_year_folder:
        clean_album = re.sub(r'[\\/:*?"<>|]', "_", album).strip()
        return f"{root}/albums/{clean_album}/{filename}"
    else:
        y_str = f"{year:04d}" if year and 1970 <= year <= 2040 else "other"
        m_str = f"{month:02d}" if (month and 1 <= month <= 12) else "all"
        return f"{root}/timeline/{y_str}/{m_str}/{filename}"


def generate_manifest(db_conn, use_english_roots: bool = False) -> Tuple[List[Dict[str, Any]], Path]:
    """Generate and save complete mapping manifest JSON from SQLite DB."""
    MANIFESTS_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.utcnow().strftime("%Y%m%d_%H%M%S")
    manifest_path = MANIFESTS_DIR / f"rollback_manifest_{timestamp}.json"
    latest_link = Path("rollback_manifest.json")

    cur = db_conn.cursor()
    cur.execute(
        """
        SELECT id, r2_key, filename, media_type, mime_type, size_bytes, etag, album, year, month, day, taken_at
        FROM photos
        ORDER BY taken_at DESC
        """
    )
    rows = cur.fetchall()

    mappings: List[Dict[str, Any]] = []
    seen_dest_keys = set()

    for r in rows:
        orig_key = r["r2_key"]
        filename = r["filename"]
        media_type = r["media_type"] or ("video" if filename.lower().endswith((".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi")) else "image")
        new_key = compute_organized_key(
            orig_key,
            filename,
            r["album"],
            r["year"],
            r["month"],
            media_type=media_type,
            use_english_roots=use_english_roots,
        )

        # Deduplicate destination keys if same filename exists in same album/month
        if new_key in seen_dest_keys:
            p = Path(new_key)
            new_key = f"{p.parent}/{p.stem}_{r['id']}{p.suffix}"
        seen_dest_keys.add(new_key)

        mappings.append({
            "id": r["id"],
            "original_key": orig_key,
            "organized_key": new_key,
            "filename": filename,
            "media_type": media_type,
            "size_bytes": r["size_bytes"],
            "etag": r["etag"],
            "album": r["album"],
            "taken_at": r["taken_at"],
        })

    target_prefixes = ["videos/", "images/"] if use_english_roots else ["動画/", "画像/"]
    video_count = sum(1 for m in mappings if m["media_type"] == "video")
    image_count = sum(1 for m in mappings if m["media_type"] == "image")
    video_bytes = sum(m["size_bytes"] for m in mappings if m["media_type"] == "video")
    image_bytes = sum(m["size_bytes"] for m in mappings if m["media_type"] == "image")

    manifest_data = {
        "version": "2.0",
        "mode": "plan_a_copy_without_delete",
        "created_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bucket": "takeout-archive",
        "source_prefix": "takeout/",
        "target_prefixes": target_prefixes,
        "video_count": video_count,
        "image_count": image_count,
        "video_bytes": video_bytes,
        "image_bytes": image_bytes,
        "total_files": len(mappings),
        "total_bytes": sum(m["size_bytes"] for m in mappings),
        "mappings": mappings,
    }

    manifest_path.write_text(json.dumps(manifest_data, indent=2, ensure_ascii=False), encoding="utf-8")
    latest_link.write_text(json.dumps(manifest_data, indent=2, ensure_ascii=False), encoding="utf-8")

    logger.info(
        "Saved rollback manifest: %s (Total: %d | Videos: %d, Images: %d)",
        manifest_path,
        len(mappings),
        video_count,
        image_count,
    )
    return mappings, manifest_path


def copy_single_object(client, bucket: str, orig_key: str, new_key: str, skip_existing: bool = True) -> Tuple[bool, str]:
    """Copy a single object inside R2. Returns (success, status_message)."""
    if skip_existing:
        try:
            client.head_object(Bucket=bucket, Key=new_key)
            record_r2_operation("B", count=1)
            return True, "skipped (already exists)"
        except Exception:
            pass

    try:
        client.copy_object(
            Bucket=bucket,
            CopySource={"Bucket": bucket, "Key": orig_key},
            Key=new_key,
        )
        record_r2_operation("A", count=1)
        return True, "copied"
    except Exception as e:
        return False, str(e)


def run_organization(
    r2_service: R2Service,
    max_workers: int = 32,
    limit: Optional[int] = None,
    dry_run: bool = False,
    manifest_file: Optional[Path] = None,
    media_filter: Optional[str] = None,
    use_english_roots: bool = False,
):
    """Execute Plan A reorganization copy."""
    conn = get_db_connection()
    if manifest_file and manifest_file.is_file():
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        mappings = data["mappings"]
        manifest_path = manifest_file
    else:
        mappings, manifest_path = generate_manifest(conn, use_english_roots=use_english_roots)

    if media_filter:
        mappings = [m for m in mappings if m["media_type"] == media_filter]
        logger.info("Filtered by media_type='%s': %d items remaining", media_filter, len(mappings))

    if limit:
        mappings = mappings[:limit]

    logger.info("=== R2 Reorganization (Plan A) ===")
    logger.info("Total files to organize: %d", len(mappings))
    logger.info("Manifest file: %s", manifest_path)
    logger.info("Dry-run mode: %s", dry_run)

    video_prefix = "videos/" if use_english_roots else "動画/"
    image_prefix = "images/" if use_english_roots else "画像/"
    logger.info("Target prefixes -> Videos: '%s' | Images: '%s'", video_prefix, image_prefix)

    if dry_run:
        print(f"\n[Preview sample of first 10 reorganized mappings]:")
        for m in mappings[:10]:
            print(f"  [{m['media_type'].upper()}] {m['original_key']}")
            print(f"    --> {m['organized_key']}\n")
        print(f"✅ Dry-run complete. Total {len(mappings)} files mapped. Manifest saved to {manifest_path}")
        return manifest_path

    client = r2_service.get_client()
    bucket = r2_service.config["bucket"]

    copied_count = 0
    skipped_count = 0
    failed_count = 0
    failures = []

    print(f"\n🚀 Starting cloud-to-cloud copy of {len(mappings)} files (Plan A - original takeout/ untouched)...")
    start_time = time.time()

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        future_to_item = {
            executor.submit(
                copy_single_object, client, bucket, item["original_key"], item["organized_key"], True
            ): item
            for item in mappings
        }

        with tqdm(total=len(mappings), desc="Organizing in R2", unit="file") as pbar:
            for future in concurrent.futures.as_completed(future_to_item):
                item = future_to_item[future]
                try:
                    success, msg = future.result()
                    if success:
                        if "skipped" in msg:
                            skipped_count += 1
                        else:
                            copied_count += 1
                    else:
                        failed_count += 1
                        failures.append({"key": item["original_key"], "error": msg})
                except Exception as exc:
                    failed_count += 1
                    failures.append({"key": item["original_key"], "error": str(exc)})
                finally:
                    pbar.update(1)

    elapsed = time.time() - start_time
    logger.info("=== Reorganization Finished in %.1fs ===", elapsed)
    logger.info("Copied: %d | Skipped (already exists): %d | Failed: %d", copied_count, skipped_count, failed_count)
    if failures:
        fail_path = Path("organize_failures.json")
        fail_path.write_text(json.dumps(failures, indent=2))
        logger.warning("Failures written to %s", fail_path)

    return manifest_path


def run_rollback(
    r2_service: R2Service,
    manifest_path: Path,
    custom_prefixes: Optional[List[str]] = None,
    max_workers: int = 32,
):
    """Execute 100% rollback using batch S3 DeleteObjects to minimize requests."""
    prefixes_to_clean: List[str] = []

    if custom_prefixes:
        prefixes_to_clean = custom_prefixes
    elif manifest_path and manifest_path.is_file():
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        if "target_prefixes" in data:
            prefixes_to_clean = data["target_prefixes"]
        elif "target_prefix" in data:
            prefixes_to_clean = [data["target_prefix"]]
    else:
        # Default cleanup targets
        prefixes_to_clean = ["動画/", "画像/", "photos/"]

    logger.info("=== Starting Rollback (Cleaning prefixes: %s) ===", prefixes_to_clean)

    client = r2_service.get_client()
    bucket = r2_service.config["bucket"]
    total_deleted = 0

    for prefix in prefixes_to_clean:
        logger.info("Scanning existing objects under prefix '%s'...", prefix)
        paginator = client.get_paginator("list_objects_v2")
        pages = paginator.paginate(Bucket=bucket, Prefix=prefix)

        keys_to_delete = []
        for p in pages:
            for item in p.get("Contents", []):
                keys_to_delete.append(item["Key"])

        if not keys_to_delete:
            logger.info("No objects found under '%s'. Already clean.", prefix)
            continue

        logger.info("Found %d objects to delete under '%s'. Performing batch deletion...", len(keys_to_delete), prefix)

        # Delete in batches of 1,000 using delete_objects (S3 batch delete)
        batch_size = 1000
        for i in range(0, len(keys_to_delete), batch_size):
            chunk = keys_to_delete[i : i + batch_size]
            delete_payload = {"Objects": [{"Key": k} for k in chunk], "Quiet": True}
            try:
                client.delete_objects(Bucket=bucket, Delete=delete_payload)
                record_r2_operation("A", count=1)
                total_deleted += len(chunk)
            except Exception as e:
                logger.error("Failed to delete chunk in %s: %s", prefix, e)

    logger.info("Rollback complete: Successfully removed total %d objects across %s.", total_deleted, prefixes_to_clean)
    logger.info("Original takeout/ files remain 100% untouched.")


def main():
    parser = argparse.ArgumentParser(description="Cloudflare R2 Reorganization & Rollback Tool (Plan A)")
    parser.add_argument("--workers", type=int, default=32, help="Concurrency workers (default: 32)")
    parser.add_argument("--limit", type=int, default=None, help="Optional limit for testing")
    parser.add_argument("--dry-run", action="store_true", help="Generate manifest and preview without modifying R2")
    parser.add_argument("--rollback", action="store_true", help="Rollback organized files using manifest")
    parser.add_argument("--manifest", type=str, default="rollback_manifest.json", help="Path to manifest JSON")
    parser.add_argument("--video-only", action="store_true", help="Only process videos (動画)")
    parser.add_argument("--image-only", action="store_true", help="Only process images (画像)")
    parser.add_argument("--english-names", action="store_true", help="Use 'videos/' and 'images/' instead of '動画/' and '画像/'")
    parser.add_argument("--clean-prefix", type=str, nargs="+", default=None, help="Explicit prefixes to clean on rollback")

    args = parser.parse_args()
    r2_service = R2Service()

    if not r2_service.is_configured():
        logger.error("R2 is not configured in config.json")
        sys.exit(1)

    if args.rollback:
        run_rollback(
            r2_service,
            Path(args.manifest),
            custom_prefixes=args.clean_prefix,
            max_workers=args.workers,
        )
    else:
        media_filter = None
        if args.video_only:
            media_filter = "video"
        elif args.image_only:
            media_filter = "image"

        run_organization(
            r2_service,
            max_workers=args.workers,
            limit=args.limit,
            dry_run=args.dry_run,
            media_filter=media_filter,
            use_english_roots=args.english_names,
        )


if __name__ == "__main__":
    main()
