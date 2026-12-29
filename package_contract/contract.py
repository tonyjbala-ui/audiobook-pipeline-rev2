"""Book-package contract — the single source of truth for issue #126 (POR hc-0/hc-1).

Spec: docs/reference/book-package.md and the issue #126 body. Pure stdlib so
the coordinator image (copies only coordinator/), the worker images (copy only
worker/), and the CLI can all import the same validation logic — one behavior,
one place.

Public API (re-exported from package_contract/__init__.py):

- ``build_manifest(job_id, files, ...)`` — assemble the manifest.json shape
  (version, quality profile, artifact map, checksums, validation records).
- ``validate_package_files(files)`` / ``validate_package_dir(dir)`` — the
  admission gate: structural, integrity, version, profile, and semantic checks.
- ``cross_reference_errors(script, ledger)`` — narrator-script segment and
  chapter references must resolve to the page ledger, and every kept, narrated
  page/item must be referenced (docs/reference/book-package.md, Validation).
  Non-narrated kept pages stay in the EPUB/page ledger and need not appear in
  script.json (issue #257).
- ``chapter_consistency_errors(epub, script, ledger)`` — narrated chapter
  structure (count, order, and titles) must agree across book.epub,
  script.json, and page-ledger.json, ignoring non-narrated EPUB/ledger
  frontmatter/backmatter sections (issue #259).
- ``pronunciation_errors(script, pronunciations)`` — pronunciation-inventory
  occurrences (issue #75 schema v0.1, ``entries[].segment_ids``) must resolve
  to narrator-script segment ids. The inventory producer stays with #75; this
  validates resolution when the artifact is present (COS scope call).
"""

from __future__ import annotations

import hashlib
import io
import json
import posixpath
import re
import zipfile
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

# --------------------------------------------------------------------------
# Contract constants
# --------------------------------------------------------------------------

MANIFEST_VERSION = "1.0"
SUPPORTED_MANIFEST_VERSIONS = frozenset({MANIFEST_VERSION})

DEFAULT_QUALITY_PROFILE = "high"

# Quality profiles: which logical artifacts a package must carry (issue #126
# deliverable 2 — required/conditional/optional definitions).
#
# "required" is unconditional. "conditional" maps a logical artifact to a
# manifest field and the value that triggers the requirement: an artifact is
# required only when the prep worker declares that source/step was used.
# Packages that do not declare the flag keep the old (backward-compatible)
# behavior: the artifact is not demanded. "optional" artifacts are never
# required, but are integrity-checked (and semantically checked where the
# contract defines such a check) whenever present.
QUALITY_PROFILES: dict[str, dict] = {
    "high": {
        "required": ("epub", "script", "page_ledger", "cover", "metadata", "llm_analysis"),
        "conditional": {
            "abbyy_quality": ("validation.abbyy_used", True),
            "ocr_quality": ("validation.ocr_used", True),
        },
        "optional": (
            "fidelity_report",
            "pronunciations",
            "declared_inventory",
            "adjudication",
            "pronunciation_lexicon_generated",
            "pronunciation_lexicon_pls",
            "pronunciation_lexicon_json",
        ),
    },
}

# Filename -> logical artifact name (docs/reference/book-package.md).
# Conditional/optional artifacts are listed here too; only the profile's
# "required" tuple decides what admission enforces. An images/ directory
# artifact is out of scope for this module (top-level files only).
ARTIFACT_LOGICAL_NAMES: dict[str, str] = {
    "book.epub": "epub",
    "script.json": "script",
    "page-ledger.json": "page_ledger",
    "cover.jpg": "cover",
    "metadata.json": "metadata",
    "llm-analysis.json": "llm_analysis",
    "abbyy-quality.json": "abbyy_quality",
    "cleanup-log.json": "cleanup_log",
    "fidelity-report.json": "fidelity_report",
    "ocr-quality.json": "ocr_quality",
    "pronunciations.json": "pronunciations",
    "declared-inventory.json": "declared_inventory",
    "adjudication.json": "adjudication",
    # #352: system-generated per-book pronunciation lexicon written by prep,
    # plus optional operator override files consumed by the recipe's
    # performance layer (never edits script.json/EPUB).
    "generated-lexicon.json": "pronunciation_lexicon_generated",
    "lexicon.pls": "pronunciation_lexicon_pls",
    "lexicon.json": "pronunciation_lexicon_json",
}

# Violation codes (issue #126 deliverable 7 categories + acceptance).
PACKAGE_NOT_FOUND = "package_not_found"
PACKAGE_INCOMPLETE = "package_incomplete"
PACKAGE_CORRUPT = "package_corrupt"
PACKAGE_VERSION_UNSUPPORTED = "package_version_unsupported"
PACKAGE_INVALID = "package_invalid"


@dataclass(frozen=True)
class Violation:
    """One admission-gate failure: a machine code plus a human message."""

    code: str
    message: str


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256(content: str | bytes) -> str:
    if isinstance(content, str):
        content = content.encode("utf-8")
    return hashlib.sha256(content).hexdigest()


# --------------------------------------------------------------------------
# Manifest assembly (deliverable 1)
# --------------------------------------------------------------------------

def build_manifest(
    job_id: str,
    files: Mapping[str, str | bytes],
    *,
    source: dict | None = None,
    book: dict | None = None,
    cover: dict | None = None,
    quality_profile: str = DEFAULT_QUALITY_PROFILE,
    statistics: dict | None = None,
    validation: dict | None = None,
    package_id: str | None = None,
    created_at: str | None = None,
) -> dict:
    """Build the manifest.json dict for a package.

    ``files`` maps package filename -> content (str or bytes). The manifest
    derives the artifact map (logical name -> filename) and sha256 checksums
    from it, so the map can never drift from what is actually in the package.
    ``manifest.json`` itself is excluded from both.
    """
    files = {fn: content for fn, content in files.items() if fn != "manifest.json"}
    artifacts = {
        ARTIFACT_LOGICAL_NAMES[fn]: fn
        for fn in sorted(files)
        if fn in ARTIFACT_LOGICAL_NAMES
    }
    checksums = {fn: _sha256(content) for fn, content in sorted(files.items())}
    validation = dict(validation or {})
    validation.setdefault("validated_at", _now_iso())
    return {
        "package_id": package_id or uuid4().hex,
        "job_id": job_id,
        "version": MANIFEST_VERSION,
        "created_at": created_at or _now_iso(),
        "quality_profile": quality_profile,
        "source": dict(source or {}),
        "book": dict(book or {}),
        "cover": dict(cover or {}),
        "artifacts": artifacts,
        "checksums": checksums,
        "statistics": dict(statistics or {}),
        "validation": validation,
    }


# --------------------------------------------------------------------------
# Semantic cross-references: narrator script <-> page ledger (deliverable 3)
# --------------------------------------------------------------------------

_PAGE_REF = re.compile(r"page (\d+)")
_PAGES_REF = re.compile(r"pages (\d+)-(\d+)")


def _script_refs(script: dict) -> list[tuple[str, str]]:
    """All (source_ref, kind) pairs the narrator script carries.

    kind is "segment" or "chapter" (chapter-level refs use "pages A-B").
    """
    refs: list[tuple[str, str]] = []
    for chapter in script.get("chapters") or []:
        if not isinstance(chapter, dict):
            continue
        chapter_ref = chapter.get("source_ref")
        if chapter_ref:
            refs.append((str(chapter_ref), "chapter"))
        for segment in chapter.get("segments") or []:
            if isinstance(segment, dict) and segment.get("source_ref"):
                refs.append((str(segment["source_ref"]), "segment"))
    for key in ("opening_credits", "closing_credits"):
        for segment in script.get(key) or []:
            if isinstance(segment, dict) and segment.get("source_ref"):
                refs.append((str(segment["source_ref"]), "segment"))
    return refs


def _script_segment_ids(script: dict) -> set[str]:
    ids: set[str] = set()
    for chapter in script.get("chapters") or []:
        if not isinstance(chapter, dict):
            continue
        for segment in chapter.get("segments") or []:
            if isinstance(segment, dict) and segment.get("id"):
                ids.add(str(segment["id"]))
    for key in ("opening_credits", "closing_credits"):
        for segment in script.get(key) or []:
            if isinstance(segment, dict) and segment.get("id"):
                ids.add(str(segment["id"]))
    return ids


def _resolve_ref(
    ref: str,
    fmt: str,
    page_set: set[int],
    item_count: int,
    item_set: set[str],
) -> tuple[bool, set[int]]:
    """Resolve one source_ref. Returns (ok, covered_positions).

    For pdf, positions are page numbers; for epub and docx they are 1-based
    item positions (the ledger preserves parser order — page-ledger.md:
    "no gaps or duplicates"). Raw item names/hrefs resolve against the item
    set but contribute no positional coverage.
    """
    if ref == "credits":
        return True, set()
    match = _PAGE_REF.fullmatch(ref)
    if match:
        number = int(match.group(1))
        if fmt == "pdf":
            ok = number in page_set
            return ok, {number} if ok else set()
        ok = 1 <= number <= item_count
        return ok, {number} if ok else set()
    match = _PAGES_REF.fullmatch(ref)
    if match:
        start, end = int(match.group(1)), int(match.group(2))
        if start < 1 or start > end:
            return False, set()
        if fmt == "pdf":
            covered = set(range(start, end + 1))
            ok = covered <= page_set
            return ok, covered if ok else set()
        ok = end <= item_count
        return ok, set(range(start, end + 1)) if ok else set()
    if fmt in ("epub", "docx") and ref in item_set:
        return True, set()
    return False, set()


# Mirrors worker/prep/page_types.py (package_contract is standalone
# stdlib and cannot import worker modules). Prep ledgers carry an explicit
# `narrated` boolean; these sets let older ledgers without the flag still be
# interpreted by their ledger section/reason.
NON_NARRATED_SECTIONS = frozenset({
    "frontmatter-title",
    "frontmatter-copyright",
    "frontmatter-toc",
    "backmatter-index",
    "backmatter-bibliography",
    "backmatter-glossary",
    "backmatter-acknowledgments",
    "backmatter-about-author",
    "backmatter-colophon",
    "backmatter-publisher-ad",
})

NON_NARRATED_REASONS = frozenset({
    "title page",
    "copyright",
    "table of contents",
    "acknowledgments",
    "index",
    "bibliography",
    "glossary",
    "about the author",
    "colophon",
    "publisher ad",
})


def _entry_is_narrated(entry: dict) -> bool:
    """True when a kept ledger entry must be covered by script.json."""
    if entry.get("action") != "kept":
        return False
    if "narrated" in entry:
        return bool(entry["narrated"])
    if entry.get("section") in NON_NARRATED_SECTIONS:
        return False
    if entry.get("reason") in NON_NARRATED_REASONS:
        return False
    return True


def cross_reference_errors(script: dict, ledger: dict) -> list[str]:
    """Script refs must resolve to the ledger, and every kept, narrated
    page/item must be referenced by the script.

    Kept non-narrated pages (title/copyright/TOC/backmatter and other
    non-spoken sections) are accounted for by the page ledger and EPUB, so
    script.json is not required to reference them (issue #257).
    """
    fmt = ledger.get("source_format")
    if fmt not in ("pdf", "epub", "docx"):
        return ["page ledger has no recognized source_format ('pdf', 'epub', or 'docx'); cannot cross-reference the narrator script"]

    if fmt == "pdf":
        entries = ledger.get("pages") or []
        page_set = {e["page"] for e in entries if isinstance(e, dict) and "page" in e}
        narrated = [
            e["page"] for e in entries
            if isinstance(e, dict) and "page" in e and _entry_is_narrated(e)
        ]
        item_count, item_set = 0, set()
    else:
        entries = ledger.get("items") or []
        item_set = {e["item"] for e in entries if isinstance(e, dict) and "item" in e}
        item_count = len(entries)
        narrated = [
            position
            for position, e in enumerate(entries, start=1)
            if isinstance(e, dict) and _entry_is_narrated(e)
        ]
        page_set = set()

    errors: list[str] = []
    referenced: set[int] = set()
    for ref, kind in _script_refs(script):
        ok, covered = _resolve_ref(ref, fmt, page_set, item_count, item_set)
        if not ok:
            if _PAGE_REF.fullmatch(ref) or _PAGES_REF.fullmatch(ref):
                errors.append(
                    f"narrator-script {kind} source_ref {ref!r} does not resolve to the page ledger"
                )
            else:
                errors.append(
                    f"narrator-script {kind} source_ref {ref!r} is not a recognized reference form"
                )
            continue
        referenced |= covered

    if fmt == "pdf":
        for page in narrated:
            if page not in referenced:
                errors.append(
                    f"kept page {page} is not referenced by any narrator-script segment or chapter range"
                )
    else:
        for position in narrated:
            if position not in referenced:
                item_name = entries[position - 1].get("item", "?") if position <= len(entries) else "?"
                errors.append(
                    f"kept item at position {position} ({item_name!r}) is not referenced by any narrator-script segment or chapter range"
                )
    return errors


# --------------------------------------------------------------------------
# Cross-artifact chapter consistency (issue #259)
# --------------------------------------------------------------------------

_XHTML_NS = "http://www.w3.org/1999/xhtml"
_CONTAINER_NS = "urn:oasis:names:tc:opendocument:xmlns:container"
_OPF_NS = "http://www.idpf.org/2007/opf"
_EPUB_NS = "http://www.idpf.org/2007/ops"

# Mirrors worker/prep/epub_builder._SECTION_EPUB_TYPES for non-spoken
# frontmatter/backmatter. Spoken frontmatter (dedication, epigraph) is not
# listed: it is narrated and must match script.json chapter parity.
_NON_NARRATED_EPUB_TYPES = frozenset({
    "titlepage",
    "copyright-page",
    "toc",
    "index",
    "bibliography",
    "glossary",
    "acknowledgments",
    "contributors",
    "colophon",
    "advertisement",
})


def _read_epub_sections(epub: bytes) -> list[dict]:
    """Read ordered XHTML section records from an EPUB package.

    Returns dicts with section (filename stem), title (h1 text), kind (class
    attribute), and epub_type. Raises ValueError on unreadable structure.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(epub)) as zf:
            names = set(zf.namelist())
            if "META-INF/container.xml" not in names:
                raise ValueError("missing META-INF/container.xml")
            container = ET.fromstring(zf.read("META-INF/container.xml"))
            rootfile = container.find(f".//{{{_CONTAINER_NS}}}rootfile")
            if rootfile is None:
                raise ValueError("container.xml has no rootfile")
            opf_path = rootfile.get("full-path")
            if not opf_path or opf_path not in names:
                raise ValueError("container.xml rootfile is missing from the EPUB")
            opf = ET.fromstring(zf.read(opf_path))
            manifest_el = opf.find(f"{{{_OPF_NS}}}manifest")
            spine_el = opf.find(f"{{{_OPF_NS}}}spine")
            if manifest_el is None or spine_el is None:
                raise ValueError("OPF has no manifest or spine")
            manifest = {
                item.get("id"): item.get("href")
                for item in manifest_el.findall(f"{{{_OPF_NS}}}item")
                if item.get("id") and item.get("href")
            }
            opf_dir = posixpath.dirname(opf_path)
            sections: list[dict] = []
            for itemref in spine_el.findall(f"{{{_OPF_NS}}}itemref"):
                idref = itemref.get("idref")
                href = manifest.get(idref)
                if not href:
                    raise ValueError(f"spine itemref {idref!r} has no manifest href")
                if not href.lower().endswith((".xhtml", ".html", ".htm")):
                    continue
                doc_path = posixpath.normpath(
                    posixpath.join(opf_dir, href) if opf_dir else href
                )
                if doc_path not in names:
                    raise ValueError(f"spine document {doc_path!r} is missing from the EPUB")
                root = ET.fromstring(zf.read(doc_path))
                section_id = posixpath.splitext(posixpath.basename(href))[0]
                for node in root.findall(f".//{{{_XHTML_NS}}}section"):
                    h1 = node.find(f"{{{_XHTML_NS}}}h1")
                    title = "".join(h1.itertext()).strip() if h1 is not None else ""
                    sections.append(
                        {
                            "section": section_id,
                            "title": title,
                            "kind": node.get("class") or "",
                            "epub_type": node.get(f"{{{_EPUB_NS}}}type") or "",
                            "has_heading": h1 is not None,
                        }
                    )
            return sections
    except (zipfile.BadZipFile, KeyError, ET.ParseError, ValueError) as exc:
        raise ValueError(str(exc) or exc.__class__.__name__) from exc


def _epub_narrated_chapters(sections: list[dict]) -> list[tuple[str, str]]:
    result: list[tuple[str, str]] = []
    for entry in sections:
        section = entry["section"]
        if section in NON_NARRATED_SECTIONS or section == "unassigned":
            continue
        if entry["epub_type"] in _NON_NARRATED_EPUB_TYPES:
            continue
        if not entry["has_heading"]:
            raise ValueError(f"EPUB section {section!r} has no h1 title")
        result.append((section, entry["title"]))
    return result


def _script_narrated_chapters(script: dict) -> list[tuple[str, str]]:
    chapters = script.get("chapters")
    if not isinstance(chapters, list):
        raise ValueError("narrator script has no chapters array")
    result: list[tuple[str, str]] = []
    for index, chapter in enumerate(chapters):
        if not isinstance(chapter, dict):
            raise ValueError(f"narrator script chapters[{index}] is not an object")
        section = chapter.get("section")
        title = chapter.get("title")
        if not section or title is None:
            raise ValueError(
                f"narrator script chapters[{index}] is missing section or title"
            )
        result.append((str(section), str(title)))
    return result


def _ledger_narrated_chapters(ledger: dict) -> list[tuple[str, str]]:
    structure = ledger.get("structure")
    if not isinstance(structure, list):
        raise ValueError("page ledger has no structure array")
    entries = (
        ledger.get("pages")
        if ledger.get("source_format") == "pdf"
        else ledger.get("items")
    )
    entries_by_section: dict[str, list[dict]] = {}
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, dict) and entry.get("section") is not None:
                entries_by_section.setdefault(str(entry["section"]), []).append(entry)
    result: list[tuple[str, str]] = []
    for index, item in enumerate(structure):
        if not isinstance(item, dict):
            raise ValueError(f"page ledger structure[{index}] is not an object")
        section = item.get("section")
        if not section:
            raise ValueError(f"page ledger structure[{index}] is missing section")
        section = str(section)
        if section in NON_NARRATED_SECTIONS or section == "unassigned":
            continue
        section_entries = entries_by_section.get(section) or []
        if section_entries and not any(
            _entry_is_narrated(entry) for entry in section_entries
        ):
            continue
        title = item.get("title")
        result.append((section, "" if title is None else str(title)))
    return result


def chapter_consistency_errors(epub: bytes, script: dict, ledger: dict) -> list[str]:
    """Narrated chapter count, order, and titles must agree across all three
    artifacts: book.epub, script.json, and page-ledger.json.

    Non-narrated frontmatter/backmatter sections kept in the EPUB and ledger
    (issue #257) are excluded from comparison with script.json.
    """
    try:
        epub_chapters = _epub_narrated_chapters(_read_epub_sections(epub))
    except ValueError as exc:
        return [f"book.epub chapter structure could not be read: {exc}"]
    try:
        script_chapters = _script_narrated_chapters(script)
    except ValueError as exc:
        return [f"script.json chapter structure is invalid: {exc}"]
    try:
        ledger_chapters = _ledger_narrated_chapters(ledger)
    except ValueError as exc:
        return [f"page-ledger.json chapter structure is invalid: {exc}"]

    error_list: list[str] = []
    counts = {
        "book.epub": len(epub_chapters),
        "script.json": len(script_chapters),
        "page-ledger.json": len(ledger_chapters),
    }
    if len(set(counts.values())) > 1:
        detail = ", ".join(f"{name} has {count}" for name, count in counts.items())
        error_list.append(
            f"chapter count mismatch across book.epub, script.json, and page-ledger.json: {detail}"
        )
        return error_list

    for index in range(len(epub_chapters)):
        section_by_artifact = {
            "book.epub": epub_chapters[index][0],
            "script.json": script_chapters[index][0],
            "page-ledger.json": ledger_chapters[index][0],
        }
        title_by_artifact = {
            "book.epub": epub_chapters[index][1],
            "script.json": script_chapters[index][1],
            "page-ledger.json": ledger_chapters[index][1],
        }
        if len(set(section_by_artifact.values())) > 1:
            detail = ", ".join(
                f"{name} has section {value!r}"
                for name, value in section_by_artifact.items()
            )
            error_list.append(
                f"chapter order mismatch at position {index + 1} across book.epub, script.json, and page-ledger.json: {detail}"
            )
        elif len(set(title_by_artifact.values())) > 1:
            detail = ", ".join(
                f"{name} has title {value!r}"
                for name, value in title_by_artifact.items()
            )
            error_list.append(
                f"chapter title mismatch at position {index + 1} "
                f"(section {section_by_artifact['book.epub']!r}) across book.epub, script.json, and page-ledger.json: {detail}"
            )
    return error_list


# --------------------------------------------------------------------------
# Pronunciation resolution (deliverable 4; producer stays with issue #75)
# --------------------------------------------------------------------------

def pronunciation_errors(script: dict, pronunciations: object) -> list[str]:
    """Every pronunciation occurrence's segment_ids must resolve to a
    narrator-script segment id (issue #75 input schema v0.1)."""
    if not isinstance(pronunciations, dict):
        return ["pronunciation inventory is not a JSON object"]
    entries = pronunciations.get("entries")
    if entries is None:
        return ["pronunciation inventory has no 'entries' (expected pronunciation-input schema v0.1)"]
    if not isinstance(entries, list):
        return ["pronunciation inventory 'entries' is not a list"]

    segment_ids = _script_segment_ids(script)
    errors: list[str] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            errors.append(f"pronunciation entries[{index}] is not an object")
            continue
        label = entry.get("string", "?")
        segment_ids_entry = entry.get("segment_ids")
        if segment_ids_entry is None:
            errors.append(f"pronunciation entry {index} ({label!r}) has no segment_ids")
            continue
        if not isinstance(segment_ids_entry, list):
            errors.append(f"pronunciation entry {index} ({label!r}) has a non-list segment_ids")
            continue
        for segment_id in segment_ids_entry:
            if segment_id not in segment_ids:
                errors.append(
                    f"pronunciation entry {index} ({label!r}) references unknown segment id {segment_id!r}"
                )
    return errors


# --------------------------------------------------------------------------
# Admission gate (deliverables 5 and 7)
# --------------------------------------------------------------------------

def _condition_holds(manifest: dict, rule: tuple[str, object]) -> bool:
    """True when a conditional artifact's declaring field equals its trigger.

    Missing or malformed declarations never trigger a requirement, which
    keeps pre-D2 packages admissible without changing their manifest.
    """
    field, expected = rule
    value: object = manifest
    for part in field.split("."):
        if not isinstance(value, Mapping) or part not in value:
            return False
        value = value[part]
    return value == expected


def validate_package_files(files: Mapping[str, str | bytes]) -> list[Violation]:
    """Validate an in-memory package (filename -> content). Empty list = admitted."""
    violations: list[Violation] = []

    if "manifest.json" not in files:
        return [Violation(PACKAGE_INCOMPLETE, "package has no manifest.json")]
    try:
        manifest = json.loads(files["manifest.json"])
    except (ValueError, UnicodeDecodeError, TypeError) as exc:
        return [Violation(PACKAGE_CORRUPT, f"manifest.json is not valid JSON: {exc}")]
    if not isinstance(manifest, dict):
        return [Violation(PACKAGE_CORRUPT, "manifest.json is not a JSON object")]

    version = manifest.get("version")
    if version not in SUPPORTED_MANIFEST_VERSIONS:
        return [
            Violation(
                PACKAGE_VERSION_UNSUPPORTED,
                f"package manifest version {version!r} is not supported "
                f"(supported: {sorted(SUPPORTED_MANIFEST_VERSIONS)})",
            )
        ]

    profile = manifest.get("quality_profile")
    if profile not in QUALITY_PROFILES:
        violations.append(
            Violation(PACKAGE_INVALID, f"package quality_profile {profile!r} is not a known profile")
        )

    artifacts = manifest.get("artifacts")
    if not isinstance(artifacts, dict):
        violations.append(Violation(PACKAGE_INCOMPLETE, "manifest has no artifacts map"))
        artifacts = {}
    else:
        if profile in QUALITY_PROFILES:
            definition = QUALITY_PROFILES[profile]
            required = list(definition["required"])
            for logical, rule in definition.get("conditional", {}).items():
                if _condition_holds(manifest, rule):
                    required.append(logical)
            # "optional" artifacts are intentionally not added: they are
            # integrity-checked by the loops below only when present.
            for logical in required:
                filename = artifacts.get(logical)
                if filename is None:
                    violations.append(
                        Violation(
                            PACKAGE_INCOMPLETE,
                            f"quality profile {profile!r} requires artifact {logical!r}, which the package does not list",
                        )
                    )
                elif filename not in files:
                    violations.append(
                        Violation(
                            PACKAGE_INCOMPLETE,
                            f"required artifact {logical!r} ({filename}) is not present in the package",
                        )
                    )
        for logical, filename in artifacts.items():
            if not isinstance(filename, str):
                violations.append(
                    Violation(PACKAGE_INCOMPLETE, f"artifact {logical!r} has a non-string filename")
                )
            elif filename not in files:
                violations.append(
                    Violation(PACKAGE_INCOMPLETE, f"artifact {logical!r} ({filename}) is not present in the package")
                )

    checksums = manifest.get("checksums")
    if not isinstance(checksums, dict):
        violations.append(Violation(PACKAGE_INCOMPLETE, "manifest has no checksums map"))
        checksums = {}
    else:
        for filename, expected in checksums.items():
            if filename not in files:
                violations.append(
                    Violation(PACKAGE_INCOMPLETE, f"checksum recorded for missing file {filename!r}")
                )
            elif _sha256(files[filename]) != expected:
                violations.append(
                    Violation(PACKAGE_CORRUPT, f"checksum mismatch for {filename!r}: content does not match the manifest")
                )
        for logical, filename in artifacts.items():
            if isinstance(filename, str) and filename in files and filename not in checksums:
                violations.append(
                    Violation(PACKAGE_CORRUPT, f"artifact {filename!r} has no recorded checksum")
                )

    parsed: dict[str, object] = {}
    for filename, content in files.items():
        if filename.endswith(".json"):
            try:
                parsed[filename] = json.loads(content)
            except (ValueError, UnicodeDecodeError, TypeError) as exc:
                violations.append(Violation(PACKAGE_CORRUPT, f"{filename} is not valid JSON: {exc}"))

    script = parsed.get("script.json")
    ledger = parsed.get("page-ledger.json")
    if isinstance(script, dict) and isinstance(ledger, dict):
        for message in cross_reference_errors(script, ledger):
            violations.append(Violation(PACKAGE_INVALID, message))
        epub = files.get("book.epub")
        if isinstance(epub, bytearray):
            epub = bytes(epub)
        if isinstance(epub, str):
            epub = epub.encode("utf-8")
        if isinstance(epub, bytes):
            for message in chapter_consistency_errors(epub, script, ledger):
                violations.append(Violation(PACKAGE_INVALID, message))

    pronunciations = parsed.get("pronunciations.json")
    if pronunciations is not None and isinstance(script, dict):
        for message in pronunciation_errors(script, pronunciations):
            violations.append(Violation(PACKAGE_INVALID, message))

    return violations


def validate_package_dir(package_dir) -> list[Violation]:
    """Validate an on-disk package directory (transport-agnostic: the caller
    resolves accessibility; this module only reads what is there)."""
    path = Path(package_dir)
    if not path.is_dir():
        return [Violation(PACKAGE_NOT_FOUND, f"package directory not found: {path}")]
    files: dict[str, bytes] = {}
    for entry in sorted(path.iterdir()):
        if entry.is_file():
            files[entry.name] = entry.read_bytes()
    return validate_package_files(files)