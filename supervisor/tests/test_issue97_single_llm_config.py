"""#327: coordinator owns LLM endpoints; supervisor carries no LLM config."""

from __future__ import annotations

from pathlib import Path

import yaml

from supervisor.config import load_settings
from supervisor.coordinator_client import CoordinatorClient
from supervisor.docker_manager import DockerManager, ProbeRunner
from worker.common.llm_client import llm_settings_from_mapping

REPO = Path(__file__).resolve().parents[2]


def test_shipped_configs_have_no_llm_block():
    for name in ("supervisor.yaml", "worker-prep.yaml", "worker-tts.yaml"):
        data = yaml.safe_load((REPO / "config" / name).read_text())
        assert "llm" not in data, name


def test_supervisor_load_settings_ignores_legacy_llm_block(tmp_path: Path):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text(
        "node:\n  id: n1\n"
        "llm:\n  base_url: http://llm:8080/v1\n  api_key: secret\n"
    )
    settings = load_settings(cfg)
    assert not hasattr(settings, "llm_base_url")
    assert not hasattr(settings, "llm_api_key")
    assert not hasattr(settings, "llm_model")
    assert not hasattr(settings, "llm_slots")


class _Runner(ProbeRunner):
    def __init__(self):
        self.runs = []
        self.running_containers = set()

    def running(self, name: str) -> bool:
        return name in self.running_containers

    def start_worker(self, name, image, env, gpu, volumes, extra_devices):
        self.runs.append((name, image, env))
        self.running_containers.add(name)


def test_supervisor_does_not_inject_llm_env(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text(
        "node:\n  id: n1\n"
        "coordinator:\n  url: http://c/api/v1\n  api_key: k\n"
        "docker:\n  images:\n    prep: audiobook-worker-prep:local\n"
        "llm:\n  base_url: http://llm:8080/v1\n  api_key: secret\n"
    )
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.setenv(var, "stale")
    settings = load_settings(cfg)
    manager = DockerManager(settings, _Runner(), CoordinatorClient(settings))
    runner = manager.runner
    manager.start_worker("prep")
    name, _image, env = runner.runs[0]
    assert name == "audiobook-worker-prep"
    assert not any(key.startswith("LLM_") for key in env)


def test_worker_mapping_still_reads_legacy_llm_block():
    legacy = {"llm": {"base_url": "http://legacy:8081/v1", "model": "legacy"}}
    resolved = llm_settings_from_mapping(legacy, environ={})
    assert resolved.base_url == "http://legacy:8081/v1"
    assert resolved.model == "legacy"
