#!/usr/bin/env python3
"""
Standalone Tool 1 CLI: PDF -> Clean, Cover-Embedded EPUB 3.0 + Narrator Script.

Runs audiobook-pipeline-rev2's real worker/prep pipeline directly in Python —
NO Redis, NO Postgres, NO Coordinator, NO Docker required.

Usage:
    # Single PDF
    python prep_local.py path/to/book.pdf --out ./out_epubs --title "My Book" --author "Author"

    # Whole folder of PDFs (skips Sumerian Swindle by default)
    python prep_local.py path/to/books_dir --out ./out_epubs --report ./prep_report.csv

    # With OpenAI-compatible LLM for verify-and-revert OCR cleanup:
    # Set LLM_BASE_URL, LLM_MODEL, LLM_API_KEY env vars (or pass --no-llm for CPU-only)
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import logging
import os
import re
import sys
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import httpx
import yaml

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from worker.prep import cleanup as prep_cleanup
from worker.prep.cover import get_cover
from worker.prep.epub_builder import build_epub
from worker.prep.frontmatter import classify_frontmatter
from worker.prep.llm.analyzer import analyzer_from_settings
from worker.prep.metadata_enrich import enrich_metadata
from worker.prep.metadata_extract import extract_title_author
from worker.prep.narrator_script import build_narrator_script, validate_script
from worker.prep.normalization_settings import NormalizationSettings
from worker.prep.ocr_cleanup import OcrQualitySettings, declare_page_words
from worker.prep.page_ledger import build_page_ledger, validate_page_ledger
from worker.prep.pdf_parser import classify_page, detect_chapters, parse_pdf


def validate_epub_bytes(epub_bytes: bytes) -> list[str]:
    """Validate EPUB 3.0 bytes (mimetype, OPF XML, manifest <-> spine idref match)."""
    errors: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
            names = zf.namelist()
            if not names or names[0] != "mimetype":
                errors.append("mimetype is not first zip entry")
            if "OEBPS/content.opf" not in names:
                return errors + ["missing OEBPS/content.opf"]
            opf = ET.fromstring(zf.read("OEBPS/content.opf"))
            ns = {"opf": "http://www.idpf.org/2007/opf"}
            manifest_ids = {
                el.attrib["id"]
                for el in opf.findall(".//opf:manifest/opf:item", ns)
                if "id" in el.attrib
            }
            itemrefs = opf.findall(".//opf:spine/opf:itemref", ns)
            if not itemrefs:
                errors.append("empty spine")
            for ir in itemrefs:
                idref = ir.attrib.get("idref")
                if not idref:
                    errors.append("spine itemref missing idref=")
                elif idref not in manifest_ids:
                    errors.append(f"spine idref={idref!r} missing from manifest")
    except Exception as exc:
        errors.append(f"zip/xml error: {exc}")
    return errors

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("prep_local")


def _ensure_windows_dict() -> None:
    """On Windows (no /usr/share/dict), bootstrap american-english-large from pyspellchecker
    so fragment completion, joined-word repair, and word declaration all run natively."""
    if os.environ.get("AUDIOBOOK_DICT_DIR") or Path("/usr/share/dict/american-english-large").exists():
        return
    dict_dir = REPO_ROOT / ".local_dict"
    dict_file = dict_dir / "american-english-large"
    if not dict_file.exists():
        try:
            from spellchecker import SpellChecker
            dict_dir.mkdir(parents=True, exist_ok=True)
            words = sorted(SpellChecker().word_frequency.dictionary.keys())
            dict_file.write_text("\n".join(words) + "\n", encoding="utf-8")
        except Exception:
            return
    os.environ["AUDIOBOOK_DICT_DIR"] = str(dict_dir)


def _load_prep_config(config_path: Path) -> dict:
    if config_path.exists():
        return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    return {}


def _safe_filename(author: str, title: str) -> str:
    raw = f"{author}_{title}" if author and author != "Unknown Author" else title
    cleaned = re.sub(r'[<>:"/\\|?*]+', "_", raw).strip(" .")
    return cleaned or "book"


def _infer_hints_from_path(pdf_path: Path, root: Path | None) -> tuple[str, str]:
    title_hint = pdf_path.stem.replace("_", " ").strip()
    author_hint = ""
    if root and root.is_dir():
        try:
            rel = pdf_path.relative_to(root)
            if len(rel.parts) > 1:
                author_hint = rel.parts[0]
        except ValueError:
            pass
    return title_hint, author_hint


def prep_one_pdf(
    pdf_path: Path,
    out_dir: Path,
    cfg: dict,
    *,
    root: Path | None = None,
    title_override: str | None = None,
    author_override: str | None = None,
    language: str = "en",
    use_llm: bool = True,
    write_package: bool = False,
    allow_footer_debris: bool = False,
) -> dict:
    t0 = time.perf_counter()
    job_id = str(uuid.uuid4())[:8]
    data = pdf_path.read_bytes()
    path_title, path_author = _infer_hints_from_path(pdf_path, root)

    # Configure optional LLM client from env vars
    settings = dict(cfg)
    if use_llm and os.environ.get("LLM_BASE_URL"):
        settings["llm"] = {
            "base_url": os.environ.get("LLM_BASE_URL", ""),
            "api_key": os.environ.get("LLM_API_KEY", ""),
            "model": os.environ.get("LLM_MODEL", ""),
            "timeout_seconds": int(os.environ.get("LLM_TIMEOUT_SECONDS", "120")),
        }
        analyzer = analyzer_from_settings(settings)
        llm_client = getattr(analyzer, "client", None)
    else:
        analyzer = None
        llm_client = None

    ocr_settings = OcrQualitySettings.from_config(cfg)
    if not use_llm:
        ocr_settings.llm_cleanup_enabled = False

    norm_settings = NormalizationSettings.from_config(cfg)

    try:
        doc = parse_pdf(
            data,
            llm_client=llm_client,
            language="eng" if language.startswith("en") else language,
            ocr_settings=ocr_settings,
        )
        metadata = doc["metadata"]
        extracted = extract_title_author(doc["pages"], None)
        if extracted.get("title") and not (metadata.get("title") or "").strip():
            metadata["title"] = extracted["title"]
        if extracted.get("author") and not (metadata.get("author") or "").strip():
            metadata["author"] = extracted["author"]

        title = (title_override or metadata.get("title") or path_title or "Unknown Title").strip()
        author = (author_override or metadata.get("author") or path_author or "Unknown Author").strip()

        # Classify & detect chapters on raw line structure before paragraph merging
        for page in doc["pages"]:
            action, reason = classify_page(page)
            page["action"] = action
            page["reason"] = reason
        raw_pages = doc["pages"]
        fm_sections = classify_frontmatter(raw_pages)
        chapters = detect_chapters(raw_pages, fm_sections)
        strip_headings = getattr(prep_cleanup, "strip_heading_lines", None)
        if strip_headings is not None:
            raw_pages, _ = strip_headings(raw_pages, chapters)

        # Deterministic normalization (headers, footers, hyphens, paragraphs)
        doc["pages"], norm_notes = prep_cleanup.normalize_pages(
            raw_pages, title=title, author=author, settings=norm_settings
        )
        join_cross = getattr(prep_cleanup, "join_cross_page_hyphens", None)
        if join_cross is not None:
            doc["pages"], _ = join_cross(
                doc["pages"], "eng" if language.startswith("en") else language
            )

        # Word-site declaration audit
        declared_count = sum(
            len(declare_page_words(p["page"], p.get("text", ""), "eng"))
            for p in doc["pages"]
        )

        # Enrich metadata & cover
        with httpx.Client(timeout=20) as http:
            try:
                enriched = enrich_metadata(
                    {"title": title, "author": author, "subject": metadata.get("subject") or "", "language": language},
                    doc["pages"],
                    http=http,
                )
                title = title_override or enriched.get("title") or title
                author = author_override or enriched.get("author") or author
            except Exception as e:
                logger.warning("Metadata enrich skipped: %s", e)

            try:
                cover_bytes, cover_source = get_cover(data, "pdf", title, author, http=http)
            except Exception as e:
                logger.warning("Cover fetch skipped: %s", e)
                cover_bytes, cover_source = None, "none"

        # Ledger & Narrator Script
        ledger = build_page_ledger("pdf", str(pdf_path), raw_pages, chapters, fm_sections)
        ledger_errors = validate_page_ledger(ledger, doc["total_pages"])
        script = build_narrator_script(
            job_id, "pdf", str(pdf_path), title, author, language, doc["pages"], chapters
        )
        script_errors = validate_script(script, ledger)

        # Build & validate EPUB 3.0
        epub_data = build_epub(title, author, language, doc["pages"], chapters, cover=cover_bytes)
        epub_errors = validate_epub_bytes(epub_data)

        out_dir.mkdir(parents=True, exist_ok=True)
        stem = _safe_filename(author, title)
        epub_out = out_dir / f"{stem}.epub"
        epub_out.write_bytes(epub_data)

        if write_package:
            pkg_dir = out_dir / f"{stem}_package"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            (pkg_dir / "book.epub").write_bytes(epub_data)
            (pkg_dir / "script.json").write_text(json.dumps(script, indent=2), encoding="utf-8")
            (pkg_dir / "page-ledger.json").write_text(json.dumps(ledger, indent=2), encoding="utf-8")
            if cover_bytes:
                (pkg_dir / "cover.jpg").write_bytes(cover_bytes)

        body_words = sum(len((p.get("text") or "").split()) for p in doc["pages"] if p.get("action") != "skipped")
        status = "PASS" if not epub_errors else "WARN_EPUB"
        return {
            "pdf": str(pdf_path),
            "epub": str(epub_out),
            "title": title,
            "author": author,
            "pages": doc["total_pages"],
            "chapters": len(chapters),
            "body_words": body_words,
            "declared_unknowns": declared_count,
            "cover_source": cover_source,
            "epub_bytes": len(epub_data),
            "ledger_errors": len(ledger_errors),
            "script_errors": len(script_errors),
            "epub_errors": "; ".join(epub_errors),
            "status": status,
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }
    except Exception as exc:
        logger.exception("Failed on %s", pdf_path)
        return {
            "pdf": str(pdf_path),
            "epub": "",
            "title": title_override or path_title,
            "author": author_override or path_author,
            "pages": 0,
            "chapters": 0,
            "body_words": 0,
            "declared_unknowns": 0,
            "cover_source": "",
            "epub_bytes": 0,
            "ledger_errors": 0,
            "script_errors": 0,
            "epub_errors": f"{type(exc).__name__}: {exc}",
            "status": "ERROR",
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }


def main() -> int:
    _ensure_windows_dict()
    ap = argparse.ArgumentParser(description="Standalone rev2 PDF -> Clean EPUB 3.0 CLI (no Redis/Docker)")
    ap.add_argument("source", type=Path, help="Single PDF file or root folder of PDFs")
    ap.add_argument("--out", type=Path, required=True, help="Output folder for clean EPUBs")
    ap.add_argument("--config", type=Path, default=REPO_ROOT / "config" / "worker-prep.yaml")
    ap.add_argument("--report", type=Path, help="Optional CSV report path")
    ap.add_argument("--title", help="Override title (single-PDF mode)")
    ap.add_argument("--author", help="Override author (single-PDF mode)")
    ap.add_argument("--language", default="en", help="Language code (default: en)")
    ap.add_argument("--no-llm", action="store_true", help="Disable LLM OCR cleanup / analysis")
    ap.add_argument("--package", action="store_true", help="Also write script.json + page-ledger.json folder")
    ap.add_argument("--skip-dir", action="append", default=["Sumerian Swindle"])
    args = ap.parse_args()

    cfg = _load_prep_config(args.config)
    if args.source.is_file():
        pdfs = [args.source]
        root = args.source.parent
    else:
        skip = {s.lower() for s in args.skip_dir}
        pdfs = sorted(
            p for p in args.source.rglob("*.pdf")
            if not any(part.lower() in skip for part in p.relative_to(args.source).parts)
        )
        root = args.source

    logger.info("Processing %d PDF(s) via rev2 worker/prep (LLM=%s)...", len(pdfs), not args.no_llm and bool(os.environ.get("LLM_BASE_URL")))
    rows = []
    for i, pdf in enumerate(pdfs, 1):
        res = prep_one_pdf(
            pdf,
            args.out,
            cfg,
            root=root,
            title_override=args.title if len(pdfs) == 1 else None,
            author_override=args.author if len(pdfs) == 1 else None,
            language=args.language,
            use_llm=not args.no_llm,
            write_package=args.package,
        )
        rows.append(res)
        print(
            f"[{i}/{len(pdfs)}] {res['status']:9s} | {res['chapters']:2d} ch | "
            f"{res['body_words']:7d} w | cover={res['cover_source']} | {res['elapsed_s']}s | {pdf.name}",
            flush=True,
        )
        if res["epub_errors"]:
            print(f"    errors: {res['epub_errors']}", flush=True)

    if args.report and rows:
        args.report.parent.mkdir(parents=True, exist_ok=True)
        with open(args.report, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        print(f"Report written: {args.report}")

    return 0 if all(r["status"] != "ERROR" for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
