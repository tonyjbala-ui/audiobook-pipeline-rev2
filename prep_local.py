#!/usr/bin/env python3
"""
Standalone Tool 1 CLI: Bulletproof PDF -> Clean, Cover-Embedded EPUB 3.0 + Narrator Script.

Runs audiobook-pipeline-rev2's real worker/prep pipeline directly in Python —
NO Redis, NO Postgres, NO Coordinator, NO Docker required.

6-Layer Bulletproof Flow:
  1. Auto PDF Triage + Force-OCR (if ocrmypdf is installed):
     - Image-only scan (<50 words/page) -> ocrmypdf
     - Corrupted OCR layer (dict_share < 0.78) -> ocrmypdf --force-ocr --deskew
     - Clean text layer -> fast PyMuPDF path
  2. Geometric & Deterministic Cleanup (rev2 worker/prep: headers, footers, hyphens,
     frontmatter separation, plus HTML-entity & broken space-hyphen sweep)
  3. Targeted Verify-and-Revert LLM OCR Repair (when LLM_BASE_URL is configured)
  4. Spec-Compliant EPUB 3.0 + Cover Packaging (embedded -> IA ID -> Open Library ->
     IA Search fallback + OEBPS/cover.jpg + OEBPS/cover.xhtml + <guide>)
  5. Hard Quarantine Gates (valid ZIP/XML, 100% spine idref= match, >=2,000 words,
     post-cleanup spell/OCR threshold with lexicon whitelist, embedded cover check).
     Failing books go to <out>/quarantine/ instead of silently entering production.
  6. Deterministic Manifest (prep_manifest.csv with SHA-256) + --resume support.

Usage:
    python prep_local.py path/to/book.pdf --out ./EPUBs --package
    python prep_local.py path/to/books_dir --out ./EPUBs --report ./prep_manifest.csv --resume
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import html
import io
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import httpx
import yaml
from PIL import Image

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

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%H:%M:%S",
)
logger = logging.getLogger("prep_local")

UA = {"User-Agent": "LibraryOfForgottenKnowledge/2.0 (prep_local)"}
TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:['\u2019-][A-Za-z0-9]+)*")
MIXED_CASE_RE = re.compile(r"^[A-Za-z]*[a-z][A-Z][A-Za-z]*$")
DIGIT_ALPHA_RE = re.compile(r"^(?=.*[A-Za-z])(?=.*\d)[A-Za-z0-9]+$")
BAD_CLUSTER_RE = re.compile(r"(?:[bcdfghjklmnpqrstvwxz]{5,}|[aeiou]{4,})", re.I)

ARCHAIC_AND_DOMAIN_WORDS = {
    "thou", "thee", "thy", "thine", "ye", "hath", "doth", "shalt", "wilt", "art",
    "unto", "whereby", "thereof", "herein", "wherein", "thereto", "therein", "whosoever",
    "whatsoever", "forasmuch", "inasmuch", "alway", "nay", "yea", "lo", "verily",
    "saviour", "labour", "colour", "favour", "honour", "humour", "vapour", "vigour",
    "centre", "metre", "theatre", "defence", "offence", "practise", "realise", "realising",
    "fulfil", "fulfilment", "shew", "shewed", "shewn", "spake", "brake", "gat", "begat",
    "atman", "brahma", "brahman", "veda", "vedas", "vedanta", "yoga", "yogi", "sutra",
    "sutras", "sattva", "rajas", "tamas", "prana", "karma", "dharma", "mantra", "tantra",
    "shiva", "krishna", "vishnu", "buddha", "nirvana", "maya", "guru", "ashram", "chakra",
    "chakras", "kundalini", "samadhi", "upanishad", "upanishads", "bhagavad", "gita",
    "mahabharata", "ramayana", "manu", "sanskrit", "shastra", "sanhita", "samhita",
}

COVER_XHTML = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="en" lang="en">
<head>
  <meta charset="UTF-8"/>
  <title>Cover</title>
  <style>
    html, body { margin: 0; padding: 0; height: 100%; text-align: center; background: #111; }
    img { max-width: 100%; max-height: 100%; object-fit: contain; }
  </style>
</head>
<body epub:type="cover">
  <img src="cover.jpg" alt="Book Cover"/>
</body>
</html>
""".encode("utf-8")

_VOCAB_CACHE: set[str] | None = None


def _ensure_windows_dict() -> None:
    """Bootstrap american-english-large from pyspellchecker on Windows so rev2
    ocr_cleanup helpers run natively without /usr/share/dict."""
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


def _get_vocab(lexicon_path: Path | None = None) -> set[str]:
    global _VOCAB_CACHE
    if _VOCAB_CACHE is None:
        vocab = set(ARCHAIC_AND_DOMAIN_WORDS)
        try:
            from spellchecker import SpellChecker
            vocab |= set(SpellChecker().word_frequency.dictionary.keys())
        except Exception:
            dict_file = REPO_ROOT / ".local_dict" / "american-english-large"
            if dict_file.exists():
                vocab |= {w.strip().lower() for w in dict_file.read_text(encoding="utf-8").splitlines() if w.strip()}
        if lexicon_path and lexicon_path.exists():
            try:
                lex = json.loads(lexicon_path.read_text(encoding="utf-8"))
                if isinstance(lex, dict):
                    vocab |= {k.lower() for k in lex.keys()}
                elif isinstance(lex, list):
                    vocab |= {str(k).lower() for k in lex}
            except Exception as e:
                logger.warning("Could not load lexicon %s: %s", lexicon_path, e)
        _VOCAB_CACHE = vocab
    return _VOCAB_CACHE


def _is_known_word(w: str, vocab: set[str]) -> bool:
    wl = w.lower()
    if wl in vocab:
        return True
    if wl.endswith(("'s", "\u2019s")) and wl[:-2] in vocab:
        return True
    if "-" in wl:
        parts = [p for p in wl.split("-") if p]
        if parts and all(p in vocab for p in parts):
            return True
    for suf in ("eth", "est", "ings", "ness", "ment", "less", "ful", "ly", "ed", "ing", "s", "es"):
        if wl.endswith(suf) and len(wl) > len(suf) + 2:
            stem = wl[:-len(suf)]
            if stem in vocab or (stem + "e") in vocab:
                return True
    if "our" in wl and wl.replace("our", "or") in vocab:
        return True
    if "ise" in wl and wl.replace("ise", "ize") in vocab:
        return True
    return False


# ---------------------------------------------------------------------------
# Layer 1: Auto PDF Triage & Optional Force-OCR
# ---------------------------------------------------------------------------

def triage_pdf(pdf_path: Path, vocab: set[str]) -> tuple[str, dict]:
    """Sample up to 12 pages via PyMuPDF and classify: clean | bad_ocr | image_scan."""
    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf  # type: ignore

    with pymupdf.open(str(pdf_path)) as doc:
        n_pages = len(doc)
        if n_pages == 0:
            return "image_scan", {"pages": 0, "words_per_page": 0.0, "dict_share": 0.0}
        step = max(1, n_pages // 12)
        idxs = list(range(0, n_pages, step))[:12]
        texts = [doc[i].get_text("text") or "" for i in idxs]

    total_toks = 0
    known_toks = 0
    for t in texts:
        for tok in TOKEN_RE.findall(t):
            if tok.isdigit() or len(tok) <= 1:
                continue
            total_toks += 1
            if _is_known_word(tok, vocab) or (tok[0].isupper() and tok[1:].islower()):
                known_toks += 1

    wpp = round(total_toks / max(1, len(idxs)), 1)
    dict_share = round(known_toks / max(1, total_toks), 3) if total_toks else 0.0
    info = {"pages": n_pages, "words_per_page": wpp, "dict_share": dict_share}

    if wpp < 50:
        return "image_scan", info
    if dict_share < 0.78:
        return "bad_ocr", info
    return "clean", info


def maybe_run_ocrmypdf(pdf_path: Path, triage_mode: str, allow_ocr: bool) -> tuple[bytes, str]:
    """Run ocrmypdf into a temp file when needed and available; never overwrites source."""
    if not allow_ocr or triage_mode == "clean":
        return pdf_path.read_bytes(), triage_mode
    ocrmypdf_bin = shutil.which("ocrmypdf")
    if not ocrmypdf_bin:
        logger.warning("Triage=%s for %s, but ocrmypdf is not on PATH; proceeding with existing layer", triage_mode, pdf_path.name)
        return pdf_path.read_bytes(), f"{triage_mode}_no_ocrmypdf"

    with tempfile.TemporaryDirectory(prefix="prep_ocr_") as td:
        out_pdf = Path(td) / "ocr.pdf"
        cmd = [ocrmypdf_bin, "--deskew", "--rotate-pages"]
        if triage_mode == "bad_ocr":
            cmd.append("--force-ocr")
        else:
            cmd.append("--skip-text")
        cmd.extend([str(pdf_path), str(out_pdf)])
        logger.info("Running %s on %s (triage=%s)...", " ".join(cmd[:4]), pdf_path.name, triage_mode)
        r = subprocess.run(cmd, capture_output=True, text=True)
        if r.returncode == 0 and out_pdf.exists():
            return out_pdf.read_bytes(), f"{triage_mode}_repaired"
        logger.warning("ocrmypdf failed (rc=%d): %s", r.returncode, (r.stderr or "")[:200])
        return pdf_path.read_bytes(), f"{triage_mode}_ocr_failed"


# ---------------------------------------------------------------------------
# Layer 2 extra: HTML entity unescape + broken space-hyphen repair
# ---------------------------------------------------------------------------

# Full-page digitization cover-sheet markers (Google Books / Internet Archive / HathiTrust).
# Any page matching these is dropped in full before chapter detection / EPUB assembly.
DIGITIZATION_PAGE_RE = re.compile(
    r"(?:"
    r"make\s+the\s+world.?s\s+books\s+discoverable\s+online"
    r"|preserved\s+for\s+generations\s+on\s+library\s+shelves"
    r"|public\s+domain\s+books\s+are\s+our\s+gateways\s+to\s+the\s+past"
    r"|marks,\s+notations\s+and\s+other\s+marginalia\s+present\s+in\s+the\s+original"
    r"|about\s+google\s+book\s+search"
    r"|google\s+is\s+proud\s+to\s+partner\s+with\s+libraries"
    r"|usage\s+guidelines\s+we\s+proudly"
    r"|there\s+are\s+no\s+known\s+copyright\s+restrictions\s+in\s+the\s+united\s+states"
    r"|this\s+is\s+a\s+digital\s+copy\s+of\s+a\s+book"
    r"|digitized\s+by\s+(?:google|the\s+internet\s+archive)"
    r"|generated\s+(?:on|at)\s+\d{4}-\d{2}-\d{2}.*hathitrust"
    r"|https?://books\.google\.com"
    r")",
    re.IGNORECASE | re.DOTALL,
)


def strip_digitization_pages(pages: list[dict]) -> int:
    """Mark entire Google Books / Internet Archive / HathiTrust cover-sheet pages as skipped."""
    dropped = 0
    for p in pages:
        txt = p.get("text") or ""
        if txt and DIGITIZATION_PAGE_RE.search(txt):
            p["text"] = ""
            p["action"] = "skipped"
            p["reason"] = "digitization_boilerplate_page"
            dropped += 1
    return dropped


def polish_page_texts(pages: list[dict], vocab: set[str]) -> None:
    """Fix residual HTML entities (&quot;/&gt;) and broken space-hyphens ('speci- mens')."""
    space_hyphen_re = re.compile(r"\b([A-Za-z]{2,})-\s+([a-z]{2,})\b")

    def _join_if_word(m: re.Match) -> str:
        joined = m.group(1) + m.group(2)
        return joined if _is_known_word(joined, vocab) else m.group(0)

    for p in pages:
        txt = p.get("text") or ""
        if not txt:
            continue
        if "&quot;" in txt or "&gt;" in txt or "&lt;" in txt or "&amp;" in txt:
            txt = html.unescape(txt)
        txt = space_hyphen_re.sub(_join_if_word, txt)
        p["text"] = txt


# ---------------------------------------------------------------------------
# Layer 4: IA cover fallback + cover.xhtml + <guide> embedding
# ---------------------------------------------------------------------------

def _http_get(url: str, timeout: int = 15) -> bytes | None:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=timeout) as r:
            return r.read() if r.status == 200 else None
    except Exception:
        return None


def _validate_cover_jpg(raw: bytes | None) -> bytes | None:
    if not raw or len(raw) < 3000:
        return None
    try:
        im = Image.open(io.BytesIO(raw))
        im.load()
        if im.size[0] < 100 or im.size[1] < 130:
            return None
        extrema = im.convert("L").getextrema()
        if extrema[1] - extrema[0] < 15:
            return None
        if im.mode != "RGB":
            im = im.convert("RGB")
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=90)
        return buf.getvalue()
    except Exception:
        return None


def fetch_ia_cover_fallback(pdf_stem: str, title: str, author: str) -> tuple[bytes | None, str]:
    # 1. Direct IA identifier from filename (Author_<ia_id>)
    if "_" in pdf_stem:
        cand = pdf_stem.split("_", 1)[1].strip()
        if " " not in cand and len(cand) >= 5 and re.match(r"^[A-Za-z0-9._-]+$", cand):
            cands = [cand, cand[:-5]] if cand.endswith("_text") else [cand]
            for cid in cands:
                jpg = _validate_cover_jpg(_http_get(f"https://archive.org/services/img/{urllib.parse.quote(cid)}"))
                if jpg:
                    return jpg, f"ia_direct:{cid}"
    # 2. IA Search fallback
    q = urllib.parse.urlencode({"q": f"{title} {author}".strip(), "fl[]": "identifier", "rows": 4, "output": "json"})
    raw = _http_get(f"https://archive.org/advancedsearch.php?{q}")
    if raw:
        try:
            for doc in json.loads(raw).get("response", {}).get("docs", []):
                cid = doc.get("identifier")
                if cid:
                    jpg = _validate_cover_jpg(_http_get(f"https://archive.org/services/img/{urllib.parse.quote(cid)}"))
                    if jpg:
                        return jpg, f"ia_search:{cid}"
        except Exception:
            pass
    return None, "none"


def ensure_cover_page_in_epub(epub_bytes: bytes, cover_bytes: bytes | None) -> bytes:
    """Guarantee OEBPS/cover.jpg + OEBPS/cover.xhtml (first spine item) + <guide> + <meta name='cover'/>."""
    if not cover_bytes:
        return epub_bytes
    out_buf = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zin, zipfile.ZipFile(out_buf, "w") as zout:
        zout.writestr("mimetype", "application/epub+zip", compress_type=zipfile.ZIP_STORED)
        for info in zin.infolist():
            if info.filename in ("mimetype", "OEBPS/cover.jpg", "OEBPS/cover.xhtml"):
                continue
            data = zin.read(info.filename)
            if info.filename == "OEBPS/content.opf":
                opf = data.decode("utf-8")
                opf = re.sub(r'\s*<meta\s+name="cover"[^>]*/>\s*', "\n", opf)
                opf = re.sub(r'\s*<item\s+id="(?:cover|cover-image)"[^>]*/>\s*', "\n", opf)
                opf = re.sub(r'\s*<itemref\s+idref="cover"[^>]*/>\s*', "\n", opf)
                opf = re.sub(r'\s*<guide>.*?</guide>\s*', "\n", opf, flags=re.S)
                opf = opf.replace("</metadata>", '    <meta name="cover" content="cover-image"/>\n  </metadata>', 1)
                opf = opf.replace(
                    "</manifest>",
                    '    <item id="cover-image" href="cover.jpg" media-type="image/jpeg" properties="cover-image"/>\n'
                    '    <item id="cover" href="cover.xhtml" media-type="application/xhtml+xml"/>\n  </manifest>',
                    1,
                )
                opf = re.sub(r'(<spine[^>]*>)', r'\1\n    <itemref idref="cover" linear="yes"/>', opf, count=1)
                opf = opf.replace("</package>", '  <guide>\n    <reference type="cover" title="Cover" href="cover.xhtml"/>\n  </guide>\n</package>', 1)
                data = opf.encode("utf-8")
            zout.writestr(info.filename, data, compress_type=zipfile.ZIP_DEFLATED)
        zout.writestr("OEBPS/cover.jpg", cover_bytes, compress_type=zipfile.ZIP_DEFLATED)
        zout.writestr("OEBPS/cover.xhtml", COVER_XHTML, compress_type=zipfile.ZIP_DEFLATED)
    return out_buf.getvalue()


# ---------------------------------------------------------------------------
# Layer 5: Hard Quarantine Gates (Structure + Spell/OCR + Cover)
# ---------------------------------------------------------------------------

def audit_epub_bytes(epub_bytes: bytes, vocab: set[str]) -> dict:
    """Validate EPUB 3.0 structure, embedded cover, word count, and spell/OCR quality."""
    errors: list[str] = []
    total_words = 0
    unknown_lower = 0
    ocr_hard = 0
    has_cover = False
    chapters = 0

    try:
        with zipfile.ZipFile(io.BytesIO(epub_bytes), "r") as zf:
            names = zf.namelist()
            if not names or names[0] != "mimetype":
                errors.append("mimetype_not_first")
            if "OEBPS/content.opf" not in names:
                return {"errors": errors + ["missing_opf"], "words": 0, "chapters": 0, "has_cover": False, "issue_pct": 100.0, "ocr_pct": 100.0}

            opf = ET.fromstring(zf.read("OEBPS/content.opf"))
            ns = {"opf": "http://www.idpf.org/2007/opf"}
            manifest_ids = {el.attrib["id"] for el in opf.findall(".//opf:manifest/opf:item", ns) if "id" in el.attrib}
            itemrefs = opf.findall(".//opf:spine/opf:itemref", ns)
            if not itemrefs:
                errors.append("empty_spine")
            for ir in itemrefs:
                idref = ir.attrib.get("idref")
                if not idref:
                    errors.append("spine_missing_idref")
                elif idref not in manifest_ids:
                    errors.append(f"spine_idref_mismatch:{idref}")

            has_cover = ("OEBPS/cover.jpg" in names) and ("OEBPS/cover.xhtml" in names)

            for name in names:
                if name.startswith("OEBPS/") and name.endswith(".xhtml") and name not in ("OEBPS/nav.xhtml", "OEBPS/cover.xhtml", "OEBPS/title.xhtml"):
                    chapters += 1
                    root = ET.fromstring(zf.read(name).decode("utf-8", errors="replace"))
                    text = " ".join(root.itertext())
                    for tok in TOKEN_RE.findall(text):
                        if tok.isdigit() or len(tok) <= 1:
                            continue
                        total_words += 1
                        if DIGIT_ALPHA_RE.match(tok) and not re.match(r"^\d+(?:st|nd|rd|th|s)$", tok, re.I):
                            ocr_hard += 1
                        elif MIXED_CASE_RE.match(tok) and not tok.startswith(("Mc", "Mac", "De", "La")):
                            ocr_hard += 1
                        elif tok.isalpha() and BAD_CLUSTER_RE.search(tok) and not _is_known_word(tok, vocab):
                            ocr_hard += 1
                        elif tok[0].islower() and not _is_known_word(tok, vocab):
                            unknown_lower += 1
    except Exception as exc:
        errors.append(f"zip_xml_error:{exc}")

    issue_pct = round(((unknown_lower + ocr_hard) / max(1, total_words)) * 100.0, 2)
    ocr_pct = round((ocr_hard / max(1, total_words)) * 100.0, 3)
    return {
        "errors": errors,
        "words": total_words,
        "chapters": chapters,
        "has_cover": has_cover,
        "issue_pct": issue_pct,
        "ocr_pct": ocr_pct,
    }


def _load_prep_config(config_path: Path) -> dict:
    return yaml.safe_load(config_path.read_text(encoding="utf-8")) or {} if config_path.exists() else {}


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
    vocab: set[str],
    *,
    root: Path | None = None,
    title_override: str | None = None,
    author_override: str | None = None,
    language: str = "en",
    use_llm: bool = True,
    allow_ocr: bool = True,
    write_package: bool = False,
    min_words: int = 2000,
    max_issue_pct: float = 1.0,
    max_ocr_pct: float = 0.15,
) -> dict:
    t0 = time.perf_counter()
    job_id = str(uuid.uuid4())[:8]
    path_title, path_author = _infer_hints_from_path(pdf_path, root)

    # Layer 1: Triage & optional force-OCR
    triage_mode, triage_info = triage_pdf(pdf_path, vocab)
    data, ocr_action = maybe_run_ocrmypdf(pdf_path, triage_mode, allow_ocr)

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

        # Scrub entire Google Books / Internet Archive / HathiTrust curation pages first
        dropped_boiler_pages = strip_digitization_pages(doc["pages"])
        if dropped_boiler_pages:
            logger.info("Stripped %d digitization boilerplate page(s)", dropped_boiler_pages)

        for page in doc["pages"]:
            if page.get("action") == "skipped":
                continue
            action, reason = classify_page(page)
            page["action"] = action
            page["reason"] = reason
        raw_pages = doc["pages"]
        fm_sections = classify_frontmatter(raw_pages)
        chapters = detect_chapters(raw_pages, fm_sections)
        strip_headings = getattr(prep_cleanup, "strip_heading_lines", None)
        if strip_headings is not None:
            raw_pages, _ = strip_headings(raw_pages, chapters)

        doc["pages"], _ = prep_cleanup.normalize_pages(
            raw_pages, title=title, author=author, settings=norm_settings
        )
        join_cross = getattr(prep_cleanup, "join_cross_page_hyphens", None)
        if join_cross is not None:
            doc["pages"], _ = join_cross(doc["pages"], "eng" if language.startswith("en") else language)
        polish_page_texts(doc["pages"], vocab)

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
            except Exception:
                cover_bytes, cover_source = None, "none"

        # Layer 4 fallback: Internet Archive direct ID / search cover
        if not cover_bytes or cover_source == "placeholder":
            ia_cov, ia_src = fetch_ia_cover_fallback(pdf_path.stem, title, author)
            if ia_cov:
                cover_bytes, cover_source = ia_cov, ia_src

        ledger = build_page_ledger("pdf", str(pdf_path), raw_pages, chapters, fm_sections)
        ledger_errors = validate_page_ledger(ledger, doc["total_pages"])
        script = build_narrator_script(
            job_id, "pdf", str(pdf_path), title, author, language, doc["pages"], chapters
        )
        script_errors = validate_script(script, ledger)

        epub_data = build_epub(title, author, language, doc["pages"], chapters, cover=cover_bytes)
        epub_data = ensure_cover_page_in_epub(epub_data, cover_bytes)

        # Layer 5: Hard Quarantine Gates
        audit = audit_epub_bytes(epub_data, vocab)
        gate_reasons: list[str] = list(audit["errors"])
        if audit["words"] < min_words:
            gate_reasons.append(f"words={audit['words']}<{min_words}")
        if audit["issue_pct"] > max_issue_pct:
            gate_reasons.append(f"spell_issue={audit['issue_pct']}%>{max_issue_pct}%")
        if audit["ocr_pct"] > max_ocr_pct:
            gate_reasons.append(f"hard_ocr={audit['ocr_pct']}%>{max_ocr_pct}%")
        if not audit["has_cover"]:
            gate_reasons.append("missing_cover")

        passed = len(gate_reasons) == 0
        target_dir = out_dir if passed else (out_dir / "quarantine")
        target_dir.mkdir(parents=True, exist_ok=True)

        stem = _safe_filename(author, title)
        epub_out = target_dir / f"{stem}.epub"
        tmp_out = epub_out.with_suffix(".epub.tmp")
        tmp_out.write_bytes(epub_data)
        os.replace(tmp_out, epub_out)
        sha256 = hashlib.sha256(epub_data).hexdigest()

        if write_package:
            pkg_dir = target_dir / f"{stem}_package"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            (pkg_dir / "book.epub").write_bytes(epub_data)
            (pkg_dir / "script.json").write_text(json.dumps(script, indent=2), encoding="utf-8")
            (pkg_dir / "page-ledger.json").write_text(json.dumps(ledger, indent=2), encoding="utf-8")
            if cover_bytes:
                (pkg_dir / "cover.jpg").write_bytes(cover_bytes)

        return {
            "pdf": str(pdf_path),
            "epub": str(epub_out),
            "sha256": sha256,
            "title": title,
            "author": author,
            "triage": ocr_action,
            "pages": doc["total_pages"],
            "chapters": audit["chapters"],
            "body_words": audit["words"],
            "spell_issue_pct": audit["issue_pct"],
            "hard_ocr_pct": audit["ocr_pct"],
            "cover_source": cover_source,
            "has_cover": audit["has_cover"],
            "ledger_errors": len(ledger_errors),
            "script_errors": len(script_errors),
            "status": "PASS" if passed else "QUARANTINE",
            "reasons": "; ".join(gate_reasons),
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }
    except Exception as exc:
        logger.exception("Failed on %s", pdf_path)
        return {
            "pdf": str(pdf_path),
            "epub": "",
            "sha256": "",
            "title": title_override or path_title,
            "author": author_override or path_author,
            "triage": ocr_action,
            "pages": triage_info.get("pages", 0),
            "chapters": 0,
            "body_words": 0,
            "spell_issue_pct": 100.0,
            "hard_ocr_pct": 100.0,
            "cover_source": "",
            "has_cover": False,
            "ledger_errors": 0,
            "script_errors": 0,
            "status": "ERROR",
            "reasons": f"{type(exc).__name__}: {exc}",
            "elapsed_s": round(time.perf_counter() - t0, 1),
        }


def main() -> int:
    _ensure_windows_dict()
    ap = argparse.ArgumentParser(description="Bulletproof standalone rev2 PDF -> Clean EPUB 3.0 CLI")
    ap.add_argument("source", type=Path, help="Single PDF file or root folder of PDFs")
    ap.add_argument("--out", type=Path, required=True, help="Output folder (failures go to <out>/quarantine/)")
    ap.add_argument("--config", type=Path, default=REPO_ROOT / "config" / "worker-prep.yaml")
    ap.add_argument("--report", type=Path, help="Manifest CSV path (default: <out>/prep_manifest.csv)")
    ap.add_argument("--lexicon", type=Path, default=REPO_ROOT / "config" / "pronunciation_lexicon.json", help="Pronunciation/whitelist lexicon JSON for spell gate")
    ap.add_argument("--title", help="Override title (single-PDF mode)")
    ap.add_argument("--author", help="Override author (single-PDF mode)")
    ap.add_argument("--language", default="en")
    ap.add_argument("--no-llm", action="store_true", help="Disable LLM OCR cleanup")
    ap.add_argument("--no-ocr", action="store_true", help="Disable auto ocrmypdf force-OCR")
    ap.add_argument("--package", action="store_true", help="Also write script.json + page-ledger.json folder")
    ap.add_argument("--resume", action="store_true", help="Skip PDFs already marked PASS in --report")
    ap.add_argument("--min-words", type=int, default=2000)
    ap.add_argument("--max-issue-pct", type=float, default=1.0)
    ap.add_argument("--max-ocr-pct", type=float, default=0.15)
    ap.add_argument("--skip-dir", action="append", default=["Sumerian Swindle"])
    args = ap.parse_args()

    cfg = _load_prep_config(args.config)
    vocab = _get_vocab(args.lexicon)
    report_path = args.report or (args.out / "prep_manifest.csv")

    prior_pass: dict[str, dict] = {}
    if args.resume and report_path.exists():
        for r in csv.DictReader(open(report_path, encoding="utf-8")):
            if r.get("status") == "PASS" and r.get("epub") and Path(r["epub"]).exists():
                prior_pass[r["pdf"]] = r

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

    logger.info(
        "Tool 1 prep_local: %d PDF(s) | LLM=%s | auto-OCR=%s | resume=%d cached",
        len(pdfs),
        not args.no_llm and bool(os.environ.get("LLM_BASE_URL")),
        not args.no_ocr and bool(shutil.which("ocrmypdf")),
        len(prior_pass),
    )

    rows = []
    for i, pdf in enumerate(pdfs, 1):
        if str(pdf) in prior_pass:
            rows.append(prior_pass[str(pdf)])
            print(f"[{i}/{len(pdfs)}] CACHED_PASS | {pdf.name}", flush=True)
            continue
        res = prep_one_pdf(
            pdf,
            args.out,
            cfg,
            vocab,
            root=root,
            title_override=args.title if len(pdfs) == 1 else None,
            author_override=args.author if len(pdfs) == 1 else None,
            language=args.language,
            use_llm=not args.no_llm,
            allow_ocr=not args.no_ocr,
            write_package=args.package,
            min_words=args.min_words,
            max_issue_pct=args.max_issue_pct,
            max_ocr_pct=args.max_ocr_pct,
        )
        rows.append(res)
        print(
            f"[{i}/{len(pdfs)}] {res['status']:10s} | triage={res['triage']:18s} | "
            f"{res['chapters']:2d} ch | {res['body_words']:6d} w | spell={res['spell_issue_pct']:5.2f}% | "
            f"cover={res['cover_source']} | {res['elapsed_s']}s | {pdf.name}",
            flush=True,
        )
        if res["reasons"]:
            print(f"    gate: {res['reasons']}", flush=True)

    if rows:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        with open(report_path, "w", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(rows[0].keys()))
            w.writeheader()
            w.writerows(rows)
        passed = sum(1 for r in rows if r["status"] == "PASS")
        quar = sum(1 for r in rows if r["status"] == "QUARANTINE")
        errs = sum(1 for r in rows if r["status"] == "ERROR")
        print(f"\nMANIFEST: {report_path} | PASS={passed} | QUARANTINE={quar} | ERROR={errs}")

    return 0 if all(r["status"] != "ERROR" for r in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
