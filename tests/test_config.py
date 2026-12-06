"""Unit tests for config module."""
import pytest
import json
import sys
import os
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


class TestLoadConfig:
    def test_loads_valid_config(self, tmp_path):
        cfg_data = {
            "r2": {
                "endpoint_url": "https://test.r2.cf.com",
                "access_key_id": "key",
                "secret_access_key": "secret",
                "bucket": "bucket",
            },
            "youtube": {
                "client_secrets_file": "client.json",
                "credentials_file": "creds.json",
            },
            "amazon_photos": {
                "access_token": "tok",
                "upload_endpoint": "http://endpoint",
            },
        }
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps(cfg_data))

        from config import load_config
        result = load_config(cfg_file)
        assert result["r2"]["bucket"] == "bucket"

    def test_env_vars_override_config(self, tmp_path, monkeypatch):
        cfg_data = {
            "r2": {
                "endpoint_url": "https://test.r2.cf.com",
                "access_key_id": "key",
                "secret_access_key": "secret",
                "bucket": "bucket",
            },
            "youtube": {
                "client_secrets_file": "client.json",
                "credentials_file": "creds.json",
            },
            "amazon_photos": {
                "access_token": "tok",
                "upload_endpoint": "http://endpoint",
            },
        }
        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps(cfg_data))

        monkeypatch.setenv("R2_BUCKET", "env-bucket")

        import importlib
        import config as cfg_module
        importlib.reload(cfg_module)
        from config import load_config
        result = load_config(cfg_file)
        assert result["r2"]["bucket"] == "env-bucket"

    def test_missing_file_exits(self, tmp_path):
        from config import load_config
        with pytest.raises(SystemExit):
            load_config(tmp_path / "nonexistent.json")


class TestMultiAccountYoutubeConfig:
    def _base_config(self):
        return {
            "r2": {
                "endpoint_url": "https://test.r2.cf.com",
                "access_key_id": "key",
                "secret_access_key": "secret",
                "bucket": "bucket",
            },
            "youtube": {
                "client_secrets_file": "client_secret.json",
                "credentials_file": "youtube_credentials.json",
            },
            "amazon_photos": {
                "access_token": "tok",
                "upload_endpoint": "http://endpoint",
            },
        }

    def test_validate_channel_name(self):
        from config import validate_channel_name

        assert validate_channel_name("ch_c") == "ch_c"
        assert validate_channel_name(" sub-account_2 ") == "sub-account_2"
        for bad in ("", "all", "both", "ch c", "ch/c", "../etc"):
            with pytest.raises(ValueError):
                validate_channel_name(bad)

    def test_resolve_youtube_channel_config_precedence(self, tmp_path):
        from config import resolve_youtube_channel_config

        (tmp_path / "client_secret_ch_d.json").write_text("{}")
        cfg = self._base_config()
        cfg["youtube_channels"] = {
            "ch_c": {
                "client_secrets_file": "client_secret_custom.json",
                "credentials_file": "yt_c.json",
                "account_label": "sub@gmail.com",
                "enabled": False,
            }
        }

        # Explicit overrides everything
        c_exp = resolve_youtube_channel_config(
            cfg, "ch_c", explicit_client_secrets="/tmp/override.json", base_dir=tmp_path
        )
        assert c_exp["client_secrets_file"] == "/tmp/override.json"
        assert c_exp["credentials_file"] == "yt_c.json"
        assert c_exp["account_label"] == "sub@gmail.com"
        assert c_exp["enabled"] is False

        # Configured channel_secrets beats auto-detect and default
        c_cfg = resolve_youtube_channel_config(cfg, "ch_c", base_dir=tmp_path)
        assert c_cfg["client_secrets_file"] == "client_secret_custom.json"

        # Auto-detect client_secret_<name>.json beats default
        c_auto = resolve_youtube_channel_config(cfg, "ch_d", base_dir=tmp_path)
        assert c_auto["client_secrets_file"].endswith("client_secret_ch_d.json")
        assert c_auto["credentials_file"] == "youtube_credentials_ch_d.json"
        assert c_auto["enabled"] is True

        # Fallback to primary default
        c_def = resolve_youtube_channel_config(cfg, "ch_e", base_dir=tmp_path)
        assert c_def["client_secrets_file"] == "client_secret.json"
        assert c_def["credentials_file"] == "youtube_credentials_ch_e.json"

    def test_save_and_remove_youtube_channel_config(self, tmp_path):
        from config import load_config, remove_youtube_channel_config, save_youtube_channel_config

        cfg_file = tmp_path / "config.json"
        cfg_file.write_text(json.dumps(self._base_config()), encoding="utf-8")

        saved = save_youtube_channel_config(
            cfg_file,
            "ch_c",
            credentials_file="youtube_credentials_ch_c.json",
            client_secrets_file="client_secret_ch_c.json",
            account_label="sub@gmail.com",
            enabled=True,
        )
        assert saved["youtube_channels"]["ch_c"]["account_label"] == "sub@gmail.com"

        loaded = load_config(cfg_file)
        assert loaded["youtube_channels"]["ch_c"]["client_secrets_file"] == "client_secret_ch_c.json"
        assert loaded["youtube_channels"]["ch_c"]["enabled"] is True

        assert remove_youtube_channel_config(cfg_file, "ch_c") is True
        assert remove_youtube_channel_config(cfg_file, "ch_c") is False
        reloaded = load_config(cfg_file)
        assert "ch_c" not in reloaded.get("youtube_channels", {})
