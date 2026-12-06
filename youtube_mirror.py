#!/usr/bin/env python3
"""N-channel YouTube backup & playlist mirroring CLI (Phase 1 - Phase 5).

Supports any number of YouTube channels across the same Google account (brand accounts)
and/or separate Google accounts (e.g. ch_a, ch_b, ch_c, ...).

Commands:
  # Phase 1: Authenticate any channel (same or different Google account)
  .venv/bin/python youtube_mirror.py --auth ch_b
  .venv/bin/python youtube_mirror.py --auth ch_c --client-secrets client_secret_ch_c.json
  .venv/bin/python youtube_mirror.py --channels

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
import sqlite3
from typing import Dict, List, Optional, Tuple

from config import load_config
from youtube_uploader import _build_youtube_client, _get_youtube_credentials, get_channel_info
from yt_mirror.api import fetch_all_channel_videos, fetch_all_playlists_and_items, fetch_channel_profile
from yt_mirror.db import DEFAULT_DB_PATH, get_mirror_summary, init_mirror_db, list_registered_channels
from yt_mirror.matcher import reconcile_channel_scan
from yt_mirror.syncer import import_local_originals, ingest_new_videos, sync_channels

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("youtube_mirror")


def discover_channel_names(cfg: dict, conn: Optional[sqlite3.Connection] = None) -> List[str]:
    """Discover all configured/registered channel names (ch_a, ch_b, ch_c, ...)."""
    names = {"ch_a", "ch_b"}
    names.update((cfg.get("youtube_channels") or {}).keys())
    if conn is not None:
        names.update(list_registered_channels(conn))
    # Also detect youtube_credentials_<name>.json files in workspace
    for p in Path(".").glob("youtube_credentials_*.json"):
        suffix = p.stem[len("youtube_credentials_") :]
        if suffix:
            names.add(suffix)
    return sorted(names)


def get_channel_auth_config(
    cfg: dict,
    channel_name: str,
    explicit_client_secrets: Optional[str] = None,
) -> dict:
    """Resolve client_secrets_file and credentials_file for any channel_name."""
    yt_cfg = cfg.get("youtube", {})
    channels_cfg = cfg.get("youtube_channels", {})
    ch_cfg = channels_cfg.get(channel_name, {})

    default_client = yt_cfg.get("client_secrets_file", "client_secret.json")
    # Auto-detect per-channel client_secret_<name>.json if present
    per_ch_secret = Path(f"client_secret_{channel_name}.json")
    if explicit_client_secrets:
        client_secrets = explicit_client_secrets
    elif ch_cfg.get("client_secrets_file"):
        client_secrets = ch_cfg["client_secrets_file"]
    elif per_ch_secret.is_file():
        client_secrets = str(per_ch_secret)
    else:
        client_secrets = default_client

    default_cred = (
        yt_cfg.get("credentials_file", "youtube_credentials.json")
        if channel_name == "ch_a"
        else f"youtube_credentials_{channel_name}.json"
    )
    return {
        "client_secrets_file": client_secrets,
        "credentials_file": ch_cfg.get("credentials_file", default_cred),
    }


def _extract_project_id(client_secrets_path: str) -> str:
    try:
        data = json.loads(Path(client_secrets_path).read_text(encoding="utf-8"))
        section = data.get("installed") or data.get("web") or {}
        return str(section.get("project_id") or Path(client_secrets_path).resolve())
    except Exception:
        return str(client_secrets_path)


def load_available_credentials(
    cfg: dict,
    conn: sqlite3.Connection,
    interactive: bool = False,
) -> Tuple[Dict[str, object], Dict[str, str]]:
    """Return (channel_name -> Credentials, channel_name -> gcp_project_key)."""
    creds_map: Dict[str, object] = {}
    project_map: Dict[str, str] = {}
    for ch in discover_channel_names(cfg, conn):
        ch_cfg = get_channel_auth_config(cfg, ch)
        cred_path = Path(ch_cfg["credentials_file"])
        if cred_path.is_file() or interactive:
            try:
                creds_map[ch] = _get_youtube_credentials(ch_cfg, interactive=interactive)
                project_map[ch] = _extract_project_id(ch_cfg["client_secrets_file"])
            except Exception as exc:
                logger.warning("Could not load credentials for %s (%s): %s", ch, cred_path, exc)
    return creds_map, project_map


def cmd_auth(
    cfg: dict,
    conn: sqlite3.Connection,
    channel_name: str,
    explicit_client_secrets: Optional[str] = None,
) -> None:
    """Run interactive OAuth login for *channel_name* (same or separate Google account)."""
    ch_cfg = get_channel_auth_config(cfg, channel_name, explicit_client_secrets=explicit_client_secrets)
    print(f"🔐 Starting OAuth login for '{channel_name}'")
    print(f"   Client Secrets : {ch_cfg['client_secrets_file']}")
    print(f"   Token Output   : {ch_cfg['credentials_file']}")
    print("   ブラウザが開いたら、対象の Google アカウントおよび YouTube チャンネルを選択してください。")
    print("   ※ 別 Google アカウントで『アクセスをブロック(403)』が出る場合は、")
    print("     GCP Console の「OAuth 同意画面 → テストユーザー」にそのメールを追加するか、")
    print("     別 GCP プロジェクトの client_secret を `--client-secrets` で指定してください。")

    creds = _get_youtube_credentials(ch_cfg, interactive=True, force_reauth=True)
    info = get_channel_info(creds)
    print(f"✅ Authenticated '{channel_name}':")
    print(f"   Title      : {info['title']}")
    print(f"   Channel ID : {info['channel_id']}")
    print(f"   Videos     : {info['video_count']}")

    # Warn if same channel_id as any other registered channel
    cur = conn.cursor()
    cur.execute(
        "SELECT channel_name, title FROM channels WHERE channel_id = ? AND channel_name != ?",
        (info["channel_id"], channel_name),
    )
    dup = cur.fetchone()
    if dup:
        print(
            f"⚠️  WARNING: '{channel_name}' has the SAME channel_id ({info['channel_id']}) as '{dup['channel_name']}' ('{dup['title']}').\n"
            f"    別チャンネルを選択して再度 `--auth {channel_name}` を実行してください。"
        )


def cmd_channels(cfg: dict, conn: sqlite3.Connection) -> None:
    """Display connection status and channel details for all discovered channels."""
    names = discover_channel_names(cfg, conn)
    print("=" * 72)
    print(f"📺 YouTube Multi-Channel Auth Status ({len(names)} slots)")
    print("=" * 72)
    for ch in names:
        ch_cfg = get_channel_auth_config(cfg, ch)
        cred_path = Path(ch_cfg["credentials_file"])
        proj = _extract_project_id(ch_cfg["client_secrets_file"])
        if not cred_path.is_file():
            print(f"  [{ch}] ❌ Not configured ({cred_path} missing) -> Run: youtube_mirror.py --auth {ch}")
            continue
        try:
            creds = _get_youtube_credentials(ch_cfg, interactive=False)
            info = get_channel_info(creds)
            print(
                f"  [{ch}] ✅ {info['title']} (id={info['channel_id']}, "
                f"cred={cred_path.name}, gcp={proj})"
            )
        except Exception as exc:
            print(f"  [{ch}] ⚠️  Auth error ({cred_path}): {exc}")
    print("=" * 72)


def cmd_scan(cfg: dict, conn: sqlite3.Connection, only: Optional[str] = None) -> None:
    """Phase 1: Scan channel(s) videos and playlists into yt_mirror.db."""
    all_names = discover_channel_names(cfg, conn)
    targets = [t.strip() for t in only.split(",") if t.strip()] if only else all_names
    for ch in targets:
        ch_cfg = get_channel_auth_config(cfg, ch)
        cred_path = Path(ch_cfg["credentials_file"])
        if not cred_path.is_file():
            logger.warning("Skipping scan for %s: %s not found. Run --auth %s first.", ch, cred_path, ch)
            continue
        creds = _get_youtube_credentials(ch_cfg, interactive=False)
        youtube = _build_youtube_client(creds)
        profile = fetch_channel_profile(youtube)
        logger.info("Scanning %s: '%s' (%s)...", ch, profile["title"], profile["channel_id"])
        videos = fetch_all_channel_videos(youtube, profile["uploads_playlist_id"])
        playlists = fetch_all_playlists_and_items(youtube)
        res = reconcile_channel_scan(
            conn,
            ch,
            profile,
            videos,
            playlists,
            all_channel_names=[c for c in all_names if Path(get_channel_auth_config(cfg, c)["credentials_file"]).is_file()],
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
            lines.append(
                f"- **{ch['channel_name']}**: `{ch['title']}` (ID: `{ch['channel_id']}` / 最終スキャン: `{ch['last_scanned_at']}`)"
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
    print("=" * 76)
    print("🪞 YouTube Multi-Channel Mirror & Playlist Backup Status")
    print("=" * 76)
    for ch in s["channels"]:
        print(f"  📺 {ch['channel_name']}: {ch['title']} ({ch['channel_id']})")
    print("-" * 76)
    print(
        f"  🎬 Master Videos (Union) : {s['total_master']:,}  "
        f"(All synced: {s['all_synced']:,} | R2 original: {s['with_r2_original']:,} | Rescue: {s['without_r2_original']:,})"
    )
    print(f"  ⚠️  Ambiguous matches    : {s['ambiguous_count']:,}")
    print(
        f"  📂 Playlists (Union)     : {p['total_playlists']:,}  "
        f"(All present: {p['all_playlists']:,} | Total items: {p['total_entries']:,})"
    )
    print("-" * 76)
    for ch_name, st in s["per_channel"].items():
        print(
            f"  • [{ch_name}] Videos: synced={st['synced']:,} | ready={st['ready']:,} | rescue={st['needs_rescue']:,} | fail={st['failed']:,} "
            f"|| Playlists: {st['playlists_present']}/{p['total_playlists']} (missing items: {st['playlist_items_missing']:,})"
        )
    print("=" * 76)


def main() -> None:
    parser = argparse.ArgumentParser(description="N-channel YouTube backup & playlist mirroring tool")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--db", default=str(DEFAULT_DB_PATH), help="Path to SQLite mirror DB")

    # Actions
    parser.add_argument("--auth", help="Run OAuth flow for any channel name (e.g. ch_a, ch_b, ch_c)")
    parser.add_argument("--client-secrets", help="Optional custom client_secrets.json path for --auth")
    parser.add_argument("--channels", action="store_true", help="Show authenticated channel status")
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

    cfg = load_config(Path(args.config))
    conn = init_mirror_db(Path(args.db))

    try:
        if args.auth:
            cmd_auth(cfg, conn, args.auth, explicit_client_secrets=args.client_secrets)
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
                names = discover_channel_names(cfg, conn)
                creds_map = {ch: object() for ch in names}
                proj_map = {ch: _extract_project_id(get_channel_auth_config(cfg, ch)["client_secrets_file"]) for ch in names}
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
                names = discover_channel_names(cfg, conn)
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
