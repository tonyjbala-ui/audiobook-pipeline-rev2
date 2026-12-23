"""Issue #228: an unreadable dictionary raises the named dictionary error
with page + fragment context, never a raw filesystem exception.
"""
from __future__ import annotations

import os

import pytest

from worker.prep import cleanup, dicts
from worker.prep.cleanup import DictionaryUnavailableError


def _clear_cache():
    dicts._words.cache_clear()


def _dict_file(tmp_path, monkeypatch, filename="american-english-large", mode=0o644):
    dictdir = tmp_path / "dicts"
    dictdir.mkdir(exist_ok=True)
    path = dictdir / filename
    path.write_text("the\nwar\npeace\nprecious\nseason\n", encoding="utf-8")
    path.chmod(mode)
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    _clear_cache()
    return path


@pytest.fixture
def unreadable_dict(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    path = _dict_file(tmp_path, monkeypatch, mode=0o000)
    try:
        yield path
    finally:
        path.chmod(0o644)
        _clear_cache()


def test_dictionary_share_unreadable_raises_named_error_with_context(unreadable_dict):
    from worker.prep.ocr_cleanup import _dictionary_share

    with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable") as exc:
        _dictionary_share("almos feel that", "eng", page=8)
    message = str(exc.value)
    assert "page 8" in message
    assert "almos" in message


def test_judge_ocr_quality_unreadable_raises_named_error_with_page_and_fragment(unreadable_dict):
    from worker.prep.ocr_cleanup import OcrQualitySettings, judge_ocr_quality

    with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable") as exc:
        judge_ocr_quality(
            {"page": 8, "text": "almos feel that", "confidence": 99.0},
            OcrQualitySettings(min_confidence=0.0),
        )
    message = str(exc.value)
    assert "page 8" in message
    assert "almos" in message


def test_declare_page_words_unreadable_raises_named_error_with_page_and_fragment(unreadable_dict):
    from worker.prep.ocr_cleanup import declare_page_words

    with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable") as exc:
        declare_page_words(8, "almos almos", "eng")
    message = str(exc.value)
    assert "page 8" in message
    assert "almos" in message


def test_repair_fragment_completions_unreadable_raises_named_error_with_context(unreadable_dict):
    from worker.prep.ocr_cleanup import repair_fragment_completions

    pages = [{"page": 8, "ocr_quality": {"passed": True}, "text": "almos almos"}]
    with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable") as exc:
        repair_fragment_completions(pages, "eng")
    message = str(exc.value)
    assert "page 8" in message
    assert "almos" in message


def test_repair_joined_words_unreadable_raises_named_error_with_context(unreadable_dict):
    from worker.prep.ocr_cleanup import repair_joined_words

    pages = [{"page": 3, "ocr_quality": {"passed": True}, "text": "didso"}]
    with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable") as exc:
        repair_joined_words(pages, "eng")
    message = str(exc.value)
    assert "page 3" in message
    assert "didso" in message


def test_known_unreadable_non_english_dictionary_raises_named_error(tmp_path, monkeypatch):
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    path = _dict_file(tmp_path, monkeypatch, filename="ngerman", mode=0o000)
    cleanup.set_language("deu")
    try:
        with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable") as exc:
            cleanup.known("war")
        assert "war" in str(exc.value)
    finally:
        cleanup.set_language("eng")
        path.chmod(0o644)
        _clear_cache()


def test_known_unreadable_english_dictionary_raises_named_error(unreadable_dict):
    cleanup.set_language("eng")
    with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable") as exc:
        cleanup.known("war")
    assert "war" in str(exc.value)


def test_known_readable_dictionary_uses_word_list(tmp_path, monkeypatch):
    _dict_file(tmp_path, monkeypatch, filename="american-english-large")
    cleanup.set_language("eng")
    try:
        assert cleanup.known("war") is True
        assert cleanup.known("zzzzz") is False
    finally:
        _clear_cache()


def test_readable_dictionary_cross_page_hyphens_join_and_skip(tmp_path, monkeypatch):
    _dict_file(tmp_path, monkeypatch)
    try:
        pages = [
            {"page": 10, "text": "extend their pre-"},
            {"page": 11, "text": "cious season"},
            {"page": 12, "text": "another zz-"},
            {"page": 13, "text": "qq remains"},
        ]
        joined, notes = cleanup.join_cross_page_hyphens(pages, "eng")
        assert "precious season" in joined[0]["text"]
        assert "cious season" not in joined[1]["text"]
        assert any(n[0] == "cross-page-hyphen-joined" for n in notes)
        assert any(n[0] == "cross-page-hyphen-skipped" for n in notes)
    finally:
        _clear_cache()


def test_prep_job_unreadable_dictionary_fails_named_with_page_and_fragment(tmp_path, monkeypatch):
    import fitz

    from test_prep import _stub_prep_worker

    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    path = _dict_file(tmp_path, monkeypatch, mode=0o000)
    try:
        doc = fitz.open()
        page = doc.new_page()
        page.insert_text((72, 72), "Plain body text long enough to narrate properly.")
        pdf = tmp_path / "book.pdf"
        pdf.write_bytes(doc.tobytes())
        doc.close()
        out = tmp_path / "out"
        out.mkdir()
        worker = _stub_prep_worker(tmp_path, out)
        with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable") as exc:
            worker.process_job({
                "job_id": "j-228-unreadable",
                "input_format": "pdf",
                "input_url": f"file://{pdf}",
                "metadata": {"title": "A Real Title", "author": "A Real Author"},
            })
        message = str(exc.value)
        assert "page 1" in message
        assert "Plain body text" in message
        assert not (out / "manifest.json").exists()
    finally:
        path.chmod(0o644)
        _clear_cache()
