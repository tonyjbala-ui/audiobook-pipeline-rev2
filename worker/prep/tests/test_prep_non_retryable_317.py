"""#317: prep worker classifies deterministic failures as non-retryable.

Validation, bad-input, corrupt-input, and missing-metadata failures raise
NonRetryableError so the run loop reports ``retryable=False`` with a
structured ``error_code``; transient failures stay ``retryable=True``.
"""

import pytest

from worker.common.errors import NonRetryableError, failure_details
from worker.prep.docx_parser import parse_docx
from worker.prep.epub_parser import parse_epub
from worker.prep.pdf_parser import parse_pdf
from worker.prep.worker import require_known_metadata
from worker.prep.tests.test_prep_worker_claim import RecordingHttp, RecordingRedis, _message, _response, _worker


def test_missing_metadata_is_non_retryable():
    with pytest.raises(NonRetryableError) as exc_info:
        require_known_metadata("Unknown Title", "A Real Author")
    details = failure_details(exc_info.value)
    assert details["retryable"] is False
    assert details["error_code"] == "missing_metadata"


def test_corrupt_docx_is_non_retryable():
    with pytest.raises(NonRetryableError) as exc_info:
        parse_docx(b"not a zip archive at all")
    # The historical ValueError contract for parser callers is preserved.
    assert isinstance(exc_info.value, ValueError)
    details = failure_details(exc_info.value)
    assert details["retryable"] is False
    assert details["error_code"] == "corrupt_input"


def test_corrupt_epub_is_non_retryable():
    with pytest.raises(NonRetryableError) as exc_info:
        parse_epub(b"not a zip archive at all")
    details = failure_details(exc_info.value)
    assert details["retryable"] is False
    assert details["error_code"] == "corrupt_input"


def test_corrupt_pdf_is_non_retryable():
    with pytest.raises(NonRetryableError) as exc_info:
        parse_pdf(b"this is not a pdf at all")
    assert isinstance(exc_info.value, RuntimeError)
    details = failure_details(exc_info.value)
    assert details["retryable"] is False
    assert details["error_code"] == "corrupt_input"


def _stub_worker(tmp_path):
    from test_prep import _stub_prep_worker

    out = tmp_path / "out"
    out.mkdir(exist_ok=True)
    return _stub_prep_worker(tmp_path, out)


def test_unsupported_input_format_is_non_retryable(tmp_path):
    src = tmp_path / "notes.txt"
    src.write_text("Plain text file.")
    worker = _stub_worker(tmp_path)
    with pytest.raises(NonRetryableError) as exc_info:
        worker.process_job(
            {
                "job_id": "job-317-fmt",
                "input_format": "txt",
                "input_url": f"file://{src}",
                "metadata": {"title": "Notes", "author": "Author"},
            }
        )
    details = failure_details(exc_info.value)
    assert details["retryable"] is False
    assert details["error_code"] == "unsupported_input_format"


def test_invalid_page_range_is_non_retryable(tmp_path):
    from test_prep import make_test_pdf

    src = tmp_path / "book.pdf"
    src.write_bytes(make_test_pdf())
    worker = _stub_worker(tmp_path)
    with pytest.raises(NonRetryableError) as exc_info:
        worker.process_job(
            {
                "job_id": "job-317-range",
                "input_format": "pdf",
                "input_url": f"file://{src}",
                "metadata": {"title": "T", "author": "A", "page_range": [3, 2]},
            }
        )
    details = failure_details(exc_info.value)
    assert details["retryable"] is False
    assert details["error_code"] == "invalid_page_range"


def _run_one_job(monkeypatch, exc):
    from worker.prep.tests.test_prep_worker_claim import _claim_body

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


def test_run_loop_reports_non_retryable_for_package_validation(monkeypatch):
    payload = _run_one_job(
        monkeypatch,
        NonRetryableError("package validation failed: package_invalid: x", error_code="package_invalid"),
    )
    assert payload["retryable"] is False
    assert payload["error_code"] == "package_invalid"
    assert "package validation failed" in payload["error"]


def test_run_loop_reports_retryable_for_transient_failure(monkeypatch):
    payload = _run_one_job(monkeypatch, ConnectionError("redis connection reset"))
    assert payload["retryable"] is True
    assert payload["error_code"] is None
    assert "redis connection reset" in payload["error"]
