"""Issue #218 RED tests: prep must ship a valid, legible, complete package.

Written before any production change. Each test names one behavior the shipped
job 8c1ed588 got wrong.
"""

from __future__ import annotations

import io
import re
import uuid
import zipfile

import pytest
from PIL import Image, ImageDraw, ImageStat
from test_prep import _stub_prep_worker, make_test_pdf

from package_contract.contract import (
    PACKAGE_INVALID,
    Violation,
    cross_reference_errors,
)
from worker.prep import cover as cover_mod
from worker.prep import structure
from worker.prep import worker as worker_mod
from worker.prep.epub_builder import build_epub as _build_epub
from worker.prep.narrator_script import _chapter_header, build_narrator_script
from worker.prep.textutils import collapse_spaced_letters, has_spaced_letter_debris


def _pages(*specs):
    return [
        {"page": n, "text": text, "action": "kept", "reason": "body text", "paragraphs": []}
        for n, text in specs
    ]


# ---------------------------------------------------------------------------
# Page coverage: contract requires every kept page to be referenced
# ---------------------------------------------------------------------------


def test_script_excludes_non_spoken_kept_pages_before_the_first_chapter():
    # Issue #257: kept non-spoken frontmatter stays in the EPUB/ledger but
    # is omitted from script.json; the contract only requires narrated pages.
    pages = _pages(
        (1, "Copyright page text that is long enough to narrate."),
        (2, "Chapter 1: Opening\n\nThe body text continues for a while here."),
    )
    chapters = [
        {
            "number": 1,
            "title": "Opening",
            "section": "chapter-1",
            "start_page": 2,
            "end_page": 2,
            "pages": [2],
        }
    ]
    fm_sections = {1: "frontmatter-copyright"}
    script = build_narrator_script(
        "j", "pdf", "f.pdf", "T", "A", "en", pages, chapters,
        fm_sections=fm_sections,
    )
    ledger = {
        "source_format": "pdf",
        "pages": [
            {"page": 1, "action": "kept", "reason": "copyright",
             "section": "frontmatter-copyright", "narrated": False},
            {"page": 2, "action": "kept", "reason": "body text",
             "section": "chapter-1", "narrated": True},
        ],
    }
    assert cross_reference_errors(script, ledger) == []
    narrated = " ".join(
        seg["text"] for ch in script["chapters"] for seg in ch["segments"]
    )
    assert "Copyright page text" not in narrated
    assert "The body text continues" in narrated


# ---------------------------------------------------------------------------
# One spoken chapter heading; no duplicated labels
# ---------------------------------------------------------------------------


def test_header_is_spoken_once_when_label_equals_title():
    ch = {
        "number": 1,
        "title": "Foreword",
        "label": "Foreword",
        "section": "section-foreword",
        "start_page": 1,
        "end_page": 1,
        "pages": [1],
    }
    assert _chapter_header(ch) == "Foreword."


def test_spaced_letter_heading_line_yields_no_label():
    assert structure.label_from_heading_line("To Be H E N W E a S K E D T H E") is None


def test_unreadable_label_is_not_spoken():
    ch = {
        "number": 2,
        "title": "The Poetry of Food",
        "label": "To Be H E N W E a S K E D T H E",
        "section": "chapter-2",
        "start_page": 2,
        "end_page": 2,
        "pages": [2],
    }
    header = _chapter_header(ch)
    assert "H E N" not in header
    assert header == "Chapter Two. The Poetry of Food."


# ---------------------------------------------------------------------------
# normalize_pages must remove the chapter heading from the body (old unit_lines)
# ---------------------------------------------------------------------------


def test_normalize_pages_removes_the_chapter_heading_from_body():
    from worker.prep.cleanup import remove_chapter_headings

    page = {
        "page": 1,
        "text": "CHAPTER ONE\nTHE POETRY OF FOOD\n\nThis is the body text and it is long enough to narrate.\n",
    }
    chapters = [
        {
            "number": 1,
            "title": "The Poetry of Food",
            "section": "chapter-1",
            "start_page": 1,
            "end_page": 1,
            "pages": [1],
        }
    ]
    normalized, notes = remove_chapter_headings([page], chapters)
    assert "THE POETRY OF FOOD" not in normalized[0]["text"]
    assert "This is the body text" in normalized[0]["text"]
    assert any(n[0] == "heading-removed" for n in notes)


# ---------------------------------------------------------------------------
# Garbage heading text must not survive into titles or duplicated body text
# ---------------------------------------------------------------------------


def test_spaced_letter_heading_is_not_used_as_chapter_title():
    assert structure.heading_title(["To Be H E N W E a S K E D T H E"]) == ""


def test_merged_heading_prefix_is_stripped_from_body():
    from worker.prep.cleanup import remove_chapter_headings

    text = ("PRESERVATION WITHOUT NUTRIENT LOSS A N N I N G O R F R E E Z I N G . "
            "W I T H F E W exceptions, these seem to be our only choices.")
    page = {"page": 1, "text": text, "paragraphs": [text]}
    ch = {
        "number": 1,
        "title": "Preservation Without Nutrient Loss",
        "section": "section-introduction",
        "start_page": 1,
        "end_page": 1,
        "pages": [1],
    }
    cleaned, _ = remove_chapter_headings([page], [ch])
    assert cleaned[0]["text"].startswith("exceptions,")
    assert "PRESERVATION" not in cleaned[0]["text"]


# ---------------------------------------------------------------------------
# Real metadata: never publish the Unknown placeholders
# ---------------------------------------------------------------------------


def test_unknown_metadata_is_rejected():
    with pytest.raises(ValueError, match="Unknown Title"):
        worker_mod.require_known_metadata("Unknown Title", "Author")
    with pytest.raises(ValueError, match="Unknown Author"):
        worker_mod.require_known_metadata("Title", "Unknown Author")
    assert worker_mod.require_known_metadata("Preserving Food", "Isea Jensen") is None


def test_process_job_fails_instead_of_shipping_unknown_metadata(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(make_test_pdf())
    worker = _stub_prep_worker(tmp_path, out)
    with pytest.raises(ValueError, match="Unknown Title"):
        worker.process_job(
            {
                "job_id": "j-unknown",
                "input_format": "pdf",
                "input_url": f"file://{pdf}",
                "metadata": {},
            }
        )
    assert not (out / "manifest.json").exists()


# ---------------------------------------------------------------------------
# Computed validation flags, not literals
# ---------------------------------------------------------------------------


def test_validation_flags_follow_the_checks():
    flags = worker_mod.compute_validation_flags(
        ledger_errors=["ledger gap"],
        script_errors=[],
        epub_errors=["bad opf"],
        abbyy_used=False,
        ocr_used=True,
    )
    assert flags["page_parity"] is False
    assert flags["epub_valid"] is False
    assert flags["script_valid"] is True
    assert flags["abbyy_used"] is False
    assert flags["ocr_used"] is True
    assert flags["validated_at"]

    good = worker_mod.compute_validation_flags([], [], [], False, False)
    assert good["page_parity"] is True
    assert good["epub_valid"] is True
    assert good["script_valid"] is True


def test_process_job_manifest_flags_are_computed(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(make_test_pdf())
    worker = _stub_prep_worker(tmp_path, out)
    package = worker.process_job(
        {
            "job_id": "j-flags",
            "input_format": "pdf",
            "input_url": f"file://{pdf}",
            "metadata": {"title": "T", "author": "A"},
        }
    )
    validation = package["manifest"]["validation"]
    assert validation["page_parity"] is True
    assert validation["epub_valid"] is True
    assert validation["script_valid"] is True


# ---------------------------------------------------------------------------
# Prep-side contract gate: never publish a package that fails validation
# ---------------------------------------------------------------------------


def test_contract_gate_blocks_publish_and_completion(tmp_path, monkeypatch):
    out = tmp_path / "out"
    out.mkdir()
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(make_test_pdf())

    class RecordingHttp:
        def __init__(self):
            self.calls = []

        def post(self, url, headers=None, json=None, timeout=None):
            self.calls.append(url)
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def get(self, url, headers=None, timeout=None, stream=None):
            return type(
                "R",
                (),
                {
                    "status_code": 200,
                    "content": b"",
                    "raise_for_status": lambda self=None: None,
                    "json": lambda self=None: {"status": "submitted"},
                },
            )()

    http = RecordingHttp()
    worker = _stub_prep_worker(tmp_path, out, http=http)
    monkeypatch.setattr(
        worker_mod,
        "validate_package_files",
        lambda files: [Violation(PACKAGE_INVALID, "kept page 1 is not referenced")],
        raising=False,
    )
    with pytest.raises(ValueError, match="package validation failed"):
        worker.process_job(
            {
                "job_id": "j-invalid",
                "input_format": "pdf",
                "input_url": f"file://{pdf}",
                "metadata": {"title": "T", "author": "A"},
            }
        )
    assert not (out / "manifest.json").exists()
    assert not any("/complete" in url for url in http.calls)


# ---------------------------------------------------------------------------
# Legible cover: lift crushed shadow detail in an extracted cover
# ---------------------------------------------------------------------------


def test_extracted_cover_shadow_detail_is_lifted():
    img = Image.new("RGB", (80, 80), (0, 0, 0))
    for x in range(20, 60):
        for y in range(20, 60):
            img.putpixel((x, y), (40, 40, 40))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=100)

    enhanced = Image.open(io.BytesIO(cover_mod.enhance_cover_legibility(buf.getvalue()))).convert("L")
    before = Image.open(io.BytesIO(buf.getvalue())).convert("L")
    assert ImageStat.Stat(enhanced).stddev > 2 * ImageStat.Stat(before).stddev


# ---------------------------------------------------------------------------
# Rebuilt #218 fixes: real UUID, spaced-letter segmentation backed by the real
# dictionaries, heading cleanup, local cover contrast, package text gate.
# No word list is defined in this file: segmentation tests use the real
# dictionaries prep uses (pyspellchecker's corpus / distro word lists).
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Real UUID identifier + validator (commit 1)
# ---------------------------------------------------------------------------


_OPF_ID_RE = re.compile(r'<dc:identifier[^>]*>([^<]+)</dc:identifier>')
_NCX_UID_RE = re.compile(r'<meta name="dtb:uid" content="([^"]+)"')


def _minimal_epub(title: str = "Preserving Food Without Freezing", author: str = "Isea Jensen",
                  language: str = "en") -> bytes:
    pages = [{"page": 1, "text": "Body text for this book is here."}]
    chapters = [{"number": 1, "title": "Chapter One", "section": "chapter-1", "pages": [1]}]
    return _build_epub(title, author, language, pages, chapters)


def _epub_entry(epub: bytes, suffix: str) -> str:
    with zipfile.ZipFile(io.BytesIO(epub)) as zf:
        name = next(n for n in zf.namelist() if n.endswith(suffix))
        return zf.read(name).decode("utf-8")


def _rewrite_epub(epub: bytes, replacements: dict[str, str]) -> bytes:
    src = zipfile.ZipFile(io.BytesIO(epub))
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as dst:
        for info in src.infolist():
            blob = replacements.get(info.filename, src.read(info.filename))
            if info.filename == "mimetype":
                dst.writestr(zipfile.ZipInfo("mimetype"), blob, zipfile.ZIP_STORED)
            else:
                dst.writestr(info.filename, blob)
    return buf.getvalue()


def test_epub_identifier_is_real_uuid_and_matches_ncx():
    epub = _minimal_epub()
    opf = _epub_entry(epub, ".opf")
    ncx = _epub_entry(epub, ".ncx")
    opf_id = _OPF_ID_RE.search(opf).group(1)
    ncx_uid = _NCX_UID_RE.search(ncx).group(1)
    assert opf_id.startswith("urn:uuid:")
    uuid.UUID(opf_id[len("urn:uuid:"):])
    assert opf_id == ncx_uid
    assert worker_mod.validate_epub_bytes(epub) == []


def test_epub_identifier_is_deterministic():
    first = _OPF_ID_RE.search(_epub_entry(_minimal_epub(), ".opf")).group(1)
    second = _OPF_ID_RE.search(_epub_entry(_minimal_epub(), ".opf")).group(1)
    other = _OPF_ID_RE.search(_epub_entry(_minimal_epub(title="Another Book"), ".opf")).group(1)
    assert first == second
    assert first != other


def test_validate_epub_rejects_slug_identifier():
    epub = _minimal_epub()
    slug = "urn:uuid:Preserving-Food-Isea-Jensen"
    opf = _epub_entry(epub, ".opf")
    ncx = _epub_entry(epub, ".ncx")
    old_id = _OPF_ID_RE.search(opf).group(1)
    fixed = _rewrite_epub(epub, {
        "OEBPS/content.opf": opf.replace(old_id, slug),
        "OEBPS/toc.ncx": ncx.replace(old_id, slug),
    })
    errors = worker_mod.validate_epub_bytes(fixed)
    assert any("not a valid UUID" in e for e in errors)


def test_validate_epub_rejects_mismatched_ncx_uid():
    epub = _minimal_epub()
    ncx = _epub_entry(epub, ".ncx")
    other = "urn:uuid:" + str(uuid.uuid4())
    fixed = _rewrite_epub(epub, {"OEBPS/toc.ncx": _NCX_UID_RE.sub(
        f'<meta name="dtb:uid" content="{other}"', ncx)})
    errors = worker_mod.validate_epub_bytes(fixed)
    assert any("dtb:uid does not match" in e for e in errors)


# ---------------------------------------------------------------------------
# OCR spaced-letter runs collapse into words, never one blob (commit 2)
# ---------------------------------------------------------------------------



def test_spaced_letters_uppercase_multiword_preserves_word_boundaries():
    text = "E  H E N  W E  A S K E D  T H E  R E A D E R S"
    out = collapse_spaced_letters(text)
    assert out == "E HEN WE ASKED THE READERS"
    assert "EHENWEASKEDTHEREADERS" not in out


def test_spaced_letters_lowercase_run_segments_into_words():
    assert collapse_spaced_letters("m e t h o d s o f food preservation") == (
        "methods of food preservation"
    )


def test_spaced_letters_short_debris_is_left_for_debris_removal():
    # 'G A M' / 'N A R' are scanner debris (#218 evidence); joining them to
    # 'GAM' / 'NAR' would hide them from drop_scanner_debris.
    from worker.prep.cleanup import normalize_pages

    assert collapse_spaced_letters("G A M") == "G A M"
    assert collapse_spaced_letters("N A R") == "N A R"
    normalized, _ = normalize_pages([{
        "page": 1,
        "text": "Food G A M preservation N A R works well and keeps for months.",
    }])
    assert "GAM" not in normalized[0]["text"] and "NAR" not in normalized[0]["text"]
    assert "G A M" not in normalized[0]["text"]


def test_spaced_letters_do_not_touch_contractions_and_hyphenated_words():
    for text in ("it's a T-shirt", "that's a U-turn", "he's a B-movie actor", "wasn't I a T-shirt wearer"):
        assert collapse_spaced_letters(text) == text
        assert not has_spaced_letter_debris("wasn't I a T-shirt wearer")


def test_spaced_letters_segment_common_phrases():
    assert collapse_spaced_letters("T H E A R T O F") == "THE ART OF"
    assert collapse_spaced_letters("T H I S I S A T E S T") == "THIS IS A TEST"
    assert collapse_spaced_letters("m e t h o d s o f") == "methods of"


def test_spaced_letters_leaves_initials_and_single_words_alone():
    text = "J. R. R. Tolkien wrote that I am a reader."
    assert collapse_spaced_letters(text) == text


def test_spaced_letters_long_unknown_run_is_not_glued_into_a_blob():
    text = "X Q Z W K V B D F J M N P T R S L"
    assert collapse_spaced_letters(text) == text


def test_join_lines_collapses_spaced_letters_before_whitespace_narrowing():
    from worker.prep import cleanup

    para = [{"text": "E  H E N  W E  A S K E D  T H E  R E A D E R S", "where": "pdf p.1", "indent": 0}]
    assert cleanup.join_lines(para, set(), []) == "E HEN WE ASKED THE READERS"


# ---------------------------------------------------------------------------
# Heading-label plausibility and duplicate heading guards (commit 3)
# ---------------------------------------------------------------------------


def test_garbage_book_line_does_not_trigger_a_section():
    from worker.prep.structure import find_headings

    units = [
        {
            "pdf_page": 1,
            "half": None,
            "text": "Book Came\n\nBody text of the section goes here and is long enough to be body.",
            "geom": None,
            "normalized": {},
        }
    ]
    heads = find_headings(units)
    assert not any(h.get("label", "").casefold() == "book came" for h in heads)


def test_valid_book_division_still_splits():
    from worker.prep.structure import find_headings

    units = [
        {
            "pdf_page": 1,
            "half": None,
            "text": "BOOK ONE\n\nTHE OPENING\n\nThis body text is long enough to count as content here.",
            "geom": None,
            "normalized": {},
        }
    ]
    heads = find_headings(units)
    assert any(h.get("label") == "Book One" for h in heads)


def test_foreword_subtitle_is_not_duplicated_in_body():
    from worker.prep.cleanup import remove_chapter_headings

    page = {
        "page": 1,
        "text": "Foreword to the New Edition\n\nBody text of the foreword goes here.",
        "paragraphs": ["Foreword to the New Edition", "Body text of the foreword goes here."],
    }
    ch = {
        "number": 1,
        "title": "Foreword",
        "label": "Foreword",
        "section": "section-foreword",
        "start_page": 1,
        "end_page": 1,
        "pages": [1],
    }
    cleaned, _ = remove_chapter_headings([page], [ch])
    assert "Foreword to the New Edition" not in cleaned[0]["text"]
    assert "Body text" in cleaned[0]["text"]


def test_foreword_subtitle_is_not_spoken_twice():
    pages = _pages((1, "Foreword to the New Edition\n\nBody text of the foreword."))
    chapters = [
        {
            "number": 1,
            "title": "Foreword",
            "label": "Foreword",
            "section": "section-foreword",
            "start_page": 1,
            "end_page": 1,
            "pages": [1],
        }
    ]
    script = build_narrator_script("j", "pdf", "f.pdf", "T", "A", "en", pages, chapters)
    texts = [s["text"] for ch in script["chapters"] for s in ch["segments"]]
    assert texts.count("Foreword.") == 1
    assert not any("Foreword to the New Edition" in t for t in texts)


def test_frontmatter_headings_are_left_intact():
    from worker.prep.cleanup import remove_chapter_headings

    page = {
        "page": 1,
        "text": "Foreword\n\nForeword to the New Edition\n\nBody text.",
        "paragraphs": ["Foreword", "Foreword to the New Edition", "Body text."],
    }
    ch = {
        "number": 0,
        "title": "Frontmatter",
        "section": "frontmatter",
        "start_page": 1,
        "end_page": 1,
        "pages": [1],
        "frontmatter": True,
    }
    cleaned, _ = remove_chapter_headings([page], [ch])
    assert "Foreword to the New Edition" in cleaned[0]["text"]


# ---------------------------------------------------------------------------
# Local luminance contrast enhancement for multi-panel dark covers (commit 4)
# ---------------------------------------------------------------------------


def test_local_cover_enhancement_recovers_dark_panels_and_keeps_bright_panel():
    w, h = 240, 320
    img = Image.new("RGB", (w, h), (14, 24, 20))          # dark green panel
    draw = ImageDraw.Draw(img)
    for y in range(24, 190, 26):                          # low-contrast lettering
        draw.rectangle([24, y, w - 24, y + 8], fill=(40, 48, 44))
    draw.rectangle([0, 190, w, 232], fill=(16, 18, 34))   # dark blue panel
    for y in range(200, 230, 10):
        draw.rectangle([24, y, w - 24, y + 4], fill=(30, 34, 60))
    draw.rectangle([0, 232, w, h], fill=(236, 232, 222))  # bright panel
    for y in range(244, h - 8, 22):
        draw.rectangle([24, y, w - 48, y + 6], fill=(18, 18, 18))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=95)

    enhanced = Image.open(io.BytesIO(cover_mod.enhance_cover_legibility(buf.getvalue())))
    before = Image.open(io.BytesIO(buf.getvalue())).convert("L")
    after = enhanced.convert("L")

    dark_before = ImageStat.Stat(before.crop((0, 0, w, 190)))
    dark_after = ImageStat.Stat(after.crop((0, 0, w, 190)))
    assert dark_after.stddev[0] > 1.5 * dark_before.stddev[0]

    blue_before = ImageStat.Stat(before.crop((0, 190, w, 232)))
    blue_after = ImageStat.Stat(after.crop((0, 190, w, 232)))
    assert blue_after.stddev[0] > 1.5 * blue_before.stddev[0]

    # Bright panel stays legible: paper still light, dark lettering still dark.
    import numpy as np

    bright_after = np.asarray(after.crop((0, 232, w, h)), dtype=float)
    assert bright_after.mean() > 150
    assert (bright_after > 180).mean() > 0.4
    assert (bright_after < 120).mean() > 0.02


# ---------------------------------------------------------------------------
# EPUB text-quality gate rejects residual spaced-letter debris (commit 5)
# ---------------------------------------------------------------------------


def _epub_with_body(text: str) -> bytes:
    pages = [{"page": 1, "text": text}]
    chapters = [{"number": 1, "title": "Chapter One", "section": "chapter-1", "pages": [1]}]
    return _build_epub("Preserving Food", "Isea Jensen", "en", pages, chapters)


def test_validate_epub_rejects_spaced_letter_debris():
    epub = _epub_with_body("E H E N W E A S K E D T H E R E A D E R S and more text.")
    errors = worker_mod.validate_epub_bytes(epub)
    assert any("spaced-letter OCR debris" in e for e in errors)


def test_validate_epub_allows_clean_text_and_three_letter_debris():
    assert worker_mod.validate_epub_bytes(_epub_with_body("Clean narration text here.")) == []
    short = _epub_with_body("A short G A M and N A R fragment.")
    assert worker_mod.validate_epub_bytes(short) == []

def test_spaced_letter_segmentation_uses_the_book_vocabulary():
    # A word the real dictionary may not carry still segments when the book
    # itself uses it inline.
    from worker.prep import textutils

    run = "q v x z q v x"
    assert textutils.collapse_spaced_letters(run) == run
    assert textutils.collapse_spaced_letters("the " + run + " met", {"qvxzqvx"}) == "the qvxzqvx met"


def test_spaced_letter_segmentation_fails_loudly_without_a_real_dictionary(monkeypatch, tmp_path):
    """#227: a missing dictionary is a failed job, never an invented fallback list."""
    import builtins

    from worker.prep import dicts, textutils

    real_import = builtins.__import__

    def no_spellchecker(name, *args, **kwargs):
        if name == "spellchecker":
            raise ImportError("pyspellchecker not installed")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_spellchecker)
    monkeypatch.setattr(textutils, "_SPELLCHECKER", None)
    monkeypatch.setenv("AUDIOBOOK_DICT_DIR", str(tmp_path / "no-dicts"))
    dicts._words.cache_clear()
    try:
        with pytest.raises(textutils.SpacedLetterDictionaryError, match="dictionary unavailable"):
            textutils.collapse_spaced_letters("m e t h o d s o f food")
    finally:
        dicts._words.cache_clear()


def test_normalized_body_keeps_collapsed_spaced_letter_words():
    from worker.prep.cleanup import normalize_pages

    page = {"page": 1, "text": "The title said E H E N W E A S K E D T H E R E A D E R S here.\n"}
    normalized, _ = normalize_pages([page])
    assert "E HEN WE ASKED THE READERS" in normalized[0]["text"]


def test_production_code_defines_no_common_words_list():
    from pathlib import Path

    prep = Path(__file__).resolve().parents[1]
    for path in prep.glob("*.py"):
        assert "_COMMON_WORDS" not in path.read_text(), path


def _process_pdf_job(tmp_path, pages_lines, job_id, language=None):
    import fitz
    from test_prep import _stub_prep_worker

    out = tmp_path / "out"
    out.mkdir()
    doc = fitz.open()
    for lines in pages_lines:
        page = doc.new_page()
        y = 72
        for line in lines:
            page.insert_text((72, y), line, fontsize=11)
            y += 16
    pdf = tmp_path / "book.pdf"
    pdf.write_bytes(doc.tobytes())
    metadata = {"title": "A Real Title", "author": "A Real Author"}
    if language:
        metadata["language"] = language
    worker = _stub_prep_worker(tmp_path, out)
    return worker.process_job({
        "job_id": job_id,
        "input_format": "pdf",
        "input_url": f"file://{pdf}",
        "metadata": metadata,
    })


def _epub_body_text(package) -> str:
    with zipfile.ZipFile(io.BytesIO(package["epub"])) as zf:
        return " ".join(
            " ".join(re.sub(r"<[^>]+>", " ", zf.read(n).decode("utf-8")).split())
            for n in zf.namelist()
            if n.endswith(".xhtml") and "nav" not in n and "cover" not in n
        )


def test_multiline_book_phrase_heading_is_removed_from_body_and_spoken_once(tmp_path):
    package = _process_pdf_job(
        tmp_path,
        [["HOW THIS", "BOOK CAME", "TO BE", "",
          "When we asked the readers what they wanted from this book they told us many things."]],
        "j-218-bookcame",
    )
    body = _epub_body_text(package)
    assert "HOW THIS" not in body and "BOOK CAME" not in body
    assert "When we asked the readers" in body
    assert body.count("How This Book Came to Be") <= 2
    assert "How This. How This" not in body


def test_foreword_subtitle_is_removed_on_the_live_prep_path(tmp_path):
    package = _process_pdf_job(
        tmp_path,
        [["Foreword", "Foreword to the New Edition", "",
          "Body text of the foreword goes here and continues for a while longer."]],
        "j-218-foreword",
    )
    body = _epub_body_text(package)
    assert "Foreword to the New Edition" not in body
    assert "Body text of the foreword" in body


def test_epub_validation_errors_fail_the_prep_job(tmp_path, monkeypatch):
    from worker.prep import worker as worker_mod

    monkeypatch.setattr(
        worker_mod, "validate_epub_bytes",
        lambda data: ["EPUB OEBPS/chapter-1.xhtml contains spaced-letter OCR debris"],
    )
    with pytest.raises(ValueError, match="EPUB validation failed"):
        _process_pdf_job(
            tmp_path,
            [["Chapter One", "", "The body text is long enough to narrate properly here."]],
            "j-218-epubgate",
        )
    assert not (tmp_path / "out" / "manifest.json").exists()
