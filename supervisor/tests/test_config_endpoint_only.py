"""#327: supervisor config ignores endpoint-only LLM settings."""

from __future__ import annotations

from pathlib import Path

import yaml

from supervisor.config import load_settings


def _write_config(tmp_path: Path, model_value):
    path = tmp_path / "supervisor.yaml"
    path.write_text(
        yaml.safe_dump(
            {
                "node": {"id": "node-1"},
                "coordinator": {"url": "http://coordinator:8000/api/v1"},
                "queues": ["convert"],
                "llm": {"base_url": "http://llm:8080/v1", "model": model_value},
            }
        )
    )
    return path


def test_legacy_llm_block_is_ignored(tmp_path, monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "env-model")
    settings = load_settings(_write_config(tmp_path, "yaml-model"))
    assert not hasattr(settings, "llm_model")
    assert not hasattr(settings, "llm_base_url")
