"""Comprehensive unit tests for N-channel (including 3-channel multi-account) YouTube mirroring."""

from pathlib import Path
import sqlite3
from unittest.mock import MagicMock, patch

from botocore.exceptions import ClientError

from youtube_uploader import CHUNK_SIZE, choose_chunk_size, is_quota_or_limit_error
from yt_mirror.api import append_sync_id, extract_sync_id, parse_iso8601_duration
from yt_mirror.db import get_mirror_summary, init_mirror_db
from yt_mirror.matcher import normalize_playlist_key, normalize_title, reconcile_channel_scan
from yt_mirror.syncer import (
    _compute_per_channel_limits,
    import_local_originals,
    ingest_new_videos,
    sync_channels,
)
from youtube_mirror import format_report_markdown


def test_iso8601_duration_parser():
    assert parse_iso8601_duration("PT1H2M10S") == 3730.0
    assert parse_iso8601_duration("PT45S") == 45.0
    assert parse_iso8601_duration("PT12M") == 720.0
    assert parse_iso8601_duration("P1DT2H3M4S") == 93784.0
    assert parse_iso8601_duration(None) is None
    assert parse_iso8601_duration("INVALID") is None


def test_sync_id_description_helpers():
    d1 = append_sync_id("My vacation video", "abc123def456")
    assert "[sync-id: abc123def456]" in d1
    assert extract_sync_id(d1) == "abc123def456"
    assert append_sync_id(d1, "abc123def456") == d1
    assert append_sync_id("", "id_99") == "[sync-id: id_99]"
    assert extract_sync_id("no tag here") is None


def test_normalize_quota_and_per_project_limit_allocation(tmp_path):
    assert normalize_title("  IMG_0001.MOV  ") == "img_0001"
    assert normalize_title("2024   旅行.mp4") == "2024 旅行"
    assert normalize_playlist_key("  2024 年の動画 ") == "2024 年の動画"
    assert is_quota_or_limit_error(RuntimeError("HttpError 429: rateLimitExceeded"))
    assert is_quota_or_limit_error(RuntimeError("uploadLimitExceeded"))
    assert not is_quota_or_limit_error(RuntimeError("Connection timed out"))

    small = tmp_path / "small.mp4"
    small.write_bytes(b"0" * 100)
    assert choose_chunk_size(small) == CHUNK_SIZE
    assert choose_chunk_size(small, explicit_chunk_size=4 * 1024 * 1024) == 4 * 1024 * 1024

    # ch_a & ch_b share proj_1 (80 / 2 = 40 each), ch_c has its own proj_2 (full 80)
    limits = _compute_per_channel_limits(
        ["ch_a", "ch_b", "ch_c"],
        limit_per_project=80,
        project_key_by_channel={"ch_a": "proj_1", "ch_b": "proj_1", "ch_c": "proj_2"},
    )
    assert limits == {"ch_a": 40, "ch_b": 40, "ch_c": 80}


def _make_fake_takeout_dbs(tmp_path: Path):
    photos_db = tmp_path / "photos.db"
    pconn = sqlite3.connect(str(photos_db))
    pconn.execute(
        "CREATE TABLE photos (r2_key TEXT, filename TEXT, media_type TEXT, size_bytes INTEGER, duration_sec REAL, album TEXT, taken_at TEXT)"
    )
    pconn.execute(
        "INSERT INTO photos VALUES ('takeout/2024/VID_001.mp4', 'VID_001.mp4', 'video', 12345678, 60.0, '2024', '2024-05-01')"
    )
    pconn.commit()
    pconn.close()

    hist_db = tmp_path / "sync_history.db"
    hconn = sqlite3.connect(str(hist_db))
    hconn.execute(
        "CREATE TABLE sync_history (r2_key TEXT, target TEXT, filename TEXT, status TEXT, external_id TEXT)"
    )
    hconn.execute(
        "INSERT INTO sync_history VALUES ('takeout/2024/VID_001.mp4', 'youtube', 'VID_001.mp4', 'success', 'yt_a_1')"
    )
    hconn.commit()
    hconn.close()
    return hist_db, photos_db


def test_reconcile_three_channels_and_ambiguity(tmp_path):
    conn = init_mirror_db(tmp_path / "yt_mirror.db")
    hist_db, photos_db = _make_fake_takeout_dbs(tmp_path)

    # Channel A (Google Account 1 - Main)
    reconcile_channel_scan(
        conn,
        "ch_a",
        {"channel_id": "UC_AAA", "title": "Channel A", "uploads_playlist_id": "UU_AAA", "video_count": 3},
        [
            {"video_id": "yt_a_1", "title": "VID_001", "description": "Takeout video", "duration_sec": 60.0},
            {"video_id": "yt_a_2", "title": "Shared Trip", "description": "Trip clip", "duration_sec": 120.0},
            {"video_id": "yt_a_3", "title": "Duplicate Name", "description": "Short", "duration_sec": 30.0},
        ],
        [
            {
                "playlist_id": "PL_A_2024",
                "title": "2024 年の動画",
                "description": "",
                "items": [
                    {"item_id": "PLI_A1", "video_id": "yt_a_1", "position": 0},
                    {"item_id": "PLI_A2", "video_id": "yt_a_2", "position": 1},
                ],
            }
        ],
        sync_history_db=hist_db,
        photos_db=photos_db,
        asus_db=tmp_path / "none.db",
    )

    # Channel B (Google Account 1 - Brand)
    res_b = reconcile_channel_scan(
        conn,
        "ch_b",
        {"channel_id": "UC_BBB", "title": "Channel B", "uploads_playlist_id": "UU_BBB", "video_count": 3},
        [
            {"video_id": "yt_b_2", "title": "Shared Trip.mp4", "description": "", "duration_sec": 121.0},
            {"video_id": "yt_b_only", "title": "Big Concert 4K", "description": "", "duration_sec": 3600.0},
            {"video_id": "yt_b_amb", "title": "Duplicate Name", "description": "Long", "duration_sec": 500.0},
        ],
        [
            {
                "playlist_id": "PL_B_LIVE",
                "title": "Live Concerts",
                "description": "",
                "items": [{"item_id": "PLI_B1", "video_id": "yt_b_only", "position": 0}],
            }
        ],
        sync_history_db=hist_db,
        photos_db=photos_db,
        asus_db=tmp_path / "none.db",
    )
    assert res_b["matched_existing"] == 1
    assert res_b["ambiguous"] == 1

    # Channel C (Separate Google Account 2)
    res_c = reconcile_channel_scan(
        conn,
        "ch_c",
        {"channel_id": "UC_CCC", "title": "Channel C (Sub Account)", "uploads_playlist_id": "UU_CCC", "video_count": 2},
        [
            {"video_id": "yt_c_2", "title": "Shared Trip", "description": "", "duration_sec": 120.5},
            {"video_id": "yt_c_only", "title": "Sub Account Exclusive", "description": "", "duration_sec": 90.0},
        ],
        [
            {
                "playlist_id": "PL_C_2024",
                "title": "2024 年の動画",
                "description": "",
                "items": [{"item_id": "PLI_C2", "video_id": "yt_c_2", "position": 0}],
            }
        ],
        sync_history_db=hist_db,
        photos_db=photos_db,
        asus_db=tmp_path / "none.db",
    )
    assert res_c["matched_existing"] == 1  # Shared Trip matched across all 3 channels!

    s = get_mirror_summary(conn)
    assert s["channel_names"] == ["ch_a", "ch_b", "ch_c"]
    assert s["total_master"] == 6  # 3(A) + 2(B new) + 1(C new)
    assert s["all_synced"] == 1    # Shared Trip is on all 3 channels
    assert s["per_channel"]["ch_a"]["synced"] == 3
    assert s["per_channel"]["ch_b"]["synced"] == 3
    assert s["per_channel"]["ch_c"]["synced"] == 2
    assert s["per_channel"]["ch_b"]["ready"] == 1  # VID_001 from R2
    assert s["per_channel"]["ch_c"]["ready"] == 1  # VID_001 from R2
    assert s["playlists"]["total_playlists"] == 2
    assert s["per_channel"]["ch_a"]["playlists_missing"] == 1
    assert s["per_channel"]["ch_b"]["playlists_missing"] == 1
    assert s["per_channel"]["ch_c"]["playlists_missing"] == 1

    md = format_report_markdown(conn)
    assert "ch_c" in md
    assert "Sub Account Exclusive" in md
    conn.close()


def test_import_originals_and_three_channel_full_sync(tmp_path):
    conn = init_mirror_db(tmp_path / "yt_mirror.db")
    hist_db, photos_db = _make_fake_takeout_dbs(tmp_path)

    reconcile_channel_scan(
        conn,
        "ch_a",
        {"channel_id": "UC_A", "title": "Ch A", "uploads_playlist_id": "UU_A", "video_count": 1},
        [{"video_id": "yt_a_1", "title": "VID_001", "description": "Desc A", "duration_sec": 60.0}],
        [{"playlist_id": "PL_A_1", "title": "2024 年の動画", "description": "", "items": [{"item_id": "IA1", "video_id": "yt_a_1", "position": 0}]}],
        sync_history_db=hist_db,
        photos_db=photos_db,
        asus_db=tmp_path / "none.db",
    )
    reconcile_channel_scan(
        conn,
        "ch_b",
        {"channel_id": "UC_B", "title": "Ch B", "uploads_playlist_id": "UU_B", "video_count": 1},
        [{"video_id": "yt_b_1", "title": "Big Concert 4K", "description": "Desc B", "duration_sec": 3600.0}],
        [{"playlist_id": "PL_B_1", "title": "Live Concerts", "description": "", "items": [{"item_id": "IB1", "video_id": "yt_b_1", "position": 0}]}],
        sync_history_db=hist_db,
        photos_db=photos_db,
        asus_db=tmp_path / "none.db",
    )
    reconcile_channel_scan(
        conn,
        "ch_c",
        {"channel_id": "UC_C", "title": "Ch C", "uploads_playlist_id": "UU_C", "video_count": 0},
        [],
        [],
        sync_history_db=hist_db,
        photos_db=photos_db,
        asus_db=tmp_path / "none.db",
    )

    rec_dir = tmp_path / "takeout_b"
    rec_dir.mkdir()
    orig_file = rec_dir / "Big Concert 4K.mp4"
    orig_file.write_bytes(b"fake-video-bytes-12345")

    r2_cfg = {"endpoint_url": "https://r2", "access_key_id": "k", "secret_access_key": "s", "bucket": "test-bucket"}
    fake_s3 = MagicMock()
    fake_s3._uploaded = set()

    def fake_head(Bucket, Key):
        if Key in fake_s3._uploaded:
            return {"ContentLength": orig_file.stat().st_size, "ETag": '"etag123"'}
        raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

    fake_s3.head_object.side_effect = fake_head
    fake_s3.upload_file.side_effect = lambda f, b, k, Config=None: fake_s3._uploaded.add(k)
    fake_s3.download_file.side_effect = lambda Bucket, Key, Filename: Path(Filename).write_bytes(b"downloaded")

    with patch("yt_mirror.syncer.get_s3_client", return_value=fake_s3):
        imp_res = import_local_originals(conn, rec_dir, r2_cfg, r2_prefix="youtube_ch_b/")
        assert imp_res["linked_existing"] == 1

    counters = {"pl": 0, "item": 0, "vid": 0}

    def fake_create_pl(yt, title, description="", privacy_status="private"):
        counters["pl"] += 1
        return f"PL_NEW_{counters['pl']}"

    def fake_add_item(yt, playlist_id, video_id, position=None):
        counters["item"] += 1
        return f"ITEM_NEW_{counters['item']}"

    def fake_upload_vid(creds, file_path, title="", description="", privacy_status="private"):
        assert "[sync-id:" in description
        counters["vid"] += 1
        return f"YT_NEW_{counters['vid']}"

    with patch("yt_mirror.syncer.get_s3_client", return_value=fake_s3), \
         patch("yt_mirror.syncer._build_youtube_client", return_value=MagicMock()), \
         patch("yt_mirror.syncer.create_playlist", side_effect=fake_create_pl), \
         patch("yt_mirror.syncer.add_video_to_playlist", side_effect=fake_add_item), \
         patch("yt_mirror.syncer.upload_video_to_youtube", side_effect=fake_upload_vid):
        sync_res = sync_channels(
            conn=conn,
            r2_cfg=r2_cfg,
            credentials_by_channel={"ch_a": MagicMock(), "ch_b": MagicMock(), "ch_c": MagicMock()},
            targets=["ch_a", "ch_b", "ch_c"],
            limit=20,
            delay_sec=0,
            project_key_by_channel={"ch_a": "p1", "ch_b": "p1", "ch_c": "p2"},
        )

    assert sync_res["ch_a"]["videos"]["uploaded"] == 1
    assert sync_res["ch_b"]["videos"]["uploaded"] == 1
    assert sync_res["ch_c"]["videos"]["uploaded"] == 2
    assert sync_res["ch_c"]["playlists_created"]["created"] == 2
    assert sync_res["ch_c"]["playlist_items"]["added"] == 2

    post = get_mirror_summary(conn)
    assert post["all_synced"] == 2
    assert post["playlists"]["all_playlists"] == 2
    for ch in ("ch_a", "ch_b", "ch_c"):
        assert post["per_channel"][ch]["ready"] == 0
        assert post["per_channel"][ch]["playlists_missing"] == 0
        assert post["per_channel"][ch]["playlist_items_missing"] == 0
    conn.close()


def test_phase5_three_channel_unified_ingest(tmp_path):
    conn = init_mirror_db(tmp_path / "yt_mirror.db")
    vid = tmp_path / "new_vlog.mp4"
    vid.write_bytes(b"brand-new-vlog-content")

    r2_cfg = {"endpoint_url": "https://r2", "access_key_id": "k", "secret_access_key": "s", "bucket": "b"}
    fake_s3 = MagicMock()
    fake_s3._uploaded = set()

    def fake_head(Bucket, Key):
        if Key in fake_s3._uploaded:
            return {"ContentLength": vid.stat().st_size, "ETag": '"e1"'}
        raise ClientError({"Error": {"Code": "404"}}, "HeadObject")

    fake_s3.head_object.side_effect = fake_head
    fake_s3.upload_file.side_effect = lambda f, b, k, Config=None: fake_s3._uploaded.add(k)
    fake_s3.download_file.side_effect = lambda Bucket, Key, Filename: Path(Filename).write_bytes(b"brand-new-vlog-content")

    with patch("yt_mirror.syncer.get_s3_client", return_value=fake_s3), \
         patch("yt_mirror.syncer._build_youtube_client", return_value=MagicMock()), \
         patch("yt_mirror.syncer.create_playlist", side_effect=["PL_A", "PL_B", "PL_C"]), \
         patch("yt_mirror.syncer.add_video_to_playlist", side_effect=["ITM_A", "ITM_B", "ITM_C"]), \
         patch("yt_mirror.syncer.upload_video_to_youtube", side_effect=["VID_A", "VID_B", "VID_C"]):
        out = ingest_new_videos(
            conn=conn,
            input_path=vid,
            r2_cfg=r2_cfg,
            credentials_by_channel={"ch_a": MagicMock(), "ch_b": MagicMock(), "ch_c": MagicMock()},
            playlist_title="2026 年の動画",
        )

    assert out["ingested_to_r2"] == 1
    s = get_mirror_summary(conn)
    assert s["total_master"] == 1
    assert s["all_synced"] == 1
    assert s["playlists"]["all_playlists"] == 1
    conn.close()


def _write_client_secret(path: Path, project_id: str, client_id: str) -> Path:
    import json

    path.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": client_id,
                    "project_id": project_id,
                    "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "client_secret": "dummy-secret",
                }
            }
        ),
        encoding="utf-8",
    )
    return path


def _write_minimal_config(path: Path) -> dict:
    import json

    data = {
        "r2": {
            "endpoint_url": "https://r2.example.com",
            "access_key_id": "k",
            "secret_access_key": "s",
            "bucket": "b",
        },
        "youtube": {
            "client_secrets_file": "client_secret.json",
            "credentials_file": "youtube_credentials.json",
        },
        "amazon_photos": {
            "access_token": "tok",
            "upload_endpoint": "https://amazon.example.com",
        },
    }
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return data


def test_inspect_client_secrets_and_credentials(tmp_path):
    import json
    import pytest
    from youtube_uploader import inspect_client_secrets, inspect_credentials_file

    sec = _write_client_secret(tmp_path / "client_secret_sub.json", "proj-sub", "cid-sub-123")
    meta = inspect_client_secrets(sec)
    assert meta["project_id"] == "proj-sub"
    assert meta["client_id"] == "cid-sub-123"
    assert meta["client_type"] == "installed"

    with pytest.raises(FileNotFoundError):
        inspect_client_secrets(tmp_path / "missing.json")

    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"unexpected": {}}), encoding="utf-8")
    with pytest.raises(ValueError):
        inspect_client_secrets(bad)

    tok = tmp_path / "youtube_credentials_ch_c.json"
    tok.write_text(json.dumps({"client_id": "cid-sub-123", "refresh_token": "rt-1"}), encoding="utf-8")
    tmeta = inspect_credentials_file(tok)
    assert tmeta["exists"] is True
    assert tmeta["client_id"] == "cid-sub-123"
    assert tmeta["has_refresh_token"] is True


def test_add_separate_google_account_channel_persists_config_and_db(tmp_path, monkeypatch):
    import json
    from youtube_mirror import cmd_auth, discover_channel_names, suggest_next_channel_name

    ws = tmp_path / "workspace"
    ws.mkdir()
    monkeypatch.chdir(ws)
    cfg_path = ws / "config.json"
    cfg = _write_minimal_config(cfg_path)
    _write_client_secret(ws / "client_secret.json", "proj-main", "cid-main")

    # External client_secret downloaded outside the workspace (e.g. ~/Downloads)
    ext_dir = tmp_path / "external_downloads"
    ext_dir.mkdir()
    ext_secret = _write_client_secret(ext_dir / "client_secret_other_gcp.json", "proj-other", "cid-other")

    conn = init_mirror_db(ws / "yt_mirror.db")
    assert suggest_next_channel_name(discover_channel_names(cfg, conn)) == "ch_c"

    captured_kwargs = {}

    def fake_get_creds(ch_cfg, interactive=True, force_reauth=False, open_browser=True, login_hint=None):
        captured_kwargs["ch_cfg"] = dict(ch_cfg)
        captured_kwargs["open_browser"] = open_browser
        captured_kwargs["login_hint"] = login_hint
        Path(ch_cfg["credentials_file"]).write_text(
            json.dumps({"client_id": "cid-other", "refresh_token": "rt-other"}),
            encoding="utf-8",
        )
        return MagicMock()

    fake_info = {
        "channel_id": "UC_SUB_999",
        "title": "Sub Account Channel",
        "custom_url": "@subchan",
        "uploads_playlist_id": "UU_SUB_999",
        "video_count": 42,
    }

    with patch("youtube_mirror._get_youtube_credentials", side_effect=fake_get_creds), \
         patch("youtube_mirror.get_channel_info", return_value=fake_info):
        res = cmd_auth(
            cfg,
            conn,
            "ch_c",
            explicit_client_secrets=str(ext_secret),
            account_label="sub@gmail.com",
            open_browser=False,
            config_path=cfg_path,
        )

    assert res["saved"] is True
    assert res["gcp_project_id"] == "proj-other"
    assert captured_kwargs["open_browser"] is False
    assert captured_kwargs["login_hint"] == "sub@gmail.com"

    # External secret should have been copied into workspace as client_secret_ch_c.json
    assert (ws / "client_secret_ch_c.json").is_file()

    # config.json should have youtube_channels.ch_c persisted
    saved_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    ch_entry = saved_cfg["youtube_channels"]["ch_c"]
    assert ch_entry["client_secrets_file"] == "client_secret_ch_c.json"
    assert ch_entry["credentials_file"] == "youtube_credentials_ch_c.json"
    assert ch_entry["account_label"] == "sub@gmail.com"
    assert ch_entry["enabled"] is True

    # DB channels table should immediately record metadata
    row = conn.execute("SELECT * FROM channels WHERE channel_name = 'ch_c'").fetchone()
    assert row["channel_id"] == "UC_SUB_999"
    assert row["account_label"] == "sub@gmail.com"
    assert row["gcp_project_id"] == "proj-other"
    conn.close()


def test_duplicate_channel_id_guard_and_channel_lifecycle(tmp_path, monkeypatch, capsys):
    import json
    from yt_mirror.db import upsert_channel, upsert_video_master, upsert_channel_video
    from youtube_mirror import (
        cmd_auth,
        cmd_channels,
        cmd_remove_channel,
        cmd_set_channel_enabled,
        discover_channel_names,
    )

    monkeypatch.chdir(tmp_path)
    cfg_path = tmp_path / "config.json"
    cfg = _write_minimal_config(cfg_path)
    _write_client_secret(tmp_path / "client_secret.json", "proj-main", "cid-main")

    conn = init_mirror_db(tmp_path / "yt_mirror.db")
    upsert_channel(
        conn,
        "ch_a",
        {"channel_id": "UC_MAIN", "title": "Main Channel", "uploads_playlist_id": "UU_MAIN", "video_count": 5},
        account_label="main@gmail.com",
        gcp_project_id="proj-main",
    )

    # Attempt to auth ch_c but accidentally picking Main Channel again -> must guard & back up token
    def fake_get_creds(ch_cfg, **_kw):
        Path(ch_cfg["credentials_file"]).write_text(
            json.dumps({"client_id": "cid-main", "refresh_token": "rt-dup"}),
            encoding="utf-8",
        )
        return MagicMock()

    with patch("youtube_mirror._get_youtube_credentials", side_effect=fake_get_creds), \
         patch("youtube_mirror.get_channel_info", return_value={"channel_id": "UC_MAIN", "title": "Main Channel", "video_count": 5}):
        res = cmd_auth(cfg, conn, "ch_c", config_path=cfg_path)

    assert res["saved"] is False
    assert res["duplicate_of"] == "ch_a"
    assert not (tmp_path / "youtube_credentials_ch_c.json").exists()
    assert (tmp_path / "youtube_credentials_ch_c.json.duplicate.bak").is_file()
    assert "ch_c" not in json.loads(cfg_path.read_text(encoding="utf-8")).get("youtube_channels", {})

    # Now register a genuine distinct ch_c, then disable, inspect --channels, and remove with --purge-db
    with patch("youtube_mirror._get_youtube_credentials", side_effect=fake_get_creds), \
         patch("youtube_mirror.get_channel_info", return_value={"channel_id": "UC_SUB", "title": "Sub Channel", "video_count": 1}):
        ok = cmd_auth(cfg, conn, "ch_c", account_label="sub@gmail.com", config_path=cfg_path)
    assert ok["saved"] is True

    upsert_video_master(conn, "sid_keep", "Keep Me", r2_key="takeout/keep.mp4")
    upsert_channel_video(conn, "ch_c", "sid_keep", status="synced", youtube_video_id="yt_sub_1")

    # Disable ch_c -> excluded from active discovery, still visible in include_disabled
    cmd_set_channel_enabled(cfg_path, cfg, "ch_c", enabled=False)
    assert "ch_c" not in discover_channel_names(cfg, conn, include_disabled=False)
    assert "ch_c" in discover_channel_names(cfg, conn, include_disabled=True)

    # --channels output shows disabled status and account label
    with patch("youtube_mirror._get_youtube_credentials", return_value=MagicMock()), \
         patch("youtube_mirror.get_channel_info", return_value={"channel_id": "UC_SUB", "title": "Sub Channel", "video_count": 1}):
        cmd_channels(cfg, conn)
    out = capsys.readouterr().out
    assert "[ch_c] [DISABLED]" in out
    assert "account=sub@gmail.com" in out

    # Re-enable then remove with purge_db=True (must preserve videos_master)
    cmd_set_channel_enabled(cfg_path, cfg, "ch_c", enabled=True)
    assert "ch_c" in discover_channel_names(cfg, conn, include_disabled=False)

    rem = cmd_remove_channel(cfg_path, cfg, conn, "ch_c", purge_db=True)
    assert rem["removed_from_config"] is True
    assert not (tmp_path / "youtube_credentials_ch_c.json").exists()
    assert (tmp_path / "youtube_credentials_ch_c.json.removed.bak").is_file()
    assert conn.execute("SELECT COUNT(*) FROM channels WHERE channel_name = 'ch_c'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM videos_master WHERE sync_id = 'sid_keep'").fetchone()[0] == 1
    conn.close()


def test_legacy_channels_table_migration(tmp_path):
    db_path = tmp_path / "legacy.db"
    raw = sqlite3.connect(str(db_path))
    raw.execute(
        """
        CREATE TABLE channels (
            channel_name TEXT PRIMARY KEY,
            channel_id TEXT NOT NULL,
            title TEXT NOT NULL,
            custom_url TEXT,
            uploads_playlist_id TEXT,
            video_count INTEGER DEFAULT 0,
            last_scanned_at TEXT NOT NULL
        )
        """
    )
    raw.execute(
        "INSERT INTO channels VALUES ('ch_a', 'UC_A', 'Legacy A', '', 'UU_A', 10, '2026-01-01T00:00:00Z')"
    )
    raw.commit()
    raw.close()

    conn = init_mirror_db(db_path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(channels)").fetchall()}
    assert "account_label" in cols
    assert "gcp_project_id" in cols
    row = conn.execute("SELECT * FROM channels WHERE channel_name = 'ch_a'").fetchone()
    assert row["title"] == "Legacy A"
    conn.close()


def test_bridge_youtube_channel_target_resolution():
    from bridge import _resolve_bridge_youtube_targets

    cfg = {
        "youtube": {
            "client_secrets_file": "client_secret.json",
            "credentials_file": "youtube_credentials.json",
        },
        "youtube_channels": {
            "ch_a": {
                "client_secrets_file": "client_secret.json",
                "credentials_file": "youtube_credentials.json",
                "enabled": True,
            },
            "ch_c": {
                "client_secrets_file": "client_secret_ch_c.json",
                "credentials_file": "youtube_credentials_ch_c.json",
                "enabled": True,
            },
            "ch_old": {
                "client_secrets_file": "client_secret_old.json",
                "credentials_file": "youtube_credentials_old.json",
                "enabled": False,
            },
        },
    }

    single = _resolve_bridge_youtube_targets(cfg, "ch_c")
    assert [n for n, _ in single] == ["ch_c"]
    assert single[0][1]["client_secrets_file"] == "client_secret_ch_c.json"

    multi = _resolve_bridge_youtube_targets(cfg, "ch_a, ch_c")
    assert [n for n, _ in multi] == ["ch_a", "ch_c"]

    all_enabled = _resolve_bridge_youtube_targets(cfg, "all")
    assert [n for n, _ in all_enabled] == ["ch_a", "ch_c"]
