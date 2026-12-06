# Route 1: Google Photos (Takeout) 移行パイプライン

Google フォト（Google Takeout エクスポート）から Cloudflare R2（**永続マスター原本**）へ全件移行・検証し、Amazon Photos / YouTube へ配布するルートです。

- **入力元**: Google Takeout ZIP / 2GB超単体動画
- **設定ファイル**: リポジトリルート `config.json`
- **R2 バケット / プレフィックス**: `takeout-archive`（`takeout/...`, `画像/...`, `動画/...` — 永続原本保持）
- **SQLite 台帳**: `data/migration_state.db`, `data/sync_history.db`
- **主要スクリプト**: リポジトリルート直下の `bridge.py`, `takeout_browser.py`, `downloader.py`, `extractor.py`, `splitter.py`, `verifier.py`（※後方互換性のためルート直下に維持）

> Android 一眼レフ SD カードからの日常取り込みは、完全に分離された **Route 2（[`pipelines/android_dslr/`](../android_dslr/README.md)）** を使用します。
