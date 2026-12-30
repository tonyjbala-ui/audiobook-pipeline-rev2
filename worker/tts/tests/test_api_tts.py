"""#188/#303: API recipe runs GPU-less with claim-delivered endpoint details."""

import json
import os
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3] / "recipe"))

from worker.tts.output_validator import validate_audiobook_output  # noqa: E402
from worker.tts.tests.test_tts import StubRunner  # noqa: E402
from worker.tts.worker import TTSWorker  # noqa: E402


class _FakeRedis:
    def exists(self, key):
        return 0

    def blmove(self, src, dst, timeout=30, src_end=None, dst_end=None):
        return None

    def hset(self, name, key, value):
        return 1

    def hdel(self, name, key):
        return 1

    def lrem(self, name, count, value):
        return 0

    def delete(self, name):
        return 1


class _FakeHttp:
    def __init__(self):
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "json": json})
        return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    def delete(self, url, headers=None):
        self.calls.append({"url": url})
        return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()


def _job(recipe_overrides):
    endpoint = {
        "endpoint_id": "fish",
        "base_url": "http://tts:8080/v1",
        "api_key": "secret-key",
        "model": "fish_audio",
        "voice": "alloy",
        "response_format": "wav",
        "timeout_seconds": 90,
    }
    endpoint.update(recipe_overrides.pop("endpoint", {}))
    return {
        "job_id": "api-job",
        "package_url": "file://" + "/tmp" + "/",
        "resolved_recipe": {
            "name": "openai-tts",
            "version": "0.1.0",
            "image": "audiobook-recipe-openai-tts:local",
            "engine": "api",
            "performance_style": "neutral",
            "voice": "alloy",
            "endpoint": endpoint,
            **recipe_overrides,
        },
        "performance_style": "neutral",
    }


def _worker(tmp_path, monkeypatch, runner, settings_extra=None):
    # Node-level TTS_API_* env must be ignored; the claim handoff is the only source.
    monkeypatch.setenv("TTS_API_BASE_URL", "http://node-env-should-not-be-used/v1")
    monkeypatch.setenv("TTS_API_KEY", "node-env-key")
    for var in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL", "LLM_TIMEOUT_SECONDS", "LLM_SLOTS", "LLM_RETRY_BUDGET_SECONDS"):
        monkeypatch.delenv(var, raising=False)

    package_dir = tmp_path / "pkg"
    package_dir.mkdir(exist_ok=True)
    (package_dir / "script.json").write_text(json.dumps({"chapters": []}))

    output_prefix = tmp_path / "output"
    output_prefix.mkdir()

    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": str(output_prefix) + "/",
        "storage_root": str(tmp_path),
    }
    if settings_extra:
        settings.update(settings_extra)
    return TTSWorker(settings, runner=runner, http=_FakeHttp(), redis_client=_FakeRedis()), str(package_dir)


def test_api_engine_job_skips_gpu_and_uses_claim_endpoint_env(tmp_path, monkeypatch):
    runner = StubRunner(code=0)
    worker, package = _worker(tmp_path, monkeypatch, runner)
    job = _job({})
    job["package_url"] = "file://" + package + "/"

    result = worker.process_job(job)
    assert result["job_id"] == "api-job"
    assert runner.calls[0]["gpu_required"] is False
    assert runner.calls[0]["image"] == "audiobook-recipe-openai-tts:local"
    env = runner.calls[0]["env"]
    assert env["TTS_API_BASE_URL"] == "http://tts:8080/v1"
    assert env["TTS_API_KEY"] == "secret-key"
    assert env["TTS_API_MODEL"] == "fish_audio"
    assert env["TTS_API_VOICE"] == "alloy"
    assert env["TTS_API_RESPONSE_FORMAT"] == "wav"
    assert env["TTS_API_TIMEOUT_SECONDS"] == "90"
    assert "TTS_API_CHUNK_SIZE" not in env


def test_api_engine_forwards_endpoint_chunk_size_override(tmp_path, monkeypatch):
    runner = StubRunner(code=0)
    worker, package = _worker(tmp_path, monkeypatch, runner)
    job = _job({"endpoint": {"chunk_size": 500}})
    job["package_url"] = "file://" + package + "/"

    worker.process_job(job)
    assert runner.calls[0]["env"]["TTS_API_CHUNK_SIZE"] == "500"


def test_api_engine_forwards_job_retain_chunk_wavs_flag(tmp_path, monkeypatch):
    base_true = tmp_path / "true"
    base_true.mkdir()
    runner = StubRunner(code=0)
    worker, package = _worker(base_true, monkeypatch, runner)
    job = _job({})
    job["package_url"] = "file://" + package + "/"
    job["metadata"] = {"retain_chunk_wavs": True}

    worker.process_job(job)
    assert runner.calls[0]["env"]["TTS_API_RETAIN_CHUNK_WAVS"] == "1"

    base_false = tmp_path / "false"
    base_false.mkdir()
    runner = StubRunner(code=0)
    worker, package = _worker(base_false, monkeypatch, runner)
    job = _job({})
    job["package_url"] = "file://" + package + "/"
    job["metadata"] = {"retain_chunk_wavs": False}
    worker.process_job(job)
    assert runner.calls[0]["env"]["TTS_API_RETAIN_CHUNK_WAVS"] == "0"

    base_absent = tmp_path / "absent"
    base_absent.mkdir()
    runner = StubRunner(code=0)
    worker, package = _worker(base_absent, monkeypatch, runner)
    job = _job({})
    job["package_url"] = "file://" + package + "/"
    worker.process_job(job)
    assert "TTS_API_RETAIN_CHUNK_WAVS" not in runner.calls[0]["env"]


def test_normal_job_keeps_gpu_required_and_does_not_receive_tts_env(tmp_path, monkeypatch):
    monkeypatch.setenv("GPU_DEVICE", "0")
    runner = StubRunner(code=0)
    worker, package = _worker(tmp_path, monkeypatch, runner)
    job = {
        "job_id": "normal-job",
        "package_url": "file://" + package + "/",
        "resolved_recipe": {
            "name": "test-recipe",
            "version": "1.0",
            "image": "test-recipe:latest",
            "engine": "indextts2.5",
            "performance_style": "neutral",
            "voice": "",
            "endpoint": None,
        },
        "performance_style": "neutral",
    }
    result = worker.process_job(job)
    assert result["job_id"] == "normal-job"
    assert runner.calls[0]["gpu_required"] is True
    assert "TTS_API_BASE_URL" not in runner.calls[0]["env"]


def test_missing_resolved_recipe_fails_without_defaulting(tmp_path, monkeypatch):
    runner = StubRunner(code=0)
    worker, package = _worker(tmp_path, monkeypatch, runner)
    job = {
        "job_id": "unresolved-job",
        "package_url": "file://" + package + "/",
        "voice_recipe": {"image": "audiobook-recipe-michael-cosyvoice:local"},
        "performance_style": "neutral",
    }
    with pytest.raises(RuntimeError, match="no resolved recipe"):
        worker.process_job(job)
    assert runner.calls == []


class _FailingEndpointRunner(StubRunner):
    def __init__(self, status_code: int):
        super().__init__(code=1)
        self.status_code = status_code

    def run(self, *args, **kwargs):
        raise RuntimeError(
            f"Recipe container exited 1; last log lines:\n"
            f"TTS API request failed (HTTP {self.status_code}): upstream error"
        )


@pytest.mark.parametrize("status_code", [400, 503])
def test_worker_fails_job_with_endpoint_status_code(tmp_path, monkeypatch, status_code):
    from worker.tts.tests.test_tts_worker_claim import RecordingHttp, RecordingRedis, _claim_body, _message, _response

    pkg = tmp_path / "pkg"
    pkg.mkdir()
    (pkg / "script.json").write_text("{}")
    runner = _FailingEndpointRunner(status_code)
    http = RecordingHttp({
        "/jobs/j1/claim": _response(
            200,
            _claim_body(
                "j1",
                package_url=f"file://{pkg}/",
                resolved_recipe={
                    "name": "openai-tts",
                    "version": "0.1.0",
                    "image": "audiobook-recipe-openai-tts:local",
                    "engine": "api",
                    "performance_style": "neutral",
                    "voice": "",
                    "endpoint": {
                        "base_url": "http://tts:8080/v1",
                        "api_key": "k",
                        "model": "fish_audio",
                        "voice": "",
                        "response_format": "wav",
                        "timeout_seconds": 90,
                    },
                },
            ),
        ),
    })
    redis = RecordingRedis(_message("j1"))
    worker = TTSWorker(
        {
            "node_id": "e2e-node",
            "coordinator_url": "http://coordinator.test/api/v1",
            "api_key": "***",
            "redis_host": "localhost",
            "redis_port": 6379,
            "storage_root": str(tmp_path),
            "output_prefix": str(tmp_path / "out") + "/",
        },
        runner=runner,
        http=http,
        redis_client=redis,
    )
    worker.run(max_jobs=1)
    fails = [c for c in http.calls if c["url"].endswith("/jobs/j1/fail")]
    assert fails, "worker must report the failure through /fail"
    assert f"HTTP {status_code}" in fails[0]["json"]["error"]
    # #317: an upstream/recipe failure is transient by default, so the
    # worker reports it retryable (the coordinator requeues it).
    assert fails[0]["json"]["retryable"] is True


class _FakeContainer:
    def wait(self, timeout=None):
        return {"StatusCode": 0}

    def logs(self, tail=None):
        return b""

    def remove(self, force=False):
        return None


class _FakeDockerClient:
    def __init__(self):
        self.kwargs = []

    @property
    def containers(self):
        outer = self

        class _Containers:
            def run(self, **kwargs):
                outer.kwargs.append(kwargs)
                return _FakeContainer()

        return _Containers()


def _docker_runner():
    from worker.tts.worker import DockerRecipeRunner

    runner = DockerRecipeRunner.__new__(DockerRecipeRunner)
    runner.client = _FakeDockerClient()
    return runner


def test_gpu_recipe_on_gpu_less_node_fails_loudly(tmp_path, monkeypatch):
    monkeypatch.setenv("GPU_DEVICE", "")
    real_exists = os.path.exists
    monkeypatch.setattr("worker.tts.worker.os.path.exists",
                        lambda p: False if p == "/dev/nvidia0" else real_exists(p))
    runner = _docker_runner()

    with pytest.raises(RuntimeError, match="must go to a GPU node"):
        runner.run("img", str(tmp_path / "in"), str(tmp_path / "out"), {})
    assert runner.client.kwargs == []


def test_api_recipe_launch_has_no_gpu_device_request(tmp_path, monkeypatch):
    monkeypatch.setenv("GPU_DEVICE", "")
    runner = _docker_runner()

    code = runner.run("img", str(tmp_path / "in"), str(tmp_path / "out"), {}, gpu_required=False)
    assert code == 0
    assert "device_requests" not in runner.client.kwargs[0]
