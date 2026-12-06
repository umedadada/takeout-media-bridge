#!/usr/bin/env python3
"""Daily scheduled runner for N-channel YouTube mirroring with Discord notifications.

Designed to be invoked from crontab (e.g. daily at 17:00 JST):
  0 17 * * * cd /Users/umeda.yoshinao/orca/workspaces/takeout-media-bridge/goldeye && .venv/bin/python resume_youtube_mirror.py >> youtube_mirror.log 2>&1
"""

import argparse
from datetime import datetime
from pathlib import Path
import subprocess
import sys

sys.path.insert(0, "/Users/umeda.yoshinao/sandbox/youtube_auto_upload")
try:
    from discord_tools.discord_notifier import send_embed
except Exception:
    send_embed = None

from yt_mirror.db import DEFAULT_DB_PATH, get_mirror_summary, init_mirror_db

WORKSPACE_DIR = Path(__file__).resolve().parent
_VENV_PYTHON = WORKSPACE_DIR / ".venv/bin/python"
PYTHON_BIN = _VENV_PYTHON if _VENV_PYTHON.is_file() else Path(sys.executable)


def _send_discord(title: str, description: str, color: int, summary: dict) -> None:
    if not send_embed:
        return
    p = summary["playlists"]
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S JST")

    ch_lines = []
    for ch_name, st in summary["per_channel"].items():
        ch_lines.append(
            f"• `{ch_name}`: 完了 **{st['synced']:,}** / 待ち {st['ready']:,} / 要回収 {st['needs_rescue']:,} "
            f"(再生リスト未登録: {st['playlist_items_missing']:,})"
        )

    send_embed(
        title=title,
        description=description,
        color=color,
        fields=[
            {
                "name": f"全体同期状況 ({len(summary['channel_names'])} チャンネル和集合)",
                "value": (
                    f"全ch完全一致: **{summary['all_synced']:,} / {summary['total_master']:,}** 本\n"
                    f"再生リスト: **{p['all_playlists']:,} / {p['total_playlists']:,}**"
                ),
                "inline": False,
            },
            {
                "name": "チャンネル別内訳",
                "value": "\n".join(ch_lines) if ch_lines else "未登録",
                "inline": False,
            },
            {"name": "時刻", "value": now_str, "inline": True},
        ],
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run daily N-channel YouTube mirror sync")
    parser.add_argument("--limit", type=int, default=85, help="Max uploads per GCP project for this run")
    parser.add_argument("--delay", type=float, default=15.0, help="Delay seconds between uploads")
    parser.add_argument("--target", default="all", help="'all' or comma-separated channel names (e.g. ch_b,ch_c)")
    parser.add_argument("--skip-scan", action="store_true", help="Skip pre-sync channel scan")
    parser.add_argument("--no-notify", action="store_true", help="Disable Discord notifications")
    args = parser.parse_args()

    print(f"[{datetime.now().isoformat()}] Starting scheduled N-channel YouTube mirror...")

    if not args.skip_scan:
        scan_cmd = [str(PYTHON_BIN), str(WORKSPACE_DIR / "youtube_mirror.py"), "--scan"]
        subprocess.run(scan_cmd, cwd=str(WORKSPACE_DIR), check=False)

    conn = init_mirror_db(WORKSPACE_DIR / DEFAULT_DB_PATH)
    before = get_mirror_summary(conn)
    conn.close()

    if not args.no_notify:
        _send_discord(
            "🪞 YouTube マルチチャンネル同期 開始",
            f"対象: `{args.target}` / 上限: 1 GCP プロジェクトあたり最大 {args.limit} 本",
            0x3498DB,
            before,
        )

    sync_cmd = [
        str(PYTHON_BIN),
        str(WORKSPACE_DIR / "youtube_mirror.py"),
        "--sync",
        "--target",
        args.target,
        "--limit",
        str(args.limit),
        "--delay",
        str(args.delay),
    ]
    proc = subprocess.run(sync_cmd, cwd=str(WORKSPACE_DIR))

    conn = init_mirror_db(WORKSPACE_DIR / DEFAULT_DB_PATH)
    after = get_mirror_summary(conn)
    conn.close()

    delta_synced = after["all_synced"] - before["all_synced"]
    remaining_ready = sum(st["ready"] for st in after["per_channel"].values())
    remaining_items = sum(st["playlist_items_missing"] for st in after["per_channel"].values())

    if not args.no_notify:
        if proc.returncode == 0 and remaining_ready == 0 and remaining_items == 0:
            _send_discord(
                "🎉 YouTube マルチチャンネル同期 完了！",
                f"R2 原本ありの全動画および再生リストの同期が完了しました（全ch一致増: +{delta_synced} 本）。",
                0x2ECC71,
                after,
            )
        elif proc.returncode == 0:
            _send_discord(
                "✅ YouTube マルチチャンネル同期 本日バッチ完了",
                f"今回バッチ完了（全ch一致増: **+{delta_synced} 本**）。残りは次回定常実行で継続します。",
                0x2ECC71,
                after,
            )
        else:
            _send_discord(
                "⚠️ YouTube マルチチャンネル同期 エラー終了",
                f"終了コード {proc.returncode} で終了しました。ログを確認してください。",
                0xE74C3C,
                after,
            )

    print(f"[{datetime.now().isoformat()}] Finished N-channel YouTube mirror (code={proc.returncode}).")
    sys.exit(proc.returncode)


if __name__ == "__main__":
    main()
