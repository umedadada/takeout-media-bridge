# SD2R2 — 一眼レフ SDカード → Cloudflare R2 自動アップローダー (Android)

Android 端末に USB-OTG SD カードリーダーを挿すだけで、一眼レフの写真（JPEG / RAW）と動画（MP4 / MOV 等）を検出し、スマホ内部ストレージを消費せずに **16MB ストリーミング・マルチパート** で Cloudflare R2 (`dslr-staging`) へ直接アップロードするアプリです。

## 主な機能
- **USB-OTG 自動検知 + SAF 永続権限**: SD カードリーダー接続でアプリが反応し、記憶済み SD カードを自動スキャン
- **1 タップ送信開始**: 未送信の枚数（写真/動画別）・合計容量を確認してから 1 タップで開始（誤爆防止）
- **スマホ容量消費ゼロ**: SD カードから 16MB チャンクで直接 R2 へ送信（途中切断時も Room DB チェックポイントからレジューム）
- **ETag 厳密検証 & 読み取り専用**: 単一PUT / マルチパート ETag をローカル検証。SD カード内の原本は一切削除しません
- **JSON 一括設定**: R2 接続情報を JSON 貼り付けでワンタッチ設定（EncryptedSharedPreferences で暗号化保存）

## ビルド方法

### 方法 1：Android Studio（推奨）
1. Android Studio で `pipelines/android_dslr/android_app` を開く
2. Gradle Sync 完了後、`Run 'app'` または `Build > Build APK(s)` を実行

### 方法 2：GitHub Actions（ローカルに Android Studio 不要）
`pipelines/android_dslr/android_app/ci-template/build-android-apk.yml` をリポジトリ直下の `.github/workflows/build-android-apk.yml` に配置（GitHub Web UI または `workflow` スコープ付き PAT で追加）すると、Push / 手動実行で単体テストと APK ビルドが走り、`sd2r2-debug-apk` としてダウンロード可能になります。

## 初期設定用 JSON フォーマット
アプリの「設定」タブ →「JSON を貼り付けて一括入力」に以下を貼り付けます：

```json
{
  "account_id": "<Cloudflare Account ID>",
  "bucket": "dslr-staging",
  "access_key_id": "<dslr-staging 専用 Access Key ID>",
  "secret_access_key": "<dslr-staging 専用 Secret Access Key>"
}
```
