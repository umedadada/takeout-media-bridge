#!/usr/bin/env python3
"""Send current YouTube upload progress to Discord."""

import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, "/Users/umeda.yoshinao/sandbox/youtube_auto_upload")
from discord_tools.discord_notifier import send_embed

WORKSPACE_DIR = Path("/Users/umeda.yoshinao/orca/workspaces/takeout-media-bridge/goldeye")
PHOTOS_DB = WORKSPACE_DIR / "data/photos.db"
HISTORY_DB = WORKSPACE_DIR / "data/sync_history.db"


def is_uploading() -> bool:
    res = subprocess.run(
        ["pgrep", "-f", "sync_media.py --target youtube"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    return res.returncode == 0 and bool(res.stdout.strip())


def get_progress():
    conn = sqlite3.connect(PHOTOS_DB)
    conn.execute(f"ATTACH DATABASE '{HISTORY_DB}' AS sh")
    cur = conn.cursor()
    cur.execute(
        """
        SELECT
            p.year,
            COUNT(*) as total,
            SUM(CASE WHEN s.status = 'success' THEN 1 ELSE 0 END) as done
        FROM photos p
        LEFT JOIN sh.sync_history s ON p.r2_key = s.r2_key AND s.target = 'youtube'
        WHERE p.media_type = 'video'
          AND (p.filename LIKE '%.mp4' OR p.filename LIKE '%.mov' OR p.filename LIKE '%.MP4'
               OR p.filename LIKE '%.MOV' OR p.filename LIKE '%.m4v' OR p.filename LIKE '%.avi'
               OR p.filename LIKE '%.3gp' OR p.filename LIKE '%.mkv')
        GROUP BY p.year
        ORDER BY p.year DESC
        """
    )
    rows = cur.fetchall()
    conn.close()
    total = sum(r[1] for r in rows)
    done = sum(r[2] for r in rows)
    rem = total - done
    pct = (done * 100.0 / total) if total else 0.0
    rem_years = [f"{y}年: {d}/{t} (残{t-d})" for y, t, d in rows if t > d]
    return total, done, rem, pct, rem_years


def main():
    total, done, rem, pct, rem_years = get_progress()
    running = is_uploading()
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S JST")

    if rem == 0:
        title = "🎉 YouTube 動画アップロード全件完了！"
        desc = "すべての対象動画のアップロードが完了しました。"
        color = 0x2ECC71
        status_text = "全件完了"
    elif running:
        title = "📊 YouTube 動画アップロード定期進捗レポート"
        desc = "現在バックグラウンドでアップロード処理が稼働中です。"
        color = 0x3498DB
        status_text = "アップロード稼働中"
    else:
        title = "📊 YouTube 動画アップロード定期進捗レポート（待機中）"
        desc = "現在アップロードプロセスは待機中です（次回 17:00 の定常実行待ち）。"
        color = 0x95A5A6
        status_text = "待機中（次回 17:00 定常実行）"

    ok = send_embed(
        title=title,
        description=desc,
        color=color,
        fields=[
            {"name": "全体進捗", "value": f"**{done:,} / {total:,} 本 完了 ({pct:.1f}%)**\n残り: **{rem:,} 本**", "inline": False},
            {"name": "ステータス", "value": status_text, "inline": True},
            {"name": "確認時刻", "value": now_str, "inline": True},
            {"name": "未完了の年代内訳", "value": "\n".join(rem_years) if rem_years else "なし（全件完了）", "inline": False},
        ],
    )
    print(f"Sent={ok} running={running} done={done}/{total} ({pct:.1f}%) rem={rem}")


if __name__ == "__main__":
    main()
