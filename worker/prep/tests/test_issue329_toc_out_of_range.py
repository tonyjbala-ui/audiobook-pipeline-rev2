"""Issue #329 acceptance tests: TOC offset alignment must not pin out-of-range
TOC entries onto boundary pages as phantom chapters."""

from __future__ import annotations

from worker.prep.structure import _locate_toc_entry_aligned, find_headings


def _unit(page: int, text: str) -> dict:
    return {
        "pdf_page": page,
        "half": None,
        "text": text,
        "geom": None,
        "normalized": {},
    }


def test_out_of_range_toc_entry_has_no_blind_boundary_fallback():
    units = [
        _unit(1, "CHAPTER 1\nTHE START\n\nOpening prose for the first chapter."),
        _unit(2, "The first chapter continues across this page."),
        _unit(3, "Still continuing the first chapter."),
        _unit(4, "Mid-chapter prose on the final extracted page."),
    ]
    # Partial range 1..4: the next TOC entries map to 5 and 6, within the
    # ±2-page drift window of boundary page 4, but page 4 has no heading.
    assert _locate_toc_entry_aligned(
        units, {"title": "The Next Chapter", "page": 5}, delta=0, min_page=1
    ) is None
    assert _locate_toc_entry_aligned(
        units, {"title": "The Next Chapter", "page": 6}, delta=0, min_page=1
    ) is None


def test_find_headings_skips_out_of_range_toc_entries_without_phantom_boundary():
    units = [
        _unit(1, "CHAPTER 1\nTHE START\n\nOpening prose for the first chapter."),
        _unit(2, "The first chapter continues across this page."),
        _unit(3, "Still continuing the first chapter."),
        _unit(4, "Mid-chapter prose on the final extracted page."),
    ]
    toc_entries = [
        {"title": "The Start", "page": 1},
        {"title": "The Next Chapter", "page": 5},
        {"title": "A Later Chapter", "page": 6},
    ]

    heads = find_headings(units, toc_entries=toc_entries)

    assert [units[h["unit"]]["pdf_page"] for h in heads] == [1]
    assert heads[0]["title"].casefold() == "the start"
    assert not any(units[h["unit"]]["pdf_page"] == 4 for h in heads)


def test_out_of_range_target_still_matches_fuzzy_title_on_boundary_page():
    units = [
        _unit(1, "Earlier prose on the first extracted page."),
        _unit(2, "More earlier prose."),
        _unit(3, "Still more earlier prose."),
        _unit(4, "The Hidden Gardcn\n\nBody prose for the drifted chapter."),
    ]

    located = _locate_toc_entry_aligned(
        units, {"title": "The Hidden Garden", "page": 5}, delta=0, min_page=1
    )

    assert located is not None
    ui, line, title_end = located
    assert units[ui]["pdf_page"] == 4
    assert line == 0
    assert title_end == 1


def test_out_of_range_target_still_matches_section_break_on_boundary_page():
    units = [
        _unit(1, "Earlier prose on the first extracted page."),
        _unit(2, "More earlier prose."),
        _unit(3, "Still more earlier prose."),
        _unit(4, "CHAPTER 7\nTHE UNNAMED CHAPTER\n\nBody prose for the drifted chapter."),
    ]

    located = _locate_toc_entry_aligned(
        units, {"title": "Unreadable Heading", "page": 5}, delta=0, min_page=1
    )

    assert located is not None
    ui, line, title_end = located
    assert units[ui]["pdf_page"] == 4
    assert line == 0
    assert title_end >= 1


def test_in_range_unreadable_heading_falls_back_to_top_of_target():
    units = [
        _unit(1, "Earlier prose on the first extracted page."),
        _unit(2, "More earlier prose."),
        _unit(3, "Still more earlier prose."),
        _unit(4, "\n   \nUnreadable body prose with no heading match."),
    ]

    located = _locate_toc_entry_aligned(
        units, {"title": "The Missing Heading", "page": 4}, delta=0, min_page=1
    )

    assert located == (3, 2, 2)


def test_avoided_target_unit_does_not_get_blind_fallback():
    units = [
        _unit(1, "Earlier prose on the first extracted page."),
        _unit(2, "More earlier prose."),
        _unit(3, "Still more earlier prose."),
        _unit(4, "Unreadable body prose with no heading match."),
    ]

    located = _locate_toc_entry_aligned(
        units,
        {"title": "The Missing Heading", "page": 4},
        delta=0,
        min_page=1,
        avoid_units={3},
    )

    assert located is None
