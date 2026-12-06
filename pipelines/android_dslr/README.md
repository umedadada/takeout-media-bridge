# Route 2: Android アプリ (SD2R2) → R2 ステージング自動振り分けパイプライン

一眼レフの SD カードを Android 端末（USB-OTG）に挿して Cloudflare R2（**一時ステージング**）へ直接アップロードし、Mac 側で **画像 → Amazon Photos（無制限）** / **動画 → YouTube（非公開＋再生リスト＋Ch B 同期ゲート）** へ自動振り分け＆検証後削除するルートです。

> Google Photos Takeout 移行ルート（[`pipelines/google_takeout/`](../google_takeout/README.md)）とは **設定・R2 バケット・キープレフィックス・SQLite 台帳・ローカル同期フォルダのすべてが完全分離** されています。

## 構成
- `android_app/` — Android アプリ `SD2R2`（Kotlin + Jetpack Compose / 16MB ストリーミング S3 Multipart UP）
- `router/` — Mac 側振り分けルーター（`dslr_router.py`, `dslr_config.example.json`, `launchd/`, `tests/`）

## 独立リソース仕様
- **専用設定**: `pipelines/android_dslr/router/dslr_config.json`
- **R2 バケット / プレフィックス**: `dslr-staging` / `android-dslr/inbox/{YYYY-MM-DD}/{image|video}/{filename}`
- **SQLite 台帳**: `data/android_dslr_router.db`
- **Amazon Photos 監視フォルダ**: `~/Pictures/Amazon Photos/Android_DSLR_Inbox/{YYYY-MM-DD}/`
- **YouTube タグ・再生リスト**: `[source: android-dslr]`, `[sync-id: adslr-...]`, `{YYYY} 年の動画`, `DSLR`

## 実行コマンド
```bash
# 1. 初回設定ファイル作成
cp pipelines/android_dslr/router/dslr_config.example.json pipelines/android_dslr/router/dslr_config.json

# 2. ステータス確認
python pipelines/android_dslr/router/dslr_router.py --status

# 3. 振り分け実行（dry-run / 本番）
python pipelines/android_dslr/router/dslr_router.py --run --dry-run
python pipelines/android_dslr/router/dslr_router.py --run

# 4. Amazon Photos バックアップ完了確認後の一括削除（R2 + ローカル）
python pipelines/android_dslr/router/dslr_router.py --confirm-amazon-cleanup --dry-run
python pipelines/android_dslr/router/dslr_router.py --confirm-amazon-cleanup
```
