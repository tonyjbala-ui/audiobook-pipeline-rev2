"""PDF parsing: PyMuPDF extraction + OCR fallback + old pipeline's unit-based structure detection.

The new pipeline uses PyMuPDF for text extraction. If a page has no text layer
(scanned PDF), it falls back to Tesseract OCR. The old pipeline's structure
detection works on "units" (pages with layout text and geometry). We convert
PyMuPDF pages into units so the old structure.py, pageparts.py, and treatise.py
can work without modification.
"""

from __future__ import annotations

import difflib
import json as _json
import logging
import os as _os
import pathlib as _pathlib
import re

import fitz  # PyMuPDF

from worker.common.errors import NonRetryableError
from worker.prep import ocr_signals

logger = logging.getLogger(__name__)


# Landscape aspect ratio threshold for detecting 2-up (double-page spread) scans.
# Standard US Letter 2-up (11"x8.5" = 792x612 pt) has ratio 1.294.
_TWO_UP_ASPECT_RATIO = 1.15

# Embedded-text quality thresholds for detecting corrupted scanner OCR layers.
# Clean English prose typically scores >= 0.92 dictionary share and < 0.02 junk tokens.
# Because re-OCR only replaces embedded text when the new OCR scores better,
# triggering at < 0.88 catches degraded scanner layers (0.73-0.87) safely.
_GARBLED_DICT_SHARE_THRESHOLD = 0.88
_GARBLED_JUNK_RATIO_THRESHOLD = 0.05
_GARBLED_SHORT_LINE_RATIO_THRESHOLD = 0.35
_GARBLED_MIN_TOKENS = 5

# A scanned PDF page is backed by a raster image covering at least this share
# of the page area. Born-digital PDFs with small figures/logos stay below it.
_SCAN_IMAGE_COVERAGE_THRESHOLD = 0.6

# Shared corruption regexes/helpers (one definition in ocr_signals.py).
_OCR_SYMBOL_CORRUPTION_RE = ocr_signals.OCR_SYMBOL_CORRUPTION_RE
_OCR_DIGIT_LETTER_RE = ocr_signals.OCR_DIGIT_LETTER_RE
_OCR_MID_CASE_RE = ocr_signals.OCR_MID_CASE_RE


def _junk_token_ratio(text: str) -> float:
    """Fraction of whitespace tokens showing clear OCR character corruption."""
    return ocr_signals.junk_token_ratio(text)


def page_image_coverage(page, clip=None) -> float:
    """Largest raster-image coverage of the page (or clip), as a 0..1 fraction."""
    try:
        infos = page.get_image_info(xrefs=False)
    except Exception:  # noqa: BLE001 - geometry is best-effort
        return 0.0
    target = clip if clip is not None else page.rect
    try:
        area = float(target.width * target.height)
    except Exception:  # noqa: BLE001
        return 0.0
    if area <= 0:
        return 0.0
    best = 0.0
    for info in infos or []:
        bbox = info.get("bbox")
        if not bbox:
            continue
        try:
            r = fitz.Rect(bbox) & target
            if r.width <= 0 or r.height <= 0:
                continue
            best = max(best, float(r.width * r.height) / area)
        except Exception:  # noqa: BLE001
            continue
    return min(1.0, best)


def page_has_full_page_scan_image(page, clip=None) -> bool:
    """True when a raster scan image backs most/all of the page area."""
    return page_image_coverage(page, clip) >= _SCAN_IMAGE_COVERAGE_THRESHOLD


def is_scanned_embedded_ocr_page(page, text: str, clip=None) -> bool:
    """True for a scanned page carrying an embedded (scanner OCR) text layer.

    Distinguishes archive/library scans (full-page raster backing plus an
    embedded text layer) from born-digital typeset PDFs (no full-page raster
    backing), whose non-dictionary words are author intent and never rewritten.
    """
    return bool((text or "").strip()) and page_has_full_page_scan_image(page, clip)


def _short_line_ratio(text: str) -> float:
    """Fraction of non-empty lines that are 1-4 chars (vertical margin/gutter OCR fragmentation)."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < 10:
        return 0.0
    short = sum(1 for ln in lines if len(ln) <= 4)
    return short / len(lines)


def is_garbled_embedded_text(text: str, language: str = "eng") -> bool:
    """Return True if an embedded PDF text layer looks like degraded scanner OCR.

    Used only on pages that also carry a full-page scan raster so born-digital
    PDFs with technical jargon or equations are never falsely re-OCR'd. Besides
    whole-page junk/short-line/dictionary-share gates, this catches localized
    garbage runs and alphabetic OCR corruption (near-dictionary tokens,
    vowel-less collisions, joined words) that can leave dict_share >= 0.88.
    """
    tokens = text.split()
    if len(tokens) < _GARBLED_MIN_TOKENS:
        return False

    if _junk_token_ratio(text) >= _GARBLED_JUNK_RATIO_THRESHOLD:
        return True

    if _short_line_ratio(text) >= _GARBLED_SHORT_LINE_RATIO_THRESHOLD:
        return True

    from worker.prep import dicts

    try:
        share = dicts.share(text, language)
        dictionary = dicts.words(language)
    except (FileNotFoundError, ValueError, PermissionError, OSError):
        return False
    if share < _GARBLED_DICT_SHARE_THRESHOLD:
        return True

    # Localized junk runs: two or more consecutive symbol/digit/case-corrupt
    # tokens, or a run of three or more consecutive non-dictionary tokens,
    # even when the whole page's dictionary share is high.
    corrupt_run = 0
    non_dict_run = 0
    lower_garbage_run = 0
    suspicious_alpha = 0
    for tok in tokens:
        if ocr_signals.is_corrupt_token(tok):
            corrupt_run += 1
            if corrupt_run >= 2:
                return True
        else:
            corrupt_run = 0
        plain = ocr_signals._plain_word(tok)
        if (
            len(plain) == 2
            and plain.isalpha()
            and not ocr_signals.is_dictionary_word(tok, dictionary)
        ):
            return True
        if (
            len(plain) >= 2
            and plain.isalpha()
            and not ocr_signals.is_dictionary_word(tok, dictionary)
        ):
            non_dict_run += 1
            if plain[:1].islower():
                lower_garbage_run += 1
                if lower_garbage_run >= 2:
                    return True
            else:
                lower_garbage_run = 0
            if ocr_signals.looks_like_alphabetic_ocr_damage(tok, dictionary):
                suspicious_alpha += 1
            if non_dict_run >= 3:
                return True
        else:
            non_dict_run = 0
            lower_garbage_run = 0
    if suspicious_alpha >= 1:
        return True
    return False


def _is_better_text(candidate: str, original: str, language: str = "eng") -> bool:
    """Return True if candidate OCR text is higher quality than original embedded text."""
    if not candidate.strip():
        return False
    from worker.prep import dicts

    try:
        cand_share = dicts.share(candidate, language)
        orig_share = dicts.share(original, language)
        if abs(cand_share - orig_share) >= 0.03:
            return cand_share > orig_share
        # A garbled embedded layer often improves by only a few points of
        # dictionary share because the scanner's proper names and folios stay
        # intact. Accept a modest improvement when the candidate is not
        # noisier than the original; a clean image re-OCR jumps 2-3 points.
        if (
            cand_share > orig_share
            and _junk_token_ratio(candidate) <= _junk_token_ratio(original) + 0.01
        ):
            return True
    except (FileNotFoundError, ValueError, PermissionError, OSError):
        pass
    return _junk_token_ratio(candidate) < _junk_token_ratio(original)


def _is_2up_document(doc, start_idx: int, end_idx: int) -> bool:
    """Return True if the page range is predominantly landscape 2-up spreads."""
    count = end_idx - start_idx
    if count <= 0:
        return False
    landscape = 0
    for idx in range(start_idx, end_idx):
        rect = doc[idx].rect
        if rect.height > 0 and (rect.width / rect.height) >= _TWO_UP_ASPECT_RATIO:
            landscape += 1
    return (landscape / count) >= 0.5


def _page_is_2up_spread(page, is_2up_doc: bool) -> bool:
    """Return True if this individual page should be split into left/right halves."""
    if not is_2up_doc:
        return False
    rect = page.rect
    if rect.height <= 0 or (rect.width / rect.height) < _TWO_UP_ASPECT_RATIO:
        return False
    # Scanned 2-up spread: has an embedded image spanning the landscape page.
    if page.get_images(full=True):
        return True
    # Digital 2-up spread: text blocks on both left and right halves, few crossing center.
    mid = (rect.x0 + rect.x1) / 2.0
    margin = rect.width * 0.04
    left_blocks = 0
    right_blocks = 0
    crossing_blocks = 0
    for b in page.get_text("blocks"):
        if len(b) >= 7 and b[6] == 0 and str(b[4]).strip():
            x0, x1 = b[0], b[2]
            if x1 <= mid + margin:
                left_blocks += 1
            elif x0 >= mid - margin:
                right_blocks += 1
            else:
                crossing_blocks += 1
    return left_blocks >= 1 and right_blocks >= 1 and crossing_blocks <= max(1, (left_blocks + right_blocks) // 4)


def _page_slices(doc, start_idx: int, end_idx: int) -> list[tuple[int, str | None, fitz.Rect | None]]:
    """Build the ordered list of logical page slices (pdf_idx, side, clip_rect)."""
    is_2up_doc = _is_2up_document(doc, start_idx, end_idx)
    slices: list[tuple[int, str | None, fitz.Rect | None]] = []
    for idx in range(start_idx, end_idx):
        page = doc[idx]
        if _page_is_2up_spread(page, is_2up_doc):
            r = page.rect
            mid = (r.x0 + r.x1) / 2.0
            slices.append((idx, "left", fitz.Rect(r.x0, r.y0, mid, r.y1)))
            slices.append((idx, "right", fitz.Rect(mid, r.y0, r.x1, r.y1)))
        else:
            slices.append((idx, None, None))
    return slices


def _page_line_geom(page, clip=None) -> list[dict] | None:
    """Per-line geometry from PyMuPDF's dict extraction (COS ask A32, #175).

    Returns a list parallel to the page's text lines: each entry is
    ``{"x", "y", "size", "text"}`` — the line's left edge, top edge, the
    largest span size on the line, and the line's text — or ``None`` when the
    page has no extractable text layer. ``get_text("text")`` alone discards
    font size and vertical position, which is exactly what separates a running
    header (small, repeated top y-band) from body content (body size, body
    block). Returns ``None`` on any extraction error so callers fall back to
    the text-only path.
    """
    try:
        d = page.get_text("dict", clip=clip) if clip is not None else page.get_text("dict")
    except Exception:  # noqa: BLE001 - geometry is best-effort; never break parsing
        return None
    x_offset = clip.x0 if clip is not None else 0.0
    lines = []
    for block in d.get("blocks", []):
        if block.get("type") != 0:  # 0 = text block
            continue
        for line in block.get("lines", []):
            spans = line.get("spans", [])
            if not spans:
                continue
            text = "".join(s.get("text", "") for s in spans)
            if not text.strip():
                continue
            xs = [s["bbox"][0] - x_offset for s in spans if s.get("bbox")]
            ys = [s["bbox"][1] for s in spans if s.get("bbox")]
            sizes = [s.get("size", 0) for s in spans]
            if not xs or not ys:
                continue
            lines.append({
                "x": min(xs),
                "y": min(ys),
                "size": max(sizes) if sizes else 0,
                "text": text,
            })
    if not lines:
        return None
    lines.sort(key=lambda ln: (ln["y"], ln["x"]))
    return lines


def _outline_title_score(title: str, text: str) -> float:
    """How well an outline title matches a logical page's text (#39, 2-up mapping)."""
    norm_title = re.sub(r"[^a-z0-9 ]+", "", title.lower()).strip()
    norm_text = re.sub(r"[^a-z0-9 ]+", "", (text or "").lower()).strip()
    if not norm_title or not norm_text:
        return 0.0
    if norm_title in norm_text:
        return 1.0 + min(len(norm_title) / max(len(norm_text), 1), 0.5)
    head = norm_text[: max(60, len(norm_title) + 80)]
    return difflib.SequenceMatcher(None, norm_title, head).ratio()


def _extract_logical_outline(doc, slices, pages: list[dict]) -> list[dict]:
    """Read PyMuPDF bookmarks (doc.get_toc) and map physical PDF pages to logical pages.

    On 2-up spreads one physical page becomes two logical pages; the outline
    title is matched against both halves' text so the chapter lands on the
    side that actually carries its heading (falling back to the left half).
    """
    try:
        raw = doc.get_toc(simple=True) or []
    except Exception:  # noqa: BLE001 - bookmark extraction is best-effort
        return []
    by_phys: dict[int, list[tuple[int, str]]] = {}
    for logical_idx, (pdf_idx, _side, _clip) in enumerate(slices):
        if logical_idx >= len(pages):
            continue
        logical_page = pages[logical_idx].get("page")
        if not isinstance(logical_page, int):
            continue
        by_phys.setdefault(pdf_idx + 1, []).append((logical_page, pages[logical_idx].get("text") or ""))
    outline: list[dict] = []
    for row in raw:
        if not isinstance(row, (list, tuple)) or len(row) < 3:
            continue
        level_raw, title_raw, page_raw = row[0], row[1], row[2]
        title = str(title_raw or "").strip()
        try:
            physical_page = int(page_raw)
            level = int(level_raw)
        except (TypeError, ValueError):
            continue
        if not title or physical_page < 1:
            continue
        candidates = by_phys.get(physical_page) or []
        if not candidates:
            continue
        if len(candidates) == 1:
            logical_page = candidates[0][0]
        else:
            logical_page = max(candidates, key=lambda c: _outline_title_score(title, c[1]))[0]
        outline.append({"level": level, "title": title, "page": logical_page})
    return outline


def parse_pdf(data: bytes, use_ocr: bool = True, ocr_dpi: int = 300, progress_callback=None, llm_client=None, language: str = "eng", ocr_settings=None, checkpoint_dir: str | None = None, start_page: int | None = None, end_page: int | None = None, ocr_language: str | None = None) -> dict:
    """Parse PDF bytes into a structured document representation.

    Args:
        data: PDF file bytes.
        use_ocr: If True, use Tesseract OCR for pages with no text layer.
        ocr_dpi: Resolution for OCR rendering.
        progress_callback: Optional callable(page_num, total_pages) for progress updates.
        llm_client: Optional LLM client for cleaning up low-quality OCR pages.
        language: Language code for OCR and dictionary checking.
        ocr_settings: Optional OcrQualitySettings from config.
        checkpoint_dir: Optional directory for per-page OCR checkpoints. If set,
            completed pages are saved as page-{N}.json and skipped on restart.
        start_page: Optional 1-based start page (inclusive). Defaults to 1.
        end_page: Optional 1-based end page (inclusive). Defaults to last page.
    """
    from worker.prep.ocr_cleanup import OcrQualitySettings

    if ocr_settings is None:
        ocr_settings = OcrQualitySettings()
    # The gate's dictionary language must follow the job's actual OCR
    # language, not just the static config default (#48).
    ocr_settings.language = language

    if start_page is not None and start_page < 1:
        raise NonRetryableError(
            f"Invalid page_range: start_page {start_page} is not 1-based",
            error_code="invalid_page_range",
        )
    if end_page is not None and start_page is not None and end_page < start_page:
        raise NonRetryableError(
            f"Invalid page_range: end_page {end_page} is before start_page {start_page}",
            error_code="invalid_page_range",
        )
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as exc:
        # A file PyMuPDF cannot open at all will never open on retry (#317).
        raise NonRetryableError(f"Invalid PDF: cannot open input ({exc})", error_code="corrupt_input") from exc
    pages = []
    ocr_count = 0
    llm_cleanup_count = 0
    total_pages = len(doc)

    # Apply page range (1-based, inclusive)
    start_idx = (start_page or 1) - 1
    end_idx = end_page if end_page else total_pages
    start_idx = max(0, min(start_idx, total_pages))
    end_idx = max(start_idx + 1, min(end_idx, total_pages))
    page_count = end_idx - start_idx
    if page_count != total_pages:
        logger.info("Processing page range %d-%d of %d", start_idx + 1, end_idx, total_pages)

    # Load existing checkpoints
    checkpoints: dict[int, dict] = {}
    if checkpoint_dir:
        cp_path = _pathlib.Path(checkpoint_dir)
        cp_path.mkdir(parents=True, exist_ok=True)
        for f in cp_path.glob("page-*.json"):
            try:
                page_num = int(f.stem.split("-")[1])
                with open(f) as fh:
                    checkpoints[page_num] = _json.load(fh)
            except (ValueError, _json.JSONDecodeError, OSError):
                continue
        if checkpoints:
            logger.info("Loaded %d page checkpoints from %s", len(checkpoints), checkpoint_dir)

    def save_checkpoint(page_num: int, page_data: dict) -> None:
        if checkpoint_dir:
            cp_path = _pathlib.Path(checkpoint_dir)
            cp_file = cp_path / f"page-{page_num}.json"
            tmp_file = cp_file.with_suffix(".tmp")
            tmp_file.write_text(_json.dumps(page_data))
            tmp_file.rename(cp_file)

    slices = _page_slices(doc, start_idx, end_idx)
    logical_count = len(slices)
    has_spreads = any(side is not None for _, side, _ in slices)
    if has_spreads:
        logger.info(
            "Detected 2-up spread PDF: splitting %d PDF pages into %d logical pages",
            page_count,
            logical_count,
        )

    for logical_idx, (pdf_idx, side, clip) in enumerate(slices):
        checkpoint_key = logical_idx if has_spreads else pdf_idx
        logical_page_num = (logical_idx + 1) if has_spreads else (pdf_idx + 1)

        # Check if this page has a valid checkpoint
        if checkpoint_key in checkpoints:
            page_data = checkpoints[checkpoint_key]
            pages.append(page_data)
            # A resumed job must still report that OCR ran: the counter is
            # rebuilt from the checkpointed page records (#126 ocr_used).
            if page_data.get("ocr_quality"):
                ocr_count += 1
            logger.debug("Page %d loaded from checkpoint", logical_page_num)
            if progress_callback:
                progress_callback(logical_idx + 1, logical_count)
            continue

        page = doc[pdf_idx]
        text = (page.get_text("text", clip=clip) if clip is not None else page.get_text("text")).strip()
        # COS ask A32 (#175): carry per-line geometry so normalize_pages can
        # decide headers on font size and vertical position. get_text("text")
        # alone throws both away; get_text("dict") gives spans with bbox+size.
        geom = _page_line_geom(page, clip=clip) if text else None
        images = page.get_images(full=True)
        scan_coverage = page_image_coverage(page, clip=clip)
        scanned_with_text = bool(text) and scan_coverage >= _SCAN_IMAGE_COVERAGE_THRESHOLD
        ocr_quality = None
        ocr_result = None
        cleanup_record = None

        # Detect scanned PDFs with a severely corrupted embedded OCR layer
        # (e.g. old Canon scanner text layers) so we re-OCR from the image
        # instead of blindly shipping gibberish. Only full-page raster-backed
        # pages qualify; a born-digital PDF with an inline figure is untouched.
        garbled_embedded = bool(
            scanned_with_text and use_ocr and is_garbled_embedded_text(text, language)
        )
        if garbled_embedded:
            logger.info(
                "Page %d%s embedded text appears garbled (junk=%.2f); attempting re-OCR",
                pdf_idx + 1,
                f" ({side})" if side else "",
                _junk_token_ratio(text),
            )

        # If no text layer (or garbled scanner text layer) and OCR is enabled, try OCR
        if (not text or garbled_embedded) and use_ocr:
            from worker.prep import ocr
            from worker.prep import ocr_cleanup

            from worker.prep.ocr import normalize_tesseract_language
            ocr_kwargs: dict = {
                "dpi": ocr_dpi,
                "language": normalize_tesseract_language(ocr_language or language),
            }
            if clip is not None:
                ocr_kwargs["clip"] = clip
            candidate = ocr.ocr_page(page, **ocr_kwargs)
            cand_text = candidate["text"]
            use_candidate = bool(cand_text) and (
                not garbled_embedded or _is_better_text(cand_text, text, language)
            )
            if use_candidate:
                ocr_result = candidate
                text = cand_text
                # COS ask A33 (#175): an OCR'd page carries no embedded text
                # layer, so _page_line_geom has nothing to read. Its word boxes
                # DO have position and size; ocr_page turns them into the same
                # per-line geometry shape, so the header decision gets one
                # code path for scanned and born-digital pages alike.
                geom = ocr_result.get("geom")

                ocr_count += 1
                ocr_result = dict(ocr_result, page=logical_page_num)
                ocr_quality = ocr_cleanup.judge_ocr_quality(ocr_result, ocr_settings)

                # If quality is poor and we have an LLM client, try cleanup
                if (not ocr_quality["passed"] and llm_client
                        and ocr_settings.llm_cleanup_enabled
                        and not ocr_settings.site_batched):
                    logger.info(
                        "Page %d OCR quality poor (%s), attempting LLM cleanup",
                        logical_page_num,
                        ", ".join(ocr_quality["reasons"]),
                    )
                    import asyncio

                    failure: dict = {}
                    try:
                        cleaned = asyncio.run(
                            ocr_cleanup.cleanup_page_with_llm(
                                llm_client,
                                logical_page_num,
                                text,
                                ocr_quality,
                                ocr_settings,
                                failure_record=failure,
                            )
                        )
                        # Verify-and-revert (#65): accept only defect-attributed
                        # repairs; every other change returns to the OCR text.
                        cleaned, cleanup_record = ocr_cleanup.verify_cleanup(
                            logical_page_num,
                            text,
                            cleaned,
                            ocr_settings,
                            failure_reason=failure.get("reason"),
                        )
                        if cleanup_record.get("kept"):
                            logger.info(
                                "Page %d cleanup verified: %d kept, %d reverted%s",
                                logical_page_num,
                                len(cleanup_record["kept"]),
                                len(cleanup_record["reverted"]),
                                " (structural revert)" if cleanup_record.get("structural_revert") else "",
                            )
                        if cleanup_record.get("failure_reason"):
                            logger.warning(
                                "Page %d LLM cleanup failed validation: %s",
                                logical_page_num,
                                cleanup_record["failure_reason"],
                            )
                        if cleaned != text:
                            text = cleaned
                            llm_cleanup_count += 1
                            logger.info("Page %d LLM cleanup applied", logical_page_num)
                    except Exception as e:
                        logger.warning("Page %d LLM cleanup failed: %s", logical_page_num, e)
                        cleanup_record = {
                            "page": logical_page_num,
                            "kept": [],
                            "reverted": [],
                            "structural_revert": False,
                            "failure_reason": f"llm_error: {e}",
                        }

                logger.info(
                    "OCR used for page %d: %d chars, conf=%.1f, dict_share=%.2f%s",
                    logical_page_num,
                    len(text),
                    ocr_quality["confidence"],
                    ocr_quality["dict_share"],
                    " (LLM cleaned)" if llm_cleanup_count > 0 else "",
                )
            elif garbled_embedded:
                logger.warning(
                    "Re-OCR for garbled page %d%s did not improve on embedded text; keeping embedded text",
                    pdf_idx + 1,
                    f" ({side})" if side else "",
                )

        if ocr_result is not None:
            text_source = "ocr"
            embedded_ocr = False
        elif scanned_with_text:
            text_source = "embedded-ocr"
            embedded_ocr = True
        else:
            text_source = "text-layer"
            embedded_ocr = False
        page_data = {
            "page": logical_page_num,
            "text": text,
            "images": len(images),
            "ocr_quality": ocr_quality,
            "cleanup": cleanup_record,
            "low_conf_words": (ocr_result or {}).get("low_conf_words", 0),
            # Per-word OCR confidence for the declared inventory's
            # confidence router (#336/#339). Embedded scan OCR layers carry
            # no word confidences; the list stays empty there.
            "word_conf": (ocr_result or {}).get("word_conf", []),
            # Scanned-embedded-OCR classification (#328): full-page raster
            # backing plus an embedded text layer is never born-digital.
            "source": text_source,
            "embedded_ocr": embedded_ocr,
            "scan_image_coverage": round(scan_coverage, 3),
            # COS ask A32 (#175): per-line geometry for header decisions.
            "geom": geom,
        }
        if side is not None:
            page_data["source_pdf_page"] = pdf_idx + 1
            page_data["spread_side"] = side
        pages.append(page_data)

        # Save checkpoint for this page
        save_checkpoint(checkpoint_key, page_data)

        # Report progress every page (callback decides whether to actually report)
        if progress_callback:
            progress_callback(logical_idx + 1, logical_count)

    metadata = doc.metadata or {}
    outline = _extract_logical_outline(doc, slices, pages)
    doc.close()

    if ocr_count > 0:
        logger.info("OCR used for %d of %d pages (%d LLM cleaned)", ocr_count, len(pages), llm_cleanup_count)

    # Deterministic fragment-completion repairs (#70) and joined-word
    # repairs (#72): consume the non-dictionary declarations as repair
    # input, now that every page is parsed and the full book corpus is
    # available for the witness check.
    from worker.prep import ocr_cleanup

    fragment_repairs = ocr_cleanup.repair_fragment_completions(pages, language)
    joined_repairs = ocr_cleanup.repair_joined_words(pages, language)
    if fragment_repairs or joined_repairs:
        logger.info(
            "Deterministic repairs: %d fragment completions, %d joined words",
            len(fragment_repairs),
            len(joined_repairs),
        )

    # Scanned PDFs with an embedded OCR layer (#328): when the page carries
    # quality-gate signals or word-site-check flags, run LLM repair with
    # verify-and-revert. Born-digital text-layer pages never enter here.
    if (llm_client is not None and ocr_settings.llm_cleanup_enabled
            and not ocr_settings.site_batched):
        for p in pages:
            if not p.get("embedded_ocr") or p.get("cleanup"):
                continue
            page_text = p.get("text") or ""
            if not page_text.strip():
                continue
            quality = ocr_cleanup.judge_ocr_quality(
                {"text": page_text, "confidence": 100.0, "page": p.get("page")},
                ocr_settings,
            )
            p["embedded_ocr_quality"] = quality
            sites = ocr_cleanup.declare_page_words(p.get("page", 0), page_text, language)
            p["embedded_ocr_declared_before"] = [s["word"] for s in sites]
            if quality.get("passed") and not sites:
                continue
            reasons = list(quality.get("reasons") or [])
            if sites:
                reasons.append(
                    f"word_site_flags ({len(sites)} non-dictionary word site(s) declared)"
                )
            prompt_quality = dict(
                quality,
                reasons=reasons,
                confidence=quality.get("confidence", 100.0),
                dict_share=quality.get("dict_share", 0.0),
            )
            flagged = {s["word"] for s in sites}
            try:
                final_text, record = ocr_cleanup.repair_page_with_llm(
                    llm_client,
                    p.get("page", 0),
                    page_text,
                    prompt_quality,
                    ocr_settings,
                    flagged_words=flagged,
                )
            except Exception as e:  # noqa: BLE001 - containment; original text ships declared
                logger.warning(
                    "Page %s embedded-OCR LLM cleanup failed: %s", p.get("page"), e
                )
                record = {
                    "page": p.get("page"),
                    "kept": [],
                    "reverted": [],
                    "structural_revert": False,
                    "failure_reason": f"llm_error: {e}; original preserved",
                }
                final_text = page_text
            p["cleanup"] = record
            if record.get("failure_reason"):
                logger.warning(
                    "Page %s embedded-OCR cleanup failed validation: %s",
                    p.get("page"),
                    record["failure_reason"],
                )
            if final_text != page_text:
                p["text"] = final_text
                llm_cleanup_count += 1
                logger.info(
                    "Page %s embedded-OCR LLM cleanup verified: %d kept, %d reverted",
                    p.get("page"),
                    len(record.get("kept", [])),
                    len(record.get("reverted", [])),
                )

    return {
        "format": "pdf",
        "pages": pages,
        "total_pages": len(pages),
        # PDF outline/bookmarks (doc.get_toc) mapped to logical page numbers.
        "outline": outline,
        # Pages whose text came from OCR rather than an embedded text layer.
        # Drives the package contract's validation.ocr_used flag (#126).
        "ocr_count": ocr_count,
        "metadata": {
            "title": metadata.get("title") or "",
            "author": metadata.get("author") or "",
            "subject": metadata.get("subject") or "",
            "creator": metadata.get("creator") or "",
        },
    }


def pages_to_units(pages: list[dict]) -> list[dict]:
    """Convert PyMuPDF pages into the old pipeline's unit format.

    Each unit is a dict with:
      - pdf_page: 1-based page number
      - half: None (we don't split landscape pages yet)
      - text: the page text (layout preserved by PyMuPDF)
      - geom: the page's per-line geometry when the parser has it (embedded
        text layer or OCR word boxes), else None
      - normalized: {}

    The old structure.py and pageparts.py work with units. They use
    unit["text"].split("\\n") for line-based analysis and unit["geom"]
    for line positions (optional — they handle None).
    """
    units = []
    for p in pages:
        units.append({
            "pdf_page": p["page"],
            "half": p.get("spread_side"),
            "text": p["text"],
            "geom": p.get("geom"),
            "normalized": {},
        })
    return units


def classify_page(page: dict) -> tuple[str, str]:
    """Classify a single page. Returns (action, reason).

    Thin wrapper over page_types.classify_text_page — the canonical
    classifier shared with the EPUB path (issue #42).
    """
    from worker.prep.page_types import classify_text_page

    return classify_text_page(page["text"], page.get("images", 0))


def detect_chapters(
    pages: list[dict],
    fm_sections: dict[int, str] | None = None,
    outline: list[dict] | None = None,
    llm_client=None,
) -> list[dict]:
    """Detect chapter boundaries using the 3-tier cascade in structure.find_headings.

    Tier 1 accepts the PDF outline/bookmarks extracted by parse_pdf (mapped to
    logical pages, including 2-up splits). Tier 2 always reconciles printed TOC
    entries against body headings using folio-offset alignment. Tier 3 uses
    in-body headings plus layout geometry. A printed TOC of 3+ entries that
    deterministic alignment cannot reconcile gets one targeted LLM call when
    llm_client is supplied.

    Pages classified as a printed table of contents are excluded from the
    scan: their 'CHAPTER N' entry lines would otherwise be read as real
    chapter headings (Unfinished Victory p.4 yields a bogus 'Chapter 1'
    from its CONTENTS page).

    Falls back to the naive regex if the old pipeline's detection fails
    (e.g., no units available).

    fm_sections: precomputed frontmatter classification (from
    frontmatter.classify_frontmatter); computed here when omitted. Pass
    it in when the caller already ran classify_frontmatter for the page
    ledger, so the job computes it once (issue #42).
    """
    from worker.prep import frontmatter as fm
    from worker.prep import structure

    fm_map = fm_sections if fm_sections is not None else fm.classify_frontmatter(pages)
    toc_pages = [p for p in pages if fm_map.get(p["page"]) == "frontmatter-toc"]
    if not toc_pages:
        # Fallback: detect printed TOC pages in the opening frontmatter window by
        # dot-leader density even when the heading ('Contents') had OCR noise (#39).
        fm_limit = min(20, max(5, len(pages) // 5))
        toc_pages = [
            p for p in pages[:fm_limit]
            if sum(1 for ln in (p.get("text") or "").split("\n") if structure.TOC_ENTRY_RE.match(ln)) >= 3
        ]
    toc_page_nums = {p["page"] for p in toc_pages}
    scan_pages = [p for p in pages if p["page"] not in toc_page_nums]
    toc_entries = structure.parse_toc_entries(toc_pages) if toc_pages else []

    units = pages_to_units(scan_pages)
    try:
        heads = structure.find_headings(
            units, toc_entries=toc_entries, outline=outline, llm_client=llm_client
        )
        if heads:
            chapters = []
            for k, h in enumerate(heads):
                if k + 1 < len(heads):
                    nh = heads[k + 1]
                    last_unit = max(h["unit"], nh["unit"] - 1)
                else:
                    last_unit = len(units) - 1
                title = h.get("title") or f"Chapter {h['number']}"
                if h.get("label"):
                    # An unnumbered section (Introduction, Part I, ...) keeps
                    # its printed name as the section id.
                    slug = re.sub(r"[^a-z0-9]+", "-", h["label"].lower()).strip("-")
                    section = f"section-{slug}"
                else:
                    section = f"chapter-{h['number']}"
                ch = {
                    "number": h["number"],
                    "title": title,
                    "section": section,
                    "start_page": units[h["unit"]]["pdf_page"],
                    "end_page": units[last_unit]["pdf_page"],
                    "pages": [units[i]["pdf_page"] for i in range(h["unit"], last_unit + 1)],
                    # Exact heading lines on the opening page. The spoken
                    # header is added by the script, so these lines must be
                    # removed from the shipped text (#218 reopened).
                    "heading_page": units[h["unit"]]["pdf_page"],
                    "heading_line": h.get("line", -1),
                    "heading_end_line": h.get("title_end", 0),
                }
                if h.get("label"):
                    ch["label"] = h["label"]
                if h.get("synthetic"):
                    ch["synthetic"] = True
                chapters.append(ch)
            if chapters:
                return chapters
    except Exception:
        pass

    # Fallback: naive regex detection (TOC pages excluded here too)
    return _detect_chapters_naive(scan_pages)


def _detect_chapters_naive(pages: list[dict]) -> list[dict]:
    """Naive chapter detection (original implementation)."""
    from worker.prep.page_types import NUMBERED_HEADING_LINE_RE

    chapters = []
    current_chapter = None
    chapter_re = NUMBERED_HEADING_LINE_RE

    for page in pages:
        text = page["text"].strip()
        first_line = text.split("\n")[0].strip() if text else ""
        match = chapter_re.match(first_line)
        if match:
            if current_chapter:
                chapters.append(current_chapter)
            title = match.group(3).strip() or f"Chapter {match.group(2)}"
            current_chapter = {
                "number": len(chapters) + 1,
                "title": title,
                "section": f"chapter-{len(chapters) + 1}",
                "start_page": page["page"],
                "end_page": page["page"],
                "pages": [page["page"]],
            }
        elif current_chapter:
            current_chapter["end_page"] = page["page"]
            current_chapter["pages"].append(page["page"])

    if current_chapter:
        chapters.append(current_chapter)

    if not chapters:
        chapters = [
            {
                "number": 1,
                "title": "Main Content",
                "section": "chapter-1",
                "start_page": pages[0]["page"] if pages else 1,
                "end_page": pages[-1]["page"] if pages else 1,
                "pages": [p["page"] for p in pages],
            }
        ]

    return chapters
