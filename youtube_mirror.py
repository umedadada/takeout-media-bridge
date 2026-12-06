#!/usr/bin/env python3
"""N-channel YouTube backup & playlist mirroring CLI (Phase 1 - Phase 5).

Supports any number of YouTube channels across the same Google account (brand accounts)
and/or separate Google accounts (e.g. ch_a, ch_b, ch_c, ...), including separate GCP
OAuth projects for independent daily upload quotas.

Commands:
  # Phase 1: Add / authenticate a channel (same or different Google account)
  .venv/bin/python youtube_mirror.py --add-channel ch_c --account sub@gmail.com --no-browser
  .venv/bin/python youtube_mirror.py --add-channel ch_c --client-secrets ~/Downloads/client_secret_sub.json --account sub@gmail.com --scan-after-auth
  .venv/bin/python youtube_mirror.py --auth ch_b
  .venv/bin/python youtube_mirror.py --channels
  .venv/bin/python youtube_mirror.py --disable-channel ch_c
  .venv/bin/python youtube_mirror.py --enable-channel ch_c
  .venv/bin/python youtube_mirror.py --remove-channel ch_c --purge-db

  # Phase 1: Scan videos & playlists from all configured channels into data/yt_mirror.db
  .venv/bin/python youtube_mirror.py --scan
  .venv/bin/python youtube_mirror.py --scan --only ch_c

  # Phase 2: Inspect diff status & export Markdown audit report
  .venv/bin/python youtube_mirror.py --status
  .venv/bin/python youtube_mirror.py --report --output data/yt_mirror_report.md

  # Phase 3: Import recovered local originals (e.g. Google Takeout) into R2 & link
  .venv/bin/python youtube_mirror.py --import-originals ~/Downloads/takeout_yt --prefix youtube_originals/

  # Phase 4: Sync missing playlists, videos, and playlist items across all (or specific) channels
  .venv/bin/python youtube_mirror.py --sync --dry-run
  .venv/bin/python youtube_mirror.py --sync --target all --limit 85 --delay 15
  .venv/bin/python youtube_mirror.py --sync --target ch_b,ch_c --playlists-only

  # Phase 5: Unified ingest (store in R2 master + upload to ALL channels + add to playlist)
  .venv/bin/python youtube_mirror.py --ingest /path/to/video_or_dir --playlist "2026 年の動画"
"""

import argparse
import json
import logging
from pathlib import Path
import shutil
import sqlite3
import string
import sys
from typing import Any, Dict, List, Optional, Tuple

from config import (
    load_config,
    remove_youtube_channel_config,
    resolve_youtube_channel_config,
    save_youtube_channel_config,
    validate_channel_name,
)
from youtube_uploader import (
    _build_youtube_client,
    _get_youtube_credentials,
    get_channel_info,
    inspect_client_secrets,
    inspect_credentials_file,
)
from yt_mirror.api import fetch_all_channel_videos, fetch_all_playlists_and_items, fetch_channel_profile
from yt_mirror.db import (
    DEFAULT_DB_PATH,
    delete_channel,
    get_mirror_summary,
    init_mirror_db,
    list_registered_channels,
    upsert_channel,
)
from yt_mirror.matcher import reconcile_channel_scan
from yt_mirror.syncer import import_local_originals, ingest_new_videos, sync_channels

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("youtube_mirror")


def suggest_next_channel_name(existing_names: List[str]) -> str:
    """Return the next unused default channel slot name (ch_a, ch_b, ch_c, ...)."""
    used = set(existing_names)
    for letter in string.ascii_lowercase:
        candidate = f"ch_{letter}"
        if candidate not in used:
            return candidate
    idx = 27
    while f"ch_{idx}" in used:
        idx += 1
    return f"ch_{idx}"


def discover_channel_names(
    cfg: dict,
    conn: Optional[sqlite3.Connection] = None,
    include_disabled: bool = False,
    base_dir: Optional[Path] = None,
) -> List[str]:
    """Discover all configured/registered channel names (ch_a, ch_b, ch_c, ...)."""
    names = {"ch_a", "ch_b"}
    channels_cfg = cfg.get("youtube_channels") or {}
    names.update(channels_cfg.keys())
    if conn is not None:
        names.update(list_registered_channels(conn))
    # Also detect youtube_credentials_<name>.json files in workspace
    search_root = Path(base_dir) if base_dir is not None else Path(".")
    for p in search_root.glob("youtube_credentials_*.json"):
        suffix = p.stem[len("youtube_credentials_") :]
        if suffix and not suffix.endswith(".bak"):
            names.add(suffix)
    if not include_disabled:
        names = {
            n
            for n in names
            if bool((channels_cfg.get(n) or {}).get("enabled", True))
        }
    return sorted(names)


def get_channel_auth_config(
    cfg: dict,
    channel_name: str,
    explicit_client_secrets: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> dict:
    """Resolve client_secrets_file, credentials_file, account_label, and enabled for *channel_name*."""
    return resolve_youtube_channel_config(
        cfg,
        channel_name,
        explicit_client_secrets=explicit_client_secrets,
        base_dir=base_dir,
    )


def _extract_project_id(client_secrets_path: str) -> str:
    try:
        return inspect_client_secrets(client_secrets_path)["project_id"]
    except Exception:
        try:
            data = json.loads(Path(client_secrets_path).read_text(encoding="utf-8"))
            section = data.get("installed") or data.get("web") or {}
            return str(section.get("project_id") or Path(client_secrets_path).resolve())
        except Exception:
            return str(client_secrets_path)


def _prepare_client_secrets_file(
    channel_name: str,
    explicit_client_secrets: str,
    copy_to_workspace: bool = True,
    workspace_dir: Optional[Path] = None,
) -> str:
    """Validate *explicit_client_secrets* and optionally copy external JSON into workspace."""
    info = inspect_client_secrets(explicit_client_secrets)
    src = Path(info["path"]).resolve()
    root = (Path(workspace_dir) if workspace_dir is not None else Path(".")).resolve()

    if not copy_to_workspace:
        return str(src)

    # Keep relative path if already inside workspace
    try:
        rel = src.relative_to(root)
        return str(rel)
    except ValueError:
        pass

    dest = root / f"client_secret_{channel_name}.json"
    shutil.copy2(src, dest)
    logger.info("Copied client secrets from %s to %s", src, dest)
    return str(dest if workspace_dir is not None else dest.name)


def load_available_credentials(
    cfg: dict,
    conn: sqlite3.Connection,
    interactive: bool = False,
    base_dir: Optional[Path] = None,
) -> Tuple[Dict[str, object], Dict[str, str]]:
    """Return (channel_name -> Credentials, channel_name -> gcp_project_key) for enabled channels."""
    creds_map: Dict[str, object] = {}
    project_map: Dict[str, str] = {}
    for ch in discover_channel_names(cfg, conn, include_disabled=False, base_dir=base_dir):
        ch_cfg = get_channel_auth_config(cfg, ch, base_dir=base_dir)
        cred_path = Path(ch_cfg["credentials_file"])
        if cred_path.is_file() or interactive:
            try:
                creds_map[ch] = _get_youtube_credentials(ch_cfg, interactive=interactive)
                project_map[ch] = _extract_project_id(str(ch_cfg["client_secrets_file"]))
            except Exception as exc:
                logger.warning("Could not load credentials for %s (%s): %s", ch, cred_path, exc)
    return creds_map, project_map


def cmd_auth(
    cfg: dict,
    conn: sqlite3.Connection,
    channel_name: str,
    explicit_client_secrets: Optional[str] = None,
    account_label: Optional[str] = None,
    login_hint: Optional[str] = None,
    open_browser: bool = True,
    copy_client_secrets: bool = True,
    config_path: Optional[Path] = None,
    save_config: bool = True,
    allow_duplicate_channel: bool = False,
    workspace_dir: Optional[Path] = None,
) -> Dict[str, Any]:
    """Run interactive OAuth login for *channel_name* (same or separate Google account).

    Validates the client secrets file, runs OAuth with account/channel selection,
    checks for duplicate ``channel_id`` collisions, persists the channel entry to
    ``config.json`` (under ``youtube_channels``), and registers it in ``yt_mirror.db``.
    """
    channel_name = validate_channel_name(channel_name)

    resolved_explicit_secret: Optional[str] = None
    if explicit_client_secrets:
        resolved_explicit_secret = _prepare_client_secrets_file(
            channel_name,
            explicit_client_secrets,
            copy_to_workspace=copy_client_secrets,
            workspace_dir=workspace_dir,
        )

    ch_cfg = get_channel_auth_config(
        cfg,
        channel_name,
        explicit_client_secrets=resolved_explicit_secret,
        base_dir=workspace_dir,
    )
    secret_info = inspect_client_secrets(str(ch_cfg["client_secrets_file"]))
    resolved_account = account_label if account_label is not None else str(ch_cfg.get("account_label") or "")
    effective_login_hint = login_hint
    if not effective_login_hint and "@" in resolved_account:
        effective_login_hint = resolved_account

    print(f"🔐 Starting OAuth login for '{channel_name}'")
    print(f"   Client Secrets : {ch_cfg['client_secrets_file']} (GCP project: {secret_info['project_id']})")
    print(f"   Token Output   : {ch_cfg['credentials_file']}")
    if resolved_account:
        print(f"   Account Label  : {resolved_account}")
    if not open_browser:
        print("   Browser Mode   : --no-browser (表示されるURLを別Googleアカウントのブラウザ/シークレットウィンドウで開いてください)")
    print("   ブラウザが開いたら、対象の Google アカウントおよび YouTube チャンネルを選択してください。")
    print("   ※ 別 Google アカウントで『アクセスをブロック(403 / access_denied)』が出る場合は、")
    print("     (A) 既存 GCP Console の「OAuth 同意画面 → テストユーザー」にそのメールを追加するか、")
    print("     (B) 別 Google アカウントの GCP プロジェクトで Desktop 用 OAuth クライアント JSON を作成し、")
    print("         `--client-secrets <path>` で指定してください（日次クォータも別枠になります）。")

    try:
        creds = _get_youtube_credentials(
            ch_cfg,
            interactive=True,
            force_reauth=True,
            open_browser=open_browser,
            login_hint=effective_login_hint,
        )
        info = get_channel_info(creds)
    except Exception as exc:
        err = str(exc)
        if "access_denied" in err or "403" in err:
            print(
                "\n❌ OAuth アクセスが拒否されました (403 / access_denied)。\n"
                "   別 Google アカウントを使う場合は以下のどちらかを実施してください:\n"
                "   1) 現在の GCP プロジェクトの『Google Auth Platform → 対象(テストユーザー)』に対象メールアドレスを追加\n"
                "   2) 別 Google アカウント側で GCP プロジェクトを作成し、YouTube Data API v3 を有効化 → "
                "デスクトップアプリ用 OAuth クライアント JSON をダウンロードし、`--client-secrets` で指定\n"
            )
        elif "No YouTube channel found" in err:
            print(
                "\n❌ この Google アカウントにはまだ YouTube チャンネルが作成されていません。\n"
                "   YouTube (https://www.youtube.com/) に該当アカウントでログインしてチャンネルを作成してから再実行してください。\n"
            )
        raise

    print(f"✅ Authenticated '{channel_name}':")
    print(f"   Title      : {info['title']}")
    print(f"   Channel ID : {info['channel_id']}")
    print(f"   Videos     : {info['video_count']}")
    print(f"   GCP Proj   : {secret_info['project_id']}")

    # Warn/guard if same channel_id as any other registered channel
    cur = conn.cursor()
    cur.execute(
        "SELECT channel_name, title FROM channels WHERE channel_id = ? AND channel_name != ?",
        (info["channel_id"], channel_name),
    )
    dup = cur.fetchone()
    if dup and not allow_duplicate_channel:
        cred_path = Path(str(ch_cfg["credentials_file"]))
        backup_path = cred_path.with_suffix(cred_path.suffix + ".duplicate.bak")
        if cred_path.is_file():
            cred_path.replace(backup_path)
        print(
            f"⚠️  WARNING: '{channel_name}' has the SAME channel_id ({info['channel_id']}) as '{dup['channel_name']}' ('{dup['title']}').\n"
            f"    誤登録を防ぐため、config.json / DB への登録をスキップしました（トークンは {backup_path.name} に退避）。\n"
            f"    別の Google アカウント / YouTube チャンネルを選択して再度 `--add-channel {channel_name} --no-browser` を実行してください。\n"
            f"    （意図的に重複登録する場合は `--allow-duplicate-channel` を指定してください）"
        )
        return {
            "channel_name": channel_name,
            "channel_id": info["channel_id"],
            "title": info["title"],
            "gcp_project_id": secret_info["project_id"],
            "account_label": resolved_account,
            "credentials_file": str(ch_cfg["credentials_file"]),
            "client_secrets_file": str(ch_cfg["client_secrets_file"]),
            "saved": False,
            "duplicate_of": dup["channel_name"],
        }

    # Register channel immediately in DB and persist to config.json
    upsert_channel(
        conn,
        channel_name,
        info,
        account_label=resolved_account,
        gcp_project_id=secret_info["project_id"],
    )

    if save_config and config_path is not None and Path(config_path).is_file():
        updated_cfg = save_youtube_channel_config(
            Path(config_path),
            channel_name,
            credentials_file=str(ch_cfg["credentials_file"]),
            client_secrets_file=str(ch_cfg["client_secrets_file"]),
            account_label=resolved_account or None,
            enabled=True,
        )
        cfg["youtube_channels"] = updated_cfg.get("youtube_channels", {})
        print(f"💾 Saved '{channel_name}' to {config_path} (youtube_channels.{channel_name})")

    return {
        "channel_name": channel_name,
        "channel_id": info["channel_id"],
        "title": info["title"],
        "gcp_project_id": secret_info["project_id"],
        "account_label": resolved_account,
        "credentials_file": str(ch_cfg["credentials_file"]),
        "client_secrets_file": str(ch_cfg["client_secrets_file"]),
        "saved": True,
        "duplicate_of": None,
    }


def cmd_channels(cfg: dict, conn: sqlite3.Connection, base_dir: Optional[Path] = None) -> None:
    """Display connection status, Google account label, and GCP quota groups for all channels."""
    names = discover_channel_names(cfg, conn, include_disabled=True, base_dir=base_dir)
    cur = conn.cursor()
    db_meta = {
        r["channel_name"]: dict(r)
        for r in cur.execute("SELECT * FROM channels").fetchall()
    }

    print("=" * 80)
    print(f"📺 YouTube Multi-Channel Auth Status ({len(names)} slots)")
    print("=" * 80)
    quota_groups: Dict[str, List[str]] = {}
    for ch in names:
        ch_cfg = get_channel_auth_config(cfg, ch, base_dir=base_dir)
        cred_path = Path(str(ch_cfg["credentials_file"]))
        secret_path = str(ch_cfg["client_secrets_file"])
        proj = _extract_project_id(secret_path)
        enabled = bool(ch_cfg.get("enabled", True))
        label = str(ch_cfg.get("account_label") or db_meta.get(ch, {}).get("account_label") or "")
        label_str = f", account={label}" if label else ""
        status_tag = "" if enabled else " [DISABLED]"

        if not cred_path.is_file():
            print(
                f"  [{ch}]{status_tag} ❌ Not configured ({cred_path} missing{label_str}) "
                f"-> Run: youtube_mirror.py --add-channel {ch}"
            )
            continue

        # Check client_id mismatch between credentials_file and client_secrets_file
        mismatch_warn = ""
        try:
            sec_meta = inspect_client_secrets(secret_path)
            tok_meta = inspect_credentials_file(cred_path)
            if tok_meta["client_id"] and sec_meta["client_id"] and tok_meta["client_id"] != sec_meta["client_id"]:
                mismatch_warn = " ⚠️ client_secret不一致!"
        except Exception:
            pass

        try:
            creds = _get_youtube_credentials(ch_cfg, interactive=False)
            info = get_channel_info(creds)
            if enabled:
                quota_groups.setdefault(proj, []).append(ch)
            print(
                f"  [{ch}]{status_tag} ✅ {info['title']} (id={info['channel_id']}, "
                f"cred={cred_path.name}, gcp={proj}{label_str}){mismatch_warn}"
            )
        except Exception as exc:
            print(f"  [{ch}]{status_tag} ⚠️  Auth error ({cred_path}{label_str}): {exc}{mismatch_warn}")

    if quota_groups:
        print("-" * 80)
        print("⚡ GCP Project Quota Groups (別GCPプロジェクトは日次アップロード上限が独立枠):")
        for proj, ch_list in sorted(quota_groups.items()):
            print(f"  • {proj}: {', '.join(ch_list)}")
    print("=" * 80)


def cmd_set_channel_enabled(
    config_path: Path,
    cfg: dict,
    channel_name: str,
    enabled: bool,
) -> dict:
    """Enable or disable a channel slot in *config_path*."""
    channel_name = validate_channel_name(channel_name)
    ch_cfg = get_channel_auth_config(cfg, channel_name)
    updated = save_youtube_channel_config(
        config_path,
        channel_name,
        credentials_file=str(ch_cfg["credentials_file"]),
        client_secrets_file=str(ch_cfg["client_secrets_file"]),
        account_label=str(ch_cfg.get("account_label") or "") or None,
        enabled=enabled,
    )
    cfg["youtube_channels"] = updated.get("youtube_channels", {})
    state = "ENABLED" if enabled else "DISABLED"
    print(f"✅ Channel '{channel_name}' is now {state} in {config_path}")
    return updated


def cmd_remove_channel(
    config_path: Path,
    cfg: dict,
    conn: sqlite3.Connection,
    channel_name: str,
    purge_db: bool = False,
) -> Dict[str, Any]:
    """Safely remove a channel slot from config.json, back up its token, and optionally purge DB rows."""
    channel_name = validate_channel_name(channel_name)
    ch_cfg = get_channel_auth_config(cfg, channel_name)
    removed_from_cfg = False
    if Path(config_path).is_file():
        removed_from_cfg = remove_youtube_channel_config(Path(config_path), channel_name)

    backed_up_cred: Optional[str] = None
    cred_path = Path(str(ch_cfg["credentials_file"]))
    default_primary_cred = Path(str((cfg.get("youtube") or {}).get("credentials_file", "youtube_credentials.json")))
    if cred_path.is_file() and cred_path.resolve() != default_primary_cred.resolve():
        bak = cred_path.with_suffix(cred_path.suffix + ".removed.bak")
        cred_path.replace(bak)
        backed_up_cred = str(bak)

    db_deleted: Dict[str, int] = {}
    if purge_db:
        db_deleted = delete_channel(conn, channel_name)

    print(f"🗑️  Removed channel '{channel_name}':")
    print(f"   config.json removed : {removed_from_cfg}")
    print(f"   token backed up to  : {backed_up_cred or '(unchanged)'}")
    print(f"   DB rows purged      : {db_deleted if purge_db else 'skipped (pass --purge-db to delete DB rows)'}")
    return {
        "channel_name": channel_name,
        "removed_from_config": removed_from_cfg,
        "backed_up_credentials": backed_up_cred,
        "db_deleted": db_deleted,
    }


def cmd_scan(cfg: dict, conn: sqlite3.Connection, only: Optional[str] = None) -> None:
    """Phase 1: Scan channel(s) videos and playlists into yt_mirror.db."""
    all_names = discover_channel_names(cfg, conn, include_disabled=False)
    targets = [t.strip() for t in only.split(",") if t.strip()] if only else all_names
    active_ready = [
        c
        for c in all_names
        if Path(str(get_channel_auth_config(cfg, c)["credentials_file"])).is_file()
    ]
    for ch in targets:
        ch_cfg = get_channel_auth_config(cfg, ch)
        cred_path = Path(str(ch_cfg["credentials_file"]))
        if not cred_path.is_file():
            logger.warning("Skipping scan for %s: %s not found. Run --add-channel %s first.", ch, cred_path, ch)
            continue
        creds = _get_youtube_credentials(ch_cfg, interactive=False)
        youtube = _build_youtube_client(creds)
        profile = fetch_channel_profile(youtube)
        profile["account_label"] = str(ch_cfg.get("account_label") or "")
        profile["gcp_project_id"] = _extract_project_id(str(ch_cfg["client_secrets_file"]))
        logger.info("Scanning %s: '%s' (%s)...", ch, profile["title"], profile["channel_id"])
        videos = fetch_all_channel_videos(youtube, profile["uploads_playlist_id"])
        playlists = fetch_all_playlists_and_items(youtube)
        res = reconcile_channel_scan(
            conn,
            ch,
            profile,
            videos,
            playlists,
            all_channel_names=active_ready,
        )
        logger.info("Scan finished for %s: %s", ch, res)


def format_report_markdown(conn: sqlite3.Connection) -> str:
    """Build a human-readable Markdown audit report of N-channel union diff and playlists."""
    s = get_mirror_summary(conn)
    p = s["playlists"]

    lines: List[str] = [
        "# YouTube マルチチャンネル同期・差分監査レポート",
        "",
        "## 1. 登録チャンネル",
    ]
    if s["channels"]:
        for ch in s["channels"]:
            extras = []
            if ch.get("account_label"):
                extras.append(f"Account: `{ch['account_label']}`")
            if ch.get("gcp_project_id"):
                extras.append(f"GCP: `{ch['gcp_project_id']}`")
            extra_str = (" / " + " / ".join(extras)) if extras else ""
            lines.append(
                f"- **{ch['channel_name']}**: `{ch['title']}` (ID: `{ch['channel_id']}`{extra_str} / 最終スキャン: `{ch['last_scanned_at']}`)"
            )
    else:
        lines.append("- （未スキャン）")

    lines.extend(
        [
            "",
            "## 2. 全体サマリー（全チャンネル和集合）",
            "",
            "| 項目 | 件数 |",
            "| :--- | ---: |",
            f"| 論理動画総数（和集合） | **{s['total_master']:,}** |",
            f"| 全チャンネル完全一致 | **{s['all_synced']:,}** |",
            f"| R2 原本あり（自動 UP 可能） | **{s['with_r2_original']:,}** |",
            f"| R2 原本なし（要原本回収） | **{s['without_r2_original']:,}** |",
            f"| 曖昧マッチ（要目視確認） | **{s['ambiguous_count']:,}** |",
            f"| 再生リスト総数（和集合） | **{p['total_playlists']:,}**（全ch作成済: **{p['all_playlists']:,}**） |",
            f"| 再生リスト内アイテム総数 | **{p['total_entries']:,}** |",
            "",
            "## 3. チャンネル別ステータス",
            "",
            "| チャンネル | 同期済動画 | UP待ち (R2あり) | 要原本回収 | 失敗 | 再生リスト (済/未) | リスト内アイテム未登録 |",
            "| :--- | ---: | ---: | ---: | ---: | :---: | ---: |",
        ]
    )
    for ch_name, st in s["per_channel"].items():
        lines.append(
            f"| `{ch_name}` | {st['synced']:,} | {st['ready']:,} | {st['needs_rescue']:,} | "
            f"{st['failed']:,} | {st['playlists_present']:,} / {st['playlists_missing']:,} | {st['playlist_items_missing']:,} |"
        )

    cur = conn.cursor()
    cur.execute(
        """
        SELECT vm.sync_id, vm.canonical_title, vm.duration_sec, vm.source_origin
        FROM videos_master vm
        WHERE vm.r2_key IS NULL OR vm.r2_key = ''
        ORDER BY vm.canonical_title ASC
        LIMIT 50
        """
    )
    rescue_rows = cur.fetchall()
    if rescue_rows:
        lines.extend(["", "## 4. R2 原本未紐づけ（要回収）サンプル（最大50件）", ""])
        for r in rescue_rows:
            dur_str = f"{r['duration_sec']:.0f}s" if r["duration_sec"] is not None else "?"
            lines.append(
                f"- `{r['canonical_title']}` ({dur_str}) | sync_id=`{r['sync_id']}` | origin=`{r['source_origin']}`"
            )

    cur.execute("SELECT * FROM ambiguous_matches ORDER BY id DESC LIMIT 30")
    amb_rows = cur.fetchall()
    if amb_rows:
        lines.extend(["", "## 5. 曖昧マッチ（要目視確認）", ""])
        for r in amb_rows:
            lines.append(
                f"- [{r['channel_name']}] `{r['title']}` (yt=`{r['youtube_video_id']}`, dur=`{r['duration_sec']}`) — {r['reason']} (candidates: `{r['candidate_sync_ids']}`)"
            )

    return "\n".join(lines) + "\n"


def print_status(conn: sqlite3.Connection) -> None:
    s = get_mirror_summary(conn)
    p = s["playlists"]
    print("=" * 80)
    print("🪞 YouTube Multi-Channel Mirror & Playlist Backup Status")
    print("=" * 80)
    for ch in s["channels"]:
        meta = []
        if ch.get("account_label"):
            meta.append(f"account={ch['account_label']}")
        if ch.get("gcp_project_id"):
            meta.append(f"gcp={ch['gcp_project_id']}")
        meta_str = f" [{', '.join(meta)}]" if meta else ""
        print(f"  📺 {ch['channel_name']}: {ch['title']} ({ch['channel_id']}){meta_str}")
    print("-" * 80)
    print(
        f"  🎬 Master Videos (Union) : {s['total_master']:,}  "
        f"(All synced: {s['all_synced']:,} | R2 original: {s['with_r2_original']:,} | Rescue: {s['without_r2_original']:,})"
    )
    print(f"  ⚠️  Ambiguous matches    : {s['ambiguous_count']:,}")
    print(
        f"  📂 Playlists (Union)     : {p['total_playlists']:,}  "
        f"(All present: {p['all_playlists']:,} | Total items: {p['total_entries']:,})"
    )
    print("-" * 80)
    for ch_name, st in s["per_channel"].items():
        print(
            f"  • [{ch_name}] Videos: synced={st['synced']:,} | ready={st['ready']:,} | rescue={st['needs_rescue']:,} | fail={st['failed']:,} "
            f"|| Playlists: {st['playlists_present']}/{p['total_playlists']} (missing items: {st['playlist_items_missing']:,})"
        )
    print("=" * 80)


def main() -> None:
    parser = argparse.ArgumentParser(description="N-channel YouTube backup & playlist mirroring tool")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite mirror DB")

    # Channel management / OAuth actions
    parser.add_argument(
        "--add-channel",
        nargs="?",
        const="AUTO",
        default=None,
        metavar="NAME",
        help="Add & authenticate a new channel (same or different Google account). Omit NAME to auto-assign next slot (e.g. ch_c).",
    )
    parser.add_argument("--auth", help="Run OAuth flow for any channel name (e.g. ch_a, ch_b, ch_c)")
    parser.add_argument("--client-secrets", help="Optional custom client_secret*.json path for --add-channel / --auth")
    parser.add_argument(
        "--no-copy-client-secrets",
        action="store_true",
        help="Reference --client-secrets path in place instead of copying external JSON into workspace",
    )
    parser.add_argument(
        "--account",
        help="Google account email or label for this channel (e.g. sub@gmail.com); emails are also used as OAuth login_hint",
    )
    parser.add_argument("--login-hint", help="Explicit Google email hint for OAuth account picker")
    parser.add_argument(
        "--no-browser",
        action="store_true",
        help="Do not auto-open default browser; print OAuth URL to open in another Google account profile / incognito window",
    )
    parser.add_argument(
        "--scan-after-auth",
        action="store_true",
        help="Immediately scan the newly authenticated channel into yt_mirror.db",
    )
    parser.add_argument(
        "--no-save-config",
        action="store_true",
        help="Do not update youtube_channels in config.json after authentication",
    )
    parser.add_argument(
        "--allow-duplicate-channel",
        action="store_true",
        help="Allow registering a channel_id that already exists under another slot name",
    )
    parser.add_argument("--channels", action="store_true", help="Show authenticated channel status & GCP quota groups")
    parser.add_argument("--enable-channel", metavar="NAME", help="Enable a previously disabled channel in config.json")
    parser.add_argument("--disable-channel", metavar="NAME", help="Temporarily disable a channel in config.json")
    parser.add_argument("--remove-channel", metavar="NAME", help="Remove a channel slot from config.json and back up its token")
    parser.add_argument("--purge-db", action="store_true", help="With --remove-channel, also delete per-channel rows from yt_mirror.db")

    # Sync / Mirror actions
    parser.add_argument("--scan", action="store_true", help="Phase 1: Scan channels videos & playlists")
    parser.add_argument("--only", help="Restrict --scan to comma-separated channel name(s), e.g. ch_c")
    parser.add_argument("--status", action="store_true", help="Phase 2: Display mirror summary status")
    parser.add_argument("--report", action="store_true", help="Phase 2: Generate Markdown diff report")
    parser.add_argument("--output", help="Output path for --report")
    parser.add_argument("--import-originals", help="Phase 3: Import local recovered videos dir to R2 & link DB")
    parser.add_argument("--prefix", default="youtube_originals/", help="R2 prefix for --import-originals or --ingest")
    parser.add_argument("--sync", action="store_true", help="Phase 4: Sync playlists, videos, and playlist items")
    parser.add_argument("--target", default="all", help="Target channel(s): 'all', 'both', or comma-separated names (e.g. ch_b,ch_c)")
    parser.add_argument("--limit", type=int, default=85, help="Max uploads per GCP project per run (default: 85)")
    parser.add_argument("--delay", type=float, default=15.0, help="Seconds to wait between uploads (default: 15)")
    parser.add_argument("--playlists-only", action="store_true", help="Only sync playlists & playlist items (no video uploads)")
    parser.add_argument("--privacy", choices=["private", "unlisted", "public"], default="private")
    parser.add_argument("--ingest", help="Phase 5: Ingest new video file or directory to R2 and all channels")
    parser.add_argument("--playlist", help="Optional playlist title for --ingest")
    parser.add_argument("--dry-run", action="store_true", help="Preview actions without mutating R2 or YouTube")
    args = parser.parse_args()

    config_path = Path(args.config)
    cfg = load_config(config_path)
    conn = init_mirror_db(Path(args.db))

    try:
        auth_target = args.add_channel or args.auth
        if auth_target:
            if auth_target == "AUTO":
                existing = discover_channel_names(cfg, conn, include_disabled=True)
                auth_target = suggest_next_channel_name(existing)
                print(f"✨ Auto-selected channel slot name: {auth_target}")

            res = cmd_auth(
                cfg,
                conn,
                auth_target,
                explicit_client_secrets=args.client_secrets,
                account_label=args.account,
                login_hint=args.login_hint,
                open_browser=not args.no_browser,
                copy_client_secrets=not args.no_copy_client_secrets,
                config_path=config_path,
                save_config=not args.no_save_config,
                allow_duplicate_channel=args.allow_duplicate_channel,
            )
            if args.scan_after_auth and res.get("saved"):
                cmd_scan(cfg, conn, only=auth_target)
                print_status(conn)
            elif not res.get("saved"):
                sys.exit(1)
            return

        if args.enable_channel:
            cmd_set_channel_enabled(config_path, cfg, args.enable_channel, enabled=True)
            return

        if args.disable_channel:
            cmd_set_channel_enabled(config_path, cfg, args.disable_channel, enabled=False)
            return

        if args.remove_channel:
            cmd_remove_channel(config_path, cfg, conn, args.remove_channel, purge_db=args.purge_db)
            return

        if args.channels:
            cmd_channels(cfg, conn)
            return

        if args.scan:
            cmd_scan(cfg, conn, only=args.only)
            print_status(conn)
            return

        if args.import_originals:
            res = import_local_originals(
                conn=conn,
                source_dir=Path(args.import_originals),
                r2_cfg=cfg["r2"],
                r2_prefix=args.prefix,
                dry_run=args.dry_run,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            print_status(conn)
            return

        if args.sync:
            if args.dry_run:
                names = discover_channel_names(cfg, conn, include_disabled=False)
                creds_map = {ch: object() for ch in names}
                proj_map = {
                    ch: _extract_project_id(str(get_channel_auth_config(cfg, ch)["client_secrets_file"]))
                    for ch in names
                }
            else:
                creds_map, proj_map = load_available_credentials(cfg, conn, interactive=False)

            if args.target in ("all", "both"):
                targets = sorted(creds_map.keys())
            else:
                targets = [t.strip() for t in args.target.split(",") if t.strip()]

            res = sync_channels(
                conn=conn,
                r2_cfg=cfg["r2"],
                credentials_by_channel=creds_map,
                targets=targets,
                limit=args.limit,
                delay_sec=args.delay,
                playlists_only=args.playlists_only,
                privacy_status=args.privacy,
                dry_run=args.dry_run,
                project_key_by_channel=proj_map,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            print_status(conn)
            return

        if args.ingest:
            if args.dry_run:
                names = discover_channel_names(cfg, conn, include_disabled=False)
                creds_map = {ch: object() for ch in names}
                proj_map = {}
            else:
                creds_map, proj_map = load_available_credentials(cfg, conn, interactive=False)

            res = ingest_new_videos(
                conn=conn,
                input_path=Path(args.ingest),
                r2_cfg=cfg["r2"],
                credentials_by_channel=creds_map,
                r2_prefix=args.prefix if args.prefix != "youtube_originals/" else "youtube_ingest/",
                playlist_title=args.playlist,
                privacy_status=args.privacy,
                dry_run=args.dry_run,
                project_key_by_channel=proj_map,
            )
            print(json.dumps(res, ensure_ascii=False, indent=2))
            print_status(conn)
            return

        if args.report:
            md = format_report_markdown(conn)
            if args.output:
                out = Path(args.output)
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_text(md, encoding="utf-8")
                print(f"📝 Saved report to {out}")
            else:
                print(md)
            return

        print_status(conn)
    finally:
        conn.close()


if __name__ == "__main__":
    main()
