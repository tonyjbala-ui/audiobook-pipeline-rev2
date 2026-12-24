"""Issue #227: the dictionary process — one measure (dicts.py), named errors.

Issue #228: an unreadable dictionary raises DictionaryUnavailableError with
page+fragment context — never a raw PermissionError.
"""

import os

import pytest

from worker.prep import cleanup, dicts
from worker.prep.cleanup import DictionaryUnavailableError


def _clear_cache():
    dicts._words.cache_clear()


def test_known_routes_through_dicts_not_pyspellchecker(tmp_path, monkeypatch):
    """#227: known() uses dicts.py for English too — a real word is known."""
    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text("war\npeace\nthe\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    _clear_cache()
    try:
        assert cleanup.known("war") is True
        assert cleanup.known("zzzzz") is False
    finally:
        _clear_cache()


def test_known_raises_named_error_when_dict_unreadable(tmp_path, monkeypatch):
    """#227: known() raises DictionaryUnavailableError when the list is missing or unreadable."""
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    dict_file = dictdir / "american-english-large"
    dict_file.write_text("war\npeace\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    _clear_cache()
    try:
        dict_file.chmod(0o000)
        try:
            with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable"):
                cleanup.known("war")
        finally:
            dict_file.chmod(0o644)
    finally:
        _clear_cache()


def test_unreadable_dict_at_declare_page_words_raises_named_error_with_page_context(tmp_path, monkeypatch):
    """#228: unreadable dict at declare_page_words → named error with page+fragment context."""
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    from worker.prep.ocr_cleanup import declare_page_words

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    dict_file = dictdir / "american-english-large"
    dict_file.write_text("the\nwar\npeace\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    _clear_cache()
    try:
        dict_file.chmod(0o000)
        try:
            with pytest.raises(DictionaryUnavailableError) as exc:
                declare_page_words(8, "almos almos", "eng")
            assert "page 8" in str(exc.value)
            assert "almos" in str(exc.value)
        finally:
            dict_file.chmod(0o644)
    finally:
        _clear_cache()


def test_unreadable_dict_at_repair_fragment_completions_raises_named_error(tmp_path, monkeypatch):
    """#228: unreadable dict at repair_fragment_completions → named error with page context."""
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    from worker.prep.ocr_cleanup import repair_fragment_completions

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    dict_file = dictdir / "american-english-large"
    dict_file.write_text("the\nwar\npeace\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    _clear_cache()
    try:
        dict_file.chmod(0o000)
        try:
            with pytest.raises(DictionaryUnavailableError) as exc:
                repair_fragment_completions(
                    [{"page": 8, "ocr_quality": {"passed": True}, "text": "almos"}],
                    "eng",
                )
            assert "page 8" in str(exc.value)
        finally:
            dict_file.chmod(0o644)
    finally:
        _clear_cache()


def test_unreadable_dict_at_repair_joined_words_raises_named_error(tmp_path, monkeypatch):
    """#228: unreadable dict at repair_joined_words → named error with page context."""
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    from worker.prep.ocr_cleanup import repair_joined_words

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    dict_file = dictdir / "american-english-large"
    dict_file.write_text("the\nwar\npeace\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    _clear_cache()
    try:
        dict_file.chmod(0o000)
        try:
            with pytest.raises(DictionaryUnavailableError) as exc:
                repair_joined_words(
                    [{"page": 3, "ocr_quality": {"passed": True}, "text": "didso"}],
                    "eng",
                )
            assert "page 3" in str(exc.value)
        finally:
            dict_file.chmod(0o644)
    finally:
        _clear_cache()


def test_unreadable_dict_at_dictionary_share_raises_named_error(tmp_path, monkeypatch):
    """#228: unreadable dict at _dictionary_share → named error, not raw PermissionError."""
    if os.geteuid() == 0:
        pytest.skip("root can read mode-000 files")
    from worker.prep.ocr_cleanup import _dictionary_share

    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    dict_file = dictdir / "american-english-large"
    dict_file.write_text("the\nwar\npeace\n")
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    _clear_cache()
    try:
        dict_file.chmod(0o000)
        try:
            with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable"):
                _dictionary_share("almos", "eng")
        finally:
            dict_file.chmod(0o644)
    finally:
        _clear_cache()
