"""Issue #337: the shipped EPUB reads as the author's book, not the scan.

The printed contents page is the author's content and stays in the body;
nav.xhtml and toc.ncx are the single contents facility. Running headers,
folios and OCR marks never reach a rendered paragraph, and adjudicated
chapter titles can replace their garbled OCR equivalents.
"""

from __future__ import annotations

import io
import re
import zipfile

from worker.prep.epub_builder import build_epub, nav_sections, strip_garbage_lines

_PRINTED_TOC_LINES = [
    "CONTENTS PAGE",
    "HISTORIAN'S TESTAMENT xxvii",
    "INTRODUCTION: Histrorian's TESTAMENT",
    "CHAPTER 2 Tse Pounp or FLEsH",
    "In TIM\u00ae oF THE BREAKING oF NATIONS",
    "......................",
    "736",
    "UNFINISHED VICTORY xxxiv",
    "CHAPTER 5",
    "INDEX",
]
_PRINTED_TOC = "\n".join(_PRINTED_TOC_LINES)


def _epub_entry(epub: bytes, name: str) -> str:
    with zipfile.ZipFile(io.BytesIO(epub)) as zf:
        return zf.read(f"OEBPS/{name}").decode("utf-8")


def test_strip_garbage_lines_drops_baseline_scan_furniture():
    assert strip_garbage_lines("HISTORIAN'S TESTAMENT xxvii") == ""
    assert strip_garbage_lines("UNFINISHED VICTORY xxxiv") == ""
    assert strip_garbage_lines("736") == ""
    assert strip_garbage_lines(".................. 14") == ""
    assert strip_garbage_lines("\u2026\u2026\u2026\u2026") == ""
    assert strip_garbage_lines("xxvii") == ""
    assert (
        strip_garbage_lines("In TIM\u00ae oF THE BREAKING oF NATIONS")
        == "In TIM oF THE BREAKING oF NATIONS"
    )


def test_strip_garbage_lines_keeps_prose_and_the_authors_contents_entries():
    assert strip_garbage_lines(_PRINTED_TOC) == "\n".join([
        "CONTENTS PAGE",
        "INTRODUCTION: Histrorian's TESTAMENT",
        "CHAPTER 2 Tse Pounp or FLEsH",
        "In TIM oF THE BREAKING oF NATIONS",
        "CHAPTER 5",
        "INDEX",
    ])
    prose = "The ship left harbor at dawn.\nThe crew worked in silence."
    assert strip_garbage_lines(prose) == prose
    assert strip_garbage_lines("Chapter One ......... 10") == "Chapter One ......... 10"
    assert strip_garbage_lines("1940") == "1940"  # publication year, not a folio
    assert strip_garbage_lines("I") == "I"  # not a folio
    assert strip_garbage_lines("") == ""


def test_nav_sections_excludes_the_printed_contents_page():
    sections = [
        {"section": "frontmatter-title", "title": "Title Page"},
        {"section": "frontmatter-toc", "title": "Table Of Contents"},
        {"section": "chapter-2", "title": "Famine Over Europe"},
    ]
    assert [s["section"] for s in nav_sections(sections)] == [
        "frontmatter-title", "chapter-2",
    ]
    assert len(sections) == 3
    assert nav_sections([]) == []


def _override_fixture():
    pages = [
        {"page": 1, "text": "CONTENTS\n\nChapter One ......... 10", "action": "kept"},
        {"page": 2, "text": "CHAPTER 2\n\nThe ship left harbor at dawn.", "action": "kept"},
    ]
    chapters = [
        {
            "number": 2, "title": "Tse Pounp or FLEsH", "section": "chapter-2",
            "start_page": 2, "end_page": 2, "pages": [2],
        }
    ]
    fm_sections = {1: "frontmatter-toc"}
    return pages, chapters, fm_sections


def _title_build(**kwargs) -> bytes:
    pages, chapters, fm_sections = _override_fixture()
    return build_epub(
        "Unfinished Victory", "Arthur Bryant", "en", pages, chapters,
        fm_sections=fm_sections, **kwargs,
    )


def test_title_override_replaces_garbled_chapter_titles():
    epub = _title_build(title_override={"chapter-2": "The Pound of Flesh"})
    nav = _epub_entry(epub, "nav.xhtml")
    ncx = _epub_entry(epub, "toc.ncx")
    body = _epub_entry(epub, "chapter-2.xhtml")
    assert "<h1>The Pound of Flesh</h1>" in body
    assert '<li><a href="chapter-2.xhtml">The Pound of Flesh</a></li>' in nav
    assert "<text>The Pound of Flesh</text>" in ncx
    assert "Tse Pounp or FLEsH" not in body + nav + ncx


def test_no_title_override_keeps_current_titles_for_existing_callers():
    epub = _title_build()
    assert "<h1>Tse Pounp or FLEsH</h1>" in _epub_entry(epub, "chapter-2.xhtml")
    assert "<text>Tse Pounp or FLEsH</text>" in _epub_entry(epub, "toc.ncx")
    assert '<li><a href="chapter-2.xhtml">Tse Pounp or FLEsH</a></li>' in _epub_entry(epub, "nav.xhtml")


def test_end_to_end_printed_toc_is_not_shipped_and_nav_is_the_only_contents():
    pages = [
        {"page": 1, "text": "UNFINISHED VICTORY\n\nby ARTHUR BRYANT", "action": "kept"},
        {"page": 2, "text": _PRINTED_TOC, "action": "kept"},
        {"page": 3, "text": "The ship left harbor at dawn.", "action": "kept"},
    ]
    chapters = [
        {
            "number": 2, "title": "Famine Over Europe", "section": "chapter-2",
            "start_page": 3, "end_page": 3, "pages": [3],
        }
    ]
    fm_sections = {1: "frontmatter-title", 2: "frontmatter-toc"}
    epub = build_epub(
        "Unfinished Victory", "Arthur Bryant", "en", pages, chapters,
        fm_sections=fm_sections,
    )
    with zipfile.ZipFile(io.BytesIO(epub)) as zf:
        names = set(zf.namelist())
        assert "OEBPS/frontmatter-toc.xhtml" not in names
        opf = zf.read("OEBPS/content.opf").decode("utf-8")
        nav = zf.read("OEBPS/nav.xhtml").decode("utf-8")
        ncx = zf.read("OEBPS/toc.ncx").decode("utf-8")
        chapter = zf.read("OEBPS/chapter-2.xhtml").decode("utf-8")

    spine_hrefs = re.findall(r'<item id="ch-\d+" href="([^"]+)"', opf)
    assert spine_hrefs == ["frontmatter-title.xhtml", "chapter-2.xhtml"]
    assert re.findall(r'<itemref idref="(ch-\d+)"/>', opf) == ["ch-1", "ch-2"]

    nav_hrefs = re.findall(r'href="([^"]+\.xhtml)"', nav)
    assert nav_hrefs == ["frontmatter-title.xhtml", "chapter-2.xhtml"]
    assert nav.count("Table of Contents") == 1
    assert "Table Of Contents" not in nav
    assert "frontmatter-toc.xhtml" not in ncx
    assert "Table Of Contents" not in ncx
    assert ncx.count("<navPoint ") == len(nav_hrefs)
    assert "The ship left harbor at dawn." in chapter
