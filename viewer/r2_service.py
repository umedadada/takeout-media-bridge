"""R2 Storage Service for R2 Photos Viewer.

Provides S3-compatible connectivity to Cloudflare R2, object streaming,
chunked reading with HTTP Range support, and presigned URL generation.
"""

import json
import logging
import mimetypes
import os
from pathlib import Path
from typing import Any, BinaryIO, Dict, Generator, Iterator, List, Optional, Tuple

import boto3
from botocore.client import Config as BotoConfig
from botocore.exceptions import ClientError

from viewer.db import record_r2_operation

logger = logging.getLogger("viewer.r2_service")


class R2Service:
    """Encapsulates Cloudflare R2 / S3 operations."""

    def __init__(self, config_dict: Optional[Dict[str, Any]] = None):
        self.config = config_dict or self._load_default_config()
        self._s3_client = None

    @staticmethod
    def _load_default_config() -> Dict[str, Any]:
        """Load R2 configuration from config.json or environment variables."""
        cfg = {
            "endpoint_url": os.getenv("R2_ENDPOINT", ""),
            "access_key_id": os.getenv("R2_KEY_ID", ""),
            "secret_access_key": os.getenv("R2_SECRET", ""),
            "bucket": os.getenv("R2_BUCKET", ""),
            "public_url": os.getenv("R2_PUBLIC_URL", ""),  # Optional: e.g. https://pub-xxx.r2.dev
            "prefix": os.getenv("R2_PREFIX", "takeout/"),
        }

        config_path = Path("config.json")
        if config_path.is_file():
            try:
                with config_path.open() as f:
                    file_cfg = json.load(f)
                    r2_part = file_cfg.get("r2", {})
                    for k in ("endpoint_url", "access_key_id", "secret_access_key", "bucket", "public_url", "prefix"):
                        if r2_part.get(k) and not cfg.get(k):
                            cfg[k] = r2_part[k]
            except Exception as e:
                logger.warning("Failed to parse config.json: %s", e)

        return cfg

    def is_configured(self) -> bool:
        """Check if required R2 credentials are present and non-placeholder."""
        cfg = self.config
        required = ["endpoint_url", "access_key_id", "secret_access_key", "bucket"]
        for key in required:
            val = cfg.get(key, "").strip()
            if not val or val.startswith("<") or "example" in val.lower():
                return False
        return True

    def get_client(self):
        """Get or initialize boto3 S3 client."""
        if self._s3_client is not None:
            return self._s3_client

        boto_conf = BotoConfig(
            signature_version="s3v4",
            retries={"max_attempts": 3, "mode": "standard"},
            max_pool_connections=32,
        )

        self._s3_client = boto3.client(
            "s3",
            endpoint_url=self.config.get("endpoint_url"),
            aws_access_key_id=self.config.get("access_key_id"),
            aws_secret_access_key=self.config.get("secret_access_key"),
            config=boto_conf,
        )
        return self._s3_client

    def test_connection(self) -> Tuple[bool, str]:
        """Test whether R2 connection works and bucket is reachable."""
        if not self.is_configured():
            return False, "R2 credentials are not configured or still contain placeholder values."

        try:
            client = self.get_client()
            client.head_bucket(Bucket=self.config["bucket"])
            record_r2_operation("B", count=1)
            return True, f"Successfully connected to bucket '{self.config['bucket']}'."
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "Unknown")
            msg = e.response.get("Error", {}).get("Message", str(e))
            logger.error("R2 connection test failed: %s (%s)", code, msg)
            return False, f"R2 Connection error [{code}]: {msg}"
        except Exception as e:
            logger.error("Unexpected error testing R2: %s", e)
            return False, str(e)

    def list_all_objects(self, prefix: Optional[str] = None) -> Iterator[Dict[str, Any]]:
        """Yield all objects matching prefix using ListObjectsV2 pagination."""
        client = self.get_client()
        bucket = self.config["bucket"]
        pref = prefix if prefix is not None else self.config.get("prefix", "takeout/")

        paginator = client.get_paginator("list_objects_v2")
        page_iterator = paginator.paginate(Bucket=bucket, Prefix=pref)

        for page in page_iterator:
            record_r2_operation("A", count=1)
            for item in page.get("Contents", []):
                yield item

    def get_object_bytes(self, key: str) -> Optional[bytes]:
        """Download entire object into memory (e.g. for JSON metadata or small image)."""
        client = self.get_client()
        try:
            resp = client.get_object(Bucket=self.config["bucket"], Key=key)
            data = resp["Body"].read()
            record_r2_operation("B", count=1, bytes_count=len(data))
            return data
        except Exception as e:
            logger.warning("Failed to fetch object bytes for %s: %s", key, e)
            return None

    def get_object_stream(
        self, key: str, range_header: Optional[str] = None
    ) -> Tuple[Optional[Iterator[bytes]], Dict[str, Any]]:
        """Get streaming body and metadata for an object with optional HTTP Range support.

        Returns (stream_iterator, headers_dict).
        """
        client = self.get_client()
        params: Dict[str, Any] = {"Bucket": self.config["bucket"], "Key": key}
        if range_header:
            params["Range"] = range_header

        try:
            resp = client.get_object(**params)
            content_length = resp.get("ContentLength", 0)
            record_r2_operation("B", count=1, bytes_count=content_length)
            content_type = resp.get("ContentType") or mimetypes.guess_type(key)[0] or "application/octet-stream"
            content_range = resp.get("ContentRange")
            etag = resp.get("ETag")
            last_modified = resp.get("LastModified")

            headers = {
                "Content-Type": content_type,
                "Content-Length": str(content_length),
                "Accept-Ranges": "bytes",
            }
            if content_range:
                headers["Content-Range"] = content_range
            if etag:
                headers["ETag"] = etag
            if last_modified:
                headers["Last-Modified"] = last_modified.strftime("%a, %d %b %Y %H:%M:%S GMT")

            body = resp["Body"]

            def stream_gen(chunk_size: int = 64 * 1024) -> Iterator[bytes]:
                try:
                    while True:
                        chunk = body.read(chunk_size)
                        if not chunk:
                            break
                        yield chunk
                finally:
                    body.close()

            return stream_gen(), headers
        except ClientError as e:
            logger.error("Failed to stream object %s: %s", key, e)
            return None, {"error": str(e)}

    def generate_presigned_url(self, key: str, expires_in: int = 3600) -> Optional[str]:
        """Generate a presigned GET URL for direct browser access."""
        public_url = self.config.get("public_url", "").strip().rstrip("/")
        if public_url:
            # If public bucket / custom domain is configured, use it directly
            return f"{public_url}/{key}"

        client = self.get_client()
        try:
            return client.generate_presigned_url(
                ClientMethod="get_object",
                Params={"Bucket": self.config["bucket"], "Key": key},
                ExpiresIn=expires_in,
            )
        except Exception as e:
            logger.warning("Failed to generate presigned URL for %s: %s", key, e)
            return None
