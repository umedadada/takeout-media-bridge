# takeout-media-bridge

Media routing & backup pipelines bridging **Google Photos** and **Android DSLR SD cards** to Cloudflare R2, Amazon Photos, and YouTube.

## 🧭 Two Independent Pipeline Routes

本リポジトリは入力元ごとに **2つの独立したルート** に明確に分離されています（設定・R2 バケット・プレフィックス・SQLite 台帳・同期フォルダは一切混線しません）：

| レイヤー | Route 1: Google Photos (`google_takeout`) | Route 2: Android DSLR (`android_dslr`) |
| :--- | :--- | :--- |
| **概要・ガイド** | [`pipelines/google_takeout/README.md`](pipelines/google_takeout/README.md) | [`pipelines/android_dslr/README.md`](pipelines/android_dslr/README.md) |
| **入力元** | Google Takeout ZIP / 2GB超単体動画 | 一眼レフ SDカード → Android アプリ (`pipelines/android_dslr/android_app/`) |
| **設定ファイル** | `config.json` | `pipelines/android_dslr/router/dslr_config.json` |
| **R2 バケット / 運用** | `takeout-archive`（永続マスター原本） | `dslr-staging`（一時ステージング・検証後自動削除） |
| **R2 プレフィックス** | `takeout/...` / `画像/...` / `動画/...` | `android-dslr/inbox/{YYYY-MM-DD}/{image\|video}/...` |
| **SQLite 台帳** | `data/migration_state.db`, `data/sync_history.db` | `data/android_dslr_router.db` |
| **Amazon Photos 監視先** | `~/Pictures/Amazon Photos/` | `~/Pictures/Amazon Photos/Android_DSLR_Inbox/` |
| **共通基盤** | [`shared/r2_integrity.py`](shared/r2_integrity.py) | [`shared/r2_integrity.py`](shared/r2_integrity.py) |

---

## 🌟 Route 1 (Google Takeout) Features

- 📸 **Google Photos-style Web Viewer**: Browse your R2 photo and video archive with a modern, high-performance Google Photos-inspired Web UI (Timeline grid, EXIF inspector, albums, interactive shooting location map, favorites, and timeline quick navigation).
- 📥 **Takeout Download**: Download large Google Takeout archives directly via URL with automatic retry on transient errors (e.g. 503).
- 📦 **Archive Extraction**: Extract ZIP archives and enumerate media contents.
- ☁️ **Cloudflare R2 Upload**: Upload all files to Cloudflare R2 (S3-compatible) concurrently with multipart threshold for large files.
- 🔍 **Strict Verification**: Validate uploaded files against original local files using MD5 checksums / ETags.
- 🖼️ **Amazon Photos Integration**: Filter image files (`.jpg`, `.png`, `.heic`, `.gif`, etc.) and upload concurrently with retry.
- 🎬 **YouTube Upload**: Filter video files (`.mp4`, `.mov`, `.avi`, `.mkv`, etc.) and upload using YouTube Data API v3 with resumable upload chunks.
- 📊 **Progress Bars**: Visual progress monitoring via `tqdm`.
- 🔁 **Exponential Backoff**: Resilient upload and download handling with `@retry` decorator.
- 🐳 **Docker Support**: Containerized execution with a lightweight Python image.
- 📝 **Rotating File Logs**: Optional `--log-file` support for long-running batch migrations.
- 🚨 **Error Reporting**: Optional `--error-report` JSON output for failed files to facilitate manual retries.

---

## 📋 Prerequisites

- **Python**: 3.10 or 3.11+
- **Cloudflare R2**: Account ID, Access Key ID, Secret Access Key, and bucket name.
- **Google Cloud / YouTube API**: A Google Cloud project with the **YouTube Data API v3** enabled and an OAuth 2.0 Client ID credentials file (`client_secret.json`).
- **Amazon Photos**: An OAuth2 access token and upload endpoint.

---

## 🚀 Installation

### Local Environment

```bash
git clone https://github.com/umedadada/takeout-media-bridge.git
cd takeout-media-bridge

# Create and activate virtual environment
python3 -m venv .venv
source .venv/bin/activate

# Install dependencies
pip install -r requirements.txt
```

### Docker

```bash
docker build -t takeout-media-bridge .
```

---

## ⚙️ Configuration

Create a `config.json` file in the project directory (or specify another path with `--config`):

```json
{
  "r2": {
    "endpoint_url": "https://<ACCOUNT_ID>.r2.cloudflarestorage.com",
    "access_key_id": "<R2_ACCESS_KEY_ID>",
    "secret_access_key": "<R2_SECRET_ACCESS_KEY>",
    "bucket": "takeout-media-archive"
  },
  "youtube": {
    "client_secrets_file": "client_secret.json",
    "credentials_file": "youtube_credentials.json"
  },
  "amazon_photos": {
    "access_token": "<AMAZON_PHOTOS_OAUTH_TOKEN>",
    "upload_endpoint": "https://photos.amazon.com/api/v1/uploads"
  }
}
```

### Environment Variable Overrides

All settings can be provided or overridden using environment variables:

| Environment Variable | Config Path | Description |
|----------------------|-------------|-------------|
| `R2_ENDPOINT` | `r2.endpoint_url` | Cloudflare R2 S3 endpoint URL |
| `R2_KEY_ID` | `r2.access_key_id` | Cloudflare R2 Access Key ID |
| `R2_SECRET` | `r2.secret_access_key` | Cloudflare R2 Secret Access Key |
| `R2_BUCKET` | `r2.bucket` | Cloudflare R2 Bucket name |
| `YOUTUBE_CLIENT_SECRETS` | `youtube.client_secrets_file` | Path to `client_secret.json` |
| `YOUTUBE_CREDENTIALS` | `youtube.credentials_file` | Path to stored OAuth credentials |
| `AMAZON_PHOTOS_TOKEN` | `amazon_photos.access_token` | Amazon Photos OAuth token |
| `AMAZON_PHOTOS_ENDPOINT` | `amazon_photos.upload_endpoint` | Amazon Photos upload API endpoint |

---

## 💻 Usage

### 📸 Launch Google Photos-style Web Viewer

Start the interactive Web Viewer to browse photos and videos in your Cloudflare R2 archive:

```bash
# Direct runner
python run_viewer.py --port 8080

# Or via bridge.py
python bridge.py --viewer --port 8080

# With demo sample photo generation (if R2 is not configured yet)
python run_viewer.py --demo
```

Open your browser at `http://localhost:8080` to access:
- **Timeline**: Google Photos-style responsive grid grouped by shooting date.
- **Year/Month Navigation**: Quick scroller on the right edge to jump across years and months.
- **Lightbox Viewer**: Fullscreen media viewer with video playback, zoom, download, and favorites.
- **EXIF Inspector**: Sidebar showing shooting date/time, camera model, lens, exposure, dimensions, and Takeout metadata.
- **Interactive Map**: OpenStreetMap Leaflet integration plotting photos by GPS coordinates.
- **Albums**: Automatic grouping by Google Takeout folders (e.g. *Photos from 2024*, vacation albums).
- **R2 Sync**: Synchronize and index new files from Cloudflare R2 on demand with background scanning and live progress.
- **Light/Dark Mode & Zoom**: Customizable grid sizing (small, medium, large) and dark/light theme toggle.

---

### 📺 Multi-Account YouTube Channels & Mirroring (`youtube_mirror.py`)

`youtube_mirror.py` supports mirroring videos and playlists across any number of YouTube channels — including channels owned by **different Google accounts** and/or **separate GCP OAuth projects** (which gives each GCP project its own independent YouTube Data API daily quota).

#### Adding a Channel from Another Google Account

Choose either setup option:

- **Option A (Quickest — share existing GCP project)**:
  1. In Google Cloud Console → **Google Auth Platform → Audience → Test users**, add the other Google account's email address.
  2. Run:
     ```bash
     python youtube_mirror.py --add-channel ch_c --account sub@gmail.com --no-browser --scan-after-auth
     ```
     Open the printed URL in a Chrome profile or incognito window logged into `sub@gmail.com`, authorize, and select the target YouTube channel.

- **Option B (Recommended for large migrations — independent daily quota)**:
  1. Sign in to Google Cloud Console with the other Google account, create a new project, enable **YouTube Data API v3**, and download a **Desktop app** OAuth 2.0 Client JSON (e.g. `~/Downloads/client_secret_sub.json`).
  2. Run:
     ```bash
     python youtube_mirror.py --add-channel ch_c \
       --client-secrets ~/Downloads/client_secret_sub.json \
       --account sub@gmail.com \
       --no-browser \
       --scan-after-auth
     ```
     The external secret JSON is automatically copied to `client_secret_ch_c.json` and registered under `youtube_channels.ch_c` in `config.json`.

#### Managing Channels & Syncing

```bash
# Check authentication status, account labels, and GCP quota groups
python youtube_mirror.py --channels

# Auto-assign the next channel slot name (e.g. ch_c, ch_d, ...)
python youtube_mirror.py --add-channel --account another@gmail.com --no-browser

# Temporarily disable / re-enable / remove a channel
python youtube_mirror.py --disable-channel ch_c
python youtube_mirror.py --enable-channel ch_c
python youtube_mirror.py --remove-channel ch_c --purge-db

# Scan & sync across all enabled channels (or specific targets)
python youtube_mirror.py --scan
python youtube_mirror.py --sync --target all --limit 85 --delay 15

# Upload directly to a specific channel (or all) via bridge.py
python bridge.py --from-r2 --youtube-channel ch_c
python bridge.py --from-r2 --youtube-channel ch_a,ch_c
python bridge.py --from-r2 --youtube-channel all
```

---

### Basic Execution

```bash
python bridge.py \
  --url "https://storage.googleapis.com/takeout-download-link..." \
  --config config.json
```

### With File Logging and Manifest

```bash
python bridge.py \
  --url "https://storage.googleapis.com/takeout-download-link..." \
  --config config.json \
  --log-level DEBUG \
  --log-file logs/bridge.log \
  --manifest
```

### With Error Reporting

```bash
python bridge.py \
  --url "https://storage.googleapis.com/takeout-download-link..." \
  --config config.json \
  --error-report failed_uploads.json
```

### Docker Execution

```bash
docker run --rm \
  -v $(pwd)/config.json:/app/config.json \
  -v $(pwd)/client_secret.json:/app/client_secret.json \
  -v $(pwd)/logs:/app/logs \
  -e R2_ENDPOINT="${R2_ENDPOINT}" \
  -e R2_KEY_ID="${R2_KEY_ID}" \
  -e R2_SECRET="${R2_SECRET}" \
  takeout-media-bridge \
  --url "https://storage.googleapis.com/takeout-download-link..." \
  --config config.json \
  --log-file /app/logs/bridge.log
```

---

## 🛠️ CLI Options

| Option | Default | Description |
|--------|---------|-------------|
| `--url` | *(required)* | Direct download URL for the Google Takeout archive |
| `--config` | `config.json` | Path to JSON configuration file |
| `--temp-dir` | *(auto)* | Directory for temporary files (cleaned up on exit) |
| `--log-level` | `INFO` | Logging level (`DEBUG`, `INFO`, `WARNING`, `ERROR`) |
| `--log-file` | *(none)* | Optional path to write rotating log files |
| `--manifest` | `False` | Generate a JSON manifest of uploaded files |
| `--error-report` | *(none)* | Path to write a JSON error report of failed files |

---

## 🧪 Testing

Run unit tests with pytest:

```bash
pip install -r requirements.txt
pytest -v
```

---

## ❓ Troubleshooting

### 1. `Configuration validation errors`
Verify that `config.json` has all required fields (`r2`, `youtube`, `amazon_photos`), or that corresponding environment variables are set.

### 2. YouTube OAuth Authorization
On the first run, the script opens a browser window or provides a link to authenticate with Google. Authorized tokens are stored in `youtube_credentials.json` for subsequent runs. In headless/Docker environments, authorize locally first and mount `youtube_credentials.json`.

### 3. Verification Mismatch on Large Files
Files larger than 8MB use S3 multipart upload. The ETag for multipart objects in S3/R2 reflects part checksums rather than a single MD5 hash. Ensure proper multipart verification or inspect `--error-report` output.

---

## 📄 License

MIT License
