"""Tests for the book-package contract (issue #126, deliverables 1-4 and 7).

Pure-logic tests: no database, no Redis, no network. The coordinator-side
admission-gate tests (HTTP surface, queue behaviour) live in
coordinator/tests/test_admission.py.

Contract sources:
- docs/reference/book-package.md (manifest shape, Validation section)
- issue #126 body (deliverables 1-4, acceptance criteria)
- issue #75 (pronunciation inventory input schema v0.1: entries[].segment_ids)
"""

import hashlib
import json
from pathlib import Path

import pytest

from package_contract.contract import PACKAGE_INVALID
from package_contract import (
    ARTIFACT_LOGICAL_NAMES,
    MANIFEST_VERSION,
    QUALITY_PROFILES,
    SUPPORTED_MANIFEST_VERSIONS,
    Violation,
    build_manifest,
    chapter_consistency_errors,
    cross_reference_errors,
    pronunciation_errors,
    validate_package_dir,
    validate_package_files,
)
from worker.prep.epub_builder import build_epub


def _sha(content) -> str:
    if isinstance(content, str):
        content = content.encode("utf-8")
    return hashlib.sha256(content).hexdigest()


def _codes(violations):
    return {v.code for v in violations}


# ---------------------------------------------------------------------------
# Fixtures: minimal valid artifacts
# ---------------------------------------------------------------------------

def make_ebook_epub(chapters=None, pages=None, fm_sections=None):
    """A real EPUB built by the prep builder, so chapter checks parse it."""
    chapters = chapters if chapters is not None else [
        {
            "number": 1,
            "title": "Chapter One",
            "section": "ch1",
            "start_page": 1,
            "end_page": 1,
            "pages": [1],
        }
    ]
    pages = pages if pages is not None else [
        {"page": 1, "text": "This is body text from page one.", "action": "kept"}
    ]
    return build_epub(
        "Test Book", "Test Author", "en", pages, chapters,
        fm_sections=fm_sections,
    )


def make_script(page_ref="page 1", chapter_ref="pages 1-1"):
    return {
        "book_id": "job-1",
        "job_id": "job-1",
        "title": "Test Book",
        "author": "Test Author",
        "source_format": "pdf",
        "source_file": "test.pdf",
        "language": "en",
        "chapters": [
            {
                "chapter": 1,
                "title": "Chapter One",
                "section": "ch1",
                "source_ref": chapter_ref,
                "segments": [
                    {
                        "id": "seg-001",
                        "text": "This is the chapter header.",
                        "source_ref": page_ref,
                        "section": "ch1",
                        "content_type": "header",
                    },
                    {
                        "id": "seg-002",
                        "text": "This is body text from page one.",
                        "source_ref": page_ref,
                        "section": "ch1",
                        "content_type": "author",
                    },
                ],
            }
        ],
        "opening_credits": [
            {
                "id": "seg-000",
                "text": "This is Test Book, written by Test Author.",
                "source_ref": "credits",
                "section": "opening-credits",
                "content_type": "credits",
            }
        ],
        "closing_credits": [
            {
                "id": "seg-999",
                "text": "This is the end of Test Book, written by Test Author.",
                "source_ref": "credits",
                "section": "closing-credits",
                "content_type": "credits",
            }
        ],
        "metadata": {
            "total_segments": 4,
            "total_chapters": 1,
            "total_pages": 1,
            "narrated_pages": 1,
            "estimated_word_count": 20,
            "estimated_duration_minutes": 1,
            "created_at": "2026-12-06T00:00:00Z",
        },
    }


def make_ledger(fmt="pdf", total_pages=1, kept_actions=None):
    """A ledger whose every page/item is kept by default."""
    if kept_actions is None:
        kept_actions = ["kept"] * total_pages
    if fmt == "pdf":
        entries = [
            {"page": i + 1, "action": act, "reason": "body text", "section": "ch1"}
            for i, act in enumerate(kept_actions)
        ]
        return {
            "source_format": "pdf",
            "source_file": "test.pdf",
            "total_pages": total_pages,
            "pages": entries,
            "structure": [
                {
                    "section": "ch1",
                    "title": "Chapter One",
                    "pages": list(range(1, total_pages + 1)),
                }
            ],
            "created_at": "2026-12-06T00:00:00Z",
            "summary": {
                "total": total_pages,
                "kept": kept_actions.count("kept"),
                "skipped": kept_actions.count("skipped"),
                "skipped_breakdown": {},
            },
        }
    entries = [
        {
            "item": f"OEBPS/ch{i + 1:03d}.xhtml",
            "action": act,
            "reason": "body text",
            "section": "ch1",
        }
        for i, act in enumerate(kept_actions)
    ]
    return {
        "source_format": "epub",
        "source_file": "test.epub",
        "total_items": total_pages,
        "items": entries,
        "structure": [
            {
                "section": "ch1",
                "title": "Chapter One",
                "items": [e["item"] for e in entries],
            }
        ],
        "created_at": "2026-12-06T00:00:00Z",
        "summary": {
            "total": total_pages,
            "kept": kept_actions.count("kept"),
            "skipped": kept_actions.count("skipped"),
            "skipped_breakdown": {},
        },
    }


def make_pronunciations(segment_ids=("seg-002",)):
    return {
        "version": "0.1",
        "narrator_primary_language": "eng",
        "entries": [
            {
                "class": "proper_noun",
                "string": "Wolfsbane",
                "language_guess": "eng",
                "occurrences": len(segment_ids),
                "segment_ids": list(segment_ids),
                "pages": [1],
                "excerpt": "...wolfsbane...",
            }
        ],
    }


def make_package_files(fmt="pdf", script=None, ledger=None, pronunciations=None, epub=None):
    """In-memory package files (as prep assembles them), minus manifest.json."""
    script = script if script is not None else make_script()
    ledger = ledger if ledger is not None else make_ledger(fmt=fmt)
    files = {
        "book.epub": epub if epub is not None else make_ebook_epub(),
        "script.json": json.dumps(script),
        "page-ledger.json": json.dumps(ledger),
        "metadata.json": json.dumps({"title": "Test Book", "author": "Test Author"}),
        "llm-analysis.json": json.dumps({}),
        "cover.jpg": b"\xff\xd8\xff\xe0fake-jpeg",
    }
    if pronunciations is not None:
        files["pronunciations.json"] = json.dumps(pronunciations)
    return files


def make_manifest(files, **overrides):
    """A manifest matching docs/reference/book-package.md + issue #126 D1."""
    manifest = {
        "package_id": "pkg-1",
        "job_id": "job-1",
        "version": MANIFEST_VERSION,
        "created_at": "2026-12-06T00:00:00Z",
        "quality_profile": "high",
        "source": {"format": "pdf", "url": "file:///src/test.pdf", "page_count": 1},
        "book": {"title": "Test Book", "author": "Test Author", "language": "en"},
        "cover": {"source": "extracted"},
        "artifacts": {
            ARTIFACT_LOGICAL_NAMES[fn]: fn
            for fn in files
            if fn in ARTIFACT_LOGICAL_NAMES
        },
        "checksums": {fn: _sha(content) for fn, content in files.items()},
        "statistics": {
            "total_pages": 1,
            "kept_pages": 1,
            "skipped_pages": 0,
            "total_segments": 4,
            "total_chapters": 1,
            "word_count": 20,
            "estimated_duration_minutes": 1,
        },
        "validation": {
            "page_parity": True,
            "epub_valid": True,
            "script_valid": True,
            "cross_references": True,
            "validated_at": "2026-12-06T00:00:00Z",
        },
    }
    manifest.update(overrides)
    return manifest


def write_package(tmp_path, files, manifest, name="package"):
    d = tmp_path / name
    d.mkdir()
    for fn, content in files.items():
        mode = "w" if isinstance(content, str) else "wb"
        (d / fn).write_text(content) if mode == "w" else (d / fn).write_bytes(content)
    (d / "manifest.json").write_text(json.dumps(manifest))
    return d


# ---------------------------------------------------------------------------
# validate_package_files / validate_package_dir — the admission gate core
# ---------------------------------------------------------------------------

class TestValidatePackageValid:
    def test_valid_pdf_package_has_no_violations(self):
        files = make_package_files()
        assert validate_package_files({**files, "manifest.json": json.dumps(make_manifest(files))}) == []

    def test_valid_package_dir_has_no_violations(self, tmp_path):
        files = make_package_files()
        d = write_package(tmp_path, files, make_manifest(files))
        assert validate_package_dir(d) == []

    def test_valid_epub_package_has_no_violations(self):
        # EPUB ledger (items/href) with page-numbered script refs resolves
        # positionally: the EPUB parser numbers spine items 1..N in order and
        # the ledger preserves that order (page-ledger.md: "no gaps or duplicates").
        files = make_package_files(fmt="epub", ledger=make_ledger("epub", 1))
        manifest = make_manifest(files)
        manifest["source"]["format"] = "epub"
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_epub_package_with_href_refs_has_no_violations(self):
        ledger = make_ledger("epub", 1)
        script = make_script(page_ref="OEBPS/ch001.xhtml", chapter_ref="pages 1-1")
        files = make_package_files(fmt="epub", script=script, ledger=ledger)
        manifest = make_manifest(files)
        manifest["source"]["format"] = "epub"
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []


class TestValidatePackageNotFound:
    def test_missing_directory_is_package_not_found(self, tmp_path):
        violations = validate_package_dir(tmp_path / "nope")
        assert _codes(violations) == {"package_not_found"}

    def test_path_is_a_file_is_package_not_found(self, tmp_path):
        f = tmp_path / "plain.epub"
        f.write_bytes(b"PK\x03\x04")
        assert _codes(validate_package_dir(f)) == {"package_not_found"}


class TestValidatePackageIncomplete:
    def test_missing_manifest_is_package_incomplete(self, tmp_path):
        files = make_package_files()
        d = tmp_path / "package"
        d.mkdir()
        for fn, content in files.items():
            (d / fn).write_text(content) if isinstance(content, str) else (d / fn).write_bytes(content)
        assert _codes(validate_package_dir(d)) == {"package_incomplete"}

    @pytest.mark.parametrize(
        "logical,fn",
        [
            ("epub", "book.epub"),
            ("script", "script.json"),
            ("page_ledger", "page-ledger.json"),
            ("cover", "cover.jpg"),
            ("metadata", "metadata.json"),
            ("llm_analysis", "llm-analysis.json"),
        ],
    )
    def test_missing_required_artifact_file_is_package_incomplete(self, tmp_path, logical, fn):
        files = make_package_files()
        if fn not in files:
            pytest.skip(f"{fn} not in base fixture")
        manifest = make_manifest(files)
        del files[fn]
        # manifest still lists the artifact and its checksum: the FILE is gone
        assert "package_incomplete" in _codes(validate_package_files({**files, "manifest.json": json.dumps(manifest)}))

    def test_required_artifact_absent_from_map_is_package_incomplete(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["artifacts"]["script"]
        assert "package_incomplete" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_missing_checksums_map_is_package_incomplete(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["checksums"]
        assert "package_incomplete" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_missing_artifacts_map_is_package_incomplete(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["artifacts"]
        assert "package_incomplete" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )


class TestValidatePackageCorrupt:
    def test_broken_manifest_json_is_package_corrupt(self, tmp_path):
        files = make_package_files()
        d = write_package(tmp_path, files, make_manifest(files), name="pkg-broken")
        (d / "manifest.json").write_text("{not json")
        assert _codes(validate_package_dir(d)) == {"package_corrupt"}

    def test_checksum_mismatch_is_package_corrupt(self):
        files = make_package_files()
        manifest = make_manifest(files)
        manifest["checksums"]["script.json"] = "0" * 64
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_unchecksummed_artifact_is_package_corrupt(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["checksums"]["book.epub"]
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_broken_script_json_is_package_corrupt(self):
        files = make_package_files()
        files["script.json"] = "{not json"
        manifest = make_manifest(files)
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_broken_optional_json_artifact_is_package_corrupt(self):
        files = make_package_files()
        files["cleanup-log.json"] = json.dumps([{"page": 1}])
        manifest = make_manifest(files)
        files["cleanup-log.json"] = "[broken"
        manifest = make_manifest(files)  # checksum recomputed over the broken content
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )


class TestValidatePackageVersion:
    @pytest.mark.parametrize("version", ["0.9", "2.0", "1", "v1.0"])
    def test_unsupported_version_is_package_version_unsupported(self, version):
        files = make_package_files()
        manifest = make_manifest(files, version=version)
        violations = validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        assert _codes(violations) == {"package_version_unsupported"}

    def test_missing_version_is_package_version_unsupported(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["version"]
        assert "package_version_unsupported" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_supported_versions_constant_matches_manifest_version(self):
        assert MANIFEST_VERSION in SUPPORTED_MANIFEST_VERSIONS


class TestValidatePackageProfile:
    def test_unknown_quality_profile_is_package_invalid(self):
        files = make_package_files()
        manifest = make_manifest(files, quality_profile="turbo")
        assert "package_invalid" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_missing_quality_profile_is_package_invalid(self):
        files = make_package_files()
        manifest = make_manifest(files)
        del manifest["quality_profile"]
        assert "package_invalid" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_high_profile_requires_the_six_core_artifacts(self):
        assert set(QUALITY_PROFILES["high"]["required"]) == {
            "epub",
            "script",
            "page_ledger",
            "cover",
            "metadata",
            "llm_analysis",
        }


class TestValidatePackageCrossReferences:
    def test_unresolvable_page_ref_is_package_invalid(self):
        script = make_script(page_ref="page 99")
        files = make_package_files(script=script)
        manifest = make_manifest(files)
        violations = validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        assert "package_invalid" in _codes(violations)

    def test_kept_page_not_referenced_is_package_invalid(self):
        # ledger keeps 2 pages, script only references page 1
        ledger = make_ledger("pdf", 2)
        files = make_package_files(ledger=ledger)
        manifest = make_manifest(files)
        violations = validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        assert "package_invalid" in _codes(violations)

    def test_skipped_page_need_not_be_referenced(self):
        ledger = make_ledger("pdf", 2, kept_actions=["kept", "skipped"])
        files = make_package_files(ledger=ledger)
        manifest = make_manifest(files)
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_chapter_range_covers_kept_pages(self):
        ledger = make_ledger("pdf", 3)
        script = make_script(page_ref="page 1", chapter_ref="pages 1-3")
        files = make_package_files(script=script, ledger=ledger)
        manifest = make_manifest(files)
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_epub_out_of_range_page_ref_is_package_invalid(self):
        ledger = make_ledger("epub", 2)
        script = make_script(page_ref="page 5")
        files = make_package_files(fmt="epub", script=script, ledger=ledger)
        manifest = make_manifest(files)
        assert "package_invalid" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_non_narrated_kept_page_need_not_appear_in_script(self):
        # Issue #257: kept copyright/title/backmatter pages stay in the EPUB
        # and ledger but are not required in script.json.
        ledger = make_ledger("pdf", 2)
        ledger["pages"][0].update({
            "reason": "copyright",
            "section": "frontmatter-copyright",
            "narrated": False,
        })
        script = make_script(page_ref="page 2", chapter_ref="pages 2-2")
        assert cross_reference_errors(script, ledger) == []
        files = make_package_files(script=script, ledger=ledger)
        manifest = make_manifest(files)
        assert validate_package_files(
            {**files, "manifest.json": json.dumps(manifest)}
        ) == []

    def test_non_narrated_kept_page_inferred_from_section_without_flag(self):
        ledger = make_ledger("pdf", 2)
        ledger["pages"][0].update({
            "reason": "copyright",
            "section": "frontmatter-copyright",
        })
        script = make_script(page_ref="page 2", chapter_ref="pages 2-2")
        assert cross_reference_errors(script, ledger) == []

    def test_missing_narrated_page_fails_contract_and_package(self):
        ledger = make_ledger("pdf", 2)
        ledger["pages"][0].update({
            "reason": "body text",
            "section": "chapter-1",
            "narrated": True,
        })
        script = make_script(page_ref="page 2", chapter_ref="pages 2-2")
        errors = cross_reference_errors(script, ledger)
        assert any("page 1" in e for e in errors)
        files = make_package_files(script=script, ledger=ledger)
        manifest = make_manifest(files)
        violations = validate_package_files(
            {**files, "manifest.json": json.dumps(manifest)}
        )
        assert PACKAGE_INVALID in _codes(violations)

    def test_epub_non_narrated_kept_item_need_not_appear_in_script(self):
        ledger = make_ledger("epub", 2)
        ledger["items"][0].update({
            "reason": "title page",
            "section": "frontmatter-title",
            "narrated": False,
        })
        script = make_script(page_ref="page 2", chapter_ref="pages 2-2")
        assert cross_reference_errors(script, ledger) == []


class TestChapterConsistency:
    """Issue #259: narrated chapter count/order/titles agree across
    book.epub, script.json, and page-ledger.json."""

    @staticmethod
    def _artifacts():
        pages = [
            {"page": 1, "text": "THE TEST BOOK\n\nby\n\nTEST AUTHOR", "action": "kept"},
            {"page": 2, "text": "Chapter One\n\nThe first chapter body.", "action": "kept"},
            {"page": 3, "text": "More of the first chapter.", "action": "kept"},
            {"page": 4, "text": "Chapter Two\n\nThe second chapter body.", "action": "kept"},
            {"page": 5, "text": "INDEX\n\nArrival ........ 2", "action": "kept"},
        ]
        fm_sections = {1: "frontmatter-title", 5: "backmatter-index"}
        chapters = [
            {
                "number": 1,
                "title": "The Arrival",
                "section": "chapter-1",
                "start_page": 2,
                "end_page": 3,
                "pages": [2, 3],
            },
            {
                "number": 2,
                "title": "The Gate",
                "section": "chapter-2",
                "start_page": 4,
                "end_page": 4,
                "pages": [4],
            },
        ]
        ledger = {
            "source_format": "pdf",
            "source_file": "test.pdf",
            "total_pages": 5,
            "pages": [
                {"page": 1, "action": "kept", "reason": "title page",
                 "section": "frontmatter-title", "narrated": False},
                {"page": 2, "action": "kept", "reason": "body text",
                 "section": "chapter-1", "narrated": True},
                {"page": 3, "action": "kept", "reason": "body text",
                 "section": "chapter-1", "narrated": True},
                {"page": 4, "action": "kept", "reason": "body text",
                 "section": "chapter-2", "narrated": True},
                {"page": 5, "action": "kept", "reason": "index",
                 "section": "backmatter-index", "narrated": False},
            ],
            "structure": [
                {"section": "frontmatter-title", "title": "Title Page", "pages": [1]},
                {"section": "chapter-1", "number": 1, "title": "The Arrival",
                 "pages": [2, 3]},
                {"section": "chapter-2", "number": 2, "title": "The Gate",
                 "pages": [4]},
                {"section": "backmatter-index", "title": "Index", "pages": [5]},
            ],
            "summary": {
                "total": 5,
                "kept": 5,
                "skipped": 0,
                "skipped_breakdown": {},
            },
            "created_at": "2026-12-06T00:00:00Z",
        }
        script = {
            "book_id": "job-1",
            "job_id": "job-1",
            "title": "Test Book",
            "author": "Test Author",
            "source_format": "pdf",
            "source_file": "test.pdf",
            "language": "en",
            "chapters": [
                {
                    "chapter": 1,
                    "title": "The Arrival",
                    "section": "chapter-1",
                    "source_ref": "pages 2-3",
                    "segments": [
                        {"id": "seg-001", "text": "The Arrival.",
                         "source_ref": "page 2", "section": "chapter-1",
                         "content_type": "header"},
                    ],
                },
                {
                    "chapter": 2,
                    "title": "The Gate",
                    "section": "chapter-2",
                    "source_ref": "pages 4-4",
                    "segments": [
                        {"id": "seg-002", "text": "The Gate.",
                         "source_ref": "page 4", "section": "chapter-2",
                         "content_type": "header"},
                    ],
                },
            ],
            "opening_credits": [],
            "closing_credits": [],
            "metadata": {"total_segments": 2, "total_chapters": 2},
        }
        epub = make_ebook_epub(chapters=chapters, pages=pages, fm_sections=fm_sections)
        return epub, script, ledger, pages, chapters, fm_sections

    @staticmethod
    def _codes_for(epub, script, ledger):
        files = make_package_files(script=script, ledger=ledger, epub=epub)
        manifest = make_manifest(files)
        return _codes(validate_package_files({**files, "manifest.json": json.dumps(manifest)}))

    def test_valid_package_with_non_narrated_front_back_matter_passes(self):
        epub, script, ledger, *_ = self._artifacts()
        assert chapter_consistency_errors(epub, script, ledger) == []
        files = make_package_files(script=script, ledger=ledger, epub=epub)
        manifest = make_manifest(files)
        assert validate_package_files(
            {**files, "manifest.json": json.dumps(manifest)}
        ) == []

    def test_tampered_epub_chapter_count_fails(self):
        epub, script, ledger, pages, chapters, fm_sections = self._artifacts()
        tampered_epub = make_ebook_epub(
            chapters=chapters[:1], pages=pages, fm_sections=fm_sections
        )
        errors = chapter_consistency_errors(tampered_epub, script, ledger)
        assert errors and "chapter count mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(tampered_epub, script, ledger)

    def test_tampered_script_chapter_count_fails(self):
        epub, script, ledger, *_ = self._artifacts()
        script["chapters"].append(
            {
                "chapter": 3,
                "title": "Extra Chapter",
                "section": "chapter-3",
                "source_ref": "pages 4-4",
                "segments": [],
            }
        )
        errors = chapter_consistency_errors(epub, script, ledger)
        assert errors and "chapter count mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(epub, script, ledger)

    def test_tampered_ledger_chapter_count_fails(self):
        epub, script, ledger, *_ = self._artifacts()
        ledger["structure"] = [
            item for item in ledger["structure"] if item["section"] != "chapter-2"
        ]
        errors = chapter_consistency_errors(epub, script, ledger)
        assert errors and "chapter count mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(epub, script, ledger)

    def test_tampered_epub_chapter_order_fails(self):
        epub, script, ledger, pages, chapters, fm_sections = self._artifacts()
        reordered = [
            {**chapters[1], "pages": [2, 3], "start_page": 2, "end_page": 3},
            {**chapters[0], "pages": [4], "start_page": 4, "end_page": 4},
        ]
        tampered_epub = make_ebook_epub(
            chapters=reordered, pages=pages, fm_sections=fm_sections
        )
        errors = chapter_consistency_errors(tampered_epub, script, ledger)
        assert errors and "chapter order mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(tampered_epub, script, ledger)

    def test_tampered_script_chapter_order_fails(self):
        epub, script, ledger, *_ = self._artifacts()
        script["chapters"] = list(reversed(script["chapters"]))
        errors = chapter_consistency_errors(epub, script, ledger)
        assert errors and "chapter order mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(epub, script, ledger)

    def test_tampered_ledger_chapter_order_fails(self):
        epub, script, ledger, *_ = self._artifacts()
        chapter_indexes = [
            i for i, item in enumerate(ledger["structure"])
            if item["section"].startswith("chapter-")
        ]
        first, second = chapter_indexes
        ledger["structure"][first], ledger["structure"][second] = (
            ledger["structure"][second],
            ledger["structure"][first],
        )
        errors = chapter_consistency_errors(epub, script, ledger)
        assert errors and "chapter order mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(epub, script, ledger)

    def test_tampered_epub_chapter_title_fails(self):
        epub, script, ledger, pages, chapters, fm_sections = self._artifacts()
        renamed = [dict(chapters[0], title="Wrong Title"), chapters[1]]
        tampered_epub = make_ebook_epub(
            chapters=renamed, pages=pages, fm_sections=fm_sections
        )
        errors = chapter_consistency_errors(tampered_epub, script, ledger)
        assert errors and "chapter title mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(tampered_epub, script, ledger)

    def test_tampered_script_chapter_title_fails(self):
        epub, script, ledger, *_ = self._artifacts()
        script["chapters"][0]["title"] = "Wrong Title"
        errors = chapter_consistency_errors(epub, script, ledger)
        assert errors and "chapter title mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(epub, script, ledger)

    def test_tampered_ledger_chapter_title_fails(self):
        epub, script, ledger, *_ = self._artifacts()
        ledger["structure"][1]["title"] = "Wrong Title"
        errors = chapter_consistency_errors(epub, script, ledger)
        assert errors and "chapter title mismatch" in errors[0]
        assert "package_invalid" in self._codes_for(epub, script, ledger)

    def test_unreadable_epub_fails_chapter_consistency(self):
        epub, script, ledger, *_ = self._artifacts()
        errors = chapter_consistency_errors(b"PK\x03\x04not-a-real-epub", script, ledger)
        assert errors and "could not be read" in errors[0]
        assert "package_invalid" in self._codes_for(
            b"PK\x03\x04not-a-real-epub", script, ledger
        )


class TestValidatePackagePronunciations:
    def test_package_with_resolved_pronunciations_has_no_violations(self):
        files = make_package_files(pronunciations=make_pronunciations(("seg-002",)))
        manifest = make_manifest(files)
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_unresolved_pronunciation_segment_is_package_invalid(self):
        files = make_package_files(pronunciations=make_pronunciations(("seg-404",)))
        manifest = make_manifest(files)
        violations = validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        assert "package_invalid" in _codes(violations)

    def test_pronunciations_missing_entries_is_package_invalid(self):
        files = make_package_files(pronunciations={"version": "0.1"})
        manifest = make_manifest(files)
        assert "package_invalid" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )

    def test_broken_pronunciations_json_is_package_corrupt(self):
        files = make_package_files()
        files["pronunciations.json"] = "{not json"
        manifest = make_manifest(files)
        assert "package_corrupt" in _codes(
            validate_package_files({**files, "manifest.json": json.dumps(manifest)})
        )


# ---------------------------------------------------------------------------
# cross_reference_errors — unit level (deliverable 3, AC5)
# ---------------------------------------------------------------------------

class TestCrossReferenceErrors:
    def test_pdf_refs_resolve(self):
        assert cross_reference_errors(make_script(), make_ledger("pdf", 1)) == []

    def test_credits_refs_always_resolve(self):
        script = make_script()
        script["opening_credits"][0]["source_ref"] = "credits"
        assert cross_reference_errors(script, make_ledger("pdf", 1)) == []

    def test_unresolved_pdf_page_ref(self):
        errors = cross_reference_errors(make_script(page_ref="page 42"), make_ledger("pdf", 1))
        assert errors and "page 42" in errors[0]

    def test_malformed_ref_is_an_error(self):
        errors = cross_reference_errors(make_script(page_ref="page abc"), make_ledger("pdf", 1))
        assert errors

    def test_reversed_chapter_range_is_an_error(self):
        errors = cross_reference_errors(make_script(chapter_ref="pages 9-2"), make_ledger("pdf", 9))
        assert errors

    def test_epub_positional_resolution(self):
        # "page N" refs against an epub ledger resolve to spine item N.
        # (1-item ledger: coverage of items 2..3 is a separate rule, tested below.)
        assert cross_reference_errors(make_script(), make_ledger("epub", 1)) == []

    def test_epub_href_resolution(self):
        ledger = make_ledger("epub", 1)
        script = make_script(page_ref="OEBPS/ch001.xhtml")
        assert cross_reference_errors(script, ledger) == []

    def test_ledger_without_source_format_is_an_error(self):
        ledger = make_ledger("pdf", 1)
        del ledger["source_format"]
        assert cross_reference_errors(make_script(), ledger)

    def test_kept_page_uncovered_is_an_error(self):
        errors = cross_reference_errors(make_script(), make_ledger("pdf", 2))
        assert any("2" in e for e in errors)

    def test_epub_kept_item_uncovered_is_an_error(self):
        ledger = make_ledger("epub", 2)
        errors = cross_reference_errors(make_script(), ledger)
        assert errors


# ---------------------------------------------------------------------------
# pronunciation_errors — unit level (deliverable 4, AC6; producer stays #75)
# ---------------------------------------------------------------------------

class TestPronunciationErrors:
    def test_resolved_segment_ids(self):
        assert pronunciation_errors(make_script(), make_pronunciations(("seg-002",))) == []

    def test_unknown_segment_id(self):
        errors = pronunciation_errors(make_script(), make_pronunciations(("seg-404",)))
        assert errors and "seg-404" in errors[0]

    def test_credits_segments_resolve(self):
        assert pronunciation_errors(make_script(), make_pronunciations(("seg-000",))) == []

    def test_missing_entries_key(self):
        errors = pronunciation_errors(make_script(), {"version": "0.1"})
        assert errors

    def test_not_a_dict(self):
        assert pronunciation_errors(make_script(), ["nope"])

    def test_empty_entries_is_fine(self):
        assert pronunciation_errors(make_script(), {"version": "0.1", "entries": []}) == []


# ---------------------------------------------------------------------------
# build_manifest — the single source for the manifest shape (deliverable 1)
# ---------------------------------------------------------------------------

class TestBuildManifest:
    def test_manifest_shape_and_version(self):
        files = make_package_files()
        manifest = build_manifest(
            "job-1",
            files,
            source={"format": "pdf", "url": "file:///src/test.pdf", "page_count": 1},
            book={"title": "Test Book", "author": "Test Author", "language": "en"},
            statistics={"total_pages": 1},
            validation={"page_parity": True, "epub_valid": True, "script_valid": True, "cross_references": True},
            created_at="2026-12-06T00:00:00Z",
            package_id="pkg-1",
        )
        assert manifest["version"] == MANIFEST_VERSION
        assert manifest["job_id"] == "job-1"
        assert manifest["package_id"] == "pkg-1"
        assert manifest["created_at"] == "2026-12-06T00:00:00Z"
        assert manifest["quality_profile"] == "high"
        assert manifest["validation"]["validated_at"]

    def test_artifacts_map_uses_logical_names(self):
        files = make_package_files()
        manifest = build_manifest("job-1", files)
        assert manifest["artifacts"]["script"] == "script.json"
        assert manifest["artifacts"]["page_ledger"] == "page-ledger.json"
        assert manifest["artifacts"]["epub"] == "book.epub"

    def test_checksums_cover_str_and_bytes_files(self):
        files = make_package_files()
        manifest = build_manifest("job-1", files)
        assert manifest["checksums"]["script.json"] == _sha(files["script.json"])
        assert manifest["checksums"]["cover.jpg"] == _sha(files["cover.jpg"])

    def test_manifest_json_itself_is_excluded(self):
        files = {**make_package_files(), "manifest.json": "{}"}
        manifest = build_manifest("job-1", files)
        assert "manifest.json" not in manifest["checksums"]
        assert "manifest.json" not in manifest["artifacts"].values()

    def test_high_profile_required_artifacts_present_when_all_files_exist(self):
        files = make_package_files()
        manifest = build_manifest("job-1", files)
        required = set(QUALITY_PROFILES["high"]["required"])
        assert required <= set(manifest["artifacts"])

    def test_built_manifest_passes_validation(self):
        files = make_package_files()
        manifest = build_manifest(
            "job-1",
            files,
            validation={"page_parity": True, "epub_valid": True, "script_valid": True, "cross_references": True},
        )
        assert validate_package_files({**files, "manifest.json": json.dumps(manifest)}) == []

    def test_unknown_files_get_no_artifact_entry_but_are_checksummed(self):
        files = {**make_package_files(), "images/cover-small.jpg": b"\xff\xd8x"}
        manifest = build_manifest("job-1", files)
        assert "images/cover-small.jpg" not in manifest["artifacts"].values()
        # nested paths are not top-level package files; checksums stay flat over given keys
        assert manifest["checksums"]["images/cover-small.jpg"] == _sha(b"\xff\xd8x")


def _add_artifact(files, manifest, logical, filename, content):
    files = {**files, filename: content}
    manifest = json.loads(json.dumps(manifest))
    manifest["artifacts"][logical] = filename
    manifest["checksums"][filename] = _sha(content)
    return files, manifest


def _check(files, manifest):
    return validate_package_files({**files, "manifest.json": json.dumps(manifest)})


class TestQualityProfileArtifactClasses:
    def test_high_profile_defines_all_three_classes(self):
        profile = QUALITY_PROFILES["high"]
        assert set(profile["required"]) == {
            "epub", "script", "page_ledger", "cover", "metadata", "llm_analysis",
        }
        assert set(profile["conditional"]) == {"abbyy_quality", "ocr_quality"}
        assert set(profile["optional"]) == {
            "fidelity_report", "pronunciations", "declared_inventory", "adjudication",
            "pronunciation_lexicon_generated", "pronunciation_lexicon_pls",
            "pronunciation_lexicon_json",
        }

    def test_undeclared_conditions_do_not_require_conditional_artifacts(self):
        files = make_package_files()
        manifest = make_manifest(files, validation={"validated_at": "2026-12-06T00:00:00Z"})
        assert _check(files, manifest) == []
        # An explicit False is also not a trigger (backward compatibility).
        manifest = make_manifest(files, validation={"abbyy_used": False, "ocr_used": False})
        assert _check(files, manifest) == []

    @pytest.mark.parametrize(
        ("flag", "logical", "filename"),
        [
            ("abbyy_used", "abbyy_quality", "abbyy-quality.json"),
            ("ocr_used", "ocr_quality", "ocr-quality.json"),
        ],
    )
    def test_declared_condition_requires_its_artifact(self, flag, logical, filename):
        files = make_package_files()
        manifest = make_manifest(files, validation={flag: True})
        violations = _check(files, manifest)
        assert "package_incomplete" in _codes(violations)
        assert any(logical in v.message for v in violations)

        files, manifest = _add_artifact(files, manifest, logical, filename, "{}")
        assert _check(files, manifest) == []

    def test_cleanup_log_is_never_conditionally_required(self):
        # cleanup_performed was dropped from the conditional class (#126):
        # normalize_pages runs on every PDF, so the flag carried no information.
        # A package that never declares it, and an old package that still does,
        # both stay admissible without cleanup-log.json.
        files = make_package_files()
        assert _check(files, make_manifest(files)) == []
        stale = make_manifest(files, validation={"cleanup_performed": True})
        violations = _check(files, stale)
        assert "package_incomplete" not in _codes(violations)
        assert not any("cleanup_log" in v.message for v in violations)

    def test_optional_artifacts_are_never_required(self):
        files = make_package_files()
        manifest = make_manifest(files)
        assert _check(files, manifest) == []

    def test_generated_lexicon_artifact_is_optional_and_integrity_checked(self):
        files = {
            **make_package_files(),
            "generated-lexicon.json": json.dumps({"entries": [], "report": []}),
        }
        manifest = build_manifest("job-1", files)
        assert manifest["artifacts"]["pronunciation_lexicon_generated"] == "generated-lexicon.json"
        assert _check(files, manifest) == []
        manifest["checksums"]["generated-lexicon.json"] = "bad-checksum"
        assert "package_corrupt" in _codes(_check(files, manifest))

    def test_optional_artifact_is_integrity_checked_when_present(self):
        files = make_package_files()
        manifest = make_manifest(files)
        files, manifest = _add_artifact(
            files, manifest, "fidelity_report", "fidelity-report.json", "{}"
        )
        assert _check(files, manifest) == []
        manifest["checksums"]["fidelity-report.json"] = "bad-checksum"
        assert "package_corrupt" in _codes(_check(files, manifest))

    def test_optional_pronunciations_are_semantically_checked_when_present(self):
        files = make_package_files()
        manifest = make_manifest(files)
        files, manifest = _add_artifact(
            files, manifest, "pronunciations", "pronunciations.json",
            json.dumps(make_pronunciations(("no-such-segment",))),
        )
        assert "package_invalid" in _codes(_check(files, manifest))