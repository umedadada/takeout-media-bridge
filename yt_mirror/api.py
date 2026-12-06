"""YouTube Data API v3 helpers for channel scanning, playlist mirroring, and sync tags."""

import logging
import re
from typing import Any, Dict, List, Optional

logger = logging.getLogger("yt_mirror.api")

SYNC_ID_PATTERN = re.compile(r"\[sync-id:\s*([A-Za-z0-9_\-:.]+)\]")
ISO8601_DURATION_RE = re.compile(
    r"^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?)?$"
)


def parse_iso8601_duration(duration_str: Optional[str]) -> Optional[float]:
    """Convert YouTube ISO-8601 duration (e.g. 'PT1H2M10S') into total seconds."""
    if not duration_str:
        return None
    m = ISO8601_DURATION_RE.match(duration_str.strip())
    if not m:
        return None
    days = float(m.group("days") or 0)
    hours = float(m.group("hours") or 0)
    minutes = float(m.group("minutes") or 0)
    seconds = float(m.group("seconds") or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def extract_sync_id(description: Optional[str]) -> Optional[str]:
    """Extract embedded ``[sync-id: ...]`` tag from a video description if present."""
    if not description:
        return None
    m = SYNC_ID_PATTERN.search(description)
    return m.group(1) if m else None


def append_sync_id(description: Optional[str], sync_id: str) -> str:
    """Append ``[sync-id: <sync_id>]`` to description unless already present."""
    base = (description or "").strip()
    existing = extract_sync_id(base)
    if existing == sync_id:
        return base
    tag = f"[sync-id: {sync_id}]"
    if not base:
        return tag
    # YouTube description limit is 5000 chars
    max_base = 5000 - len(tag) - 2
    if len(base) > max_base:
        base = base[: max(0, max_base)]
    return f"{base}\n\n{tag}"


def fetch_channel_profile(youtube) -> Dict[str, Any]:
    """Fetch authenticated channel's ID, title, uploads playlist ID, and video count."""
    resp = (
        youtube.channels()
        .list(part="snippet,contentDetails,statistics", mine=True)
        .execute()
    )
    items = resp.get("items", [])
    if not items:
        raise RuntimeError("No channel returned by YouTube API for current credentials.")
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


def fetch_all_channel_videos(youtube, uploads_playlist_id: str) -> List[Dict[str, Any]]:
    """List every video (including private/unlisted) in a channel's uploads playlist."""
    video_ids: List[str] = []
    page_token: Optional[str] = None

    while True:
        req = youtube.playlistItems().list(
            part="contentDetails",
            playlistId=uploads_playlist_id,
            maxResults=50,
            pageToken=page_token,
        )
        resp = req.execute()
        for item in resp.get("items", []):
            vid = item.get("contentDetails", {}).get("videoId")
            if vid:
                video_ids.append(vid)
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    logger.info("Found %d video IDs in uploads playlist %s", len(video_ids), uploads_playlist_id)

    videos: List[Dict[str, Any]] = []
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        resp = (
            youtube.videos()
            .list(part="snippet,contentDetails,status", id=",".join(batch))
            .execute()
        )
        for v in resp.get("items", []):
            snippet = v.get("snippet", {})
            content = v.get("contentDetails", {})
            status = v.get("status", {})
            videos.append(
                {
                    "video_id": v["id"],
                    "title": snippet.get("title", ""),
                    "description": snippet.get("description", ""),
                    "published_at": snippet.get("publishedAt", ""),
                    "duration_sec": parse_iso8601_duration(content.get("duration")),
                    "privacy_status": status.get("privacyStatus", "private"),
                    "upload_status": status.get("uploadStatus", ""),
                }
            )
    return videos


def fetch_all_playlists_and_items(youtube) -> List[Dict[str, Any]]:
    """Fetch all user-created playlists and their ordered video items."""
    playlists: List[Dict[str, Any]] = []
    page_token: Optional[str] = None

    while True:
        resp = (
            youtube.playlists()
            .list(
                part="snippet,status,contentDetails",
                mine=True,
                maxResults=50,
                pageToken=page_token,
            )
            .execute()
        )
        for pl in resp.get("items", []):
            snippet = pl.get("snippet", {})
            status = pl.get("status", {})
            playlists.append(
                {
                    "playlist_id": pl["id"],
                    "title": snippet.get("title", ""),
                    "description": snippet.get("description", ""),
                    "privacy_status": status.get("privacyStatus", "private"),
                    "item_count": int(pl.get("contentDetails", {}).get("itemCount", 0)),
                    "items": [],
                }
            )
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    for pl in playlists:
        pl_items: List[Dict[str, Any]] = []
        pt: Optional[str] = None
        while True:
            resp = (
                youtube.playlistItems()
                .list(
                    part="snippet,contentDetails",
                    playlistId=pl["playlist_id"],
                    maxResults=50,
                    pageToken=pt,
                )
                .execute()
            )
            for item in resp.get("items", []):
                vid = item.get("contentDetails", {}).get("videoId")
                if not vid:
                    continue
                pl_items.append(
                    {
                        "item_id": item["id"],
                        "video_id": vid,
                        "position": int(item.get("snippet", {}).get("position", len(pl_items))),
                        "title": item.get("snippet", {}).get("title", ""),
                    }
                )
            pt = resp.get("nextPageToken")
            if not pt:
                break
        pl["items"] = sorted(pl_items, key=lambda x: x["position"])

    logger.info("Fetched %d playlists with items", len(playlists))
    return playlists


def create_playlist(
    youtube,
    title: str,
    description: str = "",
    privacy_status: str = "private",
) -> str:
    """Create a new YouTube playlist and return its playlist ID."""
    body = {
        "snippet": {
            "title": title[:150],
            "description": (description or "")[:5000],
        },
        "status": {
            "privacyStatus": privacy_status,
        },
    }
    resp = youtube.playlists().insert(part="snippet,status", body=body).execute()
    pl_id = resp["id"]
    logger.info("Created playlist '%s' (%s) -> %s", title, privacy_status, pl_id)
    return pl_id


def add_video_to_playlist(
    youtube,
    playlist_id: str,
    video_id: str,
    position: Optional[int] = None,
) -> str:
    """Insert a video into a playlist and return the new playlistItem ID."""
    snippet: Dict[str, Any] = {
        "playlistId": playlist_id,
        "resourceId": {
            "kind": "youtube#video",
            "videoId": video_id,
        },
    }
    if position is not None and position >= 0:
        snippet["position"] = int(position)
    resp = youtube.playlistItems().insert(part="snippet", body={"snippet": snippet}).execute()
    return resp["id"]
