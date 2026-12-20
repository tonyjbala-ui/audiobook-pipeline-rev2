"""Unit and regression tests for bare Roman-numeral and TOC-driven chapter detection (#39)."""

from __future__ import annotations

from worker.prep.pdf_parser import detect_chapters
from worker.prep.structure import (
    _parse_ocr_roman,
    find_headings,
    find_roman_headings,
    parse_toc_entries,
)


def _page(num: int, text: str) -> dict:
    return {"page": num, "text": text, "images": 0, "geom": None}


def test_parse_toc_entries_extracts_dot_leader_titles():
    toc_pages = [
        _page(
            2,
            "Contents\n"
            "Basic Misconceptions of Science ....... 3\n"
            "II The Divided Light .................. 13\n"
            "IV The Coulomb Law Misconception ...... 18\n"
            "Epilogue by Lao Russell ............... 141\n",
        )
    ]
    entries = parse_toc_entries(toc_pages)
    titles = [e["title"] for e in entries]
    assert titles == [
        "Basic Misconceptions of Science",
        "The Divided Light",
        "The Coulomb Law Misconception",
        "Epilogue by Lao Russell",
    ]
    assert [e["page"] for e in entries] == [3, 13, 18, 141]


def test_bare_roman_numeral_midpage_headings_detected():
    units = [
        {"pdf_page": 1, "half": None, "text": "Introductory prose.\n\nII\nTHE DIVIDED LIGHT\nBody text starts here.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "More prose from chapter two.\n\nVI\nTHE DUALITY OF ELECTRIC EFFECT\nNext chapter prose.", "geom": None, "normalized": {}},
        {"pdf_page": 3, "half": None, "text": "Continuing prose.\n\nXXXX\nTHE SECRET OF MAN'S POWER\nFinal chapter prose.", "geom": None, "normalized": {}},
    ]
    heads = find_roman_headings(units)
    assert [h["title"] for h in heads] == [
        "The Divided Light",
        "The Duality of Electric Effect",
        "The Secret of Man's Power",
    ]
    assert [h["unit"] for h in heads] == [0, 1, 2]


def test_single_stray_roman_numeral_does_not_trigger_splitting():
    units = [
        {"pdf_page": 1, "half": None, "text": "I\nTHIS IS JUST AN EPIGRAPH\nShort essay prose.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "More short essay prose without any headings.", "geom": None, "normalized": {}},
    ]
    assert find_roman_headings(units) == []


def test_detect_chapters_combines_toc_and_roman_headings_without_duplicating_titles():
    pages = [
        _page(1, "Title Page\nA New Concept of the Universe\nWalter Russell"),
        _page(
            2,
            ": Contents\n"
            "Basic Misconceptions of Science ....... 3\n"
            "The Undivided Light ................... 12\n"
            "The Divided Light ..................... 13\n"
            "The Coulomb Law Misconception ......... 18\n",
        ),
        _page(3, "PREFACE\nSome preface prose here."),
        _page(4, "Basic Misconceptions of Science\nBody prose explaining misconceptions."),
        _page(5, "The Undivided Light\nBody prose about undivided light."),
        _page(6, "Body continuation.\n\nII\nTHE DIVIDED LIGHT\nBody prose about divided light."),
        _page(7, "IV\nTHE COULOMB LAW MISCONCEPT!\nBody prose about Coulomb."),
    ]
    chapters = detect_chapters(pages)
    titles = [c["title"] for c in chapters]
    assert titles == [
        "Preface",
        "Basic Misconceptions of Science",
        "The Undivided Light",
        "The Divided Light",
        "The Coulomb Law Misconception",
    ]
    assert [c["start_page"] for c in chapters] == [3, 4, 5, 6, 7]


def test_explicit_chapter_headings_not_overridden_by_roman_fallback():
    units = [
        {"pdf_page": 1, "half": None, "text": "CHAPTER I\nTHE BEGINNING\nSome story text.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "CHAPTER II\nTHE MIDDLE\nMore story text.\n\nIII\nAN ALL CAPS QUOTE\nBody continues.", "geom": None, "normalized": {}},
    ]
    heads = find_headings(units)
    assert len(heads) == 2
    assert [h["title"] for h in heads] == ["The Beginning", "The Middle"]


def test_parse_toc_entries_tolerates_ocr_noisy_dot_leaders():
    toc_pages = [
        _page(
            2,
            "Contents\n"
            "I. The Old Mill ....... eee 1\n"
            "II. Crossing the Ford ...................064 2\n"
            "III. The Stone Bridge ...................045 3\n"
            "IV. The Mill Stream ....... cee 4\n",
        )
    ]
    entries = parse_toc_entries(toc_pages)
    assert [e["title"] for e in entries] == [
        "The Old Mill",
        "Crossing the Ford",
        "The Stone Bridge",
        "The Mill Stream",
    ]
    assert [e["page"] for e in entries] == [1, 2, 3, 4]


def test_ocr_noisy_roman_numerals_with_title_case_headings():
    units = [
        {"pdf_page": 1, "half": None, "text": "I\nThe Old Mill\nThe old mill stood beside the narrow creek.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "I]\nCrossing the Ford\nEarly next morning they reached the crossing.", "geom": None, "normalized": {}},
        {"pdf_page": 3, "half": None, "text": "II]\nThe Stone Bridge\nBuilt of gray limestone, the bridge spanned the gorge.", "geom": None, "normalized": {}},
    ]
    heads = find_roman_headings(units)
    assert [h["number"] for h in heads] == [1, 2, 3]
    assert [h["title"] for h in heads] == [
        "The Old Mill",
        "Crossing the Ford",
        "The Stone Bridge",
    ]
    assert [h["title_end"] for h in heads] == [2, 2, 2]

    pipe_units = [
        {"pdf_page": 1, "half": None, "text": "I\nThe Old Mill\nOpening prose.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "I|\nCrossing the Ford\nSecond chapter prose.", "geom": None, "normalized": {}},
    ]
    pipe_heads = find_roman_headings(pipe_units)
    assert [h["number"] for h in pipe_heads] == [1, 2]
    assert [h["title"] for h in pipe_heads] == ["The Old Mill", "Crossing the Ford"]


def test_pure_page_numbers_not_treated_as_roman_numerals():
    assert _parse_ocr_roman("1") is None
    assert _parse_ocr_roman("2") is None
    assert _parse_ocr_roman("3") is None
    assert _parse_ocr_roman("11") is None
    assert _parse_ocr_roman("|") is None
    assert _parse_ocr_roman("]") is None

    assert _parse_ocr_roman("I]") == 2
    assert _parse_ocr_roman("I|") == 2
    assert _parse_ocr_roman("Il") == 2
    assert _parse_ocr_roman("II]") == 3
    assert _parse_ocr_roman("II|") == 3

    units = [
        {"pdf_page": 1, "half": None, "text": "2\nCrossing the Ford\nBody prose continues on page two.", "geom": None, "normalized": {}},
        {"pdf_page": 2, "half": None, "text": "3\nThe Stone Bridge\nBody prose continues on page three.", "geom": None, "normalized": {}},
    ]
    assert find_roman_headings(units) == []


def test_detect_chapters_splits_scanned_book_with_noisy_toc_and_ocr_romans():
    pages = [
        _page(1, "Title Page\nTales of the Valley\nJane Doe"),
        _page(
            2,
            "Contents\n"
            "I. The Old Mill ....... eee 1\n"
            "II. Crossing the Ford ...................064 2\n"
            "III. The Stone Bridge ...................045 3\n",
        ),
        _page(3, "I\nThe Old Mill\nThe old mill stood beside the narrow creek."),
        _page(4, "2\nThe mill wheel turned slowly.\n\nI]\nCrossing the Ford\nEarly next morning they reached the crossing."),
        _page(5, "3\nThe water was cold.\n\nII]\nThe Stone Bridge\nBuilt of gray limestone, the bridge spanned the gorge."),
    ]
    chapters = detect_chapters(pages)
    assert [c["title"] for c in chapters] == [
        "The Old Mill",
        "Crossing the Ford",
        "The Stone Bridge",
    ]
    assert [c["start_page"] for c in chapters] == [3, 4, 5]
    assert [c["heading_end_line"] for c in chapters] == [2, 5, 5]
