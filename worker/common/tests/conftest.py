"""Shared fixtures for worker/common tests (#124 storage seam).

Live S3 tests read the deployment's S3 connection data dynamically from the
standard S3_* environment variables via ``tests/s3_test_env.py``: all four
required variables absent skips with a clear message, a partial configuration
fails, and there is no local ``minio`` binary fallback. Tests write
under a unique per-run prefix and delete their objects in teardown because the
deployment bucket is shared.
"""

import uuid

import pytest

from tests.s3_test_env import (
    S3Cleanup,
    build_s3_client,
    require_s3_test_config,
)


@pytest.fixture(scope="session")
def live_s3_config():
    """Deployment-supplied live S3 connection data from the S3_* env vars."""
    return require_s3_test_config()


@pytest.fixture(scope="session")
def s3_config(live_s3_config):
    """Live S3 endpoint+credentials in the settings-dict shape."""
    return dict(
        s3_endpoint=live_s3_config.endpoint,
        s3_bucket=live_s3_config.bucket,
        s3_access_key=live_s3_config.access_key,
        s3_secret_key=live_s3_config.secret_key,
        s3_region=live_s3_config.region,
    )


@pytest.fixture(scope="session")
def s3_client(live_s3_config):
    return build_s3_client(live_s3_config)


@pytest.fixture
def s3_cleanup(live_s3_config, s3_client):
    """Track objects written by a test; delete them in teardown."""
    tracker = S3Cleanup(s3_client, live_s3_config.bucket)
    yield tracker
    tracker.cleanup()


@pytest.fixture(scope="session")
def s3_prefix():
    """Unique per-run object prefix inside the shared deployment bucket."""
    return f"packages/worker-common-{uuid.uuid4().hex}/"


@pytest.fixture(scope="session")
def s3_backend(s3_config):
    # Pre-built S3Backend for the deployment's S3 store + test bucket.
    from worker.common.storage_backend import S3Backend

    return S3Backend(
        endpoint_url=s3_config["s3_endpoint"],
        bucket=s3_config["s3_bucket"],
        region=s3_config["s3_region"],
        access_key=s3_config["s3_access_key"],
        secret_key=s3_config["s3_secret_key"],
    )
