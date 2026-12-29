"""Behavior tests for install.sh's dry-run state generation.

The script's real install path is verified against a sandbox VM pair (see
the PR that added it). What pytest can and should guard is the presentation
layer: the generated state file must parse, carry the documented defaults,
and reflect the flags the operator passed. Failures of the real install are
product issues to file, never things a test works around.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "install.sh"

STATE_START = re.compile(r"^# --- (/etc/audiobook/\S+) ---$")
STATE_END = "# --- commands ---"


def dry_run(args: list[str], env: dict | None = None) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["sh", str(SCRIPT)] + args + ["--dry-run"],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        env=env,
    )


def state_yaml(proc: subprocess.CompletedProcess) -> dict:
    lines = proc.stdout.splitlines()
    start = next(i for i, line in enumerate(lines) if STATE_START.match(line))
    end = lines.index(STATE_END, start)
    return yaml.safe_load("\n".join(lines[start + 1 : end]))


def test_standalone_defaults() -> None:
    proc = dry_run(["standalone"])
    assert proc.returncode == 0, proc.stderr
    state = state_yaml(proc)
    assert state["role"] == "standalone"
    assert state["node_id"] == "local"
    assert state["api_url"] == "http://127.0.0.1:8000/api/v1"
    assert state["redis_bind"] == "127.0.0.1"
    assert "llm" not in state
    # #364: convert stays allowed even on a GPU-less host; the coordinator's
    # effective_queues gates it on a GPU or live TTS endpoint.
    assert state["queues"] == ["prep", "convert"]


def test_standalone_does_not_require_llm_url() -> None:
    proc = dry_run(["standalone"])
    assert proc.returncode == 0, proc.stderr
    assert "llm" not in state_yaml(proc)


def test_coordinator_advertise_shapes_urls() -> None:
    proc = dry_run(["coordinator", "--advertise", "10.0.0.5"])
    assert proc.returncode == 0, proc.stderr
    state = state_yaml(proc)
    assert state["role"] == "coordinator"
    assert state["api_url"] == "http://10.0.0.5:8000/api/v1"
    assert state["redis_bind"] == "10.0.0.5"
    assert state["redis_advertise"] == "10.0.0.5"
    assert state["tls"] == {"mode": "off"}


def test_node_state_from_flags() -> None:
    proc = dry_run(
        [
            "node",
            "--coordinator-url",
            "http://10.0.0.5:8000/api/v1",
            "--operator-api-key",
            "OPKEY",
            "--node-id",
            "gpu-1",
            "--redis-password",
            "pw",
            "--queues",
            "prep,convert",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    state = state_yaml(proc)
    assert state["role"] == "node"
    assert state["node_id"] == "gpu-1"
    assert state["coordinator_url"] == "http://10.0.0.5:8000/api/v1"
    # Redis host is derived from the coordinator URL when not given.
    assert state["redis"] == {"host": "10.0.0.5", "port": 6379, "password": "pw"}
    assert state["queues"] == ["prep", "convert"]
    assert "llm" not in state
    # The invite has not run in a dry run; the one-time fields are empty.
    assert state["node_api_key"] == ""
    assert state["coordinator_id"] == ""


def test_node_requires_handoff_flags() -> None:
    for flag in ("--coordinator-url", "--operator-api-key", "--node-id", "--redis-password"):
        proc = dry_run(["node"])
        assert proc.returncode != 0
        # The first missing flag is named; which one depends on parse order.
        assert "is required" in proc.stderr
        assert "File a GitHub issue" in proc.stderr


def test_special_characters_survive_yaml_quoting() -> None:
    password = 'p"w\\d'
    proc = dry_run(
        [
            "node",
            "--coordinator-url",
            "http://10.0.0.5:8000/api/v1",
            "--operator-api-key",
            "OPKEY",
            "--node-id",
            'we"ird',
            "--redis-password",
            password,
        ]
    )
    assert proc.returncode == 0, proc.stderr
    state = state_yaml(proc)
    assert state["node_id"] == 'we"ird'
    assert state["redis"]["password"] == password


def test_s3_flags_shape_coordinator_state() -> None:
    proc = dry_run(
        [
            "coordinator",
            "--advertise",
            "10.0.0.5",
            "--s3-endpoint",
            "http://10.78.0.10:9000",
            "--s3-bucket",
            "my-bucket",
            "--s3-access-key",
            "audiobook-sandbox",
            "--s3-secret-key",
            "sandbox-only-345678",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    state = state_yaml(proc)
    assert state["s3_endpoint"] == "http://10.78.0.10:9000"
    assert state["s3_bucket"] == "my-bucket"
    assert state["s3_access_key"] == "audiobook-sandbox"
    assert state["s3_secret_key"] == "sandbox-only-345678"


def test_s3_disabled_state_records_no_s3_values() -> None:
    for role_args in (
        ["standalone"],
        ["coordinator", "--advertise", "10.0.0.5"],
    ):
        proc = dry_run(role_args)
        assert proc.returncode == 0, proc.stderr
        state = state_yaml(proc)
        assert state["s3_endpoint"] == ""
        assert state["s3_bucket"] == ""
        assert state["s3_access_key"] == ""
        assert state["s3_secret_key"] == ""


def test_s3_endpoint_without_keys_rejected() -> None:
    proc = dry_run(
        [
            "coordinator",
            "--advertise",
            "10.0.0.5",
            "--s3-endpoint",
            "http://x:9000",
            "--s3-bucket",
            "my-bucket",
        ]
    )
    assert proc.returncode != 0
    assert "--s3-access-key and --s3-secret-key are required" in proc.stderr


def test_s3_half_configured_rejected() -> None:
    endpoint_only = dry_run(
        [
            "coordinator",
            "--advertise",
            "10.0.0.5",
            "--s3-endpoint",
            "http://x:9000",
            "--s3-access-key",
            "a",
            "--s3-secret-key",
            "b",
        ]
    )
    assert endpoint_only.returncode != 0
    assert "S3 is half-configured" in endpoint_only.stderr
    assert "--s3-endpoint and --s3-bucket must both be set" in endpoint_only.stderr

    bucket_only = dry_run(
        [
            "coordinator",
            "--advertise",
            "10.0.0.5",
            "--s3-bucket",
            "my-bucket",
            "--s3-access-key",
            "a",
            "--s3-secret-key",
            "b",
        ]
    )
    assert bucket_only.returncode != 0
    assert "S3 is half-configured" in bucket_only.stderr
    assert "--s3-endpoint and --s3-bucket must both be set" in bucket_only.stderr


def test_s3_flags_rejected_for_node() -> None:
    proc = dry_run(
        [
            "node",
            "--coordinator-url",
            "http://10.0.0.5:8000/api/v1",
            "--operator-api-key",
            "OPKEY",
            "--node-id",
            "n1",
            "--redis-password",
            "pw",
            "--s3-endpoint",
            "http://x:9000",
            "--s3-bucket",
            "my-bucket",
            "--s3-access-key",
            "a",
            "--s3-secret-key",
            "b",
        ]
    )
    assert proc.returncode != 0
    assert "nodes hold no S3 configuration" in proc.stderr


def test_unknown_role_rejected() -> None:
    proc = dry_run(["worker"])
    assert proc.returncode != 0
    assert "role required" in proc.stderr or "unknown argument" in proc.stderr


def test_no_role_rejected() -> None:
    proc = dry_run([])
    assert proc.returncode != 0
    assert "role required" in proc.stderr


def test_gpu_images_off_by_default() -> None:
    proc = dry_run(["standalone"])
    assert proc.returncode == 0, proc.stderr
    assert state_yaml(proc)["gpu_images"] is False


def test_gpu_images_opt_in() -> None:
    proc = dry_run(["standalone", "--gpu-images"])
    assert proc.returncode == 0, proc.stderr
    assert state_yaml(proc)["gpu_images"] is True


def test_tts_api_install_flags_are_removed() -> None:
    proc = dry_run(
        [
            "standalone",
            "--tts-api-url", "http://tts.example:9000/v1",
        ]
    )
    assert proc.returncode != 0
    assert "unknown argument" in proc.stderr


def test_standalone_without_gpu_defaults_to_prep_convert_and_has_no_tts_api_block() -> None:
    proc = dry_run(["standalone"])
    assert proc.returncode == 0, proc.stderr
    state = state_yaml(proc)
    assert state["queues"] == ["prep", "convert"]
    assert "tts_api" not in state


def test_standalone_with_gpu_defaults_to_prep_convert(tmp_path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    nvidia_smi = fake_bin / "nvidia-smi"
    nvidia_smi.write_text("#!/bin/sh\nexit 0\n")
    nvidia_smi.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"

    proc = dry_run(["standalone"], env=env)
    assert proc.returncode == 0, proc.stderr
    assert state_yaml(proc)["queues"] == ["prep", "convert"]


def test_standalone_explicit_queues_override_wins() -> None:
    for queues in ("prep", "convert", "prep,convert"):
        proc = dry_run(["standalone", "--queues", queues])
        assert proc.returncode == 0, proc.stderr
        assert state_yaml(proc)["queues"] == queues.split(",")


def test_standalone_explicit_prep_only_override_wins_with_gpu(tmp_path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    nvidia_smi = fake_bin / "nvidia-smi"
    nvidia_smi.write_text("#!/bin/sh\nexit 0\n")
    nvidia_smi.chmod(0o755)
    env = dict(os.environ)
    env["PATH"] = f"{fake_bin}{os.pathsep}{env.get('PATH', '')}"

    proc = dry_run(["standalone", "--queues", "prep"], env=env)
    assert proc.returncode == 0, proc.stderr
    assert state_yaml(proc)["queues"] == ["prep"]


def test_gpu_less_convert_queues_are_allowed_in_state() -> None:
    proc = dry_run(
        [
            "standalone",
            "--queues", "prep,convert",
        ]
    )
    assert proc.returncode == 0, proc.stderr
    assert state_yaml(proc)["queues"] == ["prep", "convert"]
