#!/usr/bin/env python3
"""Resume YouTube video upload and notify Discord on start and completion."""

import os
import sys
import subprocess
import sqlite3
from datetime import datetime
from pathlib import Path

# Add youtube_auto_upload to sys.path for discord_notifier
sys.path.insert(0, "/Users/umeda.yoshinao/sandbox/youtube_auto_upload")
try:
    from discord_tools.discord_notifier import send_embed
except ImportError:
    send_embed = None

WORKSPACE_DIR = Path("/Users/umeda.yoshinao/orca/workspaces/takeout-media-bridge/goldeye")
PYTHON_BIN = WORKSPACE_DIR / ".venv/bin/python"
DB_PATH = WORKSPACE_DIR / "data/sync_history.db"
PHOTOS_DB = WORKSPACE_DIR / "data/photos.db"


def get_current_stats():
    """Get current YouTube sync status."""
    total_videos = 1638
    uploaded = 0
    failed = 0
    if PHOTOS_DB.exists():
        try:
            conn = sqlite3.connect(PHOTOS_DB)
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM photos WHERE media_type = 'video'")
            total_videos = cur.fetchone()[0]
            conn.close()
        except Exception:
            pass

    if DB_PATH.exists():
        try:
            conn = sqlite3.connect(DB_PATH)
            cur = conn.cursor()
            cur.execute("SELECT count(*) FROM sync_history WHERE target = 'youtube' AND status = 'success'")
            uploaded = cur.fetchone()[0]
            cur.execute("SELECT count(*) FROM sync_history WHERE target = 'youtube' AND status = 'failed'")
            failed = cur.fetchone()[0]
            conn.close()
        except Exception:
            pass

    remaining = max(0, total_videos - uploaded)
    return total_videos, uploaded, failed, remaining


def notify_start():
    if not send_embed:
        return
    total, uploaded, failed, remaining = get_current_stats()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    send_embed(
        title="🚀 YouTube動画アップロード再開",
        description="アップロード制限リセット時間（17:00 JST）になったため、本日のYouTube動画アップロードを開始します。",
        color=0xF1C40F,  # Yellow/Gold
        fields=[
            {"name": "開始時刻", "value": now_str, "inline": True},
            {"name": "処理予定数", "value": "最大 100 本（本日枠）", "inline": True},
            {"name": "全体の現在進捗", "value": f"完了: {uploaded} / 残り: {remaining} 本 (計 {total} 本)", "inline": False},
        ],
    )


def notify_end(returncode: int, before_uploaded: int):
    if not send_embed:
        return
    total, uploaded, failed, remaining = get_current_stats()
    newly_uploaded = max(0, uploaded - before_uploaded)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    # Check last error if any
    last_error = ""
    if DB_PATH.exists():
        try:
            conn = sqlite3.connect(DB_PATH)
            cur = conn.cursor()
            cur.execute(
                "SELECT error_msg FROM sync_history WHERE target = 'youtube' AND status = 'failed' ORDER BY id DESC LIMIT 1"
            )
            row = cur.fetchone()
            if row and row[0]:
                last_error = row[0][:200]
            conn.close()
        except Exception:
            pass

    if "uploadLimitExceeded" in last_error:
        title = "⏸️ 本日のYouTubeアップロード上限に達しました"
        desc = f"本日の枠を使い切りました。新たに **{newly_uploaded} 本** のアップロードが完了しました。"
        color = 0xE67E22  # Orange
    elif returncode == 0:
        title = "✅ YouTube動画アップロード完了"
        desc = f"今回のバッチで **{newly_uploaded} 本** のアップロードが完了しました。"
        color = 0x2ECC71  # Green
    else:
        title = "⚠️ YouTube動画アップロード中断"
        desc = f"処理中に終了コード {returncode} で停止しました（アップロード済み: {newly_uploaded} 本）。"
        color = 0xE74C3C  # Red

    fields = [
        {"name": "終了時刻", "value": now_str, "inline": True},
        {"name": "今回完了数", "value": f"{newly_uploaded} 本", "inline": True},
        {"name": "最新の全体進捗", "value": f"完了: {uploaded} / 残り: {remaining} 本 ({uploaded*100/total:.1f}%)", "inline": False},
    ]
    if last_error and "uploadLimitExceeded" not in last_error:
        fields.append({"name": "最新エラー", "value": f"```{last_error[:150]}```", "inline": False})

    send_embed(
        title=title,
        description=desc,
        color=color,
        fields=fields,
    )


def main():
    print(f"[{datetime.now().isoformat()}] Starting scheduled YouTube upload...")
    _, before_uploaded, _, _ = get_current_stats()

    # 1. Notify Discord: START
    notify_start()

    # 2. Run upload
    cmd = [
        str(PYTHON_BIN),
        str(WORKSPACE_DIR / "sync_media.py"),
        "--target",
        "youtube",
        "--limit",
        "100",
        "--privacy",
        "private",
    ]
    env = os.environ.copy()

    proc = subprocess.run(cmd, cwd=str(WORKSPACE_DIR), env=env)

    # 3. Notify Discord: END
    notify_end(proc.returncode, before_uploaded)
    print(f"[{datetime.now().isoformat()}] Finished scheduled YouTube upload (code: {proc.returncode}).")


if __name__ == "__main__":
    main()
