"""Canonical keyword tables and the shared page/item text classifier.

One home for the classification vocabulary so the PDF and EPUB paths
cannot drift apart (issue #42): pdf_parser.classify_page and
epub_parser.classify_epub_item are thin wrappers over
classify_text_page(), and every keyword table that used to exist in two
or three files is defined exactly once here.

What deliberately does NOT live here:
- frontmatter.COPYRIGHT_RE — a broader page-level copyright detector
  ('printed in', publisher lines); a different heuristic, not a copy of
  COPYRIGHT_KEYWORDS_RE.
- structure.UNNUMBERED_SECTION_RE — heading boundary detection, used
  once, a different concern from page-action classification.

The two backmatter tables DO live here, side by side, because they are
two consumers of one vocabulary:
- BACKMATTER_EXCLUSION_RE — structure.py: where the last chapter ends
  and narration must stop ('Publishers' Announcement', 'Also by ...').
- BACKMATTER_LABEL_RES — frontmatter.py: which page gets which
  backmatter section label (index, bibliography, ...).
"""

from __future__ import annotations

import re

# Keyword presence anywhere on the page/item.
COPYRIGHT_KEYWORDS_RE = re.compile(r"copyright|all rights reserved|isbn", re.IGNORECASE)

# Frontmatter headings sit at the top of a page/item; a mid-text line
# ("For events outstripped me.") must not reclassify it.
TOP_LINES = 6

TOC_HEADING_LINE_RE = re.compile(r"^\s*(table\s+of\s+contents|contents)\s*$", re.IGNORECASE)
DEDICATION_HEADING_RE = re.compile(r"^\s*dedication\b", re.IGNORECASE)
ACKNOWLEDGMENTS_HEADING_RE = re.compile(r"^\s*(acknowledgments?|acknowledgements?)\s*$", re.IGNORECASE)
BACKMATTER_HEADING_RE = re.compile(r"^\s*(index|bibliography|references|glossary)\s*$", re.IGNORECASE)

# Words that introduce a numbered section heading.
NUMBERED_SECTION_WORDS = "chapter|part|book|prologue|epilogue|preface|foreword|introduction"
# Heading at the very start of the page/item text ('chapter 1 ...').
NUMBERED_HEADING_START_RE = re.compile(r"^\s*(?:" + NUMBERED_SECTION_WORDS + r")\s+\d+", re.IGNORECASE)
# The naive fallback's line form: '<word> <number> [title]'.
NUMBERED_HEADING_LINE_RE = re.compile(
    r"^\s*(" + NUMBERED_SECTION_WORDS + r")\s+(\d+|[ivxlcdm]+)\.?\s*(.*)$", re.IGNORECASE
)

# Back matter that ends the last chapter: the chapter stops before the
# unit whose first body line matches this, and it is not narrated.
BACKMATTER_EXCLUSION_RE = re.compile(
    r"^\s*(bibliography|index|general index|colophon|advertisements?|publishers?\W{0,2} announcements?"
    r"|(?:other )?books by the same author|also by [A-Za-z .]{2,40}|other books by [A-Za-z .]{2,40})\s*[.:]?\s*$",
    re.I,
)

# Back matter page labels (label semantics, unlike the exclusion table above).
BACKMATTER_LABEL_RES = {
    "backmatter-index": re.compile(r"^\s*(index|general\s+index|subject\s+index|name\s+index)\s*$", re.IGNORECASE),
    "backmatter-bibliography": re.compile(r"^\s*(bibliography|references|works\s+cited|further\s+reading)\s*$", re.IGNORECASE),
    "backmatter-glossary": re.compile(r"^\s*glossary\s*$", re.IGNORECASE),
    "backmatter-acknowledgments": re.compile(r"^\s*acknowledg(?:e)?ments?\s*$", re.IGNORECASE),
    "backmatter-about-author": re.compile(r"^\s*(about\s+the\s+author|about\s+the\s+narrator)\s*$", re.IGNORECASE),
    "backmatter-colophon": re.compile(r"^\s*colophon\s*$", re.IGNORECASE),
    "backmatter-publisher-ad": re.compile(
        r"^\s*(also\s+by|other\s+books|publishers?'\s*announcements?|advertisements?)\s*$",
        re.IGNORECASE,
    ),
}

# Narration policy (issue #257). EPUB inclusion is the ledger action
# (kept/skipped); narration is narrower. Non-spoken frontmatter/backmatter
# pages stay in the EPUB as proper sections but are excluded from script.json.
# Spoken frontmatter (dedication, epigraph) stays in both. Unnumbered spoken
# sections (Preface, Foreword, Introduction, Prologue, Epilogue, ...) are
# owned by structure.py and are not in the frontmatter label table.
NON_SPOKEN_SECTIONS = frozenset({
    "frontmatter-title",
    "frontmatter-copyright",
    "frontmatter-toc",
    "backmatter-index",
    "backmatter-bibliography",
    "backmatter-glossary",
    "backmatter-acknowledgments",
    "backmatter-about-author",
    "backmatter-colophon",
    "backmatter-publisher-ad",
})

SPOKEN_FRONTMATTER_SECTIONS = frozenset({
    "frontmatter-dedication",
    "frontmatter-epigraph",
})

# Human-readable reasons from classify_text_page() and
# frontmatter.get_frontmatter_reason() that denote non-spoken pages.
NON_SPOKEN_REASONS = frozenset({
    "title page",
    "copyright",
    "table of contents",
    "acknowledgments",
    "index",
    "bibliography",
    "glossary",
    "about the author",
    "colophon",
    "publisher ad",
})


def is_narrated_page(action: str, section: str | None, reason: str | None) -> bool:
    """Whether a page/item with this ledger state is included in script.json.

    Kept pages in non-spoken frontmatter/backmatter sections are still part
    of the EPUB; they are simply not narrated. Skipped pages are neither.
    """
    if action != "kept":
        return False
    if section in NON_SPOKEN_SECTIONS:
        return False
    if reason in NON_SPOKEN_REASONS:
        return False
    return True


# Leading scan/utility pages (library stamps, scan covers, digitization
# notices, photocopier inserts) live at the front of scanned books and
# must be skipped before title-page detection runs (issue #61).
SCAN_JUNK_MAX_PAGE = 5
SCAN_JUNK_MAX_CHARS = 600
SCAN_JUNK_MAX_LINES = 15

# Scan/digitization/library-stamp phrases. Deliberately avoids bare
# 'library' (book titles like 'The Nag Hammadi Library', series like
# "Everyman's Library") and bare 'scanned' (prose like 'He scanned the
# horizon' or OCR test text like 'Scanned body text').
SCAN_JUNK_KEYWORDS_RE = re.compile(
    r"(?:"
    r"\bdigitized\s+by\b"
    r"|\bgoogle[- ]digitized\b"
    r"|\bgoogle\s+book\s+search\b"
    r"|\bbooks\.google\.com\b"
    r"|\bhathitrust(?:\.org)?\b"
    r"|\barchive\.org/details\b"
    r"|\binternet\s+archive\b"
    r"|\bdigital\s+copy\s+of\s+a\s+book\b"
    r"|\bscanned\s+(?:for|by|from|with|at|on)\b"
    r"|\bscan(?:ned)?\s+(?:cover|copy|sheet|stamp|target)\b"
    r"|^\s*scanned(?:\s+(?:in\b|\d)|\s*[:\-—]|\s*$)"
    r"|\bphotocop(?:ied|y)\b"
    r"|\bmicrofilm(?:ed)?\s+(?:by|for|from|at)\b"
    r"|\bpreservation\s+microfilm\b"
    r"|\breproduced\s+from\s+(?:microfilm|the\s+original)\b"
    r"|\b(?:property\s+of|withdrawn\s+from|discarded\s+(?:from|by)|presented\s+by|bequest\s+of)\b[\s\S]{0,80}\blibrary\b"
    r"|\blibrary\s+(?:stamp|property|copy|bookplate|of\s+the\s+university)\b"
    r"|\b(?:do\s+not\s+remove|not\s+to\s+be\s+taken)\s+from\s+(?:the\s+)?library\b"
    r"|\bfor\s+library\s+use\s+only\b"
    r"|\bex\s+libris\b"
    r"|\bdate\s+due\b"
    r"|\breturn\s+on\s+or\s+before\b"
    r"|\bborrower'?s?\s+card\b"
    r"|\b(?:call|accession)\s+(?:no\.?|number)\b"
    r"|\bthis\s+page\s+(?:is\s+)?intentionally\s+(?:left\s+)?blank\b"
    r")",
    re.IGNORECASE | re.MULTILINE,
)

# Real copyright pages often mention 'Library of Congress
# Cataloging-in-Publication Data' or 'may not be photocopied'. Do not
# misclassify a legal/copyright page as scan-junk.
_BOOK_COPYRIGHT_GUARD_RE = re.compile(
    r"all\s+rights\s+reserved"
    r"|\bisbn\b"
    r"|\bcopyright\s*,?\s*(?:©|\(c\)|\d{4}|by\b)"
    r"|©\s*\d{4}"
    r"|\bprinted\s+in\b"
    r"|\bpublished\s+by\b"
    r"|\bcatalogu?ing[- ]in[- ]publication\b"
    r"|\bcatalog\s+card\b"
    r"|\bfirst\s+published\b"
    r"|\blibrary\s+of\s+congress\s+(?:catalog\w*|number|control\s+number)\b",
    re.IGNORECASE,
)


# A leading line that opens a book section: the page is content, not a
# scan stamp ('CHAPTER I', 'Chapter One', 'PREFACE', 'INTRODUCTION', ...).
SECTION_HEADING_LINE_RE = re.compile(
    r"^\s*(?:(?:" + NUMBERED_SECTION_WORDS + r")\b|contents\b|acknowledg)",
    re.IGNORECASE,
)


def is_scan_junk_page(text: str, page_num: int) -> bool:
    """Return True if a leading page is scan/library utility junk (issue #61).

    Position-gated to the first ``SCAN_JUNK_MAX_PAGE`` pages and bounded by
    size so body prose or copyright pages mentioning scans/libraries are
    never skipped. Pages with fewer than 10 characters are left to the
    blank / illustration-only rules.
    """
    if page_num < 1 or page_num > SCAN_JUNK_MAX_PAGE:
        return False
    if not text or len(text) < 10:
        return False
    lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
    if not lines or len(lines) > SCAN_JUNK_MAX_LINES:
        return False
    if sum(len(ln) for ln in lines) > SCAN_JUNK_MAX_CHARS:
        return False
    if _BOOK_COPYRIGHT_GUARD_RE.search(text):
        return False
    if SECTION_HEADING_LINE_RE.match(lines[0]):
        return False
    # The heading regexes anchor with ^...$ and are not MULTILINE, so test
    # each top line on its own rather than the joined block.
    for line in lines[:TOP_LINES]:
        if (
            TOC_HEADING_LINE_RE.match(line)
            or DEDICATION_HEADING_RE.match(line)
            or ACKNOWLEDGMENTS_HEADING_RE.match(line)
            or BACKMATTER_HEADING_RE.match(line)
        ):
            return False
    return bool(SCAN_JUNK_KEYWORDS_RE.search(text))


def classify_text_page(
    text: str,
    images: int = 0,
    page_num: int | None = None,
) -> tuple[str, str]:
    """Classify one page (PDF) or spine item (EPUB) of text.

    Returns (action, reason). The single classifier behind
    pdf_parser.classify_page and epub_parser.classify_epub_item —
    both formats see identical rules.
    """
    if not text or len(text) < 10:
        if images > 0:
            return "skipped", "illustration only"
        return "skipped", "blank"

    if page_num is not None and is_scan_junk_page(text, page_num):
        return "skipped", "scan-junk"

    lower = text.lower()
    if COPYRIGHT_KEYWORDS_RE.search(lower):
        return "kept", "copyright"

    # Frontmatter headings sit at the top; only a literal DEDICATION
    # heading counts ('For <word>' matches ordinary sentence openings).
    # True dedication pages are labeled by frontmatter.classify_frontmatter,
    # which has length guards.
    top = "\n".join(text.split("\n")[:TOP_LINES])
    if TOC_HEADING_LINE_RE.search(top):
        return "kept", "table of contents"
    if DEDICATION_HEADING_RE.search(top):
        return "kept", "dedication"
    if ACKNOWLEDGMENTS_HEADING_RE.search(top):
        return "kept", "acknowledgments"
    if BACKMATTER_HEADING_RE.search(top):
        return "kept", "backmatter"

    if NUMBERED_HEADING_START_RE.match(lower):
        return "kept", "chapter heading"

    return "kept", "body text"
