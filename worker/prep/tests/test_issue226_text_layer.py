"""Issue #226: text-layer pages get the deterministic checks, dictionary
failures are named, and the audit artifacts record each page's word-site
decision and why the LLM repair path was or was not called.

No word list is defined here; the checks use the real dictionaries.
"""

from __future__ import annotations

import io
import json
import zipfile

import pytest
from test_prep import _stub_prep_worker

PAGE_10 = [
    "Or, consider how simple is it to wrap tomatoes in paper to extend their pre-",
    "^",
    "viii J ?",
    "cious season where frosts come early and the days grow short.",
]


def _pdf(lines_per_page: list[list[str]]) -> bytes:
    import fitz

    doc = fitz.open()
    for lines in lines_per_page:
        page = doc.new_page()
        y = 72
        for line in lines:
            page.insert_text((72, y), line)
            y += 18
    data = doc.tobytes()
    doc.close()
    return data


def test_mid_page_mangled_footer_is_removed_and_split_word_is_joined():
    from worker.prep.cleanup import normalize_pages

    normalized, notes = normalize_pages([{"page": 10, "text": "\n".join(PAGE_10)}])
    text = normalized[0]["text"]
    assert "precious season" in text
    assert "viii" not in text and "^" not in text and "J ?" not in text
    assert any(n[0] == "page-number-removed" and "mid-page" in n[2] for n in notes)


def test_bare_roman_numeral_mid_page_is_kept():
    from worker.prep.pageparts import interior_footer_roman_zones

    lines = ["as the table shows in section-", "vii", "and the text continues here."]
    assert interior_footer_roman_zones(lines) == []


def test_residual_footer_debris_is_detected():
    from worker.prep.worker import residual_footer_debris

    bad = [{"page": 10, "text": "extend their pre- ^ viii J ? to the First Edition cious season"}]
    assert residual_footer_debris(bad)
    good = [{"page": 10, "text": "extend their precious season. Civil war and xiv men."}]
    assert residual_footer_debris(good) == []


def _run(tmp_path, pdf_bytes, job_id, language=None):
    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(pdf_bytes)
    worker = _stub_prep_worker(tmp_path, out)
    package = worker.process_job({
        "job_id": job_id,
        "input_format": "pdf",
        "input_url": f"file://{pdf}",
        "metadata": {"title": "A Real Title", "author": "A Real Author",
                     **({"language": language} if language else {})},
    })
    return out, package


def test_process_job_never_ships_the_joined_footer(tmp_path):
    _, package = _run(tmp_path, _pdf([["Chapter One", "", *PAGE_10]]), "j-226-footer")
    with zipfile.ZipFile(io.BytesIO(package["epub"])) as zf:
        body = " ".join(zf.read(n).decode("utf-8") for n in zf.namelist() if n.endswith(".xhtml"))
    assert "viii J" not in body and "previii" not in body
    assert "precious season" in body


def test_process_job_records_word_site_and_llm_decision_per_text_layer_page(tmp_path):
    out, _package = _run(tmp_path, _pdf([["Chapter One", "", *PAGE_10]]), "j-226-audit")
    log = json.loads((out / "cleanup-log.json").read_text())
    decisions = [d for rec in log for d in rec["decisions"]]
    checks = [d for d in decisions if d["action"] == "word-site-check"]
    skips = [d for d in decisions if d["action"] == "llm-repair-skipped"]
    assert checks, log
    assert "text-layer" in checks[0]["detail"]
    assert skips and "text layer" in skips[0]["detail"]
    fidelity = json.loads((out / "fidelity-report.json").read_text())
    assert fidelity["pages_decision_recorded"] >= 1


def test_process_job_fails_with_named_error_when_dictionary_missing(tmp_path, monkeypatch):
    from worker.prep import dicts
    from worker.prep.cleanup import DictionaryUnavailableError

    empty = tmp_path / "no-dicts"
    empty.mkdir()
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(empty))
    dicts._words.cache_clear()
    try:
        with pytest.raises(DictionaryUnavailableError, match="dictionary unavailable"):
            _run(tmp_path, _pdf([["Chapter One", "", "Plain body text long enough to narrate."]]), "j-226-nodict")
    finally:
        dicts._words.cache_clear()
    assert not (tmp_path / "out" / "manifest.json").exists()


def test_residual_footer_gate_catches_joined_previii_and_spares_prose():
    from worker.prep.worker import residual_footer_debris

    joined = [{"page": 10, "text": "extend their previii J ? to the First Edition cious season"}]
    assert residual_footer_debris(joined)
    for prose in ("Is that a Type II b?", "Is it Class III a?", "Is he ill I?", "Louis XIV ? No."):
        assert residual_footer_debris([{"page": 1, "text": prose}]) == [], prose


def test_process_job_accepts_iso_639_1_language_code(tmp_path):
    _out, package = _run(
        tmp_path,
        _pdf([["Chapter One", "", "Plain body text that is long enough to narrate properly."]]),
        "j-226-lang-en",
        language="en",
    )
    assert package["epub"]
