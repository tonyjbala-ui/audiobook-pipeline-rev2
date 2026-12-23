"""The supervisor owns the TTS API config and injects TTS_API_* into the TTS worker (#188)."""

from __future__ import annotations

from pathlib import Path

from supervisor.config import load_settings
from supervisor.docker_manager import DockerManager


def test_load_settings_reads_tts_api_block(tmp_path: Path):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text(
        "tts_api:\n"
        "  base_url: http://tts:8080/v1\n"
        "  api_key: secret-key\n"
        "  model: tts-1\n"
        "  voice: alloy\n"
        "  response_format: wav\n"
        "  timeout_seconds: 45\n"
    )
    settings = load_settings(cfg)
    assert settings.tts_api_base_url == "http://tts:8080/v1"
    assert settings.tts_api_api_key == "secret-key"
    assert settings.tts_api_model == "tts-1"
    assert settings.tts_api_voice == "alloy"
    assert settings.tts_api_response_format == "wav"
    assert settings.tts_api_timeout_seconds == 45


def test_load_settings_tts_api_defaults(tmp_path: Path):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text("node: {}\n")
    settings = load_settings(cfg)
    assert settings.tts_api_base_url == ""
    assert settings.tts_api_model == ""
    assert settings.tts_api_voice == ""
    assert settings.tts_api_response_format == "wav"
    assert settings.tts_api_timeout_seconds == 120


def test_load_settings_tts_api_bad_timeout_falls_back(tmp_path: Path):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text("tts_api:\n  timeout_seconds: not-an-int\n")
    settings = load_settings(cfg)
    assert settings.tts_api_timeout_seconds == 120


def test_manager_tts_api_env_values(tmp_path: Path):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text(
        "tts_api:\n"
        "  base_url: http://tts:8080/v1\n"
        "  api_key: secret-key\n"
        "  model: tts-1\n"
        "  voice: alloy\n"
        "  response_format: flac\n"
        "  timeout_seconds: 90\n"
    )
    settings = load_settings(cfg)
    manager = DockerManager.__new__(DockerManager)
    manager.settings = settings
    env = manager._tts_api_env()
    assert env["TTS_API_BASE_URL"] == "http://tts:8080/v1"
    assert env["TTS_API_KEY"] == "secret-key"
    assert env["TTS_API_MODEL"] == "tts-1"
    assert env["TTS_API_VOICE"] == "alloy"
    assert env["TTS_API_RESPONSE_FORMAT"] == "flac"
    assert env["TTS_API_TIMEOUT_SECONDS"] == "90"
