"""#315: TTS worker debug=true transports logs, working files, and checkpoints."""

from __future__ import annotations

import json
import pathlib

import pytest

import worker.tts.worker as tts_worker_module
from test_checkpoint_196 import CheckpointRunner, FakeHttp, FakeRedis
from worker.tts.worker import TTSWorker


def _capture_uploads(monkeypatch) -> dict[str, bytes]:
    uploaded: dict[str, bytes] = {}

    def fake_presign(coordinator_url, api_key, job_id, objects, claim_token=None, http_client=None):
        return {obj["key"]: f"http://signed.test/{obj['key']}" for obj in objects}

    def fake_put(url, data, http_client=None):
        uploaded[url[len("http://signed.test/"):]] = data

    monkeypatch.setattr(tts_worker_module, "presign_job_objects", fake_presign)
    monkeypatch.setattr(tts_worker_module, "put_presigned", fake_put)
    return uploaded


def _setup(tmp_path, *, job_id="j-tts-debug", code=0, debug=None, s3=True):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    (input_dir / "script.json").write_text(json.dumps({"chapters": []}))
    (input_dir / "cover.jpg").write_bytes(b"fake jpg")
    settings = {
        "node_id": "test-node",
        "coordinator_url": "http://coordinator:8000",
        "api_key": "key",
        "redis_host": "localhost",
        "redis_port": 6379,
        "storage_root": str(tmp_path),
        "output_prefix": f"file://{tmp_path}/audio/{job_id}/",
    }
    worker = TTSWorker(
        settings,
        runner=CheckpointRunner(code=code),
        http=FakeHttp(),
        redis_client=FakeRedis(),
    )
    job = {
        "job_id": job_id,
        "type": "convert",
        "output_prefix": (
            f"s3://pipeline-bucket/audio/{job_id}/"
            if s3
            else f"file://{tmp_path}/audio/{job_id}/"
        ),
        "package_url": f"file://{input_dir}/",
        "resolved_recipe": {
            "name": "test",
            "version": "1.0",
            "image": "test:latest",
            "engine": "cosyvoice3",
            "performance_style": "neutral",
            "voice": "",
            "endpoint": None,
        },
        "performance_style": "neutral",
    }
    if debug is not None:
        job["debug"] = debug
    return worker, job


def test_tts_debug_false_uploads_no_debug_data(tmp_path, monkeypatch):
    uploaded = _capture_uploads(monkeypatch)
    worker, job = _setup(tmp_path)
    worker.process_job(job)

    assert uploaded
    assert not [key for key in uploaded if "/debug/" in key or key.endswith("job-log.jsonl")]


def test_tts_debug_true_uploads_logs_working_files_and_checkpoints(tmp_path, monkeypatch):
    uploaded = _capture_uploads(monkeypatch)
    worker, job = _setup(tmp_path, debug=True)
    worker.process_job(job)

    prefix = f"audio/{job['job_id']}/debug/"
    debug_keys = {key for key in uploaded if key.startswith(prefix)}
    assert f"{prefix}job-log.jsonl" in debug_keys
    assert f"{prefix}checkpoint/chapter-001.wav" in debug_keys
    assert f"{prefix}working/input/script.json" in debug_keys
    assert any(key.startswith(f"{prefix}working/output/") for key in debug_keys)

    records = [
        json.loads(line)
        for line in uploaded[f"{prefix}job-log.jsonl"].decode().splitlines()
        if line.strip()
    ]
    assert any(r.get("job_id") == job["job_id"] for r in records)
    assert any(r.get("event") == "job_outcome" and r.get("outcome") == "completed" for r in records)


def test_tts_debug_true_uploads_logs_and_working_files_on_failure(tmp_path, monkeypatch):
    uploaded = _capture_uploads(monkeypatch)
    worker, job = _setup(tmp_path, job_id="j-tts-debug-fail", code=1, debug=True)
    with pytest.raises(RuntimeError, match="exited 1"):
        worker.process_job(job)

    prefix = "audio/j-tts-debug-fail/debug/"
    debug_keys = {key for key in uploaded if key.startswith(prefix)}
    assert f"{prefix}job-log.jsonl" in debug_keys
    assert f"{prefix}working/input/script.json" in debug_keys
    assert f"{prefix}checkpoint/chapter-001.wav" in debug_keys

    records = [
        json.loads(line)
        for line in uploaded[f"{prefix}job-log.jsonl"].decode().splitlines()
        if line.strip()
    ]
    failed = [r for r in records if r.get("event") == "job_outcome"]
    assert failed and failed[-1]["outcome"] == "failed"
    assert "exited 1" in failed[-1]["error"]
