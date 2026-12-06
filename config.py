"""Configuration loader and validator for takeout-media-bridge.

Provides `load_config` which reads a JSON file and validates required keys using
`jsonschema`.  Validation errors raise a clear `ValueError` so the CLI can abort
early.
"""

import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Dict, Optional

# Optional: add jsonschema for strict validation. If the package is not
# installed we fall back to a minimal key‑presence check.
try:
    from jsonschema import Draft7Validator
except ImportError:  # pragma: no cover
    Draft7Validator = None

CHANNEL_NAME_RE = re.compile(r"^[A-Za-z0-9_\-]+$")
RESERVED_CHANNEL_NAMES = {"all", "both", "default", "auto"}

CONFIG_SCHEMA = {
    "type": "object",
    "required": ["r2", "youtube", "amazon_photos"],
    "properties": {
        "r2": {
            "type": "object",
            "required": ["endpoint_url", "access_key_id", "secret_access_key", "bucket"],
        },
        "youtube": {
            "type": "object",
            "required": ["client_secrets_file", "credentials_file"],
        },
        "youtube_channels": {
            "type": "object",
            "additionalProperties": {
                "type": "object",
                "properties": {
                    "client_secrets_file": {"type": "string"},
                    "credentials_file": {"type": "string"},
                    "account_label": {"type": "string"},
                    "enabled": {"type": "boolean"},
                },
            },
        },
        "amazon_photos": {
            "type": "object",
            "required": ["access_token", "upload_endpoint"],
        },
    },
}


def validate_channel_name(channel_name: str) -> str:
    """Validate and return a normalized YouTube channel slot name."""
    name = (channel_name or "").strip()
    if not name or not CHANNEL_NAME_RE.match(name):
        raise ValueError(
            f"Invalid channel name {channel_name!r}. Use only letters, numbers, '_' and '-' (e.g. ch_c, sub_account)."
        )
    if name.lower() in RESERVED_CHANNEL_NAMES:
        raise ValueError(
            f"Channel name {name!r} is reserved. Choose another name (e.g. ch_c, sub_account)."
        )
    return name


def resolve_youtube_channel_config(
    cfg: dict,
    channel_name: str,
    explicit_client_secrets: Optional[str] = None,
    base_dir: Optional[Path] = None,
) -> Dict[str, object]:
    """Resolve YouTube auth settings for *channel_name* from *cfg*.

    Supports multiple Google accounts and per-channel GCP OAuth client secrets.
    """
    yt_cfg = cfg.get("youtube", {}) or {}
    channels_cfg = cfg.get("youtube_channels", {}) or {}
    ch_cfg = channels_cfg.get(channel_name, {}) or {}
    root = Path(base_dir) if base_dir is not None else Path(".")

    default_client = yt_cfg.get("client_secrets_file", "client_secret.json")
    per_ch_secret = root / f"client_secret_{channel_name}.json"
    if explicit_client_secrets:
        client_secrets = str(explicit_client_secrets)
    elif ch_cfg.get("client_secrets_file"):
        client_secrets = str(ch_cfg["client_secrets_file"])
    elif per_ch_secret.is_file():
        client_secrets = str(per_ch_secret) if base_dir is not None else f"client_secret_{channel_name}.json"
    else:
        client_secrets = str(default_client)

    default_cred = (
        yt_cfg.get("credentials_file", "youtube_credentials.json")
        if channel_name == "ch_a"
        else f"youtube_credentials_{channel_name}.json"
    )
    return {
        "client_secrets_file": client_secrets,
        "credentials_file": str(ch_cfg.get("credentials_file", default_cred)),
        "account_label": str(ch_cfg.get("account_label", "")),
        "enabled": bool(ch_cfg.get("enabled", True)),
    }


def save_youtube_channel_config(
    config_path: Path,
    channel_name: str,
    *,
    credentials_file: str,
    client_secrets_file: Optional[str] = None,
    account_label: Optional[str] = None,
    enabled: Optional[bool] = None,
) -> dict:
    """Persist or update *channel_name* under ``youtube_channels`` in *config_path*."""
    name = validate_channel_name(channel_name)
    config_path = Path(config_path)
    if not config_path.is_file():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    channels = raw.setdefault("youtube_channels", {})
    if not isinstance(channels, dict):
        channels = {}
        raw["youtube_channels"] = channels

    entry = dict(channels.get(name) or {})
    entry["credentials_file"] = str(credentials_file)
    if client_secrets_file is not None:
        entry["client_secrets_file"] = str(client_secrets_file)
    if account_label is not None and account_label != "":
        entry["account_label"] = str(account_label)
    if enabled is not None:
        entry["enabled"] = bool(enabled)
    elif "enabled" not in entry:
        entry["enabled"] = True

    channels[name] = entry
    _validate(raw)
    config_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return raw


def remove_youtube_channel_config(config_path: Path, channel_name: str) -> bool:
    """Remove *channel_name* from ``youtube_channels`` in *config_path*. Returns True if removed."""
    config_path = Path(config_path)
    if not config_path.is_file():
        raise FileNotFoundError(f"Config file not found: {config_path}")

    raw = json.loads(config_path.read_text(encoding="utf-8"))
    channels = raw.get("youtube_channels")
    if not isinstance(channels, dict) or channel_name not in channels:
        return False
    del channels[channel_name]
    config_path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return True


def _validate(config: dict) -> None:
    """Validate the loaded configuration.

    If ``jsonschema`` is unavailable, perform a lightweight existence check.
    """
    if Draft7Validator is None:
        # Simple presence check – raise if any required top‑level key is missing.
        missing = [k for k in CONFIG_SCHEMA["required"] if k not in config]
        if missing:
            raise ValueError(f"Missing required config sections: {missing}")
        return
    validator = Draft7Validator(CONFIG_SCHEMA)
    errors = sorted(validator.iter_errors(config), key=lambda e: e.path)
    if errors:
        msgs = "; ".join([f"{'/'.join(map(str, e.path))}: {e.message}" for e in errors])
        raise ValueError(f"Configuration validation errors: {msgs}")


def load_config(config_path: Path) -> dict:
    """Load JSON configuration from *config_path* and validate it.

    The function exits the process with an error message if the file cannot be
    read or validation fails.
    """
    if not config_path.is_file():
        logging.error("Config file %s not found", config_path)
        sys.exit(1)
    with config_path.open() as f:
        cfg = json.load(f)
    # Merge environment variables (override config file)
    env_map = {
        "r2": {
            "endpoint_url": os.getenv("R2_ENDPOINT"),
            "access_key_id": os.getenv("R2_KEY_ID"),
            "secret_access_key": os.getenv("R2_SECRET"),
            "bucket": os.getenv("R2_BUCKET"),
        },
        "youtube": {
            "client_secrets_file": os.getenv("YOUTUBE_CLIENT_SECRETS"),
            "credentials_file": os.getenv("YOUTUBE_CREDENTIALS"),
        },
        "amazon_photos": {
            "access_token": os.getenv("AMAZON_PHOTOS_TOKEN"),
            "upload_endpoint": os.getenv("AMAZON_PHOTOS_ENDPOINT"),
            "sync_dir": os.getenv("AMAZON_PHOTOS_SYNC_DIR"),
        },
    }
    for section, values in env_map.items():
        if section not in cfg:
            cfg[section] = {}
        for key, val in values.items():
            if val is not None:
                cfg[section][key] = val
    try:
        _validate(cfg)
    except ValueError as e:
        logging.error("Invalid configuration: %s", e)
        sys.exit(1)
    return cfg
