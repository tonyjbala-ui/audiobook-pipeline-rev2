"""Unit tests for recipe.common.lexicon and recipe.common.chapter_qa."""

from __future__ import annotations

import pathlib
import tempfile
import unittest

from recipe.common.chapter_qa import (
    audit_chapter_transcript,
    detect_repeated_opening_title,
    detect_repetition_loop,
    title_matches_opening,
)
from recipe.common.lexicon import (
    Lexeme,
    apply_aliases,
    load_lexicon,
    parse_json_lexicon,
    parse_pls_xml,
)


class TestLexicon(unittest.TestCase):
    def test_parse_pls_xml(self) -> None:
        xml = """<?xml version="1.0" encoding="UTF-8"?>
        <lexicon version="1.0" xmlns="http://www.w3.org/2005/01/pronunciation-lexicon"
                 alphabet="ipa" xml:lang="en-US">
          <lexeme>
            <grapheme>Sidhe</grapheme>
            <alias>Shee</alias>
          </lexeme>
          <lexeme>
            <grapheme>Inishark</grapheme>
            <phoneme>ˈɪnɪʃɑːrk</phoneme>
          </lexeme>
        </lexicon>"""
        lexemes = parse_pls_xml(xml)
        self.assertEqual(len(lexemes), 2)
        self.assertEqual(lexemes[0].grapheme, "Sidhe")
        self.assertEqual(lexemes[0].alias, "Shee")
        self.assertEqual(lexemes[1].phoneme, "ˈɪnɪʃɑːrk")

    def test_apply_aliases_whole_word_and_longest_first(self) -> None:
        lexemes = [
            Lexeme(grapheme="rath", alias="rah"),
            Lexeme(grapheme="fairy rath", alias="fairy rah"),
            Lexeme(grapheme="Sidhe", alias="Shee"),
        ]
        out = apply_aliases("The Sidhe rode past the fairy rath, rather than the town.", lexemes)
        self.assertEqual(out, "The Shee rode past the fairy rah, rather than the town.")

    def test_parse_and_load_json_lexicon(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = pathlib.Path(td) / "irish.json"
            p.write_text('{"Puca": "Poo-ka", "Sidhe": {"alias": "Shee"}}', encoding="utf-8")
            lexemes = load_lexicon(p)
            self.assertEqual(len(lexemes), 2)
            self.assertEqual(apply_aliases("A Puca met the Sidhe.", lexemes), "A Poo-ka met the Shee.")


class TestChapterQA(unittest.TestCase):
    def test_detect_repeated_opening_title_catches_doubled_header(self) -> None:
        t = "Chapter 4. The Evil Eye. The Evil Eye. A woman was out one day."
        self.assertTrue(detect_repeated_opening_title(t, "The Evil Eye"))

    def test_detect_repeated_opening_title_allows_single_header(self) -> None:
        t = "Chapter 4. The Evil Eye. A woman was out one day."
        self.assertFalse(detect_repeated_opening_title(t, "The Evil Eye"))

    def test_title_matches_opening_catches_mismatch(self) -> None:
        self.assertTrue(title_matches_opening("Chapter 26. The Death Sign. A woman sat down.", "The Death Sign"))
        self.assertFalse(title_matches_opening("Chapter 27. Dance of the Dead. On the last night.", "November Eve"))

    def test_detect_repetition_loop(self) -> None:
        ok = "She walked down the lane in the moonlight and met an old man."
        bad = " ".join(["she walked down the lane"] * 4)
        self.assertIsNone(detect_repetition_loop(ok))
        self.assertEqual(detect_repetition_loop(bad), "she walked down the lane")

    def test_audit_chapter_transcript_reports_multiple_defects(self) -> None:
        issues = audit_chapter_transcript(
            4,
            "The Evil Eye",
            "Chapter 4. The Evil Eye. The Evil Eye. A woman was out.",
        )
        kinds = {i.kind for i in issues}
        self.assertIn("doubled_title", kinds)
        self.assertNotIn("title_mismatch", kinds)


if __name__ == "__main__":
    unittest.main()
