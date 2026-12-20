"""Tests for worker settings flattening and job output prefix resolution."""

from worker.common.settings import flatten_worker_settings, job_output_prefix

BASE_RAW = {
    "worker": {"node_id": "node-test"},
    "coordinator": {"url": "http://coordinator.test", "api_key": "***"},
}


def test_flatten_ignores_s3_env_vars(monkeypatch):
    monkeypatch.setenv("S3_ENDPOINT", "http://127.0.0.1:9000")
    monkeypatch.setenv("S3_BUCKET", "settings-bucket")
    monkeypatch.setenv("S3_ACCESS_KEY", "ak")
    monkeypatch.setenv("S3_SECRET_KEY", "sk")
    flat = flatten_worker_settings(dict(BASE_RAW))
    assert not any(key.startswith("s3_") for key in flat)


def test_flatten_succeeds_with_s3_free_node_env(monkeypatch):
    monkeypatch.delenv("S3_ENDPOINT", raising=False)
    monkeypatch.delenv("S3_BUCKET", raising=False)
    monkeypatch.delenv("S3_ACCESS_KEY", raising=False)
    monkeypatch.delenv("S3_SECRET_KEY", raising=False)
    flat = flatten_worker_settings(dict(BASE_RAW))
    assert flat["node_id"] == "node-test"
    assert not any(key.startswith("s3_") for key in flat)


def test_job_output_prefix_is_the_queue_message():
    """The coordinator's choice wins — the worker writes where it was told."""
    message = {
        "job_id": "j1",
        "type": "prep",
        "output_prefix": "s3://pipeline-bucket/packages/j1/",
    }
    settings = {"output_prefix": "file:///var/lib/audiobook/packages/j1/"}
    assert job_output_prefix(settings, message) == "s3://pipeline-bucket/packages/j1/"


def test_job_output_prefix_falls_back_to_settings_then_local():
    """An older message with no prefix keeps the old local behaviour."""
    assert (
        job_output_prefix(
            {"output_prefix": "file:///scratch/out/"},
            {"job_id": "j1", "type": "convert"},
        )
        == "file:///scratch/out/"
    )
    assert (
        job_output_prefix(
            {"storage_root": "/data"},
            {"job_id": "j1", "type": "convert"},
        )
        == "file:///data/audio/j1/"
    )
    assert (
        job_output_prefix(
            {"storage_root": "/data"},
            {"job_id": "j2", "type": "prep"},
        )
        == "file:///data/packages/j2/"
    )