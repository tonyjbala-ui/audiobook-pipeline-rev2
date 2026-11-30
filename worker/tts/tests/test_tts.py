"""Tests for TTS worker."""

import io
import json
import pathlib
import struct
import tempfile

import httpx
import pytest

from worker.tts.output_validator import validate_audiobook_output
from worker.tts.worker import RecipeRunner, TTSWorker


class StubRunner(RecipeRunner):
    """Stub recipe runner that writes fake output files."""

    def __init__(self, code=0):
        self.code = code
        self.calls = []

    def run(self, image: str, input_dir: str, output_dir: str, env: dict, models_dir: str | None = None) -> int:
        self.calls.append({"image": image, "input": input_dir, "output": output_dir, "env": env})
        if self.code != 0:
            return self.code

        out = pathlib.Path(output_dir)
        (out / "m4b").mkdir(parents=True, exist_ok=True)
        (out / "mp3").mkdir(parents=True, exist_ok=True)

        m4b_path = out / "m4b" / "audiobook.m4b"
        m4b_data = self._make_fake_m4b()
        m4b_path.write_bytes(m4b_data)

        (out / "mp3" / "opening-credits.mp3").write_bytes(b"fake mp3")
        (out / "mp3" / "chapter-001.mp3").write_bytes(b"fake mp3")
        (out / "mp3" / "closing-credits.mp3").write_bytes(b"fake mp3")
        (out / "mp3" / "retail-sample.mp3").write_bytes(b"fake mp3")

        (out / "metadata.json").write_text(json.dumps({"job_id": "test"}))
        (out / "qc-report.json").write_text(json.dumps({"acx_compliant": True}))

        return 0

    def _make_fake_m4b(self) -> bytes:
        """Create a minimal M4B-like file with ftyp and stik atoms."""
        ftyp_size = struct.pack(">I", 24)
        ftyp = ftyp_size + b"ftyp" + b"M4B " + b"\x00\x00\x00\x00" + b"M4A isommp42"
        stik_size = struct.pack(">I", 8)
        stik = stik_size + b"stik" + struct.pack(">I", 2)
        return ftyp + stik


def test_validate_audiobook_output_valid(tmp_path):
    (tmp_path / "m4b").mkdir()
    (tmp_path / "mp3").mkdir()

    ftyp_size = struct.pack(">I", 24)
    ftyp = ftyp_size + b"ftyp" + b"M4B " + b"\x00\x00\x00\x00" + b"M4A isommp42"
    stik_size = struct.pack(">I", 8)
    stik = stik_size + b"stik" + struct.pack(">I", 2)
    m4b_data = ftyp + stik
    (tmp_path / "m4b" / "audiobook.m4b").write_bytes(m4b_data)
    (tmp_path / "mp3" / "opening-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "chapter-001.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "closing-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "retail-sample.mp3").write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")

    errors = validate_audiobook_output(str(tmp_path))
    assert errors == []


def test_validate_audiobook_output_missing_m4b(tmp_path):
    (tmp_path / "mp3").mkdir()
    (tmp_path / "mp3" / "chapter-001.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "opening-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "closing-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "retail-sample.mp3").write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")

    errors = validate_audiobook_output(str(tmp_path))
    assert any("audiobook.m4b" in e for e in errors)


def test_validate_m4b_stik_flag(tmp_path):
    (tmp_path / "m4b").mkdir()
    (tmp_path / "mp3").mkdir()
    (tmp_path / "mp3" / "chapter-001.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "opening-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "closing-credits.mp3").write_bytes(b"mp3")
    (tmp_path / "mp3" / "retail-sample.mp3").write_bytes(b"mp3")
    (tmp_path / "metadata.json").write_text("{}")
    (tmp_path / "qc-report.json").write_text("{}")

    ftyp_size = struct.pack(">I", 24)
    bad_m4b = ftyp_size + b"ftyp" + b"MP42" + b"\x00\x00\x00\x00" + b"isommp42"
    (tmp_path / "m4b" / "audiobook.m4b").write_bytes(bad_m4b)

    errors = validate_audiobook_output(str(tmp_path))
    assert any("M4B" in e for e in errors)


def test_tts_worker_process_job(tmp_path):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text(json.dumps({"chapters": []}))
    (input_dir / "cover.jpg").write_bytes(b"fake jpg")

    output_prefix = tmp_path / "output"
    output_prefix.mkdir()

    class FakeRedis:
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

    class FakeHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append({"url": url, "json": json})
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def delete(self, url, headers=None):
            self.calls.append({"url": url})
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    http = FakeHttp()
    runner = StubRunner(code=0)
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": str(output_prefix) + "/",
        "storage_root": str(tmp_path),
        "llm": {
            "base_url": "http://llm:8080/v1",
            "api_key": "llm-key",
            "model": "annotator",
            "slots": 2,
        },
    }
    worker = TTSWorker(settings, runner=runner, http=http, redis_client=FakeRedis())

    job = {
        "job_id": "test-job",
        "package_url": "file://" + str(input_dir) + "/",
        "voice_recipe": {"name": "test", "version": "1.0", "image": "test-recipe:latest"},
        "performance_style": "neutral",
    }

    result = worker.process_job(job)
    assert result["job_id"] == "test-job"
    assert runner.calls[0]["image"] == "test-recipe:latest"
    assert runner.calls[0]["env"]["LLM_BASE_URL"] == "http://llm:8080/v1"
    assert runner.calls[0]["env"]["LLM_MODEL"] == "annotator"
    assert runner.calls[0]["env"]["LLM_API_KEY"] == "llm-key"
    assert any("complete" in c["url"] for c in http.calls)

    out = pathlib.Path(output_prefix)
    m4b_path = out / "m4b" / "audiobook.m4b"
    assert m4b_path.exists()
    m4b_data = m4b_path.read_bytes()
    assert m4b_data[4:8] == b"ftyp"
    assert m4b_data[8:12] == b"M4B "
    assert b"stik" in m4b_data
    stik_idx = m4b_data.find(b"stik")
    stik_value = struct.unpack(">I", m4b_data[stik_idx + 4 : stik_idx + 8])[0]
    assert stik_value == 2

    assert (out / "mp3" / "chapter-001.mp3").exists()
    assert (out / "mp3" / "opening-credits.mp3").exists()
    assert (out / "mp3" / "closing-credits.mp3").exists()
    assert (out / "mp3" / "retail-sample.mp3").exists()

    errors = validate_audiobook_output(str(out))
    assert errors == []


def test_tts_worker_fails_on_nonzero_exit(tmp_path):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text("{}")

    class FakeRedis:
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

    class FakeHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append({"url": url, "json": json})
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def delete(self, url, headers=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

    http = FakeHttp()
    runner = StubRunner(code=1)
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": str(tmp_path / "out") + "/",
        "storage_root": str(tmp_path),
    }
    worker = TTSWorker(settings, runner=runner, http=http, redis_client=FakeRedis())

    job = {
        "job_id": "test-job",
        "package_url": "file://" + str(input_dir) + "/",
        "voice_recipe": {"image": "test:latest"},
        "performance_style": "neutral",
    }

    with pytest.raises(RuntimeError, match="exited 1"):
        worker.process_job(job)


class _Ok:
    status_code = 200

    def raise_for_status(self):
        return None


class _ClaimRedis:
    def __init__(self, payload):
        self._payload = payload
        self.claims = {}

    def blmove(self, *args, timeout=30, **kwargs):
        payload, self._payload = self._payload, None
        return payload

    def hset(self, name, key, value):
        self.claims[key] = value
        return 1

    def hdel(self, name, key):
        self.claims.pop(key, None)
        return 1

    def lrem(self, name, count, value):
        return 0

    def delete(self, name):
        return 1

    def set(self, name, value, ex=None):
        return True


class _ClaimHttp:
    def __init__(self, job_status="running", job_body=None):
        self.job_status = job_status
        self.job_body = job_body or {}
        self.calls = []

    def get(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"method": "GET", "url": url, "json": json})
        # Coordinator GET never returns the worker-local _claim_token.
        body = dict(self.job_body)
        body["job_id"] = url.rstrip("/").split("/")[-1]
        body["status"] = self.job_status
        body.pop("_claim_token", None)

        class _Resp(_Ok):
            def json(inner_self):
                return dict(body)

        return _Resp()

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"method": "POST", "url": url, "json": json})
        return _Ok()

    def delete(self, url, headers=None):
        self.calls.append({"method": "DELETE", "url": url})
        return _Ok()


def _claim_settings(tmp_path):
    return {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000/api/v1",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "output_prefix": str(tmp_path / "out") + "/",
        "storage_root": str(tmp_path),
    }


def _queued_job(input_dir):
    return json.dumps({
        "job_id": "claim-job",
        "package_url": "file://" + str(input_dir) + "/",
        "voice_recipe": {"image": "test:latest"},
        "performance_style": "neutral",
    })


def test_run_preserves_claim_token_on_complete(tmp_path):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text("{}")
    (input_dir / "cover.jpg").write_bytes(b"jpg")

    queued = _queued_job(input_dir)
    http = _ClaimHttp(job_status="running", job_body=json.loads(queued))
    redis_client = _ClaimRedis(queued)
    worker = TTSWorker(
        _claim_settings(tmp_path),
        runner=StubRunner(code=0),
        http=http,
        redis_client=redis_client,
    )
    worker.run(max_jobs=1)

    complete = [c for c in http.calls if c.get("json") and "complete" in c["url"]]
    assert complete, http.calls
    # The GET refresh body has no _claim_token; complete must still send the claimed one.
    token = complete[0]["json"]["claim_token"]
    assert isinstance(token, str) and len(token) >= 32
    assert any(c["method"] == "GET" and "jobs/claim-job" in c["url"] for c in http.calls)


def test_run_preserves_claim_token_on_fail(tmp_path):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text("{}")

    queued = _queued_job(input_dir)
    http = _ClaimHttp(job_status="running", job_body=json.loads(queued))
    redis_client = _ClaimRedis(queued)
    worker = TTSWorker(
        _claim_settings(tmp_path),
        runner=StubRunner(code=1),
        http=http,
        redis_client=redis_client,
    )
    worker.run(max_jobs=1)

    failed = [c for c in http.calls if c.get("json") and c["url"].endswith("/fail")]
    assert failed, http.calls
    token = failed[0]["json"]["claim_token"]
    assert isinstance(token, str) and len(token) > 0
