"""Unit tests for organize_r2 and sync_media."""

import sqlite3
from pathlib import Path
from organize_r2 import compute_organized_key, generate_manifest
from sync_media import init_history_db, record_sync_result, get_synced_keys


def test_compute_organized_key_video():
    # Video in general year folder -> 動画/timeline/YYYY/MM/
    key = compute_organized_key(
        r2_key="takeout/2021/vid.mp4",
        filename="vid.mp4",
        album="2021 年の写真",
        year=2021,
        month=8,
        media_type="video",
    )
    assert key == "動画/timeline/2021/08/vid.mp4"

    # Video in custom album -> 動画/albums/AlbumName/
    key2 = compute_organized_key(
        r2_key="takeout/Wedding/vid.mp4",
        filename="vid.mp4",
        album="20220504-結婚式",
        year=2022,
        month=5,
        media_type="video",
    )
    assert key2 == "動画/albums/20220504-結婚式/vid.mp4"


def test_compute_organized_key_image():
    # Image in custom album -> 画像/albums/AlbumName/
    key = compute_organized_key(
        r2_key="takeout/Camp/photo.jpg",
        filename="photo.jpg",
        album="湖畔キャンプ",
        year=2020,
        month=11,
        media_type="image",
    )
    assert key == "画像/albums/湖畔キャンプ/photo.jpg"

    # Image in general folder -> 画像/timeline/YYYY/MM/
    key2 = compute_organized_key(
        r2_key="takeout/2019/photo.jpg",
        filename="photo.jpg",
        album="Photos from 2019",
        year=2019,
        month=4,
        media_type="image",
    )
    assert key2 == "画像/timeline/2019/04/photo.jpg"


def test_compute_organized_key_english_roots():
    key = compute_organized_key(
        r2_key="takeout/2020/vid.mp4",
        filename="vid.mp4",
        album="2020 年の写真",
        year=2020,
        month=3,
        media_type="video",
        use_english_roots=True,
    )
    assert key == "videos/timeline/2020/03/vid.mp4"

    key2 = compute_organized_key(
        r2_key="takeout/2020/img.jpg",
        filename="img.jpg",
        album="2020 年の写真",
        year=2020,
        month=3,
        media_type="image",
        use_english_roots=True,
    )
    assert key2 == "images/timeline/2020/03/img.jpg"


def test_sync_history_db(tmp_path, monkeypatch):
    test_db = tmp_path / "sync_history.db"
    monkeypatch.setattr("sync_media.HISTORY_DB_PATH", test_db)

    conn = init_history_db()
    assert get_synced_keys(conn, "youtube") == set()

    record_sync_result(
        conn,
        r2_key="動画/timeline/2024/01/test.mp4",
        target="youtube",
        filename="test.mp4",
        media_type="video",
        status="success",
        external_id="yt_12345",
    )

    synced = get_synced_keys(conn, "youtube")
    assert "動画/timeline/2024/01/test.mp4" in synced
    assert get_synced_keys(conn, "amazon") == set()
