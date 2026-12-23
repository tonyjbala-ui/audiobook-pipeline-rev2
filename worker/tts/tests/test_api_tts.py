"""#188: the `api` engine recipe skips the GPU requirement (#103)."""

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
    def post(self, url, headers=None, json=None, timeout=None):
        return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    def delete(self, url, headers=None):
        return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()


def _job(recipe_overrides):
    return {
        "job_id": "api-job",
        "package_url": "file://" + "/tmp" + "/",
        "voice_recipe": {"image": "audiobook-recipe-openai-tts:local", "engine": "api", **recipe_overrides},
        "performance_style": "neutral",
    }


def _worker(tmp_path, monkeypatch, runner, settings_extra=None):
    monkeypatch.setenv("TTS_API_BASE_URL", "http://tts:8080/v1")
    monkeypatch.setenv("TTS_API_KEY", "secret-key")
    monkeypatch.setenv("TTS_API_MODEL", "tts-1")
    monkeypatch.setenv("TTS_API_VOICE", "alloy")
    monkeypatch.setenv("TTS_API_RESPONSE_FORMAT", "wav")
    monkeypatch.setenv("TTS_API_TIMEOUT_SECONDS", "90")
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


def test_api_engine_job_skips_gpu_and_forwards_tts_api_env(tmp_path, monkeypatch):
    runner = StubRunner(code=0)
    worker, package = _worker(tmp_path, monkeypatch, runner)
    job = _job({})
    job["package_url"] = "file://" + package + "/"

    result = worker.process_job(job)
    assert result["job_id"] == "api-job"
    assert runner.calls[0]["gpu_required"] is False
    env = runner.calls[0]["env"]
    assert env["TTS_API_BASE_URL"] == "http://tts:8080/v1"
    assert env["TTS_API_KEY"] == "secret-key"
    assert env["TTS_API_MODEL"] == "tts-1"
    assert env["TTS_API_VOICE"] == "alloy"
    assert env["TTS_API_RESPONSE_FORMAT"] == "wav"
    assert env["TTS_API_TIMEOUT_SECONDS"] == "90"


def test_normal_job_keeps_gpu_required(tmp_path, monkeypatch):
    monkeypatch.setenv("GPU_DEVICE", "0")
    runner = StubRunner(code=0)
    worker, package = _worker(tmp_path, monkeypatch, runner)
    job = {
        "job_id": "normal-job",
        "package_url": "file://" + package + "/",
        "voice_recipe": {"image": "test-recipe:latest", "engine": "indextts2.5"},
        "performance_style": "neutral",
    }
    result = worker.process_job(job)
    assert result["job_id"] == "normal-job"
    assert runner.calls[0]["gpu_required"] is True
    assert runner.calls[0]["env"]["TTS_API_BASE_URL"] == "http://tts:8080/v1"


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
