"""Frontmatter and backmatter detection for page ledger.

Uses position + content + density heuristics to classify pages as:
- frontmatter-title: book title, author
- frontmatter-copyright: legal/copyright information
- frontmatter-toc: table of contents
- frontmatter-dedication: dedication page
- frontmatter-epigraph: a quote with an ALL-CAPS attribution
- backmatter-index: index pages
- backmatter-bibliography: references/bibliography
- backmatter-glossary: glossary
- backmatter-acknowledgments: acknowledgments
- backmatter-about-author: about the author
- backmatter-publisher-ad: advertising content
- backmatter-colophon: production information

Preface/foreword/introduction pages are NOT labeled here: structure.py's
unnumbered-section detection owns them (a section spans the whole
preface, not just its heading page).

Keyword tables shared with other files live in page_types.py (issue #42);
the heuristics below (thresholds, position guards) are this module's
own logic.

Pages not matching any of these are left as "unassigned" for the
structure detector to handle (chapters, etc.).
"""

from __future__ import annotations

import re
from typing import Any, Callable

from worker.prep.page_types import (
    BACKMATTER_LABEL_RES as BACKMATTER_RE,
    SPOKEN_FRONTMATTER_SECTIONS,
    is_scan_junk_page,
)


# Keywords that indicate a copyright PAGE (deliberately broader than
# page_types.COPYRIGHT_KEYWORDS_RE, which only tags a page reason):
# includes 'printed in' and publisher lines found on legal pages.
COPYRIGHT_RE = re.compile(
    r"copyright|all rights reserved|isbn|printed in|published\s+by\s+\w|publisher's?",
    re.IGNORECASE,
)

# Keywords that indicate a table of contents
TOC_HEADING_RE = re.compile(
    r"^\s*(table\s+of\s+)?contents?\s*$",
    re.IGNORECASE,
)

# Dot leaders typical of TOC entries: "Title ............ 14"
TOC_DOT_LEADERS_RE = re.compile(r"\.{3,}|\u2026{2,}")

# Keywords that indicate a dedication
DEDICATION_RE = re.compile(
    r"^\s*(dedication\b|for\s+\w+|to\s+\w+|dedicated\s+to|in\s+memory\s+of|in\s+honor\s+of)",
    re.IGNORECASE,
)

# Maximum number of lines on a title page (title + author + maybe publisher)
TITLE_PAGE_MAX_LINES = 8

# Maximum character count on a title page
TITLE_PAGE_MAX_CHARS = 300

# Maximum number of lines on a dedication page
DEDICATION_MAX_LINES = 6

# Frontmatter is expected in the first N pages
FRONTMATTER_MAX_PAGE = 15

# Backmatter is expected in the last N pages
BACKMATTER_MAX_PAGE_FROM_END = 30


def _line_stats(text: str) -> dict:
    """Compute basic statistics about a page's text."""
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    non_empty_lines = len(lines)
    total_chars = sum(len(l) for l in lines)
    max_line_len = max((len(l) for l in lines), default=0)
    avg_line_len = total_chars / non_empty_lines if non_empty_lines else 0
    # Centering heuristic: lines that are much shorter than the max are likely centered
    centered_lines = sum(1 for l in lines if len(l) < max_line_len * 0.7) if lines else 0
    centering_ratio = centered_lines / non_empty_lines if non_empty_lines else 0

    return {
        "non_empty_lines": non_empty_lines,
        "total_chars": total_chars,
        "max_line_len": max_line_len,
        "avg_line_len": avg_line_len,
        "centering_ratio": centering_ratio,
        "lines": lines,
    }


def _has_page_number(text: str, ignore_years: bool = False) -> bool:
    """Check if a page has a visible page number (in header or footer)."""
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    if not lines:
        return False
    # Check first and last lines for standalone numbers
    for line in [lines[0], lines[-1]]:
        if re.fullmatch(r"\d{1,4}", line):
            # A 4-digit number in 1800-2100 on a title page is a publication
            # year ("1940"), not a page number.
            if ignore_years and re.fullmatch(r"(1[89]\d{2}|20\d{2}|2100)", line):
                continue
            return True
        # Roman numerals (common in frontmatter)
        if re.fullmatch(r"[ivxlcdm]+", line, re.IGNORECASE):
            return True
    return False


def _is_title_page(page_num: int, text: str, stats: dict, max_page: int = 2) -> bool:
    """Check if a page looks like a title page."""
    # Title pages are almost always page 1 (or 2 if page 1 is blank/half-title;
    # shifted when leading scan-junk pages were skipped ahead of it)
    if page_num > max_page:
        return False
    if stats["non_empty_lines"] == 0 or stats["non_empty_lines"] > TITLE_PAGE_MAX_LINES:
        return False
    if stats["total_chars"] > TITLE_PAGE_MAX_CHARS:
        return False
    # Title pages are usually centered and don't have page numbers
    # (a publication year like "1940" on the last line is not a page number)
    if _has_page_number(text, ignore_years=True):
        return False
    # Title pages don't contain backmatter keywords
    for pattern in BACKMATTER_RE.values():
        if _match_section_heading(text, pattern):
            return False
    # Title pages typically have short, centered lines
    return stats["centering_ratio"] > 0.3


# A contents-entry line: 'CHAPTER 4', 'IV.', a lone page number, or
# 'Some Title' followed by a lone number line ('FAMINE OVER EUROPE' / '28').
TOC_ENTRY_RE = re.compile(r"^\s*(CHAPTER\s+[A-Z0-9]+|[IVXLC]+\.)\s*$", re.IGNORECASE)
TOC_NUMBER_RE = re.compile(r"^\s*[0-9OIl]{1,4}\s*$")


def _toc_entry_lines(lines: list[str]) -> int:
    """Count lines that look like contents entries."""
    count = 0
    for i, ln in enumerate(lines):
        if TOC_ENTRY_RE.fullmatch(ln):
            count += 1
        elif TOC_NUMBER_RE.fullmatch(ln) and i > 0 and lines[i - 1].strip():
            count += 1          # a lone page number under its entry title
    return count


def _is_copyright_page(page_num: int, text: str) -> bool:
    """Check if a page looks like a copyright page."""
    if page_num > 6:
        return False
    return bool(COPYRIGHT_RE.search(text))


def _is_toc_page(page_num: int, text: str, stats: dict) -> bool:
    """Check if a page looks like a table of contents."""
    if page_num > FRONTMATTER_MAX_PAGE:
        return False
    lines = stats["lines"]
    # Must have a "contents" heading
    has_heading = any(TOC_HEADING_RE.match(l) for l in lines[:3])
    if not has_heading:
        return False
    # Either classic dot leaders ('Title ............ 14') or a column of
    # entry lines ('CHAPTER 4' / 'FAMINE OVER EUROPE' / '28' — Unfinished
    # Victory's contents have no dot leaders at all).
    if any(TOC_DOT_LEADERS_RE.search(l) for l in lines):
        return True
    return _toc_entry_lines(lines) >= 3


def _is_dedication_page(page_num: int, text: str, stats: dict) -> bool:
    """Check if a page looks like a dedication."""
    if page_num > 5:
        return False
    if stats["non_empty_lines"] == 0 or stats["non_empty_lines"] > DEDICATION_MAX_LINES:
        return False
    if stats["total_chars"] > 200:
        return False
    # Check for dedication keywords or very short centered text
    if DEDICATION_RE.search(text):
        return True
    # Short, centered page in the first few pages is likely a dedication
    if stats["centering_ratio"] > 0.5 and stats["non_empty_lines"] <= 3:
        return True
    return False


EPIGRAPH_MAX_CHARS = 900
EPIGRAPH_MAX_LINES = 18
EPIGRAPH_PAGE_RE = re.compile(r"[\u201c\u201d\"]")
# Attribution core after OCR-noise stripping (#316): ALL-CAPS words and
# initial groups — 'THUCYDIDES', 'HENRY TENNANT', 'H. A. L. FISHER',
# 'J.R.R.TOLKIEN'. Leading/trailing OCR punctuation, quotes, dashes and
# periods are stripped first (_EPIGRAPH_ATTRIBUTION_NOISE_RE), so real
# attributions the old clean-single-word pattern rejected ('“THUCYDIDES.',
# '— HENRY TENNANT', 'W. SOMERSET MAUGHAM') classify deterministically.
EPIGRAPH_ATTRIBUTION_RE = re.compile(
    r"^[A-Z][A-Z'\-]*\.?(?:\.[A-Z][A-Z'\-]*)*(?:\s+[A-Z][A-Z'\-]*\.?(?:\.[A-Z][A-Z'\-]*)*)*$"
)
_EPIGRAPH_ATTRIBUTION_NOISE_RE = re.compile(
    r"^[\s\u201c\u201d\u2018\u2019\"'\u2010-\u2015.,;:!?\-]+"
    r"|[\s\u201c\u201d\u2018\u2019\"'\u2010-\u2015.,;:!?\-]+$"
)


def _is_epigraph_attribution(line: str) -> bool:
    """True for an ALL-CAPS attribution line once OCR noise is stripped (#316)."""
    stripped = _EPIGRAPH_ATTRIBUTION_NOISE_RE.sub("", line.strip())
    if not EPIGRAPH_ATTRIBUTION_RE.match(stripped):
        return False
    letters = sum(1 for c in stripped if c.isalpha())
    return 3 <= letters <= 40


def _is_epigraph_page(page_num: int, text: str, stats: dict) -> bool:
    """Check if a page looks like an epigraph (a quote with an ALL-CAPS attribution).

    Catches the 'History is philosophy learned from examples.' THUCYDIDES
    page between the dedication and the contents."""
    if page_num < 2 or page_num > 6:
        return False
    if stats["total_chars"] > EPIGRAPH_MAX_CHARS or stats["non_empty_lines"] > EPIGRAPH_MAX_LINES:
        return False
    if not EPIGRAPH_PAGE_RE.search(text):
        return False
    # A contents page with quoted entry titles carries ALL-CAPS heading and
    # entry lines; it is a TOC, not an epigraph (#316: the multi-word
    # attribution matcher widened what an 'attribution line' can be).
    if any(TOC_HEADING_RE.match(l) for l in stats["lines"][:3]):
        return False
    return any(_is_epigraph_attribution(l) for l in stats["lines"])


def _match_section_heading(text: str, pattern: re.Pattern) -> bool:
    """Check if any line in the text matches a section heading pattern."""
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    return any(pattern.match(l) for l in lines[:5])


def _is_backmatter_page(page_num: int, total_pages: int, text: str) -> str | None:
    """Check if a page is backmatter. Returns the section label or None."""
    # Backmatter is expected in the last N pages
    if page_num < total_pages - BACKMATTER_MAX_PAGE_FROM_END:
        return None
    for label, pattern in BACKMATTER_RE.items():
        if _match_section_heading(text, pattern):
            return label
    return None


def classify_frontmatter(pages: list[dict]) -> dict[int, str]:
    """Classify pages as frontmatter/backmatter sections.

    Args:
        pages: List of page dicts with 'page' (1-based number) and 'text' keys.

    Returns:
        Dict mapping page number (1-based) to section label.
        Pages not classified as frontmatter/backmatter are not in the dict.
    """
    total_pages = len(pages)
    result: dict[int, str] = {}
    frontmatter_done = False
    leading_scan_junk = 0

    for page in pages:
        page_num = page["page"]
        text = page["text"]
        stats = _line_stats(text)

        # Skip if no text
        if stats["non_empty_lines"] == 0:
            continue
        # Preserve already-skipped pages (blank / illustration only / prior scan-junk)
        if page.get("action") == "skipped":
            if page.get("reason") == "scan-junk" and not result and not frontmatter_done:
                leading_scan_junk += 1
            continue

        # Scan/utility junk first (before copyright/title heuristics) so a
        # centered library or digitization stamp can never steal the
        # frontmatter-title slot, and a corner stamp is skipped instead of
        # narrated as body prose (issue #61). Mutating action/reason in
        # place propagates to both page_ledger and narrator_script. Runs
        # independently of frontmatter_done: is_scan_junk_page is itself
        # gated to the first SCAN_JUNK_MAX_PAGE pages.
        if is_scan_junk_page(text, page_num):
            page["action"] = "skipped"
            page["reason"] = "scan-junk"
            if not result and not frontmatter_done:
                leading_scan_junk += 1
            continue

        # Frontmatter detection (only in the first N pages)
        if not frontmatter_done and page_num <= FRONTMATTER_MAX_PAGE:
            # Copyright first (more specific than title page)
            if _is_copyright_page(page_num, text):
                result[page_num] = "frontmatter-copyright"
                continue
            # Only one title page: p2 is often a dedication ('IN MEMORY OF
            # HENRY TENNANT') that also looks short and centered.
            if "frontmatter-title" not in result.values() and _is_title_page(
                page_num, text, stats, max_page=2 + leading_scan_junk
            ):
                result[page_num] = "frontmatter-title"
                continue
            if _is_dedication_page(page_num, text, stats):
                result[page_num] = "frontmatter-dedication"
                continue
            if _is_epigraph_page(page_num, text, stats):
                result[page_num] = "frontmatter-epigraph"
                continue

            # Once we hit a page that's clearly body text (long, dense),
            # stop looking for frontmatter. Preface/foreword/introduction
            # pages are NOT classified here: structure.py's unnumbered-section
            # detection owns them (it produces a section spanning the whole
            # preface, not just the heading page).
            if stats["total_chars"] > 500 and stats["non_empty_lines"] > 10:
                frontmatter_done = True

        # Contents pages are position-bound and a strong signal on their own;
        # check them even after the done-flag tripped (a long epigraph page
        # must not hide the CONTENTS page that follows it).
        if page_num <= FRONTMATTER_MAX_PAGE and _is_toc_page(page_num, text, stats):
            result[page_num] = "frontmatter-toc"
            continue

        # Backmatter detection (only in the last N pages)
        backmatter = _is_backmatter_page(page_num, total_pages, text)
        if backmatter:
            result[page_num] = backmatter

    return result


def get_frontmatter_reason(section: str) -> str:
    """Get a human-readable reason for a frontmatter/backmatter section."""
    # Preface/foreword/introduction are not page labels anymore
    # (structure.py's unnumbered sections own them), so they have no
    # entries here.
    reasons = {
        "frontmatter-title": "title page",
        "frontmatter-copyright": "copyright",
        "frontmatter-toc": "table of contents",
        "frontmatter-dedication": "dedication",
        "frontmatter-epigraph": "epigraph",
        "backmatter-index": "index",
        "backmatter-bibliography": "bibliography",
        "backmatter-glossary": "glossary",
        "backmatter-acknowledgments": "acknowledgments",
        "backmatter-about-author": "about the author",
        "backmatter-colophon": "colophon",
        "backmatter-publisher-ad": "publisher ad",
    }
    return reasons.get(section, "frontmatter")


# ---------------------------------------------------------------------------
# Last-resort classification for unclassified pre-TOC leaves (#316)
# ---------------------------------------------------------------------------

# Closed label set the LLM fallback may return. The first five map onto
# existing frontmatter section labels ("half-title" shares the title
# section — both are non-spoken title leaves). "preface" and "unknown"
# are not frontmatter sections: a page with that label falls through to
# the guarded skip (preface prose is owned by structure.py's unnumbered
# sections, and only short leaves between the title page and the
# contents ever reach this fallback).
_LLM_SECTION_LABELS = {
    "copyright": "frontmatter-copyright",
    "dedication": "frontmatter-dedication",
    "epigraph": "frontmatter-epigraph",
    "half-title": "frontmatter-title",
    "toc": "frontmatter-toc",
}
LLM_FRONTMATTER_LABELS = frozenset(_LLM_SECTION_LABELS) | {"preface", "unknown"}


def frontmatter_fallback_prompts(page_text: str, year=None) -> tuple[str, str]:
    """System + user prompts for one pre-TOC LLM classification (#316).

    The page is presented as front matter of a {year} book; the year
    clause is omitted cleanly when the metadata carries no year.
    """
    year_clause = f" The book was published in {year}." if year else ""
    labels = ", ".join(sorted(LLM_FRONTMATTER_LABELS))
    system = (
        "You classify one scanned book's front-matter page and reply with "
        "strict JSON only. Choose the most specific label; when the page "
        'fits none, choose "unknown".'
    )
    user = (
        "One front-matter page of a book scanned from print follows."
        f"{year_clause}\n"
        "It sits between the title page and the table of contents, is a "
        "short leaf, and the deterministic rules could not classify it. "
        "The text is OCR output and may carry noise.\n"
        "Reply with strict JSON with exactly two keys:\n"
        f'- "label": one of {labels}\n'
        '- "clean_text": a clean reading of the page with OCR noise '
        'repaired; empty string when "label" is "unknown"\n\n'
        f"PAGE TEXT:\n{page_text}"
    )
    return system, user


def _covered_by_chapter(chapters: list[dict], page_num: int) -> bool:
    return any(ch["start_page"] <= page_num <= ch["end_page"] for ch in chapters)


def _llm_classify_page(page: dict, llm_fallback, year) -> str | None:
    """One LLM attempt for one zone page. Returns the mapped section
    label, or None (fail-open: no callback, call error or timeout,
    non-dict response, unknown label, or "preface"/"unknown")."""
    if llm_fallback is None:
        return None
    system, user = frontmatter_fallback_prompts(page.get("text") or "", year)
    try:
        response = llm_fallback(system, user)
    except Exception:
        return None
    if not isinstance(response, dict):
        return None
    label = response.get("label")
    section = _LLM_SECTION_LABELS.get(label) if isinstance(label, str) else None
    if section is None:
        return None
    if section in SPOKEN_FRONTMATTER_SECTIONS:
        # Spoken sections (dedication, epigraph) are narrated from this
        # page: use the LLM's clean reading when it gave one.
        clean = response.get("clean_text")
        if isinstance(clean, str) and clean.strip():
            page["text"] = clean.strip()
    return section


def classify_frontmatter_fallback(
    pages: list[dict],
    fm_sections: dict[int, str],
    chapters: list[dict],
    llm_fallback: Callable[[str, str], Any] | None = None,
    year=None,
) -> dict:
    """Last-resort handling for pages the deterministic rules missed (#316).

    Zone (Guardrail A): short, non-prose leaves strictly between the
    title page and the first contents page — never multi-page prose
    runs (structure.py owns prefaces and introductions), never
    body/chapter pages, never when zero chapters were detected. In the
    zone a still-unclassified page gets one LLM attempt (fail-open),
    then either a real frontmatter section label (with the LLM's clean
    reading applied for spoken sections) or action="skipped" with
    reason="unclassified-frontmatter", so no orphaned kept page runs
    through analysis and EPUB generation only to fail at package
    validation.

    Mutates the unclassified page dicts and fm_sections in place.
    Returns {"llm_reclassified": {page: section},
    "skipped_unclassified": [page, ...]} for job diagnostics
    (Guardrail B).
    """
    diagnostics: dict = {"llm_reclassified": {}, "skipped_unclassified": []}
    toc_pages = sorted(p for p, s in fm_sections.items() if s == "frontmatter-toc")
    title_pages = sorted(p for p, s in fm_sections.items() if s == "frontmatter-title")
    if not toc_pages or not title_pages or not chapters:
        return diagnostics
    for page in pages:
        page_num = page["page"]
        if not title_pages[0] < page_num < toc_pages[0]:
            continue
        if page_num in fm_sections:
            continue
        if page.get("action", "kept") != "kept":
            continue
        if _covered_by_chapter(chapters, page_num):
            continue
        stats = _line_stats(page.get("text") or "")
        # The same dense-prose shape that ends frontmatter detection in
        # classify_frontmatter: a preface/introduction run, not a leaf.
        if stats["total_chars"] > 500 and stats["non_empty_lines"] > 10:
            continue
        section = _llm_classify_page(page, llm_fallback, year)
        if section:
            fm_sections[page_num] = section
            diagnostics["llm_reclassified"][page_num] = section
            continue
        page["action"] = "skipped"
        page["reason"] = "unclassified-frontmatter"
        diagnostics["skipped_unclassified"].append(page_num)
    return diagnostics
