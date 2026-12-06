# DSLR Sync (`dslr_sync/`)

Android アプリ `android/sd2r2` から Cloudflare R2 (`dslr-staging`) へアップロードされた一眼レフメディア（JPEG / RAW / 動画）を、Mac 側で自動振り分け＆安全削除するモジュールです。

- **画像**: `~/Pictures/Amazon Photos/DSLR_Inbox/YYYY-MM-DD/` へ配置 → 確認後 `--confirm-amazon-cleanup` で R2＆ローカルから一括削除
- **動画**: YouTube Ch A へ非公開 UP ＋ 年別（`YYYY 年の動画`）＆ `DSLR` 再生リスト自動登録 → Ch B ミラー同期完了後に R2 から自動削除

## 使い方
```bash
# ステータス確認
python dslr_sync/dslr_router.py --status

# 振り分け実行（dry-run / 本番）
python dslr_sync/dslr_router.py --run --dry-run
python dslr_sync/dslr_router.py --run

# Amazon Photos へのバックアップ完了確認後の一括削除
python dslr_sync/dslr_router.py --confirm-amazon-cleanup --dry-run
python dslr_sync/dslr_router.py --confirm-amazon-cleanup
```
