#!/usr/bin/env python3
"""Migrate all files from ASUS WebStorage (MySyncFolder) to Cloudflare R2.

Features:
- Extracts authenticated session cookies from the persistent Playwright Chrome profile
  and auto-refreshes via headless Chrome if the session expires during long transfers.
- Recursively scans all folders in MySyncFolder with proper pagination (200 items/page)
  and stores full inventory + transfer state in SQLite (data/asus_migration.db).
- Handles Unicode NFD/NFC duplicate folder/file names safely without overwriting.
- Streams files directly from ASUS WebStorage to Cloudflare R2 via boto3 upload_fileobj
  (zero local disk usage, safe for 450GB+ archives even on limited local storage).
- Verifies transferred byte count and R2 ContentLength on every file.
- Fully resumable (skips completed files in DB or already matching on R2).
- Sends progress & completion notifications to Discord.

Usage:
  .venv/bin/python migrate_asus_to_r2.py --status
  .venv/bin/python migrate_asus_to_r2.py --scan-only
  .venv/bin/python migrate_asus_to_r2.py --limit 5
  .venv/bin/python migrate_asus_to_r2.py --workers 4
"""

import argparse
import concurrent.futures
import io
import json
import logging
import os
import sqlite3
import sys
import threading
import time
import unicodedata
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import boto3
import requests
from boto3.s3.transfer import TransferConfig
from botocore.config import Config as BotocoreConfig
from botocore.exceptions import ClientError

from config import load_config

# Optional Discord notification
sys.path.insert(0, "/Users/umeda.yoshinao/sandbox/youtube_auto_upload")
try:
    from discord_tools.discord_notifier import send_embed
except Exception:
    send_embed = None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("asus_to_r2")

CHROME_EXECUTABLE = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
PROFILE_DIR = Path.home() / ".cache" / "takeout-media-bridge" / "chrome-profile"
DB_PATH = Path("data/asus_migration.db")
DEFAULT_R2_PREFIX = "asus_webstorage/"
PAGE_SIZE = 200
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36"
)


class CountingStream(io.RawIOBase):
    """Stream wrapper over a requests.Response that counts exact bytes read."""

    def __init__(self, response: requests.Response, chunk_size: int = 1024 * 1024):
        self._response = response
        self._iter = response.iter_content(chunk_size=chunk_size)
        self._buf = bytearray()
        self.bytes_read = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            chunks = [bytes(self._buf)]
            self._buf.clear()
            for chunk in self._iter:
                if chunk:
                    chunks.append(chunk)
            data = b"".join(chunks)
            self.bytes_read += len(data)
            return data

        while len(self._buf) < size:
            try:
                chunk = next(self._iter)
                if chunk:
                    self._buf.extend(chunk)
            except StopIteration:
                break

        out = bytes(self._buf[:size])
        del self._buf[:size]
        self.bytes_read += len(out)
        return out

    def readinto(self, b) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n


class AsusWebStorageClient:
    """Thread-safe client for ASUS WebStorage internal web API."""

    def __init__(self, profile_dir: Path = PROFILE_DIR):
        self.profile_dir = profile_dir
        self._lock = threading.Lock()
        self._cookies: List[dict] = []
        self._auth_data: Dict = {}
        self._last_refresh = 0.0
        self._local = threading.local()
        self.refresh_session(open_browser=False)

    def _get_thread_session(self) -> requests.Session:
        sess = getattr(self._local, "session", None)
        sess_ts = getattr(self._local, "ts", 0.0)
        if sess is None or sess_ts < self._last_refresh:
            sess = requests.Session()
            adapter = requests.adapters.HTTPAdapter(pool_connections=16, pool_maxsize=16)
            sess.mount("https://", adapter)
            sess.mount("http://", adapter)
            with self._lock:
                for c in self._cookies:
                    sess.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
                ts = self._last_refresh
            sess.headers.update(
                {
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": "https://www.asuswebstorage.com/navigate/a/",
                    "User-Agent": USER_AGENT,
                }
            )
            self._local.session = sess
            self._local.ts = ts
        return sess

    def refresh_session(self, open_browser: bool = True) -> dict:
        """Extract fresh cookies from Chrome profile and authenticate."""
        with self._lock:
            now = time.time()
            # Avoid redundant refreshes from multiple threads at once
            if self._auth_data and (now - self._last_refresh) < 20 and open_browser:
                return self._auth_data

            from playwright.sync_api import sync_playwright

            logger.info("Refreshing ASUS WebStorage session from Chrome profile (navigate=%s)...", open_browser)
            with sync_playwright() as p:
                launch_kwargs = {
                    "user_data_dir": str(self.profile_dir),
                    "headless": True,
                    "args": ["--disable-blink-features=AutomationControlled"],
                    "ignore_default_args": ["--enable-automation"],
                }
                if Path(CHROME_EXECUTABLE).is_file():
                    launch_kwargs["executable_path"] = CHROME_EXECUTABLE
                ctx = p.chromium.launch_persistent_context(**launch_kwargs)
                try:
                    if open_browser:
                        page = ctx.pages[0] if ctx.pages else ctx.new_page()
                        page.goto(
                            "https://www.asuswebstorage.com/navigate/a/#/MySync",
                            wait_until="domcontentloaded",
                            timeout=60000,
                        )
                        time.sleep(5)
                    cookies = ctx.cookies("https://www.asuswebstorage.com")
                finally:
                    ctx.close()

            sess = requests.Session()
            for c in cookies:
                sess.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
            sess.headers.update(
                {
                    "X-Requested-With": "XMLHttpRequest",
                    "Referer": "https://www.asuswebstorage.com/navigate/a/",
                    "User-Agent": USER_AGENT,
                }
            )
            resp = sess.post("https://www.asuswebstorage.com/navigate/check_authenticated", timeout=30)
            resp.raise_for_status()
            payload = resp.json()
            if str(payload.get("status")) != "0" or not payload.get("data"):
                if not open_browser:
                    # Retry once by actively navigating to refresh Keycloak session
                    self._last_refresh = 0.0
                    return self._refresh_via_browser_locked()
                raise RuntimeError(f"ASUS WebStorage authentication failed: {payload}")

            self._cookies = cookies
            self._auth_data = payload["data"]
            self._last_refresh = time.time()
            logger.info(
                "Authenticated as %s | MySyncFolder=%s | sg=%s | wr=%s",
                self._auth_data.get("uid"),
                self._auth_data.get("mysyncfolderid"),
                self._auth_data.get("servicegateway"),
                self._auth_data.get("webrelayuri"),
            )
            return self._auth_data

    def _refresh_via_browser_locked(self) -> dict:
        from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            launch_kwargs = {
                "user_data_dir": str(self.profile_dir),
                "headless": True,
                "args": ["--disable-blink-features=AutomationControlled"],
                "ignore_default_args": ["--enable-automation"],
            }
            if Path(CHROME_EXECUTABLE).is_file():
                launch_kwargs["executable_path"] = CHROME_EXECUTABLE
            ctx = p.chromium.launch_persistent_context(**launch_kwargs)
            try:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto(
                    "https://www.asuswebstorage.com/navigate/a/#/MySync",
                    wait_until="domcontentloaded",
                    timeout=60000,
                )
                time.sleep(6)
                cookies = ctx.cookies("https://www.asuswebstorage.com")
            finally:
                ctx.close()

        sess = requests.Session()
        for c in cookies:
            sess.cookies.set(c["name"], c["value"], domain=c["domain"], path=c["path"])
        sess.headers.update(
            {
                "X-Requested-With": "XMLHttpRequest",
                "Referer": "https://www.asuswebstorage.com/navigate/a/",
                "User-Agent": USER_AGENT,
            }
        )
        resp = sess.post("https://www.asuswebstorage.com/navigate/check_authenticated", timeout=30)
        resp.raise_for_status()
        payload = resp.json()
        if str(payload.get("status")) != "0" or not payload.get("data"):
            raise RuntimeError(f"ASUS WebStorage session expired; manual login required: {payload}")
        self._cookies = cookies
        self._auth_data = payload["data"]
        self._last_refresh = time.time()
        return self._auth_data

    @property
    def uid(self) -> str:
        return self._auth_data["uid"]

    @property
    def mysync_folder_id(self) -> str:
        return str(self._auth_data["mysyncfolderid"])

    @property
    def service_gateway(self) -> str:
        return self._auth_data["servicegateway"]

    def keepalive(self):
        try:
            sess = self._get_thread_session()
            r = sess.post("https://www.asuswebstorage.com/navigate/vT", timeout=15)
            if r.status_code != 200 or r.json().get("status") != 0:
                self.refresh_session(open_browser=True)
        except Exception:
            try:
                self.refresh_session(open_browser=True)
            except Exception as exc:
                logger.warning("Keepalive refresh failed: %s", exc)

    def browse_folder(self, folder_id: str, parent_id: str) -> Tuple[List[dict], List[dict]]:
        """Return (all_folders, all_files) inside folder_id across all pages."""
        all_folders: List[dict] = []
        all_files: List[dict] = []
        seen_folder_ids = set()
        seen_file_ids = set()
        page_num = 1

        while True:
            data = self._browse_page(folder_id, parent_id, page_num)
            folders = data.get("FolderList") or []
            files = data.get("FileList") or []

            new_count = 0
            for f in folders:
                fid = str(f.get("id"))
                if fid not in seen_folder_ids:
                    seen_folder_ids.add(fid)
                    all_folders.append(f)
                    new_count += 1
            for fi in files:
                fid = str(fi.get("id"))
                if fid not in seen_file_ids:
                    seen_file_ids.add(fid)
                    all_files.append(fi)
                    new_count += 1

            page_count = len(folders) + len(files)
            if page_count < PAGE_SIZE or new_count == 0:
                break
            page_num += 1

        return all_folders, all_files

    def _browse_page(self, folder_id: str, parent_id: str, page_num: int) -> dict:
        last_err = None
        for attempt in range(1, 5):
            try:
                sess = self._get_thread_session()
                resp = sess.post(
                    "https://www.asuswebstorage.com/navigate/folderbrowse",
                    data={
                        "foid": str(folder_id),
                        "sb": "2",
                        "sd": "1",
                        "pa": str(parent_id),
                        "pn": str(page_num),
                        "ow": self.uid,
                    },
                    timeout=45,
                )
                resp.raise_for_status()
                payload = resp.json()
                status = payload.get("Status")
                if status not in (0, "0"):
                    raise RuntimeError(f"folderbrowse error Status={status} for folder={folder_id} pn={page_num}")
                return payload
            except Exception as e:
                last_err = e
                logger.warning("folderbrowse attempt %d failed (folder=%s pn=%d): %s", attempt, folder_id, page_num, e)
                if attempt == 2:
                    self.refresh_session(open_browser=True)
                time.sleep(min(2 ** attempt, 10))
        raise RuntimeError(f"folderbrowse failed after retries: {last_err}")

    def get_download_url(self, file_id: str, filename: str, version: str = "1") -> str:
        """Obtain direct webrelay download URL for a single file."""
        last_err = None
        for attempt in range(1, 5):
            try:
                sess = self._get_thread_session()
                resp = sess.post(
                    "https://www.asuswebstorage.com/navigate/dlr/",
                    data={
                        "pv": "0",
                        "s": self.service_gateway,
                        "fi": str(file_id),
                        "ismenu": "1",
                        "version": str(version or "0"),
                        "filename": filename,
                    },
                    timeout=30,
                )
                resp.raise_for_status()
                payload = resp.json()
                url = payload.get("url")
                if not payload.get("status") or not url:
                    raise RuntimeError(f"dlr returned invalid payload for file_id={file_id}: {payload}")
                return url
            except Exception as e:
                last_err = e
                logger.warning("dlr attempt %d failed (file_id=%s): %s", attempt, file_id, e)
                if attempt == 2:
                    self.refresh_session(open_browser=True)
                time.sleep(min(2 ** attempt, 10))
        raise RuntimeError(f"dlr failed after retries: {last_err}")

    def open_download_stream(self, url: str) -> requests.Response:
        sess = self._get_thread_session()
        resp = sess.get(url, stream=True, timeout=(30, 600))
        resp.raise_for_status()
        return resp


def sanitize_segment(name: str) -> str:
    """Keep name safe as a single S3 path segment without slashes."""
    return name.replace("/", "_").replace("\x00", "").strip() or "unnamed"


def deduplicate_names(items: List[Tuple[str, str]], is_file: bool = False) -> Dict[str, str]:
    """Map item_id -> unique safe segment name, avoiding NFC/NFD collisions within the same folder."""
    used_nfc = set()
    result: Dict[str, str] = {}
    for item_id, raw_name in items:
        clean = sanitize_segment(raw_name)
        nfc = unicodedata.normalize("NFC", clean)
        if nfc not in used_nfc:
            used_nfc.add(nfc)
            result[item_id] = clean
        else:
            if is_file and "." in clean:
                stem, ext = clean.rsplit(".", 1)
                candidate = f"{stem}_{item_id}.{ext}"
            else:
                candidate = f"{clean}_{item_id}"
            used_nfc.add(unicodedata.normalize("NFC", candidate))
            result[item_id] = candidate
    return result


def init_db(db_path: Path = DB_PATH) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=60.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    with conn:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=60000;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS asus_files (
                file_id TEXT PRIMARY KEY,
                parent_id TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                r2_key TEXT UNIQUE NOT NULL,
                filename TEXT NOT NULL,
                size_bytes INTEGER NOT NULL,
                version TEXT NOT NULL DEFAULT '1',
                last_modified TEXT,
                status TEXT NOT NULL DEFAULT 'pending',
                r2_etag TEXT,
                error_msg TEXT,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_asus_status ON asus_files(status);")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS scan_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
    return conn


def scan_mysync(client: AsusWebStorageClient, conn: sqlite3.Connection, r2_prefix: str = DEFAULT_R2_PREFIX):
    """Recursively crawl MySyncFolder and upsert all discovered files into SQLite."""
    prefix = r2_prefix if not r2_prefix or r2_prefix.endswith("/") else f"{r2_prefix}/"
    root_id = client.mysync_folder_id
    queue: List[Tuple[str, str, str]] = [(root_id, root_id, "")]  # (folder_id, parent_id, rel_dir)
    visited_folders = set()

    total_folders = 0
    total_files = 0
    total_bytes = 0
    t0 = time.time()

    logger.info("Starting full recursive scan of ASUS WebStorage MySyncFolder (root_id=%s)...", root_id)

    while queue:
        folder_id, parent_id, rel_dir = queue.pop(0)
        if folder_id in visited_folders:
            continue
        visited_folders.add(folder_id)
        total_folders += 1

        folders, files = client.browse_folder(folder_id, parent_id)

        # Deduplicate folder names within this parent
        folder_name_map = deduplicate_names(
            [(str(f["id"]), f.get("rawfoldername") or f"folder_{f['id']}") for f in folders],
            is_file=False,
        )
        for f in folders:
            fid = str(f["id"])
            if f.get("isorigdeleted"):
                continue
            seg = folder_name_map[fid]
            child_rel = f"{rel_dir}/{seg}" if rel_dir else seg
            queue.append((fid, folder_id, child_rel))

        # Deduplicate file names within this folder
        file_name_map = deduplicate_names(
            [(str(fi["id"]), fi.get("rawfilename") or f"file_{fi['id']}") for fi in files],
            is_file=True,
        )

        now_iso = datetime.utcnow().isoformat()
        batch_rows = []
        for fi in files:
            if fi.get("isorigdeleted"):
                continue
            fid = str(fi["id"])
            raw_name = fi.get("rawfilename") or f"file_{fid}"
            seg = file_name_map[fid]
            rel_path = f"{rel_dir}/{seg}" if rel_dir else seg
            r2_key = f"{prefix}{rel_path}"
            size_bytes = int(fi.get("size") or 0)
            version = str(fi.get("version") or fi.get("headversion") or "1")
            last_mod = str(fi.get("formatedLastModifyTime") or fi.get("lastmodifiedtime") or "")

            batch_rows.append((fid, folder_id, rel_path, r2_key, raw_name, size_bytes, version, last_mod, now_iso))
            total_files += 1
            total_bytes += size_bytes

        if batch_rows:
            with conn:
                conn.executemany(
                    """
                    INSERT INTO asus_files (
                        file_id, parent_id, rel_path, r2_key, filename,
                        size_bytes, version, last_modified, status, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
                    ON CONFLICT(file_id) DO UPDATE SET
                        parent_id=excluded.parent_id,
                        rel_path=excluded.rel_path,
                        r2_key=excluded.r2_key,
                        filename=excluded.filename,
                        size_bytes=excluded.size_bytes,
                        version=excluded.version,
                        last_modified=excluded.last_modified
                    """,
                    batch_rows,
                )

        if total_folders % 25 == 0:
            logger.info(
                "Scanning... folders=%d (queued=%d) | files=%d | size=%.2f GB",
                total_folders,
                len(queue),
                total_files,
                total_bytes / (1024 ** 3),
            )

    elapsed = time.time() - t0
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO scan_meta (key, value) VALUES ('last_scan_at', ?)",
            (datetime.utcnow().isoformat(),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO scan_meta (key, value) VALUES ('total_folders', ?)",
            (str(total_folders),),
        )

    logger.info(
        "Scan complete in %.1fs: %d folders, %d files (%.2f GB)",
        elapsed,
        total_folders,
        total_files,
        total_bytes / (1024 ** 3),
    )
    return total_folders, total_files, total_bytes


def get_s3_client(r2_cfg: dict):
    session = boto3.session.Session()
    return session.client(
        service_name="s3",
        endpoint_url=r2_cfg["endpoint_url"],
        aws_access_key_id=r2_cfg["access_key_id"],
        aws_secret_access_key=r2_cfg["secret_access_key"],
        config=BotocoreConfig(
            max_pool_connections=64,
            retries={"max_attempts": 5, "mode": "standard"},
            read_timeout=300,
            connect_timeout=30,
        ),
    )


def transfer_single_file(
    client: AsusWebStorageClient,
    s3_client,
    bucket: str,
    row: dict,
) -> Tuple[str, str]:
    """Stream one file from ASUS WebStorage directly to Cloudflare R2 and verify size."""
    file_id = row["file_id"]
    r2_key = row["r2_key"]
    filename = row["filename"]
    expected_size = int(row["size_bytes"])
    version = row["version"]

    # 1. Check if already uploaded with exact size on R2
    try:
        head = s3_client.head_object(Bucket=bucket, Key=r2_key)
        if int(head.get("ContentLength", -1)) == expected_size:
            return "skipped_existing", head.get("ETag", "").strip('"')
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code", "")
        if code not in ("404", "NoSuchKey", "NotFound"):
            raise

    # 2. Handle 0-byte file directly
    if expected_size == 0:
        put_resp = s3_client.put_object(Bucket=bucket, Key=r2_key, Body=b"")
        return "uploaded", put_resp.get("ETag", "").strip('"')

    # 3. Stream download -> upload_fileobj with retry
    chunk_size = 64 * 1024 * 1024 if expected_size >= 500 * 1024 * 1024 else 16 * 1024 * 1024
    transfer_cfg = TransferConfig(
        multipart_threshold=chunk_size,
        multipart_chunksize=chunk_size,
        max_concurrency=2,
        use_threads=True,
    )

    last_err = None
    for attempt in range(1, 4):
        resp = None
        try:
            dl_url = client.get_download_url(file_id=file_id, filename=filename, version=version)
            resp = client.open_download_stream(dl_url)
            stream = CountingStream(resp, chunk_size=1024 * 1024)
            s3_client.upload_fileobj(stream, bucket, r2_key, Config=transfer_cfg)

            if stream.bytes_read != expected_size:
                # Delete incomplete object
                try:
                    s3_client.delete_object(Bucket=bucket, Key=r2_key)
                except Exception:
                    pass
                raise RuntimeError(
                    f"Byte count mismatch for {r2_key}: read={stream.bytes_read}, expected={expected_size}"
                )

            head = s3_client.head_object(Bucket=bucket, Key=r2_key)
            r2_size = int(head.get("ContentLength", -1))
            if r2_size != expected_size:
                try:
                    s3_client.delete_object(Bucket=bucket, Key=r2_key)
                except Exception:
                    pass
                raise RuntimeError(
                    f"R2 ContentLength mismatch for {r2_key}: r2={r2_size}, expected={expected_size}"
                )

            return "uploaded", head.get("ETag", "").strip('"')
        except Exception as e:
            last_err = e
            logger.warning("Transfer attempt %d/3 failed for %s (%s): %s", attempt, r2_key, file_id, e)
            if attempt == 2:
                client.refresh_session(open_browser=True)
            time.sleep(min(3 * attempt, 15))
        finally:
            if resp is not None:
                try:
                    resp.close()
                except Exception:
                    pass

    raise RuntimeError(f"Transfer failed after 3 attempts: {last_err}")


def get_stats(conn: sqlite3.Connection) -> dict:
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            status,
            COUNT(*) as cnt,
            COALESCE(SUM(size_bytes), 0) as total_bytes
        FROM asus_files
        GROUP BY status
        """
    )
    by_status = {r["status"]: {"count": r["cnt"], "bytes": r["total_bytes"]} for r in cur.fetchall()}
    total_count = sum(v["count"] for v in by_status.values())
    total_bytes = sum(v["bytes"] for v in by_status.values())
    done_count = by_status.get("done", {}).get("count", 0)
    done_bytes = by_status.get("done", {}).get("bytes", 0)
    failed_count = by_status.get("failed", {}).get("count", 0)
    pending_count = by_status.get("pending", {}).get("count", 0)
    return {
        "total_count": total_count,
        "total_bytes": total_bytes,
        "done_count": done_count,
        "done_bytes": done_bytes,
        "failed_count": failed_count,
        "pending_count": pending_count,
        "by_status": by_status,
    }


def notify_discord(title: str, description: str, color: int, stats: dict, extra_fields: Optional[List[dict]] = None):
    if not send_embed:
        return
    try:
        total_gb = stats["total_bytes"] / (1024 ** 3)
        done_gb = stats["done_bytes"] / (1024 ** 3)
        pct_bytes = (stats["done_bytes"] * 100.0 / stats["total_bytes"]) if stats["total_bytes"] else 0.0
        pct_cnt = (stats["done_count"] * 100.0 / stats["total_count"]) if stats["total_count"] else 0.0
        fields = [
            {
                "name": "ファイル進捗",
                "value": f"**{stats['done_count']:,} / {stats['total_count']:,}** 件 ({pct_cnt:.1f}%)\n失敗: {stats['failed_count']:,} 件 / 残り: {stats['pending_count']:,} 件",
                "inline": False,
            },
            {
                "name": "容量進捗",
                "value": f"**{done_gb:.2f} GB / {total_gb:.2f} GB** ({pct_bytes:.1f}%)",
                "inline": True,
            },
            {
                "name": "時刻",
                "value": datetime.now().strftime("%Y-%m-%d %H:%M:%S JST"),
                "inline": True,
            },
        ]
        if extra_fields:
            fields.extend(extra_fields)
        send_embed(title=title, description=description, color=color, fields=fields)
    except Exception as exc:
        logger.warning("Discord notification failed: %s", exc)


def print_status(conn: sqlite3.Connection):
    s = get_stats(conn)
    total_gb = s["total_bytes"] / (1024 ** 3)
    done_gb = s["done_bytes"] / (1024 ** 3)
    pct_b = (s["done_bytes"] * 100.0 / s["total_bytes"]) if s["total_bytes"] else 0.0
    pct_c = (s["done_count"] * 100.0 / s["total_count"]) if s["total_count"] else 0.0
    print("=" * 64)
    print("📦 ASUS WebStorage -> Cloudflare R2 Migration Status")
    print("=" * 64)
    print(f"  Total files : {s['total_count']:,} ({total_gb:.2f} GB)")
    print(f"  Done        : {s['done_count']:,} ({done_gb:.2f} GB)  [{pct_c:.1f}% files / {pct_b:.1f}% bytes]")
    print(f"  Pending     : {s['pending_count']:,}")
    print(f"  Failed      : {s['failed_count']:,}")
    print("=" * 64)


def run_migration(
    client: AsusWebStorageClient,
    conn: sqlite3.Connection,
    r2_cfg: dict,
    workers: int = 4,
    limit: Optional[int] = None,
    retry_failed: bool = False,
    notify: bool = True,
):
    s3_client = get_s3_client(r2_cfg)
    bucket = r2_cfg["bucket"]

    db_lock = threading.Lock()
    cur = conn.cursor()
    if retry_failed:
        sql = "SELECT * FROM asus_files WHERE status IN ('pending', 'failed') ORDER BY size_bytes ASC"
    else:
        sql = "SELECT * FROM asus_files WHERE status = 'pending' ORDER BY size_bytes ASC"
    if limit:
        sql += f" LIMIT {int(limit)}"
    cur.execute(sql)
    rows = [dict(r) for r in cur.fetchall()]

    if not rows:
        logger.info("No pending files to migrate!")
        if notify:
            notify_discord(
                "✅ ASUS WebStorage → R2 移行完了",
                "すべてのファイルが移行済みです。",
                0x2ECC71,
                get_stats(conn),
            )
        return

    total_batch_bytes = sum(int(r["size_bytes"]) for r in rows)
    logger.info(
        "Starting migration of %d files (%.2f GB) to s3://%s/%s with %d workers...",
        len(rows),
        total_batch_bytes / (1024 ** 3),
        bucket,
        DEFAULT_R2_PREFIX,
        workers,
    )

    if notify:
        notify_discord(
            "🚀 ASUS WebStorage → Cloudflare R2 移行開始",
            f"MySyncFolder の全データを `takeout-archive/{DEFAULT_R2_PREFIX}` へダイレクトストリーミング移行します。",
            0x3498DB,
            get_stats(conn),
        )

    start_time = time.time()
    last_keepalive = time.time()
    last_notify = time.time()
    last_log = time.time()
    last_milestone = int((get_stats(conn)["done_bytes"] * 10 / max(1, get_stats(conn)["total_bytes"])))
    processed = 0
    batch_ok = 0
    batch_fail = 0
    batch_bytes_done = 0

    def _worker(row_dict: dict):
        return row_dict, transfer_single_file(client, s3_client, bucket, row_dict)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        # Submit in rolling window so we don't hold 50k futures in memory at once
        row_iter = iter(rows)
        active = {}

        def _submit_next():
            try:
                nxt = next(row_iter)
                fut = ex.submit(_worker, nxt)
                active[fut] = nxt
                return True
            except StopIteration:
                return False

        for _ in range(workers * 4):
            if not _submit_next():
                break

        while active:
            done_futs, _ = concurrent.futures.wait(
                active.keys(), return_when=concurrent.futures.FIRST_COMPLETED
            )
            for fut in done_futs:
                row_dict = active.pop(fut)
                processed += 1
                now_iso = datetime.utcnow().isoformat()
                try:
                    _, (action, etag) = fut.result()
                    with db_lock, conn:
                        conn.execute(
                            "UPDATE asus_files SET status='done', r2_etag=?, error_msg=NULL, updated_at=? WHERE file_id=?",
                            (etag, now_iso, row_dict["file_id"]),
                        )
                    batch_ok += 1
                    batch_bytes_done += int(row_dict["size_bytes"])
                except Exception as exc:
                    err_msg = str(exc)[:500]
                    logger.error("FAILED %s: %s", row_dict["r2_key"], err_msg)
                    with db_lock, conn:
                        conn.execute(
                            "UPDATE asus_files SET status='failed', error_msg=?, updated_at=? WHERE file_id=?",
                            (err_msg, now_iso, row_dict["file_id"]),
                        )
                    batch_fail += 1

                _submit_next()

                now_t = time.time()
                if processed % 50 == 0 or processed == len(rows) or (now_t - last_log >= 30):
                    elapsed = max(1.0, now_t - start_time)
                    mbps = (batch_bytes_done / (1024 * 1024)) / elapsed
                    logger.info(
                        "Progress: %d/%d (ok=%d, fail=%d) | %.2f/%.2f GB | avg %.2f MB/s",
                        processed,
                        len(rows),
                        batch_ok,
                        batch_fail,
                        batch_bytes_done / (1024 ** 3),
                        total_batch_bytes / (1024 ** 3),
                        mbps,
                    )
                    last_log = now_t

            now = time.time()
            if now - last_keepalive >= 600:
                client.keepalive()
                last_keepalive = now

            if notify:
                stats = get_stats(conn)
                milestone = int((stats["done_bytes"] * 10 / max(1, stats["total_bytes"])))
                if milestone > last_milestone or (now - last_notify >= 3600):
                    elapsed = max(1.0, now - start_time)
                    mbps = (batch_bytes_done / (1024 * 1024)) / elapsed
                    notify_discord(
                        "📦 ASUS WebStorage → R2 移行進捗",
                        f"順調に移行中です（平均速度: **{mbps:.2f} MB/s**）。",
                        0x3498DB,
                        stats,
                    )
                    last_milestone = max(last_milestone, milestone)
                    last_notify = now

    final_stats = get_stats(conn)
    elapsed = time.time() - start_time
    logger.info(
        "Migration batch finished in %.1fs: ok=%d, fail=%d | Total done=%d/%d (%.2f/%.2f GB)",
        elapsed,
        batch_ok,
        batch_fail,
        final_stats["done_count"],
        final_stats["total_count"],
        final_stats["done_bytes"] / (1024 ** 3),
        final_stats["total_bytes"] / (1024 ** 3),
    )

    if notify:
        if final_stats["pending_count"] == 0 and final_stats["failed_count"] == 0:
            notify_discord(
                "🎉 ASUS WebStorage → R2 全件移行完了！",
                f"すべてのファイルを `takeout-archive/{DEFAULT_R2_PREFIX}` へ移行し、サイズ検証も完了しました。",
                0x2ECC71,
                final_stats,
            )
        else:
            notify_discord(
                "⚠️ ASUS WebStorage → R2 バッチ完了（一部未完了/失敗あり）",
                f"今回バッチ: 成功 {batch_ok:,} 件 / 失敗 {batch_fail:,} 件",
                0xE67E22,
                final_stats,
            )


def main():
    parser = argparse.ArgumentParser(description="Migrate ASUS WebStorage MySyncFolder to Cloudflare R2")
    parser.add_argument("--status", action="store_true", help="Show current migration status")
    parser.add_argument("--scan-only", action="store_true", help="Only scan ASUS WebStorage and update DB")
    parser.add_argument("--skip-scan", action="store_true", help="Skip scanning and resume from existing DB")
    parser.add_argument("--workers", type=int, default=4, help="Concurrent transfer workers (default: 4)")
    parser.add_argument("--limit", type=int, default=None, help="Limit number of files to transfer")
    parser.add_argument("--retry-failed", action="store_true", help="Include previously failed files")
    parser.add_argument("--no-notify", action="store_true", help="Disable Discord notifications")
    parser.add_argument("--prefix", default=DEFAULT_R2_PREFIX, help="R2 key prefix (default: asus_webstorage/)")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    args = parser.parse_args()

    conn = init_db()
    if args.status:
        print_status(conn)
        return

    cfg = load_config(Path(args.config))
    client = AsusWebStorageClient()

    stats = get_stats(conn)
    if not args.skip_scan and (args.scan_only or stats["total_count"] == 0):
        scan_mysync(client, conn, r2_prefix=args.prefix)
        print_status(conn)
        if args.scan_only:
            return

    run_migration(
        client=client,
        conn=conn,
        r2_cfg=cfg["r2"],
        workers=args.workers,
        limit=args.limit,
        retry_failed=args.retry_failed,
        notify=not args.no_notify,
    )


if __name__ == "__main__":
    main()
