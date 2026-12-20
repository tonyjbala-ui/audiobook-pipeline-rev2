"""Regression tests for leading scan/utility page classification (issue #61)."""

from __future__ import annotations

from package_contract.contract import cross_reference_errors
from worker.prep.cleanup import (
    join_cross_page_hyphens,
    normalize_pages,
    strip_heading_lines,
)
from worker.prep.epub_parser import classify_epub_item
from worker.prep.frontmatter import _is_title_page, _line_stats, classify_frontmatter
from worker.prep.narrator_script import build_narrator_script, validate_script
from worker.prep.page_ledger import build_page_ledger, validate_page_ledger
from worker.prep.page_types import (
    SCAN_JUNK_MAX_PAGE,
    classify_text_page,
    is_scan_junk_page,
)
from worker.prep.pdf_parser import classify_page, detect_chapters


def test_centered_scan_stamp_page1_does_not_steal_title_slot():
    stamp = "SCANNED FOR\nUNIVERSITY OF TORONTO\nLIBRARY"
    # Confirm this page shape passes every _is_title_page heuristic on its own.
    assert _is_title_page(1, stamp, _line_stats(stamp))

    pages = [
        {"page": 1, "text": stamp, "images": 0, "action": "kept", "reason": "body text"},
        {"page": 2, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH\n\nLONDON\nPUBLISHER", "images": 0, "action": "kept", "reason": "body text"},
        {"page": 3, "text": "CHAPTER 1\n\nTHE BEGINNING\n\n" + "This is the real body prose of the book. " * 20, "images": 0, "action": "kept", "reason": "body text"},
    ]
    fm = classify_frontmatter(pages)
    assert 1 not in fm
    assert pages[0]["action"] == "skipped"
    assert pages[0]["reason"] == "scan-junk"
    assert fm.get(2) == "frontmatter-title"


def test_two_leading_scan_junk_pages_shift_title_window():
    pages = [
        {"page": 1, "text": "SCANNED FOR\nLIBRARY XYZ", "images": 0, "action": "kept", "reason": "body text"},
        {"page": 2, "text": "Digitized by the Internet Archive\nin 2007 with funding from\nMicrosoft Corporation", "images": 0, "action": "kept", "reason": "body text"},
        {"page": 3, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH\n\nLONDON\nPUBLISHER", "images": 0, "action": "kept", "reason": "body text"},
        {"page": 4, "text": "CHAPTER 1\n\nTHE BEGINNING\n\n" + "This is the real body prose of the book. " * 20, "images": 0, "action": "kept", "reason": "body text"},
    ]
    fm = classify_frontmatter(pages)
    assert pages[0]["action"] == "skipped" and pages[0]["reason"] == "scan-junk"
    assert pages[1]["action"] == "skipped" and pages[1]["reason"] == "scan-junk"
    assert fm.get(3) == "frontmatter-title"


def test_corner_stamp_becomes_skipped_scan_junk():
    stamps = [
        "PROPERTY OF BOSTON PUBLIC LIBRARY",
        "Digitized by Google",
        "PHOTOCOPIED FROM THE ORIGINAL",
        "SCANNED FOR LIBRARY XYZ",
        "DATE DUE\nMAY 14 1958",
        "FOR LIBRARY USE ONLY",
    ]
    for stamp in stamps:
        # Corner / single-line stamps do not look centered to _is_title_page
        # and fall through classify_page as kept 'body text' before frontmatter.
        page = {"page": 1, "text": stamp, "images": 0}
        action, reason = classify_page(page)
        assert (action, reason) == ("kept", "body text")
        page["action"], page["reason"] = action, reason

        assert classify_text_page(stamp, images=0, page_num=1) == ("skipped", "scan-junk")

        pages = [
            page,
            {"page": 2, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH", "images": 0, "action": "kept", "reason": "body text"},
        ]
        fm = classify_frontmatter(pages)
        assert 1 not in fm
        assert page["action"] == "skipped"
        assert page["reason"] == "scan-junk"
        assert fm.get(2) == "frontmatter-title"


def test_image_only_and_blank_pages_unchanged():
    pages = [
        {"page": 1, "text": "", "images": 0},
        {"page": 2, "text": "SCANNED", "images": 1},  # < 10 chars with image -> illustration only
        {"page": 3, "text": "", "images": 2},
        {"page": 4, "text": "CHAPTER 1\n\n" + "Real story prose continues here. " * 20, "images": 0},
    ]
    for p in pages:
        p["action"], p["reason"] = classify_page(p)

    assert (pages[0]["action"], pages[0]["reason"]) == ("skipped", "blank")
    assert (pages[1]["action"], pages[1]["reason"]) == ("skipped", "illustration only")
    assert (pages[2]["action"], pages[2]["reason"]) == ("skipped", "illustration only")
    assert classify_text_page("SCANNED", images=1, page_num=1) == ("skipped", "illustration only")
    assert classify_text_page("", images=0, page_num=1) == ("skipped", "blank")

    fm = classify_frontmatter(pages)
    assert fm == {}
    assert (pages[0]["action"], pages[0]["reason"]) == ("skipped", "blank")
    assert (pages[1]["action"], pages[1]["reason"]) == ("skipped", "illustration only")
    assert (pages[2]["action"], pages[2]["reason"]) == ("skipped", "illustration only")


def test_scan_junk_keyword_later_in_book_not_skipped():
    later_page = SCAN_JUNK_MAX_PAGE + 1
    text = "SCANNED FOR LIBRARY XYZ\nDigitized by Google"
    assert not is_scan_junk_page(text, later_page)
    assert not is_scan_junk_page(text, 20)
    assert classify_text_page(text, images=0, page_num=later_page) == ("kept", "body text")

    pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH", "images": 0, "action": "kept", "reason": "body text"},
        {"page": later_page, "text": text, "images": 0, "action": "kept", "reason": "body text"},
    ]
    classify_frontmatter(pages)
    assert pages[1]["action"] == "kept"
    assert pages[1]["reason"] == "body text"


def test_real_frontmatter_and_body_prose_not_misclassified():
    pages = [
        {"page": 1, "text": "THE NAG HAMMADI LIBRARY\n\nby\n\nJAMES ROBINSON", "images": 0, "action": "kept", "reason": "body text"},
        {
            "page": 2,
            "text": (
                "Copyright 2026 by James Robinson.\n"
                "All rights reserved. No part of this book may be photocopied without permission.\n"
                "Library of Congress Cataloging-in-Publication Data.\n"
                "ISBN 978-0-306-40615-7."
            ),
            "images": 0,
            "action": "kept",
            "reason": "copyright",
        },
        {"page": 3, "text": "For my wife, who understood", "images": 0, "action": "kept", "reason": "body text"},
        {
            "page": 4,
            "text": "Chapter 1\n\nHe scanned the horizon and walked toward the university library before dusk.",
            "images": 0,
            "action": "kept",
            "reason": "chapter heading",
        },
        {
            "page": 5,
            "text": "Archival volumes were scanned for preservation and digitized by scholars at the university library. " * 10,
            "images": 0,
            "action": "kept",
            "reason": "body text",
        },
    ]
    fm = classify_frontmatter(pages)
    assert fm.get(1) == "frontmatter-title"
    assert fm.get(2) == "frontmatter-copyright"
    assert fm.get(3) == "frontmatter-dedication"
    for p in pages:
        assert p["action"] == "kept"


def test_end_to_end_pdf_scan_junk_excluded_from_ledger_and_script():
    centered_stamp = "SCANNED FOR\nUNIVERSITY OF TORONTO\nLIBRARY"
    corner_stamp = "PROPERTY OF BOSTON PUBLIC LIBRARY"
    raw_pages = [
        {"page": 1, "text": centered_stamp, "images": 0},
        {"page": 2, "text": corner_stamp, "images": 0},
        {"page": 3, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH\n\nLONDON: MACMILLAN & CO. LTD.\n1940", "images": 0},
        {"page": 4, "text": "CHAPTER 1\n\nTHE VOYAGE\n\nThe ship left harbor at dawn and crossed the calm sea toward the eastern islands.", "images": 0},
    ]
    for page in raw_pages:
        page["action"], page["reason"] = classify_page(page)

    fm_sections = classify_frontmatter(raw_pages)
    chapters = detect_chapters(raw_pages, fm_sections)
    raw_pages, _ = strip_heading_lines(raw_pages, chapters)
    norm_pages, _ = normalize_pages(raw_pages, title="The Great Adventure", author="John Smith")
    norm_pages, _ = join_cross_page_hyphens(norm_pages, "eng")

    ledger = build_page_ledger("pdf", "book.pdf", raw_pages, chapters, fm_sections)
    script = build_narrator_script(
        "job-61", "pdf", "book.pdf", "The Great Adventure", "John Smith", "en", norm_pages, chapters
    )

    assert validate_page_ledger(ledger, len(raw_pages)) == []
    assert validate_script(script, ledger) == []
    assert cross_reference_errors(script, ledger) == []

    assert ledger["pages"][0]["action"] == "skipped"
    assert ledger["pages"][0]["reason"] == "scan-junk"
    assert ledger["pages"][1]["action"] == "skipped"
    assert ledger["pages"][1]["reason"] == "scan-junk"
    assert ledger["pages"][2]["section"] == "frontmatter-title"
    assert ledger["summary"]["skipped"] == 2
    assert ledger["summary"]["skipped_breakdown"] == {"scan-junk": 2}

    narrated = "\n".join(
        seg["text"] for ch in script["chapters"] for seg in ch["segments"]
    )
    assert "SCANNED FOR" not in narrated
    assert "UNIVERSITY OF TORONTO" not in narrated
    assert "BOSTON PUBLIC LIBRARY" not in narrated
    assert "The ship left harbor at dawn" in narrated


def test_end_to_end_epub_scan_junk_excluded_from_ledger_and_script():
    doc_pages = [
        {"page": 1, "item": "scan.xhtml", "text": "Digitized by Google", "images": 0, "media_type": "application/xhtml+xml"},
        {"page": 2, "item": "title.xhtml", "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH\n\nLONDON: MACMILLAN & CO. LTD.", "images": 0, "media_type": "application/xhtml+xml"},
        {"page": 3, "item": "ch1.xhtml", "text": "CHAPTER 1\n\nTHE VOYAGE\n\nThe ship left harbor at dawn and crossed the calm sea.", "images": 0, "media_type": "application/xhtml+xml"},
    ]
    for page in doc_pages:
        page["action"], page["reason"] = classify_epub_item(page)
    raw_pages = doc_pages

    fm_sections = classify_frontmatter(raw_pages)
    chapters = detect_chapters(raw_pages, fm_sections)
    raw_pages, _ = strip_heading_lines(raw_pages, chapters)
    raw_pages, _ = join_cross_page_hyphens(raw_pages, "eng")

    ledger = build_page_ledger("epub", "book.epub", raw_pages, chapters, fm_sections)
    script = build_narrator_script(
        "job-61-epub", "epub", "book.epub", "The Great Adventure", "John Smith", "en", doc_pages, chapters
    )

    assert validate_page_ledger(ledger, len(raw_pages)) == []
    assert validate_script(script, ledger) == []
    assert cross_reference_errors(script, ledger) == []

    assert ledger["items"][0]["action"] == "skipped"
    assert ledger["items"][0]["reason"] == "scan-junk"
    assert ledger["items"][1]["section"] == "frontmatter-title"

    narrated = "\n".join(
        seg["text"] for ch in script["chapters"] for seg in ch["segments"]
    )
    assert "Digitized by Google" not in narrated
    assert "The ship left harbor at dawn" in narrated


def test_library_mentions_on_real_frontmatter_pages_are_not_scan_junk():
    # Review follow-up: pages that merely name a library, or open a section,
    # must never be skipped as scan-junk.
    cases = [
        "ACKNOWLEDGMENTS\n\nI thank the staff of the University Library for their help.",
        "CONTENTS\n\nChapter 1: The Public Library ....... 5",
        "A HISTORY OF THE\nNEW YORK PUBLIC LIBRARY\n\nby\n\nHARRY MILLER LYDENBERG",
        "For the staff of the Boston Public Library",
        "PREFACE\n\nI thank the staff of the University Library for their help.",
        "CHAPTER I\n\nShe walked into the public library before dawn.",
        "First published 1954\nLibrary of Congress Number 54-1234",
    ]
    for text in cases:
        assert not is_scan_junk_page(text, 3), text
        pages = [
            {"page": 1, "text": "THE BOOK", "images": 0, "action": "kept", "reason": "body text"},
            {"page": 2, "text": "Copyright 1950. All rights reserved.", "images": 0, "action": "kept", "reason": "copyright"},
            {"page": 3, "text": text, "images": 0, "action": "kept", "reason": "body text"},
        ]
        classify_frontmatter(pages)
        assert pages[2]["action"] == "kept", text

    title = [{"page": 1, "text": cases[2], "images": 0, "action": "kept", "reason": "body text"}]
    fm = classify_frontmatter(title)
    assert title[0]["action"] == "kept"
    assert fm.get(1) == "frontmatter-title"


def test_scan_junk_after_dense_first_page_still_skipped():
    # A dense page 1 ends frontmatter detection; a library stamp on page 2
    # (inside the leading window) must still be skipped.
    dense = "A long publisher's blurb describing the book in detail. " * 14
    pages = [
        {"page": 1, "text": "\n".join([dense[i:i + 50] for i in range(0, len(dense), 50)]), "images": 0, "action": "kept", "reason": "body text"},
        {"page": 2, "text": "PROPERTY OF BOSTON PUBLIC LIBRARY", "images": 0, "action": "kept", "reason": "body text"},
        {"page": 3, "text": "CHAPTER 1\n\n" + "Real prose continues here. " * 20, "images": 0, "action": "kept", "reason": "body text"},
    ]
    classify_frontmatter(pages)
    assert pages[0]["action"] == "kept"
    assert pages[1]["action"] == "skipped"
    assert pages[1]["reason"] == "scan-junk"
