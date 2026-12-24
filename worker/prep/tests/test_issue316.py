"""Issue #316: unclassified pre-TOC frontmatter pages must never orphan.

Covers the four plan-of-record pieces:
1. generalized deterministic epigraph attribution matching,
2. optional LLM fallback classification + clean reading (fail-open),
3. guarded best-effort pre-TOC skip (reason="unclassified-frontmatter"),
4. fail-fast kept-page coverage check inside validate_script().
"""

from __future__ import annotations

import io
import logging
import re
import zipfile

import fitz
import pytest
from test_prep import _stub_prep_worker

from worker.prep.frontmatter import (
    classify_frontmatter,
    classify_frontmatter_fallback,
    frontmatter_fallback_prompts,
)
from worker.prep.narrator_script import build_narrator_script, validate_script
from worker.prep.page_ledger import build_page_ledger


def _pages(*specs):
    return [
        {"page": n, "text": text, "action": "kept", "reason": "body text"}
        for n, text in specs
    ]


def _spy_llm():
    """An LLM callback that fails the test when invoked."""

    def spy(system, user):
        raise AssertionError("LLM fallback must not run here")

    return spy


def _llm_result(result):
    def ask(system, user):
        ask.prompts.append((system, user))
        return result

    ask.prompts = []
    return ask


# ---------------------------------------------------------------------------
# 1. Deterministic epigraph attribution matching (no LLM)
# ---------------------------------------------------------------------------


def test_epigraph_attribution_ocr_noise_formats_classify_deterministically():
    # Real-world attribution shapes the old ^[A-Z][A-Z'\-]{2,19}$ pattern
    # rejected: leading/trailing OCR punctuation, dashes, periods, spaces,
    # multi-word names and spaced initials.
    pages = _pages(
        (1, "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"),
        (2, "\u201cA smooth sea never made a skilled mariner.\u201d\n\u2014THUCYDIDES."),
        (3, "\u201cThe only true wisdom is in knowing you know nothing.\u201d\n\u2014 HENRY TENNANT"),
        (4, "\u201cI have never let my schooling interfere with my education.\u201d\nW. SOMERSET MAUGHAM"),
        (5, "\u201cThe stakes of the game are set by the players themselves.\u201d\nH. A. L. FISHER"),
        (6, "\u201cWell begun is half done.\u201d\n\n\u201c J. R. R. TOLKIEN \u201d"),
    )
    fm = classify_frontmatter(pages)
    for page_num in (2, 3, 4, 5, 6):
        assert fm.get(page_num) == "frontmatter-epigraph", page_num
    # Deterministic: the fallback LLM path never fires for these pages.
    diag = classify_frontmatter_fallback(
        pages, fm, [{"number": 1, "title": "T", "section": "chapter-1",
                     "start_page": 7, "end_page": 7, "pages": [7]}],
        llm_fallback=_spy_llm(),
    )
    assert diag == {"llm_reclassified": {}, "skipped_unclassified": []}


def test_contents_page_with_quoted_titles_is_not_an_epigraph():
    # The multi-word attribution matcher widened what an ALL-CAPS line can
    # be; a contents page with quoted entry titles stays a TOC.
    pages = _pages(
        (1, "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"),
        (2, "CONTENTS\n\nI. \u201cThe Beginning\u201d ........ 3\nII. \u201cThe Middle\u201d ........ 40\nCHAPTERS"),
    )
    fm = classify_frontmatter(pages)
    assert fm.get(2) == "frontmatter-toc"


def test_lowercase_attribution_stays_unclassified_for_the_fallback():
    pages = _pages(
        (1, "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"),
        (2, "\u201cHistory is philosophy teaching by examples.\u201d\n\nFrom the writings of THUCYDIDES"),
    )
    fm = classify_frontmatter(pages)
    assert 2 not in fm


# ---------------------------------------------------------------------------
# 2. Optional LLM fallback classification + clean reading (fail-open)
# ---------------------------------------------------------------------------


def _pre_toc_book():
    """Title p1, unclassified leaf p2, contents p3, chapter p4."""
    pages = _pages(
        (1, "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"),
        (2, "\u201cHistory is philosophy teaching by examples.\u201d\n\nFrom the writings of THUCYDIDES"),
        (3, "CONTENTS\n\nCHAPTER 1\n28\nCHAPTER 2\n54\nCHAPTER 3\n90"),
        (4, "CHAPTER 1\n\nTHE OPENING\n\nThe body text runs long enough here to count as real chapter prose."),
    )
    fm = classify_frontmatter(pages)
    chapters = [
        {"number": 1, "title": "The Opening", "section": "chapter-1",
         "start_page": 4, "end_page": 4, "pages": [4]},
    ]
    return pages, fm, chapters


def test_fallback_llm_classifies_leaf_with_year_and_clean_reading():
    pages, fm, chapters = _pre_toc_book()
    llm = _llm_result({
        "label": "epigraph",
        "clean_text": "History is philosophy teaching by examples. THUCYDIDES",
    })
    diag = classify_frontmatter_fallback(pages, fm, chapters, llm_fallback=llm, year=1940)
    assert diag == {"llm_reclassified": {2: "frontmatter-epigraph"}, "skipped_unclassified": []}
    assert len(llm.prompts) == 1
    system, user = llm.prompts[0]
    assert "The book was published in 1940." in user
    assert "clean_text" in user
    assert fm[2] == "frontmatter-epigraph"
    # The spoken frontmatter section reads the LLM's clean text.
    assert pages[1]["text"] == "History is philosophy teaching by examples. THUCYDIDES"
    assert pages[1]["action"] == "kept"
    script = build_narrator_script(
        "j-316", "pdf", "book.pdf", "T", "A", "en", pages, chapters, fm_sections=fm,
    )
    narrated = " ".join(
        seg["text"] for ch in script["chapters"] for seg in ch["segments"]
    )
    assert "philosophy teaching by examples" in narrated


def test_fallback_prompt_omits_unknown_year():
    system, user = frontmatter_fallback_prompts("Some page text.", None)
    assert "published in" not in user
    system, user = frontmatter_fallback_prompts("Some page text.", "1940")
    assert "The book was published in 1940." in user


@pytest.mark.parametrize(
    "bad_result",
    [
        None,                       # transport returned nothing
        "not json at all",          # non-dict response
        {"label": "unknown", "clean_text": ""},
        {"label": "preface", "clean_text": "once upon a time"},
        {"label": "nonsense", "clean_text": "x"},
        {"label": 7, "clean_text": "x"},
    ],
)
def test_fallback_llm_failures_fail_open_to_guarded_skip(bad_result):
    pages, fm, chapters = _pre_toc_book()
    diag = classify_frontmatter_fallback(
        pages, fm, chapters, llm_fallback=_llm_result(bad_result)
    )
    assert diag["skipped_unclassified"] == [2]
    assert 2 not in fm
    assert pages[1]["action"] == "skipped"
    assert pages[1]["reason"] == "unclassified-frontmatter"


def test_fallback_llm_error_fails_open_to_guarded_skip():
    pages, fm, chapters = _pre_toc_book()

    def boom(system, user):
        raise TimeoutError("LLM timed out")

    diag = classify_frontmatter_fallback(pages, fm, chapters, llm_fallback=boom)
    assert diag["skipped_unclassified"] == [2]
    assert pages[1]["reason"] == "unclassified-frontmatter"


def test_fallback_without_llm_configured_skips_leaf():
    pages, fm, chapters = _pre_toc_book()
    diag = classify_frontmatter_fallback(pages, fm, chapters, llm_fallback=None)
    assert diag["skipped_unclassified"] == [2]
    assert pages[1]["action"] == "skipped"
    assert pages[1]["reason"] == "unclassified-frontmatter"


# ---------------------------------------------------------------------------
# 3. Guardrails: bounded zone, no prose runs, no body pages, no zero chapters
# ---------------------------------------------------------------------------


def test_fallback_never_touches_prose_run_before_a_toc():
    prose = "\n".join(
        f"Paragraph {i} of the preface runs long and reads like ordinary book prose here."
        for i in range(12)
    )
    pages = _pages(
        (1, "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH"),
        (2, prose),
        (3, prose),
        (4, "CONTENTS\n\nCHAPTER 1\n28\nCHAPTER 2\n54\nCHAPTER 3\n90"),
        (5, "CHAPTER 1\n\nTHE OPENING\n\nThe body text runs long enough here to count as real chapter prose."),
    )
    fm = classify_frontmatter(pages)
    chapters = [
        {"number": 1, "title": "The Opening", "section": "chapter-1",
         "start_page": 5, "end_page": 5, "pages": [5]},
    ]
    diag = classify_frontmatter_fallback(pages, fm, chapters, llm_fallback=_spy_llm())
    assert diag == {"llm_reclassified": {}, "skipped_unclassified": []}
    for page in (pages[1], pages[2]):
        assert page["action"] == "kept"
        assert page["reason"] == "body text"


def test_fallback_never_touches_a_page_covered_by_a_chapter():
    pages, fm, chapters = _pre_toc_book()
    # A chapter that absorbed the zone page (e.g. a misdetected early start).
    chapters = [
        {"number": 1, "title": "Early", "section": "chapter-1",
         "start_page": 2, "end_page": 2, "pages": [2]},
        {"number": 2, "title": "The Opening", "section": "chapter-2",
         "start_page": 4, "end_page": 4, "pages": [4]},
    ]
    diag = classify_frontmatter_fallback(pages, fm, chapters, llm_fallback=_spy_llm())
    assert diag == {"llm_reclassified": {}, "skipped_unclassified": []}
    assert pages[1]["action"] == "kept"


def test_fallback_never_runs_when_zero_chapters_detected():
    pages, fm, _chapters = _pre_toc_book()
    diag = classify_frontmatter_fallback(pages, fm, [], llm_fallback=_spy_llm())
    assert diag == {"llm_reclassified": {}, "skipped_unclassified": []}
    assert pages[1]["action"] == "kept"


def test_fallback_requires_title_page_and_toc_to_bound_the_zone():
    pages, fm, chapters = _pre_toc_book()
    # No title page classified: the zone cannot be established.
    fm_no_title = {k: v for k, v in fm.items() if k != 1}
    diag = classify_frontmatter_fallback(
        pages, fm_no_title, chapters, llm_fallback=_spy_llm()
    )
    assert diag == {"llm_reclassified": {}, "skipped_unclassified": []}
    assert pages[1]["action"] == "kept"


# ---------------------------------------------------------------------------
# 3b. Guardrail B: skipped pages surface in the ledger and manifest
# ---------------------------------------------------------------------------


def _process_pdf_job(tmp_path, pages_lines, job_id):
    out = tmp_path / "out"
    out.mkdir()
    doc = fitz.open()
    for lines in pages_lines:
        page = doc.new_page()
        y = 72
        for line in lines:
            page.insert_text((72, y), line, fontsize=11)
            y += 16
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(doc.tobytes())
    worker = _stub_prep_worker(tmp_path, out)
    return worker.process_job({
        "job_id": job_id,
        "input_format": "pdf",
        "input_url": f"file://{pdf}",
        "metadata": {"title": "A Real Title", "author": "A Real Author"},
    })


def _epub_body_text(package) -> str:
    with zipfile.ZipFile(io.BytesIO(package["epub"])) as zf:
        return " ".join(
            " ".join(re.sub(r"<[^>]+>", " ", zf.read(n).decode("utf-8")).split())
            for n in zf.namelist()
            if n.endswith(".xhtml") and "nav" not in n and "cover" not in n
        )


def test_unclassified_pre_toc_leaf_is_skipped_not_orphaned(tmp_path, caplog):
    caplog.set_level(logging.WARNING, logger="worker.prep")
    package = _process_pdf_job(
        tmp_path,
        [
            ["UNFINISHED VICTORY", "", "by", "", "ARTHUR BRYANT", "", "LONDON",
             "MACMILLAN & CO. LTD", "1940"],
            ["\u201cHistory is philosophy teaching by examples.\u201d", "",
             "From the writings of THUCYDIDES"],
            ["CONTENTS", "", "CHAPTER 1", "THE OPENING", "28", "CHAPTER 2",
             "THE GATHERING", "54"],
            ["CHAPTER 1", "", "THE OPENING", "",
             "The ship left harbor at dawn and the long voyage began in earnest that very morning.",
             "Every mile of open water taught the crew something new about patience and the sea."],
        ],
        "j-316-skip",
    )
    ledger = package["page_ledger"]
    entry = ledger["pages"][1]
    assert entry["action"] == "skipped"
    assert entry["reason"] == "unclassified-frontmatter"
    assert ledger["summary"]["skipped_breakdown"] == {"unclassified-frontmatter": 1}
    assert ledger["frontmatter_fallback"]["skipped_unclassified"] == [2]
    assert package["manifest"]["statistics"]["frontmatter_fallback"][
        "skipped_unclassified"
    ] == [2]
    assert "unclassified pre-TOC page(s) [2]" in caplog.text
    body = _epub_body_text(package)
    assert "From the writings" not in body


# ---------------------------------------------------------------------------
# 4. Fail fast on uncovered kept pages (before LLM analysis)
# ---------------------------------------------------------------------------


def test_validate_script_flags_uncovered_kept_page():
    pages = _pages(
        (1, "An orphan page no section covers and no chapter claims."),
        (2, "CHAPTER 1\n\nTHE OPENING\n\nThe body text of the chapter runs long enough to narrate."),
    )
    chapters = [
        {"number": 1, "title": "The Opening", "section": "chapter-1",
         "start_page": 2, "end_page": 2, "pages": [2]},
    ]
    script = build_narrator_script(
        "j-316", "pdf", "book.pdf", "T", "A", "en", pages, chapters
    )
    ledger = build_page_ledger("pdf", "book.pdf", pages, chapters)
    errors = validate_script(script, ledger)
    assert any(
        "kept page 1 is not referenced by any narrator-script segment or chapter range"
        in e
        for e in errors
    )


def test_validate_script_passes_when_every_kept_narrated_page_is_covered():
    pages = _pages(
        (1, "An orphan page no section covers and no chapter claims."),
        (2, "CHAPTER 1\n\nTHE OPENING\n\nThe body text of the chapter runs long enough to narrate."),
    )
    chapters = [
        {"number": 1, "title": "The Opening", "section": "chapter-1",
         "start_page": 2, "end_page": 2, "pages": [2]},
    ]
    script = build_narrator_script(
        "j-316", "pdf", "book.pdf", "T", "A", "en", pages, chapters
    )
    ledger = build_page_ledger("pdf", "book.pdf", pages, chapters)
    # Same shape as the guarded skip: the page is recorded, not narrated.
    ledger["pages"][0]["action"] = "skipped"
    ledger["pages"][0]["reason"] = "unclassified-frontmatter"
    ledger["pages"][0]["narrated"] = False
    assert validate_script(script, ledger) == []


def test_coverage_gap_fails_the_job_before_analysis(tmp_path, monkeypatch):
    from worker.prep import worker as worker_mod

    class AnalyzeGuard:
        def analyze(self, **kwargs):
            raise AssertionError("analyzer.analyze ran after a script coverage gap")

    out = tmp_path / "out"
    out.mkdir()
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text(
        (72, 72),
        "The body text of this lone page is long enough to narrate properly here.",
    )
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(doc.tobytes())

    def broken_script(*args, **kwargs):
        return {
            "chapters": [],
            "opening_credits": [],
            "closing_credits": [],
            "metadata": {"total_segments": 0, "total_chapters": 0},
        }

    monkeypatch.setattr(worker_mod, "build_narrator_script", broken_script)
    worker = _stub_prep_worker(tmp_path, out)
    worker.analyzer = AnalyzeGuard()
    with pytest.raises(ValueError, match="Script validation failed") as excinfo:
        worker.process_job({
            "job_id": "j-316-coverage",
            "input_format": "pdf",
            "input_url": f"file://{pdf}",
            "metadata": {"title": "A Real Title", "author": "A Real Author"},
        })
    assert "kept page 1 is not referenced" in str(excinfo.value)
