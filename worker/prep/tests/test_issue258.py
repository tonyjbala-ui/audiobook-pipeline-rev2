"""Issue #258: validate the ledger structure array against individual entries."""

from __future__ import annotations

import copy

from worker.prep.frontmatter import classify_frontmatter
from worker.prep.page_ledger import build_page_ledger, validate_page_ledger
from worker.prep.pdf_parser import classify_page


def _pdf_fixture():
    raw_pages = [
        {"page": 1, "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH", "images": 0},
        {
            "page": 2,
            "text": (
                "Copyright 2026 by John Smith.\n"
                "All rights reserved.\n"
                "ISBN 978-0-306-40615-7.\n"
                "Printed in Great Britain."
            ),
            "images": 0,
        },
        # Blank page outside every chapter and frontmatter section: it must
        # still appear in structure under "unassigned".
        {"page": 3, "text": "", "images": 0},
        {
            "page": 4,
            "text": (
                "CHAPTER 1\n\nTHE ARRIVAL\n\n"
                "The ship left harbor at dawn and crossed the calm sea toward the "
                "eastern islands while gulls wheeled above the mast. The crew worked "
                "in silence as the coastline faded behind them and the lanterns were "
                "lit one by one along the deck. A cold wind carried the smell of salt "
                "and tar across the water."
            ),
            "images": 0,
        },
        {
            "page": 5,
            "text": (
                "The crew worked in silence as the coastline faded behind them and "
                "the lanterns were lit one by one along the deck. By midnight the "
                "watch changed and the first officer noted their position in the "
                "logbook while the ship held its steady course eastward."
            ),
            "images": 0,
        },
        {
            "page": 6,
            "text": (
                "BIBLIOGRAPHY\n\n"
                "Smith, J. (2020). The Great Adventure. Harbor Press."
            ),
            "images": 0,
        },
    ]
    for page in raw_pages:
        page["action"], page["reason"] = classify_page(page)
    fm_sections = classify_frontmatter(raw_pages)
    chapters = [
        {
            "number": 1,
            "title": "The Arrival",
            "section": "chapter-1",
            # Deliberately includes frontmatter pages: the builder must not
            # list pages under chapter-1 whose entries are frontmatter.
            "start_page": 4,
            "end_page": 5,
            "pages": [1, 2, 4, 5],
        },
    ]
    return raw_pages, chapters, fm_sections


def _pdf_ledger() -> dict:
    raw_pages, chapters, fm_sections = _pdf_fixture()
    return build_page_ledger("pdf", "book.pdf", raw_pages, chapters, fm_sections)


def test_built_pdf_ledger_structure_matches_entries():
    ledger = _pdf_ledger()

    assert validate_page_ledger(ledger, len(ledger["pages"])) == []

    by_page = {e["page"]: e for e in ledger["pages"]}
    assert by_page[1]["section"] == "frontmatter-title"
    assert by_page[2]["section"] == "frontmatter-copyright"
    assert by_page[3]["section"] == "unassigned"
    assert by_page[4]["section"] == "chapter-1"
    assert by_page[6]["section"] == "backmatter-bibliography"

    structure_pages = {
        item["section"]: item["pages"] for item in ledger["structure"]
    }
    assert structure_pages["frontmatter-title"] == [1]
    assert structure_pages["frontmatter-copyright"] == [2]
    assert structure_pages["chapter-1"] == [4, 5]
    assert structure_pages["backmatter-bibliography"] == [6]
    assert structure_pages["unassigned"] == [3]


def _epub_ledger() -> dict:
    raw_pages = [
        {"page": 1, "item": "title.xhtml", "text": "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH", "images": 0},
        {"page": 2, "item": "ch1.xhtml", "text": "CHAPTER 1\n\nBody text of the first chapter.", "images": 0},
        {"page": 3, "item": "ch2.xhtml", "text": "More body text of the chapter.", "images": 0},
    ]
    for page in raw_pages:
        page["action"], page["reason"] = classify_page(page)
    fm_sections = classify_frontmatter(raw_pages)
    chapters = [
        {
            "number": 1,
            "title": "The Arrival",
            "section": "chapter-1",
            "start_page": 2,
            "end_page": 3,
            "pages": [1, 2, 3],
        },
    ]
    return build_page_ledger("epub", "book.epub", raw_pages, chapters, fm_sections)


def test_built_epub_ledger_structure_matches_items():
    ledger = _epub_ledger()

    assert validate_page_ledger(ledger, len(ledger["items"])) == []
    structure_items = {
        item["section"]: item["items"] for item in ledger["structure"]
    }
    assert structure_items["frontmatter-title"] == ["title.xhtml"]
    assert structure_items["chapter-1"] == ["ch1.xhtml", "ch2.xhtml"]


def test_structure_with_wrong_section_fails():
    ledger = _pdf_ledger()
    tampered = copy.deepcopy(ledger)
    chapter_item = next(i for i in tampered["structure"] if i["section"] == "chapter-1")
    chapter_item["section"] = "chapter-2"

    errors = validate_page_ledger(tampered, len(tampered["pages"]))
    assert any("Structure section chapter-2" in e and "chapter-1" in e for e in errors)


def test_structure_missing_a_section_fails():
    ledger = _pdf_ledger()
    tampered = copy.deepcopy(ledger)
    tampered["structure"] = [
        item for item in tampered["structure"] if item["section"] != "chapter-1"
    ]

    errors = validate_page_ledger(tampered, len(tampered["pages"]))
    assert any("missing from structure" in e and "page 4" in e for e in errors)
    assert any("missing from structure" in e and "page 5" in e for e in errors)


def test_structure_missing_page_or_wrong_count_fails():
    ledger = _pdf_ledger()
    tampered = copy.deepcopy(ledger)
    chapter_item = next(i for i in tampered["structure"] if i["section"] == "chapter-1")
    chapter_item["pages"] = [4]

    errors = validate_page_ledger(tampered, len(tampered["pages"]))
    assert any("missing from structure" in e and "page 5" in e for e in errors)


def test_structure_extra_page_wrong_section_fails():
    ledger = _pdf_ledger()
    tampered = copy.deepcopy(ledger)
    chapter_item = next(i for i in tampered["structure"] if i["section"] == "chapter-1")
    chapter_item["pages"] = [4, 5, 1]

    errors = validate_page_ledger(tampered, len(tampered["pages"]))
    assert any("page 1" in e and "frontmatter-title" in e for e in errors)


def test_structure_out_of_range_page_fails():
    ledger = _pdf_ledger()
    tampered = copy.deepcopy(ledger)
    chapter_item = next(i for i in tampered["structure"] if i["section"] == "chapter-1")
    chapter_item["pages"].append(99)

    errors = validate_page_ledger(tampered, len(tampered["pages"]))
    assert any("unknown page 99" in e for e in errors)


def test_structure_duplicate_page_fails():
    ledger = _pdf_ledger()
    tampered = copy.deepcopy(ledger)
    chapter_item = next(i for i in tampered["structure"] if i["section"] == "chapter-1")
    chapter_item["pages"].append(4)

    errors = validate_page_ledger(tampered, len(tampered["pages"]))
    assert any("lists page 4 more than once" in e for e in errors)

    tampered = copy.deepcopy(ledger)
    title_item = next(i for i in tampered["structure"] if i["section"] == "frontmatter-title")
    title_item["pages"].append(4)

    errors = validate_page_ledger(tampered, len(tampered["pages"]))
    assert any("in both frontmatter-title and chapter-1" in e for e in errors)


def test_empty_missing_or_malformed_structure_fails():
    ledger = _pdf_ledger()

    empty = copy.deepcopy(ledger)
    empty["structure"] = []
    errors = validate_page_ledger(empty, len(empty["pages"]))
    assert any("missing from structure" in e for e in errors)

    missing = copy.deepcopy(ledger)
    del missing["structure"]
    errors = validate_page_ledger(missing, len(missing["pages"]))
    assert any("Missing or invalid structure" in e for e in errors)

    malformed = copy.deepcopy(ledger)
    malformed["structure"][0].pop("pages")
    errors = validate_page_ledger(malformed, len(malformed["pages"]))
    assert any("missing pages list" in e for e in errors)


def test_epub_structure_uses_items_not_pages():
    ledger = _epub_ledger()
    tampered = copy.deepcopy(ledger)
    for item in tampered["structure"]:
        item["pages"] = item.pop("items")

    errors = validate_page_ledger(tampered, len(tampered["items"]))
    assert any("missing items list" in e for e in errors)
