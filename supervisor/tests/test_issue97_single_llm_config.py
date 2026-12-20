"""Single source of truth for the LLM config: supervisor owns it (#97)."""

from __future__ import annotations

from pathlib import Path

import yaml

from supervisor.config import load_settings
from worker.common.llm_client import llm_settings_from_mapping
from worker.common.settings import flatten_worker_settings

REPO = Path(__file__).resolve().parents[2]


def test_shipped_worker_yaml_has_no_llm_block():
    for name in ("worker-prep.yaml", "worker-tts.yaml"):
        data = yaml.safe_load((REPO / "config" / name).read_text())
        assert "llm" not in data, name
    supervisor = yaml.safe_load((REPO / "config" / "supervisor.yaml").read_text())
    assert supervisor["llm"]["base_url"]


def test_injected_env_wins_over_stale_worker_llm_block():
    stale = {"llm": {"base_url": "http://stale:8081/v1", "model": "stale-model"}}
    env = {"LLM_BASE_URL": "http://supervisor:8080/v1", "LLM_MODEL": "live-model"}
    resolved = llm_settings_from_mapping(stale, environ=env)
    assert resolved.base_url == "http://supervisor:8080/v1"
    assert resolved.model == "live-model"


def test_worker_yaml_block_still_used_when_no_env():
    legacy = {"llm": {"base_url": "http://legacy:8081/v1", "model": "legacy"}}
    resolved = llm_settings_from_mapping(legacy, environ={})
    assert resolved.base_url == "http://legacy:8081/v1"


def test_shipped_prep_config_takes_llm_from_env(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://supervisor:8080/v1")
    monkeypatch.setenv("LLM_MODEL", "live-model")
    monkeypatch.setenv("API_KEY", "node-key")
    monkeypatch.setenv("WORKER_ID", "w1")
    monkeypatch.setenv("NODE_ID", "n1")
    monkeypatch.setenv("STORAGE_ROOT", "/tmp/store")
    raw = yaml.safe_load((REPO / "config" / "worker-prep.yaml").read_text())
    settings = flatten_worker_settings(raw)
    resolved = llm_settings_from_mapping(settings)
    assert resolved.base_url == "http://supervisor:8080/v1"
    assert resolved.model == "live-model"


def test_supervisor_reads_retry_budget(tmp_path: Path):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text(
        "llm:\n  base_url: http://llm:8080/v1\n  retry_budget_seconds: 42\n"
    )
    assert load_settings(cfg).llm_retry_budget_seconds == 42


def test_injected_empty_key_and_model_do_not_fall_back_to_stale_block():
    stale = {
        "llm": {
            "base_url": "http://stale:8081/v1",
            "api_key": "stale-secret",
            "model": "stale-model",
        }
    }
    env = {"LLM_BASE_URL": "http://open:8080/v1", "LLM_API_KEY": "", "LLM_MODEL": ""}
    resolved = llm_settings_from_mapping(stale, environ=env)
    assert resolved.base_url == "http://open:8080/v1"
    assert resolved.api_key == ""
    assert resolved.model == ""


def test_supervisor_forwards_retry_budget_to_workers(tmp_path: Path):
    from supervisor.docker_manager import DockerManager

    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text("llm:\n  base_url: http://llm:8080/v1\n  retry_budget_seconds: 0\n")
    settings = load_settings(cfg)
    assert settings.llm_retry_budget_seconds == 0
    manager = DockerManager.__new__(DockerManager)
    manager.settings = settings
    assert manager._llm_env()["LLM_RETRY_BUDGET_SECONDS"] == "0"
