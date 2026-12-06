"""YouTube uploader module for Takeout media bridge.

Provides `upload_to_youtube` and `upload_video_to_youtube` which upload video files
to YouTube using Data API v3, with OAuth2 token handling, multi-channel credential
support, large-file resumable chunking, and retry on transient errors.
"""

from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import time
from typing import Dict, List, Optional, Union

from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from google.oauth2.credentials import Credentials

from utils import retry

YOUTUBE_UPLOAD_SCOPE = "https://www.googleapis.com/auth/youtube.force-ssl"
CHUNK_SIZE = 16 * 1024 * 1024  # 16 MB default resumable-upload chunks
LARGE_FILE_THRESHOLD = 500 * 1024 * 1024  # 500 MB
LARGE_FILE_CHUNK_SIZE = 32 * 1024 * 1024  # 32 MB chunks for large videos
RETRIABLE_HTTP_STATUS_CODES = {500, 502, 503, 504}


def _build_youtube_client(credentials: Credentials):
    """Build and return an authenticated YouTube API client."""
    return build("youtube", "v3", credentials=credentials, cache_discovery=False)


def inspect_client_secrets(client_secrets_path: Union[str, Path]) -> Dict[str, str]:
    """Validate and inspect a Google OAuth ``client_secret*.json`` file.

    Returns a dict with ``project_id``, ``client_id``, and ``client_type``
    (``installed`` or ``web``). Raises ``FileNotFoundError`` or ``ValueError``
    with actionable guidance if the file is missing or malformed.
    """
    path = Path(client_secrets_path).expanduser()
    if not path.is_file():
        raise FileNotFoundError(
            f"OAuth client secrets file not found: {path}. "
            "Download a Desktop App OAuth 2.0 Client JSON from Google Cloud Console "
            "and pass it with --client-secrets <path>."
        )
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Invalid JSON in client secrets file {path}: {exc}") from exc

    if isinstance(data, dict) and isinstance(data.get("installed"), dict):
        section = data["installed"]
        client_type = "installed"
    elif isinstance(data, dict) and isinstance(data.get("web"), dict):
        section = data["web"]
        client_type = "web"
    else:
        raise ValueError(
            f"Unsupported client secrets format in {path}: expected top-level 'installed' "
            "(Desktop app) or 'web' key."
        )

    client_id = str(section.get("client_id") or "")
    if not client_id:
        raise ValueError(f"Missing 'client_id' in client secrets file: {path}")

    project_id = str(section.get("project_id") or path.resolve())
    return {
        "project_id": project_id,
        "client_id": client_id,
        "client_type": client_type,
        "path": str(path),
    }


def inspect_credentials_file(cred_path: Union[str, Path]) -> Dict[str, object]:
    """Read lightweight metadata (``client_id``, ``has_refresh_token``) from a token JSON."""
    path = Path(cred_path).expanduser()
    if not path.is_file():
        return {"exists": False, "client_id": "", "has_refresh_token": False}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return {
            "exists": True,
            "client_id": str(data.get("client_id") or ""),
            "has_refresh_token": bool(data.get("refresh_token")),
        }
    except Exception:
        return {"exists": True, "client_id": "", "has_refresh_token": False}


def _get_youtube_credentials(
    youtube_cfg: dict,
    interactive: bool = True,
    force_reauth: bool = False,
    open_browser: bool = True,
    login_hint: Optional[str] = None,
) -> Credentials:
    """Load, refresh, or obtain OAuth2 credentials from *youtube_cfg*.

    Parameters
    ----------
    youtube_cfg:
        Dict containing ``client_secrets_file`` and ``credentials_file``.
    interactive:
        If False, raises RuntimeError instead of launching a local OAuth browser
        (prevents headless cron jobs from hanging indefinitely).
    force_reauth:
        If True, ignores any existing token and runs a fresh OAuth flow so the
        user can explicitly select a Google account / brand account / channel.
    open_browser:
        If False, prints the authorization URL instead of opening the default
        browser (useful when authenticating a different Google account in an
        incognito window or separate Chrome profile).
    login_hint:
        Optional Google account email passed as OAuth ``login_hint`` to pre-select
        the intended Google account.
    """
    creds = None
    cred_path = Path(youtube_cfg.get("credentials_file", "youtube_credentials.json"))
    if not force_reauth and cred_path.is_file():
        try:
            creds = Credentials.from_authorized_user_file(str(cred_path))
        except Exception as exc:
            logging.warning("Failed to load credentials from %s: %s", cred_path, exc)
            creds = None

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token and not force_reauth:
            try:
                creds.refresh(Request())
                cred_path.parent.mkdir(parents=True, exist_ok=True)
                cred_path.write_text(creds.to_json())
                logging.info("Refreshed and saved YouTube credentials to %s", cred_path)
            except Exception as e:
                logging.warning("Failed to refresh YouTube token (%s): %s", cred_path, e)
                creds = None

        if not creds:
            if not interactive:
                raise RuntimeError(
                    f"Valid YouTube credentials not available at {cred_path} "
                    "and interactive OAuth is disabled."
                )
            client_secrets_file = youtube_cfg.get("client_secrets_file", "client_secret.json")
            inspect_client_secrets(client_secrets_file)

            scopes = [YOUTUBE_UPLOAD_SCOPE]
            flow = InstalledAppFlow.from_client_secrets_file(
                str(Path(client_secrets_file).expanduser()), scopes
            )
            server_kwargs = {
                "port": 0,
                "open_browser": open_browser,
                "prompt": "select_account consent",
                "authorization_prompt_message": (
                    "以下のURLを認証したいGoogleアカウントのブラウザ（またはシークレットウィンドウ）で開いてください:\n{url}\n"
                ),
            }
            if login_hint:
                server_kwargs["login_hint"] = login_hint
            creds = flow.run_local_server(**server_kwargs)
            cred_path.parent.mkdir(parents=True, exist_ok=True)
            cred_path.write_text(creds.to_json())
            logging.info("Saved new YouTube credentials to %s", cred_path)

    return creds


def get_channel_info(credentials: Credentials) -> Dict[str, Union[str, int]]:
    """Fetch basic metadata for the authenticated YouTube channel."""
    youtube = _build_youtube_client(credentials)
    resp = (
        youtube.channels()
        .list(part="snippet,contentDetails,statistics", mine=True)
        .execute()
    )
    items = resp.get("items", [])
    if not items:
        raise RuntimeError("No YouTube channel found for the authenticated credentials.")
    ch = items[0]
    snippet = ch.get("snippet", {})
    stats = ch.get("statistics", {})
    uploads_id = (
        ch.get("contentDetails", {})
        .get("relatedPlaylists", {})
        .get("uploads", "")
    )
    return {
        "channel_id": ch["id"],
        "title": snippet.get("title", ""),
        "custom_url": snippet.get("customUrl", ""),
        "uploads_playlist_id": uploads_id,
        "video_count": int(stats.get("videoCount", 0)),
    }


def choose_chunk_size(file_path: Path, explicit_chunk_size: Optional[int] = None) -> int:
    """Select an optimal resumable chunk size based on file size."""
    if explicit_chunk_size is not None and explicit_chunk_size > 0:
        return explicit_chunk_size
    try:
        if file_path.is_file() and file_path.stat().st_size >= LARGE_FILE_THRESHOLD:
            return LARGE_FILE_CHUNK_SIZE
    except OSError:
        pass
    return CHUNK_SIZE


def is_quota_or_limit_error(exc: Exception) -> bool:
    """Return True if *exc* indicates YouTube daily quota / upload limit exhaustion."""
    err_str = str(exc)
    return any(
        token in err_str
        for token in (
            "quotaExceeded",
            "uploadLimitExceeded",
            "rateLimitExceeded",
            "Video Uploads per day",
        )
    )


@retry(attempts=3, backoff=2)
def upload_video_to_youtube(
    credentials: Credentials,
    file_path: Path,
    title: str = "",
    description: str = "",
    privacy_status: str = "private",
    tags: Optional[List[str]] = None,
    category_id: str = "22",
    chunk_size: Optional[int] = None,
) -> str:
    """Upload a single video file to YouTube and return the video ID.

    Automatically scales resumable chunk size for large files and retries
    transient 5xx errors mid-transfer without restarting from byte 0.
    """
    file_path = Path(file_path)
    if not title:
        title = file_path.stem
    # YouTube title limit is 100 characters
    if len(title) > 100:
        title = title[:97] + "..."
    if not description:
        description = f"Uploaded by takeout-media-bridge on {datetime.now(timezone.utc).isoformat()}"

    resolved_chunk = choose_chunk_size(file_path, chunk_size)
    logging.info(
        "Uploading %s to YouTube as '%s' (%s, chunk=%dMB)",
        file_path,
        title,
        privacy_status,
        resolved_chunk // (1024 * 1024),
    )

    youtube = _build_youtube_client(credentials)

    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags if tags is not None else ["takeout", "google-photos"],
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": privacy_status,
        },
    }

    media = MediaFileUpload(
        str(file_path),
        chunksize=resolved_chunk,
        resumable=True,
    )

    request = youtube.videos().insert(
        part=",".join(body.keys()),
        body=body,
        media_body=media,
    )

    response = None
    chunk_retry = 0
    max_chunk_retries = 5
    while response is None:
        try:
            status, response = request.next_chunk()
            chunk_retry = 0
            if status:
                logging.debug("Upload progress: %d%%", int(status.progress() * 100))
        except HttpError as err:
            if err.resp.status in RETRIABLE_HTTP_STATUS_CODES and chunk_retry < max_chunk_retries:
                chunk_retry += 1
                sleep_sec = min(2 ** chunk_retry, 30)
                logging.warning(
                    "Transient HTTP %s during chunk upload (retry %d/%d in %ds)...",
                    err.resp.status,
                    chunk_retry,
                    max_chunk_retries,
                    sleep_sec,
                )
                time.sleep(sleep_sec)
                continue
            raise

    video_id = response["id"]
    logging.info("Upload complete. YouTube video ID: %s", video_id)
    return video_id


def upload_to_youtube(
    videos_or_creds: Union[List[Path], Credentials],
    cfg_or_file: Union[dict, Path],
    title: str = "",
    description: str = "",
    privacy_status: str = "private",
):
    """Upload videos to YouTube.

    Supports both:
    - ``upload_to_youtube(video_files: List[Path], youtube_cfg: dict)`` (batch pipeline)
    - ``upload_to_youtube(credentials: Credentials, file_path: Path, ...)`` (single file)
    """
    if isinstance(videos_or_creds, Credentials):
        return upload_video_to_youtube(
            videos_or_creds,
            Path(cfg_or_file),
            title=title,
            description=description,
            privacy_status=privacy_status,
        )

    video_files: List[Path] = videos_or_creds
    youtube_cfg: dict = cfg_or_file
    if not video_files:
        logging.info("No video files to upload to YouTube.")
        return []

    creds = _get_youtube_credentials(youtube_cfg)
    uploaded_ids = []
    for video_path in video_files:
        try:
            vid = upload_video_to_youtube(
                creds,
                video_path,
                title=title,
                description=description,
                privacy_status=privacy_status,
            )
            uploaded_ids.append(vid)
        except Exception as e:
            logging.error("Failed to upload %s to YouTube: %s", video_path, e)
    return uploaded_ids
