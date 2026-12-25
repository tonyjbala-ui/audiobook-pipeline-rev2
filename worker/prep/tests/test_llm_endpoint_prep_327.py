"""#327: prep worker builds its analyzer/LLMClient from the claimed job config."""

from __future__ import annotations

import json

from worker.prep.worker import PrepWorker


class StubAnalyzer:
    pass


class FakeRedis:
    def set(self, *args, **kwargs):
        return True

    def delete(self, *args, **kwargs):
        return 1


class FakeHttp:
    def __init__(self):
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        return type(
            "R",
            (),
            {"status_code": 200, "raise_for_status": lambda self=None: None},
        )()


def _settings(**overrides):
    settings = {
        "node_id": "prep-node",
        "coordinator_url": "http://coordinator.test/api/v1",
        "api_key": "node-key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "llm": {
            "base_url": "http://stale-local/v1",
            "api_key": "stale-local-key",
            "model": "stale-local-model",
            "reasoning_effort": "high",
        },
    }
    settings.update(overrides)
    return settings


def _job():
    return {
        "job_id": "j1",
        "type": "prep",
        "input_format": "pdf",
        "input_url": "file:///input/book.pdf",
        "_claim_token": "tok",
        "llm_endpoint": {
            "endpoint_id": "llm-a",
            "base_url": "http://llm:8080/v1",
            "api_key": "coord-secret",
            "model": "coord-model",
            "reasoning_effort": "low",
            "timeout_seconds": 77,
            "slots": 3,
            "retry_budget_seconds": 120,
        },
    }


def test_prep_worker_uses_claimed_llm_endpoint(monkeypatch):
    worker = PrepWorker(_settings(), http=FakeHttp(), redis_client=FakeRedis())
    worker._configure_analyzer(_job())
    settings = worker.analyzer.client.settings
    assert settings.base_url == "http://llm:8080/v1"
    assert settings.api_key == "coord-secret"
    assert settings.model == "coord-model"
    assert settings.reasoning_effort == "low"
    assert settings.timeout_seconds == 77
    assert worker.analyzer.client.http.timeout.read == 77
    # The analyzer owns its HTTP client; it is not the coordinator API client.
    assert worker.analyzer.client.http is not worker.http


def test_prep_process_job_configures_analyzer_from_claim(monkeypatch):
    http = FakeHttp()
    worker = PrepWorker(_settings(), http=http, redis_client=FakeRedis())
    monkeypatch.setattr(worker, "_heartbeat_interval", 60)
    monkeypatch.setattr(
        worker,
        "_process_job_inner",
        lambda job, job_id, input_format, input_url: {"job_id": job_id},
    )
    result = worker.process_job(_job())
    assert result == {"job_id": "j1"}
    settings = worker.analyzer.client.settings
    assert settings.base_url == "http://llm:8080/v1"
    assert settings.model == "coord-model"
    assert settings.reasoning_effort == "low"


def test_injected_analyzer_is_preserved():
    injected = StubAnalyzer()
    worker = PrepWorker(
        _settings(),
        http=FakeHttp(),
        redis_client=FakeRedis(),
        analyzer=injected,
    )
    worker._configure_analyzer(_job())
    assert worker.analyzer is injected
