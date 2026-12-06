"""Dedicated configuration loader for the Android DSLR pipeline route.

Completely decoupled from the Google Photos Takeout `config.json` so that
bucket credentials (`dslr-staging`), prefixes (`android-dslr/inbox/`),
watch directories, and SQLite ledgers never collide between the two routes.
"""

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

DEFAULT_DSLR_CONFIG_PATH = Path(__file__).resolve().parent / "dslr_config.json"


def load_dslr_config(
    config_path: Optional[Path] = None,
    fallback_root_config: Optional[Path] = None,
) -> Dict[str, Any]:
    """Load the dedicated Android DSLR route config (with env var overrides)."""
    path = Path(config_path) if config_path else DEFAULT_DSLR_CONFIG_PATH
    cfg: Dict[str, Any] = {}

    if path.is_file():
        with path.open("r", encoding="utf-8") as f:
            cfg = json.load(f)
    elif fallback_root_config and Path(fallback_root_config).is_file():
        with Path(fallback_root_config).open("r", encoding="utf-8") as f:
            root_cfg = json.load(f)
        root_r2 = root_cfg.get("r2", {})
        cfg = {
            "route": "android_dslr",
            "r2_staging": {
                "endpoint_url": root_r2.get("endpoint_url", ""),
                "access_key_id": root_r2.get("access_key_id", ""),
                "secret_access_key": root_r2.get("secret_access_key", ""),
                "bucket": root_r2.get("dslr_staging_bucket", "dslr-staging"),
                "prefix": "android-dslr/inbox/",
            },
            "amazon_photos": {
                "sync_dir": "~/Pictures/Amazon Photos/Android_DSLR_Inbox",
            },
            "youtube": {
                "client_secrets_file": root_cfg.get("youtube", {}).get("client_secrets_file", "client_secret.json"),
                "credentials_file": root_cfg.get("youtube", {}).get("credentials_file", "youtube_credentials.json"),
                "privacy_status": "private",
                "extra_playlist": "DSLR",
                "mirror_db_path": "data/yt_mirror.db",
            },
            "ledger": {
                "db_path": "data/android_dslr_router.db",
            },
        }
    else:
        raise FileNotFoundError(
            f"Android DSLR config not found at {path}. "
            f"Copy dslr_config.example.json -> dslr_config.json (or pass --fallback-root-config config.json)."
        )

    r2 = cfg.setdefault("r2_staging", {})
    r2.setdefault("bucket", "dslr-staging")
    r2.setdefault("prefix", "android-dslr/inbox/")
    if os.getenv("DSLR_R2_ENDPOINT"):
        r2["endpoint_url"] = os.getenv("DSLR_R2_ENDPOINT")
    if os.getenv("DSLR_R2_KEY_ID"):
        r2["access_key_id"] = os.getenv("DSLR_R2_KEY_ID")
    if os.getenv("DSLR_R2_SECRET"):
        r2["secret_access_key"] = os.getenv("DSLR_R2_SECRET")
    if os.getenv("DSLR_R2_BUCKET"):
        r2["bucket"] = os.getenv("DSLR_R2_BUCKET")
    if os.getenv("DSLR_R2_PREFIX"):
        r2["prefix"] = os.getenv("DSLR_R2_PREFIX")

    amz = cfg.setdefault("amazon_photos", {})
    amz.setdefault("sync_dir", "~/Pictures/Amazon Photos/Android_DSLR_Inbox")

    yt = cfg.setdefault("youtube", {})
    yt.setdefault("client_secrets_file", "client_secret.json")
    yt.setdefault("credentials_file", "youtube_credentials.json")
    yt.setdefault("privacy_status", "private")
    yt.setdefault("extra_playlist", "DSLR")
    yt.setdefault("mirror_db_path", "data/yt_mirror.db")

    ledger = cfg.setdefault("ledger", {})
    ledger.setdefault("db_path", "data/android_dslr_router.db")

    missing = [k for k in ("endpoint_url", "access_key_id", "secret_access_key", "bucket") if not r2.get(k)]
    if missing:
        raise ValueError(f"Missing required r2_staging keys in Android DSLR config: {missing}")

    return cfg
