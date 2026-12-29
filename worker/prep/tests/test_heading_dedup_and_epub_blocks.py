"""Regression tests for EPUB block extraction and doubled chapter-header guards.

Motivated by the forensic audit of Ancient Legends, Mystic Charms, and
Superstitions of Ireland (Vol. 1), where flattened EPUB headings and
duplicated opening titles leaked into narrated audio.
"""

from __future__ import annotations

import io
import unittest
import zipfile

from worker.prep.epub_parser import parse_epub
from worker.prep.narrator_script import (
    _chapter_header,
    build_narrator_script,
    strip_leading_heading,
    validate_script,
)


def _make_epub(xhtml: str) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/epub+zip")
        zf.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?>'
            '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
        )
        zf.writestr(
            "OEBPS/content.opf",
            '<?xml version="1.0"?>'
            '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
            '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
            '<dc:identifier id="id">test-headings</dc:identifier>'
            '<dc:title>Ancient Legends</dc:title>'
            '<dc:creator>Lady Wilde</dc:creator>'
            '<dc:language>en</dc:language>'
            '</metadata>'
            '<manifest>'
            '<item id="ch1" href="ch1.xhtml" media-type="application/xhtml+xml"/>'
            '</manifest>'
            '<spine><itemref idref="ch1"/></spine>'
            '</package>',
        )
        zf.writestr("OEBPS/ch1.xhtml", xhtml)
    return buf.getvalue()


class TestEpubBlockExtraction(unittest.TestCase):
    def test_skips_head_title_script_and_style(self) -> None:
        xhtml = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            '<head><title>The Evil Eye</title><style>.x { color: red; }</style></head>'
            '<body><script>var ignored = 1;</script>'
            '<h1>The Evil Eye</h1>'
            '<p>A woman was out one day in the valley.</p>'
            '</body></html>'
        )
        doc = parse_epub(_make_epub(xhtml))
        text = doc["pages"][0]["text"]
        self.assertEqual(text, "The Evil Eye\n\nA woman was out one day in the valley.")
        self.assertNotIn("color: red", text)
        self.assertNotIn("var ignored", text)

    def test_preserves_paragraph_breaks_between_headings_and_body(self) -> None:
        xhtml = (
            '<?xml version="1.0"?>'
            '<html xmlns="http://www.w3.org/1999/xhtml">'
            '<body>'
            '<h2>Chapter 4</h2>'
            '<h3>The Evil Eye</h3>'
            '<p>First paragraph of the tale.</p>'
            '<p>Second paragraph of the tale.</p>'
            '</body></html>'
        )
        doc = parse_epub(_make_epub(xhtml))
        blocks = doc["pages"][0]["text"].split("\n\n")
        self.assertEqual(
            blocks,
            [
                "Chapter 4",
                "The Evil Eye",
                "First paragraph of the tale.",
                "Second paragraph of the tale.",
            ],
        )


class TestChapterHeaderDeduplication(unittest.TestCase):
    def test_chapter_header_does_not_double_existing_chapter_prefix(self) -> None:
        ch = {"number": 4, "title": "Chapter 4: The Evil Eye"}
        self.assertEqual(_chapter_header(ch), "Chapter 4: The Evil Eye.")

    def test_strip_leading_heading_removes_delimited_duplicate(self) -> None:
        ch = {"number": 4, "title": "The Evil Eye"}
        self.assertEqual(
            strip_leading_heading("The Evil Eye. A woman was out one day.", ch),
            "A woman was out one day.",
        )
        self.assertEqual(
            strip_leading_heading("Chapter 4. The Evil Eye. A woman was out one day.", ch),
            "A woman was out one day.",
        )

    def test_strip_leading_heading_preserves_prose_starting_with_title(self) -> None:
        ch = {"number": 37, "title": "The May Festival"}
        prose = "The May Festival was one of the four great festivals held in Ireland."
        self.assertEqual(strip_leading_heading(prose, ch), prose)

    def test_build_narrator_script_deduplicates_opening_heading(self) -> None:
        pages = [
            {
                "page": 1,
                "text": "The Evil Eye. A woman was out one day looking after her sheep.",
                "action": "kept",
            }
        ]
        chapters = [
            {
                "number": 4,
                "title": "The Evil Eye",
                "section": "chapter-4",
                "start_page": 1,
                "end_page": 1,
                "pages": [1],
            }
        ]
        script = build_narrator_script(
            "job-1", "epub", "book.epub", "Ancient Legends", "Lady Wilde", "en", pages, chapters
        )
        segs = script["chapters"][0]["segments"]
        self.assertEqual(segs[0]["content_type"], "header")
        self.assertEqual(segs[0]["text"], "Chapter Four. The Evil Eye.")
        self.assertEqual(segs[1]["text"], "A woman was out one day looking after her sheep.")

    def test_build_narrator_script_preserves_later_heading_repeat(self) -> None:
        pages = [
            {
                "page": 1,
                "text": (
                    "The Evil Eye was said to bring misfortune to anyone who crossed its path.\n\n"
                    "The Evil Eye. A traveller once saw it in the glen."
                ),
                "action": "kept",
            }
        ]
        chapters = [
            {
                "number": 4,
                "title": "The Evil Eye",
                "section": "chapter-4",
                "start_page": 1,
                "end_page": 1,
                "pages": [1],
            }
        ]
        script = build_narrator_script(
            "job-1", "epub", "book.epub", "Ancient Legends", "Lady Wilde", "en", pages, chapters
        )
        segs = script["chapters"][0]["segments"]
        self.assertEqual(segs[1]["text"], "The Evil Eye was said to bring misfortune to anyone who crossed its path.")
        self.assertEqual(segs[2]["text"], "The Evil Eye. A traveller once saw it in the glen.")

    def test_validate_script_handles_header_only_chapter(self) -> None:
        script = {
            "opening_credits": [{"id": "s1", "text": "Open."}],
            "closing_credits": [{"id": "s3", "text": "Close."}],
            "chapters": [
                {
                    "chapter": 5,
                    "title": "The Evil Eye",
                    "segments": [
                        {
                            "id": "s2",
                            "content_type": "header",
                            "source_ref": "page 1",
                            "text": "Chapter Five. The Evil Eye.",
                        }
                    ],
                }
            ],
            "metadata": {"total_segments": 1},
        }
        ledger = {
            "source_format": "pdf",
            "pages": [{"page": 1, "action": "kept", "section": "chapter-5", "narrated": True}],
        }
        self.assertEqual(validate_script(script, ledger), [])

    def test_validate_script_flags_doubled_opening_title(self) -> None:
        script = {
            "opening_credits": [{"id": "s1", "text": "Open."}],
            "closing_credits": [{"id": "s4", "text": "Close."}],
            "chapters": [
                {
                    "chapter": 4,
                    "title": "The Evil Eye",
                    "segments": [
                        {"id": "s2", "content_type": "header", "source_ref": "page 1", "text": "Chapter Four. The Evil Eye."},
                        {"id": "s3", "content_type": "author", "source_ref": "page 1", "text": "The Evil Eye. One evening a woman walked home."},
                    ],
                }
            ],
            "metadata": {"total_segments": 2},
        }
        ledger = {
            "source_format": "epub",
            "pages": [{"page": 1, "action": "kept", "section": "chapter-4", "narrated": True}],
        }
        errors = validate_script(script, ledger)
        self.assertTrue(
            any("duplicates its title" in e for e in errors),
            f"Expected duplicate-title error, got: {errors}",
        )


if __name__ == "__main__":
    unittest.main()
