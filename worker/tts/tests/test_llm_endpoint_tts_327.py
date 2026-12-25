"""#327: TTS worker forwards the claimed coordinator LLM endpoint to recipes."""

from __future__ import annotations

import json
import pathlib
import sys

from worker.tts.tests.test_tts import StubRunner
from worker.tts.worker import TTSWorker

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "recipe"))


class FakeRedis:
    def exists(self, key):
        return 0

    def blmove(self, src, dst, timeout=30, src_end=None, dst_end=None):
        return None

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

    def delete(self, url, headers=None):
        return type(
            "R",
            (),
            {"status_code": 200, "raise_for_status": lambda self=None: None},
        )()


def test_tts_worker_uses_claimed_llm_endpoint_not_local_config(tmp_path):
    package_dir = tmp_path / "pkg"
    package_dir.mkdir()
    (package_dir / "script.json").write_text(json.dumps({"chapters": []}))
    (package_dir / "cover.jpg").write_bytes(b"fake jpg")
    output_prefix = tmp_path / "output"
    output_prefix.mkdir()

    settings = {
        "node_id": "tts-node",
        "coordinator_url": "http://coordinator.test/api/v1",
        "api_key": "node-key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": str(output_prefix) + "/",
        "storage_root": str(tmp_path),
        "llm": {
            "base_url": "http://stale-local/v1",
            "api_key": "stale-local-key",
            "model": "stale-local-model",
            "reasoning_effort": "high",
        },
    }
    runner = StubRunner(code=0)
    worker = TTSWorker(
        settings, runner=runner, http=FakeHttp(), redis_client=FakeRedis()
    )
    job = {
        "job_id": "job-327",
        "package_url": f"file://{package_dir}/",
        "performance_style": "neutral",
        "resolved_recipe": {
            "name": "test",
            "version": "1.0",
            "image": "test-recipe:latest",
            "engine": "cosyvoice3",
            "performance_style": "neutral",
            "voice": "",
            "endpoint": None,
        },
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

    result = worker.process_job(job)
    assert result["job_id"] == "job-327"
    env = runner.calls[0]["env"]
    assert env["LLM_BASE_URL"] == "http://llm:8080/v1"
    assert env["LLM_API_KEY"] == "coord-secret"
    assert env["LLM_MODEL"] == "coord-model"
    assert env["LLM_REASONING_EFFORT"] == "low"
    assert env["LLM_TIMEOUT_SECONDS"] == "77"
    assert env["LLM_SLOTS"] == "3"
    assert env["LLM_RETRY_BUDGET_SECONDS"] == "120"
    assert "stale-local" not in json.dumps(env)
