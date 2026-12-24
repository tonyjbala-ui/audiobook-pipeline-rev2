"""Issue #39 acceptance tests: 3-tier chapter detection cascade + folio offset alignment."""

from __future__ import annotations

import json

import fitz

from worker.prep.pdf_parser import detect_chapters, parse_pdf
from worker.prep.structure import parse_toc_entries


def _page(num: int, text: str, geom=None) -> dict:
    return {"page": num, "text": text, "images": 0, "geom": geom}


def test_pdf_outline_boundaries_used_when_real_outline_present():
    doc = fitz.open()
    titles = ["Chapter One", "Chapter Two", "Chapter Three", "Chapter Four"]
    for page_num in range(1, 8):
        page = doc.new_page(width=612, height=792)
        if page_num in (1, 3, 5, 7):
            title = titles[(page_num - 1) // 2]
            page.insert_text((72, 100), title, fontsize=16)
            page.insert_text((72, 140), f"Opening paragraph for {title}.", fontsize=11)
        else:
            page.insert_text((72, 100), "Continuation prose for the chapter.", fontsize=11)
    doc.set_toc([[1, titles[i], 1 + 2 * i] for i in range(4)])
    data = doc.tobytes()
    doc.close()

    parsed = parse_pdf(data, use_ocr=False)
    assert [e["title"] for e in parsed["outline"]] == titles
    assert [e["page"] for e in parsed["outline"]] == [1, 3, 5, 7]

    chapters = detect_chapters(parsed["pages"], outline=parsed["outline"])
    assert [c["title"] for c in chapters] == titles
    assert [c["start_page"] for c in chapters] == [1, 3, 5, 7]


def test_outline_maps_2up_spreads_to_correct_logical_pages():
    doc = fitz.open()
    spread_titles = [
        ("Chapter One", "Chapter Two"),
        ("Chapter Three", "Chapter Four"),
    ]
    for left_title, right_title in spread_titles:
        page = doc.new_page(width=792, height=612)
        page.insert_text((50, 100), left_title, fontsize=16)
        page.insert_text((50, 140), "Clean left-half body prose for the spread.", fontsize=11)
        page.insert_text((440, 100), right_title, fontsize=16)
        page.insert_text((440, 140), "Clean right-half body prose for the spread.", fontsize=11)
    # Physical page 1 holds logical pages 1 (left) and 2 (right); physical
    # page 2 holds logical pages 3 (left) and 4 (right).
    doc.set_toc([
        [1, "Chapter One", 1],
        [1, "Chapter Two", 1],
        [1, "Chapter Three", 2],
        [1, "Chapter Four", 2],
    ])
    data = doc.tobytes()
    doc.close()

    parsed = parse_pdf(data, use_ocr=False)
    assert parsed["total_pages"] == 4
    assert [p["spread_side"] for p in parsed["pages"]] == ["left", "right", "left", "right"]
    by_title = {e["title"]: e["page"] for e in parsed["outline"]}
    assert by_title == {
        "Chapter One": 1,
        "Chapter Two": 2,
        "Chapter Three": 3,
        "Chapter Four": 4,
    }

    chapters = detect_chapters(parsed["pages"], outline=parsed["outline"])
    assert [c["title"] for c in chapters] == [
        "Chapter One",
        "Chapter Two",
        "Chapter Three",
        "Chapter Four",
    ]
    assert [c["start_page"] for c in chapters] == [1, 2, 3, 4]


def test_partial_ocr_damage_recovers_all_toc_chapters_via_folio_offset():
    pages = [
        _page(1, "THE BOOK OF THINGS\nby A. Writer"),
        _page(2, "Copyright 1940. All rights reserved."),
        _page(
            3,
            "Contents\n"
            "Introduction ........ 1\n"
            "The Treaty of Versailles ........ 3\n"
            "The Gathering Storm ........ 5\n"
            "The Final Reckoning ........ 7\n",
        ),
    ]
    body_texts = {
        4: "INTRODUCTION\nTHE HISTORIAN'S TASK\n\nSome introduction prose here.",
        5: "More introduction prose on the next page.",
        6: "CHAPTER ONE\nTHE TREATY OF VERSAILLES\n\nBody prose for the first chapter.",
        7: "Continuation of the first chapter.",
        # Chapters 2 and 3 have their headings merged into/ mangled by OCR.
        8: "The (lathering Storm swept across the valley as the troops moved north.",
        9: "Continuation of the second chapter.",
        10: "The final reckoning came at dawn when the line broke.",
        11: "Last page of prose.",
    }
    for pdf_page in range(4, 12):
        printed = pdf_page - 3
        pages.append(_page(pdf_page, f"{body_texts[pdf_page]}\n{printed}"))

    chapters = detect_chapters(pages)
    assert [c["title"] for c in chapters] == [
        "The Historian's Task",
        "The Treaty of Versailles",
        "The Gathering Storm",
        "The Final Reckoning",
    ]
    assert [c["start_page"] for c in chapters] == [4, 6, 8, 10]


def test_unfinished_victory_columnar_toc_with_nonzero_folio_offset():
    pages = [
        _page(1, "UNFINISHED VICTORY\nby Arthur Bryant"),
        _page(2, "Copyright 1940. All rights reserved."),
        _page(3, "For those who lived through it."),
        _page(
            4,
            "Contents\nIntroduction\n5\nChapter One\n10\nChapter Two\n25\nChapter Three\n40",
        ),
    ]
    for pdf_page in range(5, 45):
        printed = pdf_page - 2
        if pdf_page == 7:
            body = "INTRODUCTION\nHISTORIAN'S TESTAMENT\n\nThe historian begins his account."
        elif pdf_page == 12:
            body = "CHAPTER I\nFAMINE OVER EUROPE\n\nThe famine spread across the continent."
        elif pdf_page == 27:
            body = "The twenty-seventh page merged the heading into prose and kept reading."
        elif pdf_page == 42:
            body = "The forty-second page also merged its heading into prose without a break."
        else:
            body = f"Body prose continuing on printed page {printed}."
        pages.append(_page(pdf_page, f"{body}\n{printed}"))

    entries = parse_toc_entries([pages[3]])
    assert [(e["title"], e["page"]) for e in entries] == [
        ("Introduction", 5),
        ("Chapter One", 10),
        ("Chapter Two", 25),
        ("Chapter Three", 40),
    ]

    chapters = detect_chapters(pages)
    assert len(chapters) == 4
    assert [c["start_page"] for c in chapters] == [7, 12, 27, 42]


def test_printed_toc_titles_override_noisy_ocr_in_body_headings():
    pages = [
        _page(1, "THE GREAT ADVENTURE\nby JOHN SMITH"),
        _page(
            2,
            "Contents\n"
            "The Coulomb Law Misconception ........ 3\n"
            "The Old Mill ........ 4\n"
            "Crossing the Ford ........ 5\n",
        ),
        _page(3, "CHAPTER 2\nTHE COULOMB LAW MISCONCEPT!\n\nBody prose about Coulomb."),
        _page(4, "CHAPTER 3\nTHE OLD MIL\n\nBody prose about the mill."),
        _page(5, "CHAPTER 4\nCROSSING THE FORD\n\nBody prose about the crossing."),
    ]
    chapters = detect_chapters(pages)
    assert [c["title"] for c in chapters] == [
        "The Coulomb Law Misconception",
        "The Old Mill",
        "Crossing the Ford",
    ]
    assert [c["start_page"] for c in chapters] == [3, 4, 5]


def test_non_chapter_toc_rows_filtered_and_page_drift_tolerated():
    entries = parse_toc_entries([
        _page(
            2,
            "Contents\n"
            "List of Illustrations ........ 7\n"
            "Introduction ........ 1\n"
            "The Old Mill ........ 2\n"
            "The Stone Bridge ........ 3\n"
            "Index ........ 100\n"
            "Bibliography ........ 101\n"
            "Glossary ........ 102\n",
        )
    ])
    assert [e["title"] for e in entries] == [
        "Introduction",
        "The Old Mill",
        "The Stone Bridge",
    ]

    pages = [
        _page(1, "THE VALLEY\nby Jane Doe"),
        _page(
            2,
            "Contents\n"
            "The Old Mill ........ 1\n"
            "Crossing the Ford ........ 2\n"
            "The Stone Bridge ........ 3\n"
            "The Mill Stream ........ 6\n"
            "Index ........ 8\n",
        ),
        _page(3, "The Old Mill\n\nThe old mill stood beside the narrow creek.\n1"),
        _page(4, "Crossing the Ford\n\nEarly morning they reached the crossing.\n2"),
        _page(5, "The Stone Bridge\n\nBuilt of limestone, the bridge spanned the gorge.\n3"),
        _page(6, "Body prose on the fourth printed page.\n4"),
        _page(7, "Body prose on the fifth printed page.\n5"),
        _page(8, "Body prose on the sixth printed page.\n6"),
        _page(9, "Body prose on the seventh printed page.\n7"),
        # TOC says printed 6 (target pdf 8), but unnumbered plates shift the
        # chapter two pages later; the ±2-page window still finds it.
        _page(10, "The Mill Stream\n\nWater ran over the stones.\n8"),
    ]
    chapters = detect_chapters(pages)
    assert [c["title"] for c in chapters] == [
        "The Old Mill",
        "Crossing the Ford",
        "The Stone Bridge",
        "The Mill Stream",
    ]
    assert [c["start_page"] for c in chapters] == [3, 4, 5, 10]


def test_tier3_geometry_headings_on_embedded_text_pdf():
    doc = fitz.open()
    specs = [
        ("The Storm", "Rain hammered the roof all night long."),
        ("The Quiet Morning", "Mist lay over the fields until the sun rose."),
        ("The Long Road", "They walked north along the old stone road."),
    ]
    for title, prose in specs:
        page = doc.new_page(width=612, height=792)
        page.insert_text((180, 100), title, fontsize=20)
        page.insert_text((72, 150), prose, fontsize=11)
        page.insert_text((72, 170), "More prose follows on this page.", fontsize=11)
    data = doc.tobytes()
    doc.close()

    parsed = parse_pdf(data, use_ocr=False)
    assert parsed["outline"] == []
    assert all(p.get("geom") for p in parsed["pages"])
    chapters = detect_chapters(parsed["pages"], outline=parsed["outline"])
    assert [c["title"] for c in chapters] == [s[0] for s in specs]
    assert [c["start_page"] for c in chapters] == [1, 2, 3]


def test_low_confidence_toc_escape_hatch_calls_llm_once():
    class FakeLLM:
        def __init__(self):
            self.calls = []

        def chat_text(self, *, system, user, **kwargs):
            self.calls.append((system, user))
            return json.dumps({
                "chapters": [
                    {"title": "Alpha Mystery", "pdf_page": 3},
                    {"title": "Beta Mystery", "pdf_page": 4},
                    {"title": "Gamma Mystery", "pdf_page": 5},
                ]
            })

    pages = [
        _page(1, "MYSTERY BOOK\nby A. Author"),
        _page(
            2,
            "Contents\n"
            "Alpha Mystery ........ 1\n"
            "Beta Mystery ........ 2\n"
            "Gamma Mystery ........ 3\n",
        ),
        _page(3, "unrelated prose continues on this page without any heading."),
        _page(4, "more unrelated prose continues here without any heading."),
        _page(5, "the final page of prose also lacks a readable heading."),
    ]
    client = FakeLLM()
    chapters = detect_chapters(pages, llm_client=client)
    assert len(client.calls) == 1
    system, user = client.calls[0]
    assert "Alpha Mystery" in user
    assert "pdf_page 3" in user
    assert [c["title"] for c in chapters] == [
        "Alpha Mystery",
        "Beta Mystery",
        "Gamma Mystery",
    ]
    assert [c["start_page"] for c in chapters] == [3, 4, 5]
