"""#317: TTS worker classifies deterministic failures as non-retryable.

Invalid voice recipes and packaging validation failures report
``retryable=False``; recipe-container/upstream failures (network
timeouts, HTTP 429/5xx surfaced as a recipe exit) stay retryable.
"""

import pytest

from worker.common.errors import NonRetryableError, failure_details
from worker.tts.tests.test_tts_worker_claim import (
    RecordingHttp,
    RecordingRedis,
    _claim_body,
    _message,
    _response,
    _worker,
)


def test_missing_resolved_recipe_is_non_retryable():
    worker = _worker(RecordingHttp(), RecordingRedis(_message("j1")))
    with pytest.raises(NonRetryableError) as exc_info:
        worker.process_job({"job_id": "j1", "voice_recipe": {"name": "x"}})
    # The historical RuntimeError contract for callers is preserved.
    assert isinstance(exc_info.value, RuntimeError)
    details = failure_details(exc_info.value)
    assert details["retryable"] is False
    assert details["error_code"] == "invalid_voice_recipe"


def test_packaging_validation_is_non_retryable(tmp_path, monkeypatch):
    import worker.tts.worker as tts_worker_module
    from worker.tts.tests.test_tts import StubRunner

    package_dir = tmp_path / "pkg"
    package_dir.mkdir()
    (package_dir / "script.json").write_text("{}")
    monkeypatch.setattr(
        tts_worker_module, "validate_audiobook_output", lambda path: ["no stik marker"]
    )
    worker = _worker(RecordingHttp(), RecordingRedis(_message("j1")))
    worker.runner = StubRunner(code=0)
    worker.settings = {
        **worker.settings,
        "storage_root": str(tmp_path),
        "output_prefix": str(tmp_path / "out") + "/",
    }
    job = {
        "job_id": "j1",
        "package_url": f"file://{package_dir}/",
        "resolved_recipe": {
            "name": "test-recipe",
            "version": "1.0",
            "image": "test-recipe:latest",
            "engine": "api",
            "performance_style": "neutral",
            "voice": "",
            "endpoint": {"base_url": "http://tts:8080/v1", "model": "m"},
        },
    }
    with pytest.raises(NonRetryableError) as exc_info:
        worker.process_job(job)
    details = failure_details(exc_info.value)
    assert details["retryable"] is False
    assert details["error_code"] == "packaging_invalid"
    assert "packaging validation failed" in details["error"]


def _run_one_job(monkeypatch, exc):
    redis = RecordingRedis(_message("j1"))
    http = RecordingHttp({"/jobs/j1/claim": _response(200, _claim_body("j1"))})
    worker = _worker(http, redis)

    def boom(job):
        raise exc

    monkeypatch.setattr(worker, "process_job", boom)
    worker.run(max_jobs=1)
    fails = [c for c in http.calls if c["url"].endswith("/jobs/j1/fail")]
    assert len(fails) == 1, http.calls
    return fails[0]["json"]


def test_run_loop_reports_non_retryable_for_invalid_voice_recipe(monkeypatch):
    payload = _run_one_job(
        monkeypatch,
        NonRetryableError("no resolved recipe", error_code="invalid_voice_recipe"),
    )
    assert payload["retryable"] is False
    assert payload["error_code"] == "invalid_voice_recipe"


def test_run_loop_reports_retryable_for_upstream_http_failure(monkeypatch):
    payload = _run_one_job(
        monkeypatch,
        RuntimeError("Recipe container exited 1; TTS API request failed (HTTP 503): upstream error"),
    )
    assert payload["retryable"] is True
    assert payload["error_code"] is None
    assert "HTTP 503" in payload["error"]
