"""Unit tests for dslr_sync/dslr_router.py."""

from datetime import datetime, timezone
import hashlib
from pathlib import Path
import sqlite3
import sys
from unittest.mock import MagicMock, patch

DSLR_DIR = Path(__file__).resolve().parent.parent
if str(DSLR_DIR) not in sys.path:
    sys.path.insert(0, str(DSLR_DIR))

import dslr_router


class FakeR2Object:
    def __init__(self, key: str, content: bytes, etag: str, metadata: dict = None):
        self.key = key
        self._content = content
        self.size = len(content)
        self.e_tag = f'"{etag}"'
        self.last_modified = datetime(2026, 12, 6, 10, 0, 0, tzinfo=timezone.utc)
        self.metadata = metadata or {}
        self.deleted = False

    def load(self):
        return None

    def delete(self):
        self.deleted = True


class FakeR2Bucket:
    def __init__(self):
        self._objects = {}

    def put(self, key: str, content: bytes, etag: str = None, metadata: dict = None):
        if etag is None:
            etag = hashlib.md5(content).hexdigest()
        self._objects[key] = FakeR2Object(key, content, etag, metadata=metadata)
        return self._objects[key]

    @property
    def objects(self):
        bucket = self

        class _Collection:
            def filter(self, Prefix=""):
                return [
                    obj
                    for k, obj in sorted(bucket._objects.items())
                    if k.startswith(Prefix) and not obj.deleted
                ]

        return _Collection()

    def Object(self, key: str):
        return self._objects[key]

    def download_file(self, key: str, dest_path: str):
        Path(dest_path).write_bytes(self._objects[key]._content)


def _create_mirror_db(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(path))
    with conn:
        conn.execute(
            """
            CREATE TABLE channel_videos (
                channel_name TEXT NOT NULL,
                sync_id TEXT NOT NULL,
                youtube_video_id TEXT,
                status TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
    return conn


def test_classify_r2_key():
    assert dslr_router.classify_r2_key("inbox/2026-12-06/image/DSC0001.ARW") == "image"
    assert dslr_router.classify_r2_key("inbox/2026-12-06/image/IMG_001.CR3") == "image"
    assert dslr_router.classify_r2_key("inbox/2026-12-06/video/C0012.MP4") == "video"
    assert dslr_router.classify_r2_key("inbox/2026-12-06/video/C0012M01.XML") is None
    assert dslr_router.classify_r2_key("inbox/2026-12-06/image/._DSC0001.JPG") is None


def test_verify_local_against_etag_single_and_multipart(tmp_path: Path):
    p1 = tmp_path / "single.jpg"
    data1 = b"hello dslr world" * 100
    p1.write_bytes(data1)
    md5_1 = hashlib.md5(data1).hexdigest()
    ok, _ = dslr_router.verify_local_against_etag(p1, len(data1), md5_1)
    assert ok is True

    p2 = tmp_path / "multi.arw"
    part_size = 1024 * 1024
    data2 = b"A" * part_size + b"B" * (part_size // 2)
    p2.write_bytes(data2)
    expected_mp = dslr_router.compute_multipart_etag(p2, part_size)
    ok_mp, _ = dslr_router.verify_local_against_etag(p2, len(data2), expected_mp, explicit_part_size=part_size)
    assert ok_mp is True


def test_image_staging_and_safe_confirm_cleanup(tmp_path: Path):
    conn = dslr_router.init_router_db(tmp_path / "dslr_router.db")
    sync_dir = tmp_path / "amazon_watch"
    bucket = FakeR2Bucket()
    bucket.put("inbox/2026-12-06/image/DSC0100.ARW", b"raw-bytes")
    bucket.put("inbox/2026-12-06/image/DSC0100.JPG", b"jpg-bytes")

    assert dslr_router.discover_new_r2_items(conn, bucket) == 2
    with patch("dslr_router.send_macos_notification"):
        stats = dslr_router.stage_images_to_amazon(conn, bucket, sync_dir=sync_dir)
        assert stats["succeeded"] == 2

    dry = dslr_router.confirm_amazon_cleanup(conn, bucket, dry_run=True)
    assert dry["candidates"] == 2 and dry["deleted"] == 0
    assert (sync_dir / "2026-12-06" / "DSC0100.ARW").is_file()

    real = dslr_router.confirm_amazon_cleanup(conn, bucket, dry_run=False)
    assert real["deleted"] == 2
    assert not (sync_dir / "2026-12-06").exists()
    assert bucket.Object("inbox/2026-12-06/image/DSC0100.ARW").deleted
    conn.close()


def test_video_upload_playlists_and_ch_b_sync_gate(tmp_path: Path):
    conn = dslr_router.init_router_db(tmp_path / "dslr_router.db")
    mirror_db = tmp_path / "yt_mirror.db"
    mconn = _create_mirror_db(mirror_db)

    bucket = FakeR2Bucket()
    bucket.put("inbox/2026-12-06/video/C0042.MP4", b"video-mp4-payload")
    assert dslr_router.discover_new_r2_items(conn, bucket) == 1

    created_playlists = []
    added_items = []

    def fake_create_playlist(yt, title, description="", privacy_status="private"):
        pl_id = f"PL_{len(created_playlists) + 1}"
        created_playlists.append(title)
        return pl_id

    def fake_add_video(yt, playlist_id, video_id, position=None):
        added_items.append((playlist_id, video_id))
        return "ITEM_1"

    def fake_upload_video(**kwargs):
        assert Path(kwargs["file_path"]).is_file()
        assert kwargs["privacy_status"] == "private"
        return "YT_VID_999"

    with patch("dslr_router._get_youtube_credentials", return_value=MagicMock()), \
         patch("dslr_router._build_youtube_client", return_value=MagicMock()), \
         patch("dslr_router.fetch_all_playlists_and_items", return_value=[]), \
         patch("dslr_router.create_playlist", side_effect=fake_create_playlist), \
         patch("dslr_router.add_video_to_playlist", side_effect=fake_add_video), \
         patch("dslr_router.upload_video_to_youtube", side_effect=fake_upload_video):
        vstats = dslr_router.upload_videos_to_youtube_ch_a(
            conn, bucket, youtube_cfg={"client_secrets_file": "x", "credentials_file": "y"}
        )

    assert vstats["succeeded"] == 1
    assert created_playlists == ["2026 年の動画", "DSLR"]
    assert added_items == [("PL_1", "YT_VID_999"), ("PL_2", "YT_VID_999")]

    row = conn.execute("SELECT * FROM dslr_items").fetchone()
    c1 = dslr_router.cleanup_synced_videos_from_r2(conn, bucket, mirror_db_path=mirror_db)
    assert c1["waiting_ch_b"] == 1 and c1["deleted"] == 0

    with mconn:
        mconn.execute(
            "INSERT INTO channel_videos VALUES ('ch_b', ?, 'YT_B', 'synced', '2026-12-06T12:00:00Z')",
            (row["sync_id"],),
        )
    mconn.close()

    c2 = dslr_router.cleanup_synced_videos_from_r2(conn, bucket, mirror_db_path=mirror_db)
    assert c2["deleted"] == 1
    assert bucket.Object("inbox/2026-12-06/video/C0042.MP4").deleted
    conn.close()
