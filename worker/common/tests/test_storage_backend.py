"""Tests for the #124 StorageBackend seam (worker/common/storage_backend.py).

S3 tests run against the deployment's live S3 store through the standard S3_*
test env vars (see tests/s3_test_env.py). They skip when no live S3 test env
is configured, fail on a partial one, and delete their unique-prefix objects
in teardown.
"""

import pytest

from worker.common.storage_backend import S3Backend


def test_s3_put_get_roundtrip(s3_config, s3_cleanup, s3_prefix):
    backend = S3Backend(
        endpoint_url=s3_config["s3_endpoint"],
        bucket=s3_config["s3_bucket"],
        region=s3_config["s3_region"],
        access_key=s3_config["s3_access_key"],
        secret_key=s3_config["s3_secret_key"],
    )
    key = f"{s3_prefix}job-rt/manifest.json"
    s3_cleanup.track_key(key)
    uri = f"s3://{s3_config['s3_bucket']}/{key}"
    backend.put(uri, b'{"job_id": "job-rt"}')
    assert backend.get(uri) == b'{"job_id": "job-rt"}'


def test_s3_list_returns_sorted_uris_under_prefix(
    s3_backend, s3_config, s3_cleanup, s3_prefix
):
    bucket = s3_config["s3_bucket"]
    manifest = f"{s3_prefix}job-ls/manifest.json"
    audio = f"{s3_prefix}job-ls/audio/chapter-01.wav"
    other = f"{s3_prefix}job-ls-other/manifest.json"
    for key in (manifest, audio, other):
        s3_cleanup.track_key(key)
    s3_backend.put(f"s3://{bucket}/{manifest}", b"one")
    s3_backend.put(f"s3://{bucket}/{audio}", b"two")
    s3_backend.put(f"s3://{bucket}/{other}", b"three")
    assert s3_backend.list(f"s3://{bucket}/{s3_prefix}job-ls/") == [
        f"s3://{bucket}/{audio}",
        f"s3://{bucket}/{manifest}",
    ]


def test_s3_list_empty_prefix_returns_empty_list(s3_backend, s3_config, s3_prefix):
    bucket = s3_config["s3_bucket"]
    assert s3_backend.list(f"s3://{bucket}/{s3_prefix}job-missing/") == []


def test_s3_delete_removes_object(s3_backend, s3_config, s3_cleanup, s3_prefix):
    from botocore.exceptions import ClientError

    bucket = s3_config["s3_bucket"]
    key = f"{s3_prefix}job-del/manifest.json"
    s3_cleanup.track_key(key)
    uri = f"s3://{bucket}/{key}"
    s3_backend.put(uri, b"gone-soon")
    s3_backend.delete(uri)
    with pytest.raises(ClientError):
        s3_backend.get(uri)
    assert s3_backend.list(f"s3://{bucket}/{s3_prefix}job-del/") == []


def test_s3_delete_missing_object_is_idempotent(s3_backend, s3_config, s3_prefix):
    bucket = s3_config["s3_bucket"]
    s3_backend.delete(f"s3://{bucket}/{s3_prefix}never-existed/manifest.json")


def test_s3_backend_implements_storage_interface(s3_backend):
    from worker.common.storage_backend import StorageBackend

    assert isinstance(s3_backend, StorageBackend)


def test_local_backend_put_get_roundtrip(tmp_path):
    from worker.common.storage_backend import LocalBackend

    backend = LocalBackend(root_dir=tmp_path)
    uri = "s3://fake-bucket/packages/job-lb/manifest.json"
    backend.put(uri, b"local-bytes")
    assert backend.get(uri) == b"local-bytes"


def test_local_backend_list_returns_sorted_uris(tmp_path):
    from worker.common.storage_backend import LocalBackend

    backend = LocalBackend(root_dir=tmp_path)
    backend.put("s3://fake-bucket/packages/job-ls/manifest.json", b"one")
    backend.put("s3://fake-bucket/packages/job-ls/audio/c1.wav", b"two")
    backend.put("s3://fake-bucket/packages/job-ls-other/m.json", b"three")
    assert backend.list("s3://fake-bucket/packages/job-ls/") == [
        "s3://fake-bucket/packages/job-ls/audio/c1.wav",
        "s3://fake-bucket/packages/job-ls/manifest.json",
    ]


def test_local_backend_delete_removes_object(tmp_path):
    from worker.common.storage_backend import LocalBackend

    backend = LocalBackend(root_dir=tmp_path)
    uri = "s3://fake-bucket/packages/job-del/manifest.json"
    backend.put(uri, b"bye")
    backend.delete(uri)
    assert backend.list("s3://fake-bucket/packages/job-del/") == []


def test_s3_rejects_file_uri(s3_backend):
    # #124 acceptance: file:// URIs are rejected in production code.
    with pytest.raises(ValueError):
        s3_backend.get("file:///tmp/manifest.json")
    with pytest.raises(ValueError):
        s3_backend.put("file:///tmp/manifest.json", b"x")
    with pytest.raises(ValueError):
        s3_backend.list("file:///tmp/")
