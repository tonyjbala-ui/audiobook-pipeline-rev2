"""Coordinator config reads s3.bucket from S3_BUCKET env (#356)."""
from __future__ import annotations

from pathlib import Path

from coordinator.config import load_settings

REPO_ROOT = Path(__file__).resolve().parents[2]
CONFIG = REPO_ROOT / "config" / "coordinator.yaml"


def _set_required_env(monkeypatch):
    monkeypatch.setenv("COORDINATOR_ID", "coord-test")
    monkeypatch.setenv("API_KEY_OPERATOR", "operator-secret")
    monkeypatch.setenv("API_KEY_AGENT", "agent-secret")
    monkeypatch.setenv("POSTGRES_PASSWORD", "pg")
    monkeypatch.setenv("REDIS_PASSWORD", "redis")
    monkeypatch.setenv("S3_ACCESS_KEY", "access")
    monkeypatch.setenv("S3_SECRET_KEY", "secret")


def test_bucket_comes_from_s3_bucket_env(monkeypatch):
    _set_required_env(monkeypatch)
    monkeypatch.setenv("S3_ENDPOINT", "http://10.0.0.9:9000")
    monkeypatch.setenv("S3_BUCKET", "custom-bucket")
    settings = load_settings(CONFIG)
    assert settings.s3_endpoint == "http://10.0.0.9:9000"
    assert settings.s3_bucket == "custom-bucket"


def test_missing_s3_bucket_has_no_hardcoded_default(monkeypatch):
    _set_required_env(monkeypatch)
    monkeypatch.setenv("S3_ENDPOINT", "http://10.0.0.9:9000")
    monkeypatch.delenv("S3_BUCKET", raising=False)
    settings = load_settings(CONFIG)
    assert settings.s3_bucket == ""
