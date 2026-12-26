"""Issue #257: decouple EPUB inclusion (kept) from narration (narrated).

Non-spoken frontmatter/backmatter pages stay in the EPUB as proper
frontmatter/backmatter sections while being excluded from script.json.
Spoken frontmatter sits in both and there is no catch-all Frontmatter
pseudo-chapter.
"""

from __future__ import annotations

import re
import zipfile

from package_contract import cross_reference_errors
from worker.prep.epub_builder import build_epub
from worker.prep.frontmatter import classify_frontmatter
from worker.prep.narrator_script import build_narrator_script, validate_script
from worker.prep.page_ledger import build_page_ledger, validate_page_ledger
from worker.prep.page_types import is_narrated_page
from worker.prep.pdf_parser import classify_page


def _fixture_pages() -> list[dict]:
    texts = {
        1: "THE GREAT ADVENTURE\n\nby\n\nJOHN SMITH",
        2: (
            "Copyright 2026 by John Smith.\n"
            "All rights reserved.\n"
            "ISBN 978-0-306-40615-7.\n"
            "Printed in Great Britain."
        ),
        3: (
            "CONTENTS\n\n"
            "Chapter One ......... 10\n"
            "Chapter Two ......... 20\n"
            "Chapter Three ....... 30"
        ),
        4: "DEDICATION\n\nFor my wife, who understood",
        5: (
            "PREFACE\n\n"
            + (
                "I wrote this preface to share the story of the voyage and why it "
                "mattered to the people who lived it. "
            )
            * 8
        ),
        6: (
            "CHAPTER ONE\n\nTHE ARRIVAL\n\n"
            + (
                "The ship left harbor at dawn and crossed the calm sea toward the "
                "eastern islands while gulls wheeled above the mast. "
            )
            * 3
        ),
        7: (
            "The crew worked in silence as the coastline faded behind them and the "
            "lanterns were lit one by one along the deck. "
        )
        * 3,
        8: (
            "BIBLIOGRAPHY\n\n"
            "Smith, J. (2020). The Great Adventure. Harbor Press.\n"
            "Jones, A. (2019). Ships of the East. Maritime Books."
        ),
        9: "INDEX\n\nAdventure, The ........ 12\nHarbor, The ........ 6\nVoyage ........ 7",
        10: (
            "PUBLISHERS' ANNOUNCEMENTS\n\n"
            "Also by the same author: The Long Voyage. Available wherever books are sold."
        ),
        11: (
            "COLOPHON\n\n"
            "Set in Garamond and printed on acid-free paper for the Harbor Press."
        ),
        12: (
            "GLOSSARY\n\n"
            "Harbor: a sheltered place where ships may ride at anchor.\n"
            "Voyage: a long journey by sea."
        ),
    }
    pages = []
    for num, text in texts.items():
        page = {"page": num, "text": text, "images": 0}
        page["action"], page["reason"] = classify_page(page)
        pages.append(page)
    return pages


def _fixture_chapters() -> list[dict]:
    return [
        {
            "number": 1,
            "title": "Preface",
            "label": "Preface",
            "section": "section-preface",
            "start_page": 5,
            "end_page": 5,
            "pages": [5],
        },
        {
            "number": 2,
            "title": "The Arrival",
            "section": "chapter-1",
            "start_page": 6,
            "end_page": 7,
            "pages": [6, 7],
        },
    ]


def test_narration_helper_decouples_kept_from_narrated():
    assert is_narrated_page("kept", "chapter-1", "body text") is True
    assert is_narrated_page("kept", "frontmatter-dedication", "dedication") is True
    assert is_narrated_page("kept", "frontmatter-copyright", "copyright") is False
    assert is_narrated_page("kept", "backmatter-index", "index") is False
    assert is_narrated_page("kept", "unassigned", "publisher ad") is False
    assert is_narrated_page("skipped", "chapter-1", "blank") is False


def test_non_spoken_pages_kept_in_epub_and_excluded_from_script():
    pages = _fixture_pages()
    fm_sections = classify_frontmatter(pages)
    chapters = _fixture_chapters()

    assert fm_sections[1] == "frontmatter-title"
    assert fm_sections[2] == "frontmatter-copyright"
    assert fm_sections[3] == "frontmatter-toc"
    assert fm_sections[4] == "frontmatter-dedication"
    assert 5 not in fm_sections  # preface is a spoken structure.py section
    assert 6 not in fm_sections
    assert fm_sections[8] == "backmatter-bibliography"
    assert fm_sections[9] == "backmatter-index"
    assert fm_sections[10] == "backmatter-publisher-ad"
    assert fm_sections[11] == "backmatter-colophon"
    assert fm_sections[12] == "backmatter-glossary"

    ledger = build_page_ledger("pdf", "book.pdf", pages, chapters, fm_sections)
    assert validate_page_ledger(ledger, len(pages)) == []
    by_page = {entry["page"]: entry for entry in ledger["pages"]}
    for page_num in (1, 2, 3, 8, 9, 10, 11, 12):
        assert by_page[page_num]["action"] == "kept"
        assert by_page[page_num]["narrated"] is False
    for page_num in (4, 5, 6, 7):
        assert by_page[page_num]["action"] == "kept"
        assert by_page[page_num]["narrated"] is True

    script = build_narrator_script(
        "job-257", "pdf", "book.pdf", "The Great Adventure", "John Smith", "en",
        pages, chapters, fm_sections=fm_sections,
    )
    assert validate_script(script, ledger) == []
    assert cross_reference_errors(script, ledger) == []
    assert "frontmatter" not in script
    assert script["chapters"]
    assert all(ch["title"] != "Frontmatter" for ch in script["chapters"])
    assert all(ch["section"] != "frontmatter" for ch in script["chapters"])
    script_sections = [ch["section"] for ch in script["chapters"]]
    assert "frontmatter-dedication" in script_sections
    assert "section-preface" in script_sections
    assert "chapter-1" in script_sections
    for non_spoken in (
        "frontmatter-title", "frontmatter-copyright", "frontmatter-toc",
        "backmatter-bibliography", "backmatter-index",
        "backmatter-publisher-ad", "backmatter-colophon", "backmatter-glossary",
    ):
        assert non_spoken not in script_sections

    narrated = "\n".join(
        seg["text"] for ch in script["chapters"] for seg in ch["segments"]
    )
    assert "For my wife, who understood" in narrated
    assert "I wrote this preface" in narrated
    assert "The ship left harbor at dawn" in narrated
    for non_spoken_text in (
        "Copyright 2026",
        "CONTENTS",
        "Harbor Press",
        "Adventure, The",
        "PUBLISHERS' ANNOUNCEMENTS",
        "Garamond",
        "sheltered place",
    ):
        assert non_spoken_text not in narrated

    epub = build_epub(
        "The Great Adventure", "John Smith", "en", pages, chapters,
        fm_sections=fm_sections,
    )
    with zipfile.ZipFile(__import__("io").BytesIO(epub)) as zf:
        names = set(zf.namelist())
        expected_sections = {
            "frontmatter-title": "THE GREAT ADVENTURE",
            "frontmatter-copyright": "All rights reserved",
            "frontmatter-dedication": "For my wife, who understood",
            "section-preface": "I wrote this preface",
            "chapter-1": "The ship left harbor at dawn",
            "backmatter-bibliography": "Harbor Press",
            "backmatter-index": "Adventure, The",
            "backmatter-publisher-ad": "Also by the same author",
            "backmatter-colophon": "Garamond",
            "backmatter-glossary": "sheltered place",
        }
        for section, needle in expected_sections.items():
            path = f"OEBPS/{section}.xhtml"
            assert path in names, path
            assert needle in zf.read(path).decode("utf-8")

        # The EPUB includes every section, in reading/page order.
        opf = zf.read("OEBPS/content.opf").decode("utf-8")
        hrefs = re.findall(r'<item id="ch-\d+" href="([^"]+)"', opf)
        assert hrefs == [
            "frontmatter-title.xhtml",
            "frontmatter-copyright.xhtml",
            "frontmatter-dedication.xhtml",
            "section-preface.xhtml",
            "chapter-1.xhtml",
            "backmatter-bibliography.xhtml",
            "backmatter-index.xhtml",
            "backmatter-publisher-ad.xhtml",
            "backmatter-colophon.xhtml",
            "backmatter-glossary.xhtml",
        ]
        # #337: the OCR'd printed contents page is not shipped; nav.xhtml and
        # toc.ncx are the single contents facility.
        assert "frontmatter-toc.xhtml" not in hrefs
        assert "OEBPS/frontmatter-toc.xhtml" not in names
        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        nav_hrefs = re.findall(r'href="([^"]+\.xhtml)"', nav)
        ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
        for href in hrefs:
            assert href in nav_hrefs
            assert href in ncx
        assert ncx.count("<navPoint ") == len(nav_hrefs)


def test_spoken_frontmatter_and_chapters_only_no_catch_all_frontmatter():
    pages = [
        {"page": 1, "text": "THE BOOK\n\nby\n\nAN AUTHOR", "action": "kept", "reason": "body text"},
        {"page": 2, "text": "For my mother, who taught me to read.", "action": "kept", "reason": "body text"},
        {"page": 3, "text": "PREFACE\n\nThis preface belongs in the narration.", "action": "kept", "reason": "body text"},
        {"page": 4, "text": "FOREWORD\n\nThis foreword belongs in the narration.", "action": "kept", "reason": "body text"},
        {"page": 5, "text": "INTRODUCTION\n\nThis introduction belongs in the narration.", "action": "kept", "reason": "body text"},
    ]
    fm_sections = {1: "frontmatter-title", 2: "frontmatter-dedication"}
    chapters = [
        {"number": 1, "title": "Preface", "label": "Preface",
         "section": "section-preface", "start_page": 3, "end_page": 3, "pages": [3]},
        {"number": 2, "title": "Foreword", "label": "Foreword",
         "section": "section-foreword", "start_page": 4, "end_page": 4, "pages": [4]},
        {"number": 3, "title": "Introduction", "label": "Introduction",
         "section": "section-introduction", "start_page": 5, "end_page": 5, "pages": [5]},
    ]
    script = build_narrator_script(
        "job-spoken", "pdf", "book.pdf", "The Book", "An Author", "en",
        pages, chapters, fm_sections=fm_sections,
    )
    sections = [ch["section"] for ch in script["chapters"]]
    assert sections == [
        "frontmatter-dedication",
        "section-preface",
        "section-foreword",
        "section-introduction",
    ]
    assert "frontmatter-title" not in sections
    assert "frontmatter" not in sections
    text = "\n".join(seg["text"] for ch in script["chapters"] for seg in ch["segments"])
    assert "For my mother" in text
    assert "This preface belongs" in text
    assert "This foreword belongs" in text
    assert "This introduction belongs" in text

    epub = build_epub(
        "The Book", "An Author", "en", pages, chapters, fm_sections=fm_sections,
    )
    with zipfile.ZipFile(__import__("io").BytesIO(epub)) as zf:
        names = set(zf.namelist())
        for section in (
            "frontmatter-title", "frontmatter-dedication",
            "section-preface", "section-foreword", "section-introduction",
        ):
            assert f"OEBPS/{section}.xhtml" in names
