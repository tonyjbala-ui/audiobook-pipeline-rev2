"""S3 bucket configuration plumbing (#356).

Covers the four required shapes: S3 disabled, S3 enabled, half-configured
rejected at install, and hand-edited bucket/keys preserved on rerun.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from cli._flows.base import EXIT_OK, EXIT_PRECONDITION
from cli._flows.config import render_coordinator_env, s3_pair_error
from cli._flows.install import install_coordinator
from cli.hosts import MemoryHost, linux_paths
from cli.state import dump_env, parse_env

REPO_ROOT = Path(__file__).resolve().parents[2]


def _state(**overrides):
    base = {
        "api_url": "http://127.0.0.1:8000/api/v1",
        "redis_bind": "127.0.0.1",
        "redis_advertise": "127.0.0.1",
        "coordinator_id": "coord-fixed",
        "operator_api_key": "",
        "s3_endpoint": "",
        "s3_bucket": "",
        "s3_access_key": "",
        "s3_secret_key": "",
    }
    base.update(overrides)
    return base


def test_s3_disabled_records_no_s3_values():
    env = render_coordinator_env(_state(), {})
    assert env["S3_ENDPOINT"] == ""
    assert env["S3_BUCKET"] == ""
    assert env["S3_ACCESS_KEY"] == ""
    assert env["S3_SECRET_KEY"] == ""


def test_s3_enabled_reads_bucket_and_keys_from_state():
    state = _state(
        s3_endpoint="http://10.0.0.9:9000",
        s3_bucket="custom-bucket",
        s3_access_key="access",
        s3_secret_key="secret",
    )
    env = render_coordinator_env(state, {})
    assert env["S3_ENDPOINT"] == "http://10.0.0.9:9000"
    assert env["S3_BUCKET"] == "custom-bucket"
    assert env["S3_ACCESS_KEY"] == "access"
    assert env["S3_SECRET_KEY"] == "secret"


@pytest.mark.parametrize(
    ("endpoint", "bucket", "message"),
    [
        ("http://10.0.0.9:9000", "", "S3_BUCKET is empty"),
        ("", "custom-bucket", "S3_ENDPOINT is empty"),
    ],
)
def test_s3_half_configured_fails_at_install(endpoint, bucket, message):
    state = _state(
        s3_endpoint=endpoint,
        s3_bucket=bucket,
        s3_access_key="access",
        s3_secret_key="secret",
    )
    host = MemoryHost()
    messages: list[str] = []
    result = install_coordinator(host, state, messages)
    assert result["code"] == EXIT_PRECONDITION
    assert result["changed"] is False
    assert any("S3 is half-configured" in m and message in m for m in messages)
    assert host.read(linux_paths()["coordinator_env"]) is None
    assert host.packages == []


def test_s3_pair_error_allows_both_or_neither():
    assert s3_pair_error("", "") is None
    assert s3_pair_error("http://10.0.0.9:9000", "bucket") is None


def test_reinstall_preserves_hand_edited_bucket_and_keys():
    host = MemoryHost()
    state = _state(
        s3_endpoint="http://10.0.0.9:9000",
        s3_bucket="initial-bucket",
        s3_access_key="initial-access",
        s3_secret_key="initial-secret",
    )
    assert install_coordinator(host, state, [])["code"] == EXIT_OK
    env_path = linux_paths()["coordinator_env"]
    env = parse_env(host.read(env_path))
    assert env["S3_BUCKET"] == "initial-bucket"

    # Operator hand-edits the installed env: bucket and keys.
    env["S3_BUCKET"] = "hand-edited-bucket"
    env["S3_ACCESS_KEY"] = "hand-edited-access"
    env["S3_SECRET_KEY"] = "hand-edited-secret"
    host.write(env_path, dump_env(env))

    # Rerun from state that still has the endpoint but leaves bucket/keys empty.
    rerun_state = _state(s3_endpoint="http://10.0.0.9:9000")
    result = install_coordinator(host, rerun_state, [], force=True)
    assert result["code"] == EXIT_OK
    preserved = parse_env(host.read(env_path))
    assert preserved["S3_BUCKET"] == "hand-edited-bucket"
    assert preserved["S3_ACCESS_KEY"] == "hand-edited-access"
    assert preserved["S3_SECRET_KEY"] == "hand-edited-secret"


def test_no_hardcoded_bucket_default_in_config_or_compose():
    coordinator_yaml = (REPO_ROOT / "config" / "coordinator.yaml").read_text()
    assert 'bucket: "${S3_BUCKET}"' in coordinator_yaml
    assert 'bucket: "audiobook-pipeline"' not in coordinator_yaml

    compose = (REPO_ROOT / "deploy" / "docker-compose.dev.yml").read_text()
    assert "S3_BUCKET: ${S3_BUCKET}\n" in compose
    assert "${S3_BUCKET:-" not in compose
