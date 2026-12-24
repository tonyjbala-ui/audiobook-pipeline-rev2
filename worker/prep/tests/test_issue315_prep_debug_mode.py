"""#315: prep worker debug=true transports logs, working files, and checkpoints."""

from __future__ import annotations

import json

import pytest

import worker.prep.worker as prep_worker_module
from test_prep import _stub_prep_worker, make_test_pdf


@pytest.fixture(autouse=True)
def _test_dictionary(tmp_path, monkeypatch):
    """Keep the deterministic dictionary lookup self-contained in this test."""
    dictdir = tmp_path / "dict"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text(
        "chapter\nthis\nis\nthe\nfirst\npage\nof\nbook\nit\nhas\nsome\n"
        "content\nto\nread\nsecond\ncontinues\nthe\nstory\nwith\nmore\n"
        "text\nstarts\nhere\none\ntwo\nthree\n"
    )
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))


def _capture_uploads(monkeypatch) -> dict[str, bytes]:
    uploaded: dict[str, bytes] = {}

    def fake_presign(coordinator_url, api_key, job_id, objects, claim_token=None, http_client=None):
        return {obj["key"]: f"http://signed.test/{obj['key']}" for obj in objects}

    def fake_put(url, data, http_client=None):
        uploaded[url[len("http://signed.test/"):]] = data

    monkeypatch.setattr(prep_worker_module, "presign_job_objects", fake_presign)
    monkeypatch.setattr(prep_worker_module, "put_presigned", fake_put)
    return uploaded


def _worker(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(make_test_pdf())
    worker = _stub_prep_worker(tmp_path, out)
    return worker, out, pdf_path


def test_prep_debug_false_uploads_no_debug_data(tmp_path, monkeypatch):
    uploaded = _capture_uploads(monkeypatch)
    worker, out, pdf_path = _worker(tmp_path)
    job = {
        "job_id": "j-no-debug",
        "type": "prep",
        "input_format": "pdf",
        "input_url": f"file://{pdf_path}",
        "output_prefix": "s3://pipeline-bucket/packages/j-no-debug/",
        "metadata": {"title": "T", "author": "A"},
    }
    worker.process_job(job)

    assert uploaded
    assert not [key for key in uploaded if "/debug/" in key or key.endswith("job-log.jsonl")]


def test_prep_debug_true_uploads_logs_working_files_and_checkpoints(tmp_path, monkeypatch):
    uploaded = _capture_uploads(monkeypatch)
    worker, out, pdf_path = _worker(tmp_path)
    job = {
        "job_id": "j-debug",
        "type": "prep",
        "input_format": "pdf",
        "input_url": f"file://{pdf_path}",
        "output_prefix": "s3://pipeline-bucket/packages/j-debug/",
        "debug": True,
        "metadata": {"title": "T", "author": "A"},
    }
    worker.process_job(job)

    prefix = "packages/j-debug/debug/"
    debug_keys = {key for key in uploaded if key.startswith(prefix)}
    assert f"{prefix}job-log.jsonl" in debug_keys
    assert f"{prefix}working/source.pdf" in debug_keys
    assert any(key.startswith(f"{prefix}checkpoint/page-") for key in debug_keys)

    records = [
        json.loads(line)
        for line in uploaded[f"{prefix}job-log.jsonl"].decode().splitlines()
        if line.strip()
    ]
    assert any(r.get("job_id") == "j-debug" for r in records)
    assert any(r.get("event") == "job_outcome" and r.get("outcome") == "completed" for r in records)


def test_prep_debug_true_uploads_logs_and_working_files_on_failure(tmp_path, monkeypatch):
    uploaded = _capture_uploads(monkeypatch)
    worker, out, pdf_path = _worker(tmp_path)
    # Fail after parsing created OCR page checkpoints (metadata gate raises).
    def boom(*args, **kwargs):
        raise ValueError("title/author gate failed")

    monkeypatch.setattr(prep_worker_module, "require_known_metadata", boom)
    job = {
        "job_id": "j-debug-fail",
        "type": "prep",
        "input_format": "pdf",
        "input_url": f"file://{pdf_path}",
        "output_prefix": "s3://pipeline-bucket/packages/j-debug-fail/",
        "debug": True,
        "metadata": {"title": "T", "author": "A"},
    }
    with pytest.raises(ValueError, match="title/author gate failed"):
        worker.process_job(job)

    prefix = "packages/j-debug-fail/debug/"
    debug_keys = {key for key in uploaded if key.startswith(prefix)}
    assert f"{prefix}job-log.jsonl" in debug_keys
    assert f"{prefix}working/source.pdf" in debug_keys
    assert any(key.startswith(f"{prefix}checkpoint/page-") for key in debug_keys)

    records = [
        json.loads(line)
        for line in uploaded[f"{prefix}job-log.jsonl"].decode().splitlines()
        if line.strip()
    ]
    failed = [r for r in records if r.get("event") == "job_outcome"]
    assert failed and failed[-1]["outcome"] == "failed"
    assert "title/author gate failed" in failed[-1]["error"]
