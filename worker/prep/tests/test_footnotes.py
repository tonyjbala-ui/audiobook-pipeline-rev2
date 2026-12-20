"""Unit tests for inline footnote marker stripping and bottom-of-page footnote block detection."""

from worker.prep import pageparts
from worker.prep.cleanup import normalize_pages


class TestFindInlineFootnoteMarkers:
    def test_ascii_digits_after_word_and_punctuation(self):
        lines = [
            "The fog bell tolled like a heartbeat.1",
            'He shouted, "Watch the spray."2',
            "She whispered, \u201cHold fast.\u201d3",
            "Was it the fog?4",
            "Beside the water,5 the stones were slick.",
            "Wait;12 that cannot be right!6",
            "(as noted earlier.)7 and we don't.8",
        ]
        assert pageparts.find_inline_footnote_markers(lines) == {
            "1",
            "2",
            "3",
            "4",
            "5",
            "6",
            "7",
            "8",
            "12",
        }

    def test_unicode_superscripts_normalized_to_ascii(self):
        lines = [
            "The fog bell\u00b9 tolled across the harbor.\u00b2",
            'He shouted, "Watch the spray."\u00b9\u00b2 in the wind.',
        ]
        assert pageparts.find_inline_footnote_markers(lines) == {"1", "2", "12"}

    def test_symbol_markers_after_punctuation(self):
        lines = [
            "The fog bell tolled like a heartbeat.* Waves threw spray.\u2020",
            "Was it the fog?\u2021 Beside the water,\u00a7 we waited.",
        ]
        assert pageparts.find_inline_footnote_markers(lines) == {
            "*",
            "\u2020",
            "\u2021",
            "\u00a7",
        }

    def test_rejects_decimals_years_versions_abbreviations_and_lists(self):
        lines = [
            "Pi is 3.14 and half is 0.5 or 0.25.",
            "Upgrade to v2.1 in 1898. Not 1924.",
            "See Chapter 1, p.1, and A.1 for coastal charts.",
            "1. First item in a numbered list.",
            "Powers like 10\u00b2 and x\u00b2 stay; *italic* and **bold.** stay.",
            "Out-of-range heartbeat.0 heartbeat.100 and app.1.2 stay.",
        ]
        assert pageparts.find_inline_footnote_markers(lines) == set()


class TestStripInlineFootnoteMarkers:
    def test_strips_ascii_superscript_and_symbol_markers(self):
        text, count = pageparts.strip_inline_footnote_markers(
            "The fog bell tolled like a heartbeat.1"
        )
        assert text == "The fog bell tolled like a heartbeat."
        assert count == 1

        text, count = pageparts.strip_inline_footnote_markers(
            'He shouted, "Watch the spray."2 Was it the fog?3 Beside the water,1 we stood.'
        )
        assert text == 'He shouted, "Watch the spray." Was it the fog? Beside the water, we stood.'
        assert count == 3

        text, count = pageparts.strip_inline_footnote_markers(
            "The fog bell\u00b9 tolled across the bay.\u00b2"
        )
        assert text == "The fog bell tolled across the bay."
        assert count == 2

        text, count = pageparts.strip_inline_footnote_markers(
            "The fog bell tolled like a heartbeat.* Waves threw spray.\u2020"
        )
        assert text == "The fog bell tolled like a heartbeat. Waves threw spray."
        assert count == 2

    def test_preserves_legitimate_numbers_abbreviations_and_lists(self):
        original = (
            "In 1898. Chapter 1 of v2.1 measured 3.14, 0.5, and 0.25 "
            "(see p.1 and A.1). 1. First item"
        )
        text, count = pageparts.strip_inline_footnote_markers(original)
        assert text == original
        assert count == 0


class TestFootnoteZone:
    def test_numeric_entry_variants_corroborated_by_inline_marker(self):
        lines_dot = [
            "The fog bell tolled like a heartbeat.1",
            "1. The original cast-iron fog bell was replaced in 1898.",
        ]
        assert pageparts.footnote_zone(lines_dot) == (1, 2, ["1"])

        lines_paren = [
            "Beside the water,1 the stones were slick.",
            "1) Granite blocks laid in 1860.",
        ]
        assert pageparts.footnote_zone(lines_paren) == (1, 2, ["1"])

        lines_bracket = [
            "Was it the fog?3",
            "[3] Recorded by the lighthouse keeper.",
        ]
        assert pageparts.footnote_zone(lines_bracket) == (1, 2, ["3"])

    def test_respects_dropped_footer_page_number(self):
        lines = [
            "The fog bell tolled like a heartbeat.1",
            "1. The original cast-iron fog bell was replaced in 1898.",
            "42",
        ]
        assert pageparts.footnote_zone(lines, dropped={2}) == (1, 2, ["1"])

    def test_wrapped_multiline_and_multiple_footnotes(self):
        lines = [
            "The fog bell tolled like a heartbeat.1",
            'He shouted, "Watch the spray."2',
            "1. The original cast-iron fog bell was replaced by a steam siren",
            "in 1898 after coastal vessels complained.",
            "2. Northeast gales routinely sent spray over the lantern gallery.",
        ]
        assert pageparts.footnote_zone(lines) == (2, 5, ["1", "2"])

    def test_horizontal_rule_separated_footnote_block(self):
        for rule in ("________", "-----", "\u2014\u2014\u2014\u2014", "\u2500\u2500\u2500\u2500"):
            lines = [
                "The fog bell tolled through the night.",
                rule,
                "1. Installed by the Lighthouse Board in 1898.",
            ]
            assert pageparts.footnote_zone(lines) == (1, 3, ["1"])

    def test_symbol_and_superscript_footnotes(self):
        sym_lines = [
            "The fog bell tolled like a heartbeat.* Waves threw spray.\u2020",
            "* Cast in Boston in 1854.",
            "\u2020 Recorded during the November gale.",
        ]
        assert pageparts.footnote_zone(sym_lines) == (1, 3, ["*", "\u2020"])

        sup_lines = [
            "The fog bell\u00b9 tolled across the bay.\u00b2",
            "\u00b9 Cast in Boston in 1854.",
            "\u00b2 Outer Boston Harbor.",
        ]
        assert pageparts.footnote_zone(sup_lines) == (1, 3, ["1", "2"])

    def test_guards_plain_numbered_lists_and_whole_page(self):
        numbered_list = [
            "Follow these steps before nightfall:",
            "1. Gather wood",
            "2. Light fire",
            "3. Boil water",
        ]
        assert pageparts.footnote_zone(numbered_list) is None

        # Never consume a page that has no body lines above the block.
        only_list = [
            "1. Gather wood",
            "2. Light fire",
        ]
        assert pageparts.footnote_zone(only_list) is None

        # Unrelated inline marker number must not trigger stripping.
        unmatched = [
            "The bell tolled like a heartbeat.3",
            "1. Gather wood",
            "2. Light fire",
        ]
        assert pageparts.footnote_zone(unmatched) is None

        # Scene-break ornament line is not a symbol footnote.
        ornament = [
            "The fog bell tolled through the night.",
            "* * *",
        ]
        assert pageparts.footnote_zone(ornament) is None

        # A page-long numbered list (>50% of a full page) is not stripped.
        long_list = ["Introduction.1"] + [f"{i}. Step number {i}." for i in range(1, 10)]
        assert pageparts.footnote_zone(long_list) is None

    def test_symbol_footnote_below_numbered_list_only_strips_footnote(self):
        lines = [
            "Steps to follow:",
            "1. Gather wood.",
            "2. Light fire.",
            "3. Boil water.*",
            "* Use fresh rainwater if available.",
        ]
        assert pageparts.footnote_zone(lines) == (4, 5, ["*"])


class TestNormalizePagesFootnotes:
    def test_strips_inline_marker_and_bottom_footnote_block(self):
        pages = [
            {
                "page": 1,
                "text": (
                    "The fog bell tolled through the harbor mist like a heartbeat.1\n"
                    "1. The original cast-iron fog bell was replaced by a steam siren in 1898.\n"
                ),
                "images": 0,
            }
        ]
        normalized, notes = normalize_pages(pages)
        assert normalized[0]["text"] == (
            "The fog bell tolled through the harbor mist like a heartbeat."
        )
        assert "cast-iron fog bell" not in normalized[0]["text"]
        assert "heartbeat.1" not in normalized[0]["text"]
        note_kinds = {n[0] for n in notes}
        assert "footnote-removed" in note_kinds
        assert "footnote-marker-removed" in note_kinds

    def test_strips_multiline_wrapped_and_multiple_footnotes(self):
        pages = [
            {
                "page": 1,
                "text": (
                    "The fog bell tolled like a heartbeat.1\n"
                    'He shouted, "Watch the spray."2\n'
                    "1. The original cast-iron fog bell was replaced by a steam siren\n"
                    "in 1898 after coastal vessels complained.\n"
                    "2. Northeast gales routinely sent spray over the lantern gallery.\n"
                    "14\n"
                ),
                "images": 0,
            }
        ]
        normalized, notes = normalize_pages(pages)
        assert normalized[0]["text"] == (
            'The fog bell tolled like a heartbeat. He shouted, "Watch the spray."'
        )
        assert "steam siren" not in normalized[0]["text"]
        assert "lantern gallery" not in normalized[0]["text"]
        note_kinds = {n[0] for n in notes}
        assert "page-number-removed" in note_kinds
        assert "footnote-removed" in note_kinds
        assert "footnote-marker-removed" in note_kinds

    def test_strips_symbol_and_unicode_superscript_footnotes(self):
        pages = [
            {
                "page": 1,
                "text": (
                    "The fog bell tolled like a heartbeat.* Waves threw spray.\u2020\n"
                    "* Cast in Boston in 1854.\n"
                    "\u2020 Recorded during the November gale.\n"
                ),
                "images": 0,
            },
            {
                "page": 2,
                "text": (
                    "The fog bell\u00b9 tolled across the bay.\u00b2\n"
                    "\u00b9 Cast in Boston in 1854.\n"
                    "\u00b2 Outer Boston Harbor.\n"
                ),
                "images": 0,
            },
        ]
        normalized, notes = normalize_pages(pages)
        assert normalized[0]["text"] == (
            "The fog bell tolled like a heartbeat. Waves threw spray."
        )
        assert normalized[1]["text"] == "The fog bell tolled across the bay."
        assert sum(1 for n in notes if n[0] == "footnote-removed") == 2
        assert sum(1 for n in notes if n[0] == "footnote-marker-removed") == 2

    def test_strips_horizontal_rule_separated_footnote_block(self):
        pages = [
            {
                "page": 1,
                "text": (
                    "The fog bell tolled across the rocks until dawn.\n"
                    "________\n"
                    "1. The original cast-iron fog bell was replaced by a steam siren in 1898.\n"
                ),
                "images": 0,
            }
        ]
        normalized, notes = normalize_pages(pages)
        assert normalized[0]["text"] == "The fog bell tolled across the rocks until dawn."
        assert "________" not in normalized[0]["text"]
        assert "steam siren" not in normalized[0]["text"]
        assert any(n[0] == "footnote-removed" for n in notes)

    def test_preserves_decimals_years_versions_spaced_numbers_and_numbered_lists(self):
        pages = [
            {
                "page": 1,
                "text": (
                    "In 1898. Chapter 1 of v2.1 recorded 3.14 and 0.25 in 1924.\n"
                    "See p.1 and A.1 for the coastal charts.\n"
                ),
                "images": 0,
            },
            {
                "page": 2,
                "text": (
                    "Follow these camp steps carefully:\n"
                    "1. Gather wood\n"
                    "2. Light fire\n"
                    "3. Boil water\n"
                ),
                "images": 0,
            },
        ]
        normalized, notes = normalize_pages(pages)
        page1 = normalized[0]["text"]
        for expected in ("3.14", "0.25", "1898.", "1924", "v2.1", "Chapter 1", "p.1", "A.1"):
            assert expected in page1

        page2 = normalized[1]["text"]
        for expected in ("1. Gather wood", "2. Light fire", "3. Boil water"):
            assert expected in page2

        note_kinds = {n[0] for n in notes}
        assert "footnote-removed" not in note_kinds
        assert "footnote-marker-removed" not in note_kinds
