"""Shared live-S3 test configuration for coordinator and worker S3 tests.

S3 connection data depends on the deployment, so tests never hardcode an
endpoint, bucket, or credentials. They read the standard deployment env-var
interface:

    S3_ENDPOINT    S3-compatible endpoint URL
    S3_BUCKET      bucket to write test objects into
    S3_ACCESS_KEY  access key for that bucket
    S3_SECRET_KEY  secret key for that bucket
    S3_REGION      optional; defaults to us-east-1

The sandbox deployment supplies these from ``sandbox/storage/s3.env``; another
deployment supplies its own values through the same five names (for example
the coordinator's own S3 configuration). Read values only inside the test
environment; never print or commit them.

Coordinator S3 integration tests (``coordinator/tests/``) and worker common
storage tests (``worker/common/tests/``) share this helper.

Unconfigured behavior is deliberate and shared by every live-S3 fixture:
all four required variables absent -> skip with a clear message; a partial
configuration -> fail loudly, because a half-configured store is a setup bug,
not an environment without S3. There is no local ``minio`` binary fallback:
the deployment endpoint is the one S3 interface.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import pytest

REQUIRED_ENV_VARS = ("S3_ENDPOINT", "S3_BUCKET", "S3_ACCESS_KEY", "S3_SECRET_KEY")
DEFAULT_REGION = "us-east-1"

SKIP_REASON = (
    "live S3 test environment is not configured; set S3_ENDPOINT, S3_BUCKET, "
    "S3_ACCESS_KEY, and S3_SECRET_KEY (optional S3_REGION) from the "
    "deployment's S3 config — in the sandbox, source sandbox/storage/s3.env"
)


class S3TestConfigError(RuntimeError):
    """The live S3 env vars are partially configured."""


@dataclass(frozen=True)
class S3TestConfig:
    endpoint: str
    bucket: str
    access_key: str
    secret_key: str
    region: str = DEFAULT_REGION

    def settings_kwargs(self) -> dict:
        """Coordinator Settings fields for this deployment's S3 store."""
        return {
            "s3_endpoint": self.endpoint,
            "s3_bucket": self.bucket,
            "s3_access_key": self.access_key,
            "s3_secret_key": self.secret_key,
            "s3_region": self.region,
        }


def load_s3_test_config(environ=None) -> S3TestConfig | None:
    """Load S3TestConfig from env; None when no S3 env vars are set.

    Raises S3TestConfigError on a partial configuration. Variable names are
    reported in errors, never values.
    """
    env = os.environ if environ is None else environ
    values = {name: (env.get(name) or "").strip() for name in REQUIRED_ENV_VARS}
    missing = [name for name in REQUIRED_ENV_VARS if not values[name]]
    if len(missing) == len(REQUIRED_ENV_VARS):
        return None
    if missing:
        raise S3TestConfigError(
            "live S3 test environment is partially configured; missing "
            + ", ".join(missing)
            + ". Set all of S3_ENDPOINT, S3_BUCKET, S3_ACCESS_KEY, "
            "S3_SECRET_KEY (optional S3_REGION) or unset them all to skip."
        )
    return S3TestConfig(
        endpoint=values["S3_ENDPOINT"],
        bucket=values["S3_BUCKET"],
        access_key=values["S3_ACCESS_KEY"],
        secret_key=values["S3_SECRET_KEY"],
        region=(env.get("S3_REGION") or "").strip() or DEFAULT_REGION,
    )


def require_s3_test_config() -> S3TestConfig:
    """Return the live S3 config, skip when unset, fail when half-configured."""
    try:
        config = load_s3_test_config()
    except S3TestConfigError as exc:
        pytest.fail(str(exc), pytrace=False)
    if config is None:
        pytest.skip(SKIP_REASON)
    return config


def build_s3_client(config: S3TestConfig):
    """boto3 S3 client for the deployment's store, signed with SigV4."""
    import boto3
    from botocore.client import Config

    return boto3.client(
        "s3",
        endpoint_url=config.endpoint,
        region_name=config.region,
        aws_access_key_id=config.access_key,
        aws_secret_access_key=config.secret_key,
        config=Config(signature_version="s3v4"),
    )


def list_keys(client, bucket: str, prefix: str = "") -> list[str]:
    """Every object key under ``prefix``, across all list pages."""
    keys: list[str] = []
    paginator = client.get_paginator("list_objects_v2")
    for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
        keys.extend(item["Key"] for item in page.get("Contents", []))
    return keys


class S3Cleanup:
    """Tracks objects written by a test and deletes them at teardown."""

    def __init__(self, client, bucket: str):
        self._client = client
        self._bucket = bucket
        self._keys: set[str] = set()

    def track_key(self, key: str) -> str:
        self._keys.add(key)
        return key

    def track_uri(self, uri: str) -> str:
        bucket, _, key = uri[len("s3://"):].partition("/")
        if bucket != self._bucket:
            raise AssertionError(
                f"cannot clean up s3:// URI in bucket '{bucket}'; "
                f"expected configured test bucket '{self._bucket}'"
            )
        return self.track_key(key)

    def cleanup(self) -> None:
        if not self._keys:
            return
        keys = sorted(self._keys)
        self._keys.clear()
        errors = []
        for start in range(0, len(keys), 1000):
            chunk = keys[start : start + 1000]
            response = self._client.delete_objects(
                Bucket=self._bucket,
                Delete={"Objects": [{"Key": key} for key in chunk], "Quiet": True},
            )
            errors.extend(response.get("Errors") or [])
        if errors:
            failed = ", ".join(str(item.get("Key")) for item in errors)
            raise AssertionError(f"failed to clean up test S3 objects: {failed}")
