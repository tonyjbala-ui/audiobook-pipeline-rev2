"""Issue #328: scanned PDFs with embedded OCR layers get cleanup, not a
born-digital pass-through.

Covers the acceptance shape:
1. scanned embedded-OCR classification vs born-digital protection;
2. deterministic + LLM repair on a >=0.88 dict_share scanned fixture;
3. empty/broken LLM reply guardrail with failure reason in cleanup log;
4. born-digital text-layer pages are never rewritten.
"""

from __future__ import annotations

import io
import json
import zipfile

import fitz
import pytest
from PIL import Image
from test_prep import _stub_prep_worker

from worker.prep import dicts
from worker.prep import ocr_cleanup
from worker.prep import pdf_parser
from worker.prep.ocr_cleanup import (
    OcrQualitySettings,
    is_ocr_eligible_page,
    repair_fragment_completions,
    repair_joined_words,
    verify_cleanup,
)

RAW_SCANNED_TEXT = (
    "Chapter One\n"
    "The quick brown fox didso with a quiet smile while thcy watched the peac.\n"
    "A second line has teh alpahbet and clean words for the page today.\n"
    "Some clean prose continues for the rest of the page without damage here.\n"
    "tha{ $ho broken garbage tokens appear in this local run.\n"
    "He did so and peace remained throughout the valley after the long winter ended.\n"
)

CLEAN_WORDS = """
chapter one the quick brown fox did so with a quiet smile while they watched
peace a second line has alphabet and clean words for the page today some prose
continues the rest of without damage here that no broken garbage tokens appear
in this local run he remained throughout valley after long winter ended
the quick brown fox ran across the quiet valley while the clean words remained
for today and the page prose continues here without damage watched smile
""".split()


def _write_fixture_dict(tmp_path, monkeypatch):
    dictdir = tmp_path / "dicts"
    dictdir.mkdir()
    (dictdir / "american-english-large").write_text(
        "\n".join(sorted(set(w.lower() for w in CLEAN_WORDS))) + "\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(dictdir))
    dicts._words.cache_clear()


@pytest.fixture(autouse=True)
def _fixture_dictionary(tmp_path, monkeypatch):
    _write_fixture_dict(tmp_path, monkeypatch)
    yield
    dicts._words.cache_clear()


def _pdf_with_text(text: str, *, full_page_image: bool) -> bytes:
    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    if full_page_image:
        img = Image.new("RGB", (400, 520), (255, 255, 255))
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        page.insert_image(page.rect, stream=buf.getvalue())
    page.insert_textbox(fitz.Rect(40, 40, 560, 740), text, fontsize=10)
    doc.set_metadata({"title": "Scanned Title", "author": "Scanned Author"})
    data = doc.tobytes()
    doc.close()
    return data


def _extract_llm_page_text(user: str) -> str:
    marker = "OCR text:\n---\n"
    start = user.index(marker) + len(marker)
    end = user.index("\n---\n\nCleaned text:", start)
    return user[start:end]


_REPAIRS = {
    "thcy": "they",
    "teh": "the",
    "alpahbet": "alphabet",
    "tha": "that",
    "ho": "no",
}


def _site_ids_from_prompt(user):
    """[site_id] ... word='token' lines from the site-batched prompt (#339)."""
    import re

    out = []
    for line in user.splitlines():
        match = re.match(r"\[([^\]]+)\].*word='([^']*)'", line)
        if match:
            out.append((match.group(1), match.group(2).lower()))
    return out


class _RepairingLLM:
    def __init__(self):
        self.calls = 0

    def chat_text(self, *, system, user, temperature, max_tokens):
        self.calls += 1
        assert "word_site_flags" in user or "scanned" in user.lower()
        raw = _extract_llm_page_text(user)
        return (
            raw.replace("thcy", "they")
            .replace("teh", "the")
            .replace("alpahbet", "alphabet")
            .replace("tha{", "that")
            .replace("$ho", "no")
        )

    def chat_json(self, *, system, user, temperature, max_tokens=None):
        self.calls += 1
        proposals = [
            {"site_id": sid, "after": _REPAIRS[word]}
            for sid, word in _site_ids_from_prompt(user)
            if word in _REPAIRS
        ]
        return {"proposals": proposals}


class _EmptyReplyLLM:
    def __init__(self):
        self.calls = 0

    def chat_text(self, *, system, user, temperature, max_tokens):
        self.calls += 1
        return ""

    def chat_json(self, *, system, user, temperature, max_tokens=None):
        self.calls += 1
        return {"proposals": []}


class _ExplodingLLM:
    def __init__(self):
        self.calls = 0

    def chat_text(self, *, system, user, temperature, max_tokens):
        self.calls += 1
        raise RuntimeError("endpoint returned no content")

    def chat_json(self, *, system, user, temperature, max_tokens=None):
        self.calls += 1
        raise RuntimeError("endpoint returned no content")


def _run_prep(tmp_path, pdf_bytes: bytes, llm, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(pdf_bytes)
    worker = _stub_prep_worker(tmp_path, out)
    worker.analyzer.client = llm
    # The embedded OCR layer is degraded enough to trigger a re-OCR attempt;
    # a scanner re-OCR that returns nothing leaves the embedded layer in place,
    # which is the archive-scan case this issue is about.
    empty_ocr = {"text": "", "confidence": 0.0, "words": 0, "low_conf_words": 0, "geom": None}
    monkeypatch.setattr("worker.prep.ocr.ocr_page", lambda *a, **k: empty_ocr)
    package = worker.process_job({
        "job_id": "j-328",
        "input_format": "pdf",
        "input_url": f"file://{pdf}",
        "metadata": {"title": "Scanned Title", "author": "Scanned Author"},
    })
    cleanup_log = json.loads((out / "cleanup-log.json").read_text())
    fidelity = json.loads((out / "fidelity-report.json").read_text())
    return out, package, cleanup_log, fidelity


# ---------------------------------------------------------------------------
# 1. Classification
# ---------------------------------------------------------------------------


def test_scanned_page_with_full_page_raster_and_embedded_text_is_embedded_ocr():
    pdf_bytes = _pdf_with_text(RAW_SCANNED_TEXT, full_page_image=True)
    parsed = pdf_parser.parse_pdf(pdf_bytes, use_ocr=False)
    page = parsed["pages"][0]
    assert page["embedded_ocr"] is True
    assert page["source"] == "embedded-ocr"
    assert page["scan_image_coverage"] >= 0.6

    doc = fitz.open(stream=pdf_bytes, filetype="pdf")
    try:
        raw_page = doc[0]
        assert pdf_parser.is_scanned_embedded_ocr_page(raw_page, raw_page.get_text("text"))
        assert pdf_parser.page_has_full_page_scan_image(raw_page)
    finally:
        doc.close()


def test_born_digital_text_pdf_is_not_scanned_embedded_ocr():
    pdf_bytes = _pdf_with_text(RAW_SCANNED_TEXT, full_page_image=False)
    parsed = pdf_parser.parse_pdf(pdf_bytes, use_ocr=False)
    page = parsed["pages"][0]
    assert page["embedded_ocr"] is False
    assert page["source"] == "text-layer"
    assert page["scan_image_coverage"] == 0.0


def test_garbled_detector_catches_localized_and_alphabetic_damage_at_high_dict_share():
    raw_share = dicts.share(RAW_SCANNED_TEXT, "eng")
    assert raw_share >= 0.88, raw_share
    assert pdf_parser.is_garbled_embedded_text(RAW_SCANNED_TEXT, "eng") is True

    localized = (
        "The quick brown fox ran across the quiet valley while the clean words "
        "remained for today. tha{ $ho the quick brown fox ran across the quiet "
        "valley while the clean words remained for today."
    )
    assert dicts.share(localized, "eng") >= 0.88
    assert pdf_parser.is_garbled_embedded_text(localized, "eng") is True

    clean = (
        "The quick brown fox ran across the quiet valley while the clean words "
        "remained for today and the quick brown fox watched the page."
    )
    assert pdf_parser.is_garbled_embedded_text(clean, "eng") is False


# ---------------------------------------------------------------------------
# 2. Repair execution on scanned fixture
# ---------------------------------------------------------------------------


def test_scanned_embedded_ocr_runs_deterministic_and_llm_repair(tmp_path, monkeypatch):
    """A site-batched repair the raster cannot prove is reverted, not shipped (#340).

    This fixture renders the garbled text as its own page image, so a second
    reading can never confirm the model's proposal. Unconfirmed repairs are
    reverted to the original OCR text.
    """
    import pytesseract

    pdf_bytes = _pdf_with_text(RAW_SCANNED_TEXT, full_page_image=True)
    llm = _RepairingLLM()
    # Make the raster adjudication unreadable so the model's repairs cannot be
    # confirmed against print; every repair must be reverted.
    monkeypatch.setattr(pytesseract, "image_to_string", lambda *a, **k: "")
    _out, package, cleanup_log, _fidelity = _run_prep(tmp_path, pdf_bytes, llm, monkeypatch)

    assert llm.calls >= 1
    reverted = [entry for rec in cleanup_log for entry in rec.get("reverted", [])]
    assert any(entry.get("class") == "adjudication_reverted" for entry in reverted)
    with zipfile.ZipFile(io.BytesIO(package["epub"])) as zf:
        body = " ".join(
            zf.read(n).decode("utf-8") for n in zf.namelist() if n.endswith(".xhtml")
        )
    assert "thcy" in body and "alpahbet" in body


# ---------------------------------------------------------------------------
# 3. Empty/broken LLM reply guardrail
# ---------------------------------------------------------------------------


def test_verify_cleanup_empty_reply_preserves_original_and_records_failure():
    settings = OcrQualitySettings()
    original = "He said 1x other things."
    text, record = verify_cleanup(22, original, "", settings)
    assert text == original
    assert record["kept"] == []
    assert "empty" in record["failure_reason"].lower()


@pytest.mark.parametrize("llm_kind", ["empty", "exploding"])
def test_scanned_prep_records_llm_failure_reason_and_preserves_text(tmp_path, monkeypatch, llm_kind):
    pdf_bytes = _pdf_with_text(RAW_SCANNED_TEXT, full_page_image=True)
    llm = _EmptyReplyLLM() if llm_kind == "empty" else _ExplodingLLM()
    _out, package, cleanup_log, _fidelity = _run_prep(tmp_path, pdf_bytes, llm, monkeypatch)

    assert llm.calls >= 1
    failures = [rec for rec in cleanup_log if rec.get("failure_reason")]
    assert failures, cleanup_log
    reason = failures[0]["failure_reason"].lower()
    if llm_kind == "empty":
        assert "empty" in reason
    else:
        assert "llm_error" in reason or "no content" in reason
    assert failures[0]["kept"] == []

    with zipfile.ZipFile(io.BytesIO(package["epub"])) as zf:
        body = " ".join(
            zf.read(n).decode("utf-8") for n in zf.namelist() if n.endswith(".xhtml")
        )
    # LLM edits were not accepted: damaged tokens remain rather than shipping
    # empty/truncated output.
    assert "thcy" in body and "alpahbet" in body


def test_cleanup_page_with_llm_empty_reply_returns_original():
    import asyncio

    original = "A page of original OCR text with enough characters to validate."
    settings = OcrQualitySettings()
    quality = {"reasons": ["low_dict_share (0.80 < 0.90)"], "confidence": 90.0, "dict_share": 0.80}
    failure = {}
    result = asyncio.run(
        ocr_cleanup.cleanup_page_with_llm(
            _EmptyReplyLLM(), 7, original, quality, settings, failure_record=failure
        )
    )
    assert result == original
    assert "empty" in failure["reason"].lower()


# ---------------------------------------------------------------------------
# 4. Born-digital safety
# ---------------------------------------------------------------------------


def test_born_digital_page_is_not_ocr_eligible_and_never_rewritten(tmp_path, monkeypatch):
    text = (
        "The almos quick brown fox didso across the quiet valley.\n"
        "He almost did so and the clean words remained for today.\n"
    )
    pdf_bytes = _pdf_with_text(text, full_page_image=False)
    parsed = pdf_parser.parse_pdf(pdf_bytes, use_ocr=False)
    page = parsed["pages"][0]
    assert page["source"] == "text-layer"
    assert not is_ocr_eligible_page(page)

    # Deterministic repairs refuse born-digital text-layer pages even though
    # the words are non-dictionary and repaired forms are witnessed.
    fragment = repair_fragment_completions([dict(page)], "eng")
    joined = repair_joined_words([dict(page)], "eng")
    assert fragment == [] and joined == []
    assert "almos" in page["text"] and "didso" in page["text"]

    class SpyLLM:
        def chat_text(self, **kwargs):
            raise AssertionError("born-digital text must not go to LLM OCR repair")

    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(pdf_bytes)
    worker = _stub_prep_worker(tmp_path, out)
    worker.analyzer.client = SpyLLM()
    package = worker.process_job({
        "job_id": "j-328-born",
        "input_format": "pdf",
        "input_url": f"file://{pdf}",
        "metadata": {"title": "Born Digital", "author": "A Writer"},
    })
    assert package["fidelity"]["changes_kept"] == 0
    with zipfile.ZipFile(io.BytesIO(package["epub"])) as zf:
        body = " ".join(
            zf.read(n).decode("utf-8") for n in zf.namelist() if n.endswith(".xhtml")
        )
    assert "almos" in body and "didso" in body
