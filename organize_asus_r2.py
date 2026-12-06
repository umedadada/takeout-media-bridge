#!/usr/bin/env python3
"""Cloudflare R2 ASUS WebStorage Snapshot & Extension Sorter.

1. Saves a full JSON snapshot of the current R2 `asus_webstorage/` folder
   structure, summary statistics, and object inventory.
2. Sorts files in R2 by normalized lowercase extension (e.g. `jpg/`, `mp4/`,
   `pdf/`, `zip/`, `no_ext/`) into a clean destination prefix (default:
   `asus_webstorage_by_ext/`).
3. Safely handles:
   - Filename collisions across messy folders (deterministic short-hash suffix
     in `flat` mode, or full relative path preservation in `preserve` mode).
   - Objects >= 4 GiB (up to 49+ GiB) via S3 multipart `upload_part_copy`
     with automatic abort on failure.
   - Plan A non-destructive copy by default (optional `--delete-source` only
     after verifying destination `ContentLength`).
"""

import argparse
import concurrent.futures
import hashlib
import json
import logging
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from botocore.config import Config as BotocoreConfig
from tqdm import tqdm

from config import load_config
from r2_client import get_r2_client
from utils import retry

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("organize_asus_r2")

DEFAULT_SOURCE_PREFIX = "asus_webstorage/"
DEFAULT_DEST_PREFIX = "asus_webstorage_by_ext/"
MANIFESTS_DIR = Path("data/manifests")

# S3 CopyObject hard limit is 5 GiB; switch to multipart copy above 4 GiB.
MULTIPART_COPY_THRESHOLD = 4 * 1024 * 1024 * 1024
MULTIPART_COPY_PART_SIZE = 256 * 1024 * 1024  # 256 MiB parts


def normalize_prefix(prefix: str) -> str:
    """Ensure non-empty prefix ends with '/'."""
    stripped = prefix.strip("/")
    return f"{stripped}/" if stripped else ""


def normalize_extension(filename: str, merge_jpeg: bool = False) -> str:
    """Return normalized lowercase extension without leading dot, or 'no_ext'."""
    ext = Path(filename).suffix.lower().lstrip(".")
    if not ext:
        return "no_ext"
    if merge_jpeg and ext == "jpeg":
        return "jpg"
    return ext


def list_r2_prefix_objects(bucket, prefix: str) -> List[Dict[str, Any]]:
    """List all non-directory objects under *prefix* in R2."""
    norm_prefix = normalize_prefix(prefix)
    items: List[Dict[str, Any]] = []
    for obj in bucket.objects.filter(Prefix=norm_prefix):
        key = obj.key
        if key.endswith("/"):
            continue
        rel_path = key[len(norm_prefix) :] if norm_prefix and key.startswith(norm_prefix) else key
        parts = rel_path.split("/")
        folder = "/".join(parts[:-1]) if len(parts) > 1 else ""
        filename = parts[-1]
        ext = normalize_extension(filename)
        last_mod = obj.last_modified.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if obj.last_modified else None
        etag = obj.e_tag.strip('"') if obj.e_tag else ""
        items.append(
            {
                "r2_key": key,
                "rel_path": rel_path,
                "folder": folder,
                "filename": filename,
                "ext": ext,
                "size_bytes": int(obj.size or 0),
                "etag": etag,
                "last_modified": last_mod,
            }
        )
    items.sort(key=lambda x: x["rel_path"])
    return items


def build_folder_tree(items: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Build a hierarchical folder summary tree from flat object records."""
    root: Dict[str, Any] = {"file_count": 0, "total_bytes": 0, "extensions": Counter(), "children": {}}

    for item in items:
        parts = item["rel_path"].split("/")
        folders = parts[:-1]
        node = root
        node["file_count"] += 1
        node["total_bytes"] += item["size_bytes"]
        node["extensions"][item["ext"]] += 1

        for fld in folders:
            children = node["children"]
            if fld not in children:
                children[fld] = {"file_count": 0, "total_bytes": 0, "extensions": Counter(), "children": {}}
            node = children[fld]
            node["file_count"] += 1
            node["total_bytes"] += item["size_bytes"]
            node["extensions"][item["ext"]] += 1

    def _finalize(n: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "file_count": n["file_count"],
            "total_bytes": n["total_bytes"],
            "extensions": dict(n["extensions"].most_common()),
            "children": {k: _finalize(v) for k, v in sorted(n["children"].items())},
        }

    return _finalize(root)


def build_structure_snapshot(
    items: List[Dict[str, Any]],
    bucket_name: str,
    source_prefix: str,
) -> Dict[str, Any]:
    """Assemble full snapshot dict of current folder structure and inventory."""
    ext_counts: Counter = Counter()
    ext_bytes: Counter = Counter()
    folder_counts: Counter = Counter()
    folder_bytes: Counter = Counter()
    top_folder_counts: Counter = Counter()
    top_folder_bytes: Counter = Counter()

    total_bytes = 0
    for item in items:
        sz = item["size_bytes"]
        total_bytes += sz
        ext = item["ext"]
        ext_counts[ext] += 1
        ext_bytes[ext] += sz

        fld = item["folder"] or "(root)"
        folder_counts[fld] += 1
        folder_bytes[fld] += sz

        top = item["rel_path"].split("/", 1)[0] if "/" in item["rel_path"] else "(root)"
        top_folder_counts[top] += 1
        top_folder_bytes[top] += sz

    return {
        "snapshot_version": "1.0",
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bucket": bucket_name,
        "source_prefix": normalize_prefix(source_prefix),
        "summary": {
            "total_files": len(items),
            "total_bytes": total_bytes,
            "total_gb": round(total_bytes / (1024**3), 4),
            "distinct_extensions": len(ext_counts),
            "distinct_folders": len(folder_counts),
            "distinct_top_folders": len(top_folder_counts),
        },
        "by_extension": [
            {
                "ext": ext,
                "file_count": cnt,
                "total_bytes": ext_bytes[ext],
                "total_gb": round(ext_bytes[ext] / (1024**3), 4),
            }
            for ext, cnt in ext_counts.most_common()
        ],
        "by_top_folder": [
            {
                "folder": fld,
                "file_count": cnt,
                "total_bytes": top_folder_bytes[fld],
                "total_gb": round(top_folder_bytes[fld] / (1024**3), 4),
            }
            for fld, cnt in top_folder_counts.most_common()
        ],
        "by_folder": [
            {
                "folder": fld,
                "file_count": cnt,
                "total_bytes": folder_bytes[fld],
            }
            for fld, cnt in folder_counts.most_common()
        ],
        "folder_tree": build_folder_tree(items),
        "files": items,
    }


def save_json_with_latest(data: Dict[str, Any], out_dir: Path, stem: str, timestamp: str) -> Tuple[Path, Path]:
    """Write timestamped JSON and update a *_latest.json copy."""
    out_dir.mkdir(parents=True, exist_ok=True)
    ts_path = out_dir / f"{stem}_{timestamp}.json"
    latest_path = out_dir / f"{stem}_latest.json"
    payload = json.dumps(data, indent=2, ensure_ascii=False)
    ts_path.write_text(payload, encoding="utf-8")
    latest_path.write_text(payload, encoding="utf-8")
    return ts_path, latest_path


def _disambiguate_filename(filename: str, rel_path: str, used_keys_lower: set, dest_dir: str) -> str:
    """Return a collision-free destination key under *dest_dir*."""
    candidate = f"{dest_dir}/{filename}"
    if candidate.lower() not in used_keys_lower:
        return candidate

    p = Path(filename)
    digest = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:6]
    candidate = f"{dest_dir}/{p.stem}__{digest}{p.suffix}"
    counter = 1
    while candidate.lower() in used_keys_lower:
        candidate = f"{dest_dir}/{p.stem}__{digest}_{counter}{p.suffix}"
        counter += 1
    return candidate


def build_sorted_mappings(
    items: List[Dict[str, Any]],
    dest_prefix: str = DEFAULT_DEST_PREFIX,
    layout: str = "flat",
    merge_jpeg: bool = False,
) -> List[Dict[str, Any]]:
    """Compute collision-free destination keys grouped by normalized extension."""
    norm_dest = normalize_prefix(dest_prefix).rstrip("/")
    used_keys_lower: set = set()
    mappings: List[Dict[str, Any]] = []

    for item in items:
        ext = normalize_extension(item["filename"], merge_jpeg=merge_jpeg)
        ext_dir = f"{norm_dest}/{ext}" if norm_dest else ext

        if layout == "preserve":
            dest_key = f"{ext_dir}/{item['rel_path']}"
            if dest_key.lower() in used_keys_lower:
                dest_key = _disambiguate_filename(
                    item["rel_path"], item["rel_path"], used_keys_lower, ext_dir
                )
        elif layout == "flat":
            dest_key = _disambiguate_filename(
                item["filename"], item["rel_path"], used_keys_lower, ext_dir
            )
        else:
            raise ValueError(f"Unsupported layout: {layout}")

        used_keys_lower.add(dest_key.lower())
        mappings.append(
            {
                "source_key": item["r2_key"],
                "dest_key": dest_key,
                "rel_path": item["rel_path"],
                "ext": ext,
                "size_bytes": item["size_bytes"],
                "etag": item["etag"],
            }
        )

    return mappings


@retry(attempts=3, backoff=2)
def _copy_small_object(client, bucket: str, source_key: str, dest_key: str) -> None:
    """Copy object < 4 GiB via single S3 CopyObject."""
    client.copy_object(
        Bucket=bucket,
        CopySource={"Bucket": bucket, "Key": source_key},
        Key=dest_key,
    )


def _copy_large_object_multipart(
    client,
    bucket: str,
    source_key: str,
    dest_key: str,
    size_bytes: int,
    part_size: int = MULTIPART_COPY_PART_SIZE,
) -> None:
    """Copy object >= 4 GiB using S3 multipart upload_part_copy."""
    mpu = client.create_multipart_upload(Bucket=bucket, Key=dest_key)
    upload_id = mpu["UploadId"]
    parts: List[Dict[str, Any]] = []
    try:
        offset = 0
        part_num = 1
        while offset < size_bytes:
            end = min(offset + part_size - 1, size_bytes - 1)
            resp = client.upload_part_copy(
                Bucket=bucket,
                CopySource={"Bucket": bucket, "Key": source_key},
                CopySourceRange=f"bytes={offset}-{end}",
                Key=dest_key,
                PartNumber=part_num,
                UploadId=upload_id,
            )
            parts.append({"ETag": resp["CopyPartResult"]["ETag"], "PartNumber": part_num})
            offset = end + 1
            part_num += 1

        client.complete_multipart_upload(
            Bucket=bucket,
            Key=dest_key,
            UploadId=upload_id,
            MultipartUpload={"Parts": parts},
        )
    except Exception:
        try:
            client.abort_multipart_upload(Bucket=bucket, Key=dest_key, UploadId=upload_id)
        except Exception:
            pass
        raise


def copy_and_verify_item(
    client,
    bucket: str,
    item: Dict[str, Any],
    skip_existing: bool = True,
    delete_source: bool = False,
) -> Tuple[bool, str]:
    """Copy a single R2 object to its extension-sorted key and verify size."""
    source_key = item["source_key"]
    dest_key = item["dest_key"]
    expected_size = int(item["size_bytes"])

    if source_key == dest_key:
        return True, "skipped (same key)"

    if skip_existing:
        try:
            head = client.head_object(Bucket=bucket, Key=dest_key)
            if int(head.get("ContentLength", -1)) == expected_size:
                if delete_source:
                    client.delete_object(Bucket=bucket, Key=source_key)
                    return True, "skipped_copy_and_deleted_source"
                return True, "skipped (already exists)"
        except Exception:
            pass

    if expected_size >= MULTIPART_COPY_THRESHOLD:
        _copy_large_object_multipart(client, bucket, source_key, dest_key, expected_size)
        mode = "copied_multipart"
    else:
        _copy_small_object(client, bucket, source_key, dest_key)
        mode = "copied"

    head = client.head_object(Bucket=bucket, Key=dest_key)
    actual_size = int(head.get("ContentLength", -1))
    if actual_size != expected_size:
        raise RuntimeError(
            f"Size mismatch after copy for {dest_key}: expected={expected_size}, actual={actual_size}"
        )

    if delete_source:
        client.delete_object(Bucket=bucket, Key=source_key)
        return True, f"{mode}_and_deleted_source"
    return True, mode


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Snapshot R2 ASUS WebStorage folder structure to JSON and sort by extension."
    )
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--source-prefix", default=DEFAULT_SOURCE_PREFIX, help="Source R2 prefix")
    parser.add_argument("--dest-prefix", default=DEFAULT_DEST_PREFIX, help="Destination R2 prefix")
    parser.add_argument(
        "--layout",
        choices=["flat", "preserve"],
        default="flat",
        help="flat: <dest>/<ext>/<file> (collision-safe); preserve: <dest>/<ext>/<orig_rel_path>",
    )
    parser.add_argument(
        "--merge-jpeg",
        action="store_true",
        help="Merge .jpeg into jpg/ folder (default keeps jpg/ and jpeg/ separate)",
    )
    parser.add_argument(
        "--snapshot-only",
        action="store_true",
        help="Only export the current folder structure JSON snapshot and exit",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Save snapshot and mapping manifest JSONs, preview mappings, do not modify R2",
    )
    parser.add_argument(
        "--delete-source",
        action="store_true",
        help="Delete source objects under --source-prefix after verified copy (use with caution)",
    )
    parser.add_argument("--workers", type=int, default=16, help="Concurrent R2 copy workers")
    parser.add_argument("--limit", type=int, default=None, help="Optional limit on number of files to copy")
    args = parser.parse_args()

    cfg = load_config(Path(args.config))
    bucket = get_r2_client(cfg["r2"])
    # Ensure generous read timeout on s3 client for multi-GB internal copies
    client = bucket.meta.client
    bucket_name = cfg["r2"]["bucket"]

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    logger.info("Listing live R2 objects under '%s' in bucket '%s'...", args.source_prefix, bucket_name)
    items = list_r2_prefix_objects(bucket, args.source_prefix)
    logger.info("Found %d object(s) under '%s'", len(items), args.source_prefix)

    snapshot = build_structure_snapshot(items, bucket_name=bucket_name, source_prefix=args.source_prefix)
    snap_ts, snap_latest = save_json_with_latest(
        snapshot, MANIFESTS_DIR, "asus_webstorage_structure", timestamp
    )
    logger.info("Saved structure snapshot JSON: %s (and %s)", snap_ts, snap_latest)

    if args.snapshot_only:
        return

    mappings = build_sorted_mappings(
        items,
        dest_prefix=args.dest_prefix,
        layout=args.layout,
        merge_jpeg=args.merge_jpeg,
    )
    if args.limit:
        mappings = mappings[: args.limit]

    manifest_data = {
        "version": "1.0",
        "mode": "move_verified" if args.delete_source else "plan_a_copy_without_delete",
        "layout": args.layout,
        "merge_jpeg": args.merge_jpeg,
        "created_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "bucket": bucket_name,
        "source_prefix": normalize_prefix(args.source_prefix),
        "dest_prefix": normalize_prefix(args.dest_prefix),
        "total_files": len(mappings),
        "total_bytes": sum(m["size_bytes"] for m in mappings),
        "mappings": mappings,
    }
    map_ts, map_latest = save_json_with_latest(
        manifest_data, MANIFESTS_DIR, "asus_organize_manifest", timestamp
    )
    logger.info("Saved organization mapping manifest JSON: %s (and %s)", map_ts, map_latest)

    if args.dry_run:
        print(f"[DRY-RUN] Snapshot JSON: {snap_latest}")
        print(f"[DRY-RUN] Mapping JSON : {map_latest}")
        print(f"[DRY-RUN] Total files  : {len(mappings):,} ({manifest_data['total_bytes'] / (1024**3):.2f} GB)")
        print("[DRY-RUN] Sample mappings (first 15):")
        for m in mappings[:15]:
            print(f"  {m['source_key']}")
            print(f"    -> {m['dest_key']}")
        return

    # Use longer timeout client for actual multi-GB copy operations
    import boto3

    copy_client = boto3.session.Session().client(
        service_name="s3",
        endpoint_url=cfg["r2"]["endpoint_url"],
        aws_access_key_id=cfg["r2"]["access_key_id"],
        aws_secret_access_key=cfg["r2"]["secret_access_key"],
        config=BotocoreConfig(max_pool_connections=max(32, args.workers * 2), read_timeout=600),
    )

    copied = 0
    skipped = 0
    failed = 0
    failures: List[Dict[str, Any]] = []

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        future_map = {
            executor.submit(
                copy_and_verify_item,
                copy_client,
                bucket_name,
                item,
                True,
                args.delete_source,
            ): item
            for item in mappings
        }
        with tqdm(total=len(mappings), desc="Sorting ASUS R2 by ext", unit="file") as pbar:
            for fut in concurrent.futures.as_completed(future_map):
                item = future_map[fut]
                try:
                    ok, msg = fut.result()
                    if ok:
                        if msg.startswith("skipped"):
                            skipped += 1
                        else:
                            copied += 1
                    else:
                        failed += 1
                        failures.append({"source_key": item["source_key"], "dest_key": item["dest_key"], "error": msg})
                except Exception as exc:
                    failed += 1
                    failures.append({"source_key": item["source_key"], "dest_key": item["dest_key"], "error": str(exc)})
                finally:
                    pbar.update(1)

    logger.info("Finished: copied=%d, skipped=%d, failed=%d", copied, skipped, failed)
    if failures:
        fail_path = MANIFESTS_DIR / f"asus_organize_failures_{timestamp}.json"
        fail_path.write_text(json.dumps(failures, indent=2, ensure_ascii=False), encoding="utf-8")
        logger.warning("Failures written to %s", fail_path)


if __name__ == "__main__":
    main()
