"""#327: worker LLM client construction from coordinator job claim config."""

from __future__ import annotations

import json

import httpx

from worker.common.llm_client import (
    LLMClient,
    llm_env,
    llm_settings_from_endpoint,
    llm_settings_from_job,
    llm_settings_from_mapping,
)


def _snapshot(**overrides):
    endpoint = {
        "endpoint_id": "llm-a",
        "base_url": "http://llm:8080/v1",
        "api_key": "coord-secret",
        "model": "coord-model",
        "reasoning_effort": "low",
        "timeout_seconds": 77,
        "slots": 3,
        "retry_budget_seconds": 120,
    }
    endpoint.update(overrides)
    return endpoint


def test_settings_from_endpoint_snapshot():
    settings = llm_settings_from_endpoint(_snapshot())
    assert settings.base_url == "http://llm:8080/v1"
    assert settings.api_key == "coord-secret"
    assert settings.model == "coord-model"
    assert settings.reasoning_effort == "low"
    assert settings.timeout_seconds == 77
    assert settings.slots == 3
    assert settings.retry_budget_seconds == 120


def test_settings_from_job_beats_local_yaml_and_env(monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", "http://stale-env/v1")
    monkeypatch.setenv("LLM_API_KEY", "stale-env-key")
    monkeypatch.setenv("LLM_MODEL", "stale-env-model")
    monkeypatch.setenv("LLM_REASONING_EFFORT", "high")
    local = {
        "llm": {
            "base_url": "http://stale-local/v1",
            "api_key": "stale-local-key",
            "model": "stale-local-model",
            "reasoning_effort": "medium",
        }
    }
    job = {"llm_endpoint": _snapshot()}
    settings = llm_settings_from_job(job, local)
    assert settings.base_url == "http://llm:8080/v1"
    assert settings.api_key == "coord-secret"
    assert settings.model == "coord-model"
    assert settings.reasoning_effort == "low"


def test_settings_from_job_falls_back_without_endpoint():
    local = {"llm": {"base_url": "http://fallback/v1", "model": "m"}}
    settings = llm_settings_from_job({"job_id": "j1"}, local, environ={})
    assert settings.base_url == "http://fallback/v1"
    assert settings.model == "m"


def test_settings_mapping_reads_reasoning_effort():
    nested = llm_settings_from_mapping(
        {"llm": {"base_url": "http://x/v1", "reasoning_effort": "minimal"}},
        environ={},
    )
    assert nested.reasoning_effort == "minimal"
    flat = llm_settings_from_mapping(
        {"llm_base_url": "http://x/v1", "llm_reasoning_effort": "high"},
        environ={},
    )
    assert flat.reasoning_effort == "high"


def test_chat_payload_sends_model_api_key_and_reasoning_effort():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["auth"] = request.headers.get("authorization")
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    settings = llm_settings_from_job({"llm_endpoint": _snapshot()})
    client = LLMClient(
        settings,
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert client.chat_text(system="s", user="u") == "ok"
    assert seen["url"] == "http://llm:8080/v1/chat/completions"
    assert seen["auth"] == "Bearer coord-secret"
    assert seen["body"]["model"] == "coord-model"
    assert seen["body"]["reasoning_effort"] == "low"


def test_chat_payload_omits_unset_model_and_reasoning_effort():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200, json={"choices": [{"message": {"content": "ok"}}]}
        )

    settings = llm_settings_from_endpoint(
        _snapshot(model="", reasoning_effort="", api_key="")
    )
    client = LLMClient(
        settings,
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert client.chat_text(system="s", user="u") == "ok"
    assert "model" not in seen["body"]
    assert "reasoning_effort" not in seen["body"]


def test_llm_env_forwards_reasoning_effort():
    env = llm_env(llm_settings_from_endpoint(_snapshot()))
    assert env["LLM_REASONING_EFFORT"] == "low"
    assert env["LLM_MODEL"] == "coord-model"
    assert env["LLM_API_KEY"] == "coord-secret"
