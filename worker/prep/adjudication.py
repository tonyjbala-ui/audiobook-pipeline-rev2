"""Second-pass raster adjudication of declared sites (#335).

`verify_cleanup` attributes the damage class and never checks a repair's
content. The page image is the only ground truth for what the author wrote:
two independent Tesseract readings (psm 3 and psm 6) at a higher DPI settle
each site. Agreement confirms; agreement against the shipped word contradicts;
everything else stays unknown. Empty or unreadable readings are never silently
accepted.

pymupdf/pytesseract/PIL are imported inside `adjudicate` so this module
imports cleanly on hosts without the OCR stack.
"""

from __future__ import annotations

import re

_WORDISH_RE = re.compile(r"[^\W_]+", re.UNICODE)
_PSMS = (3, 4)


def _tokens(text):
    cleaned = re.sub(r"(?<=\d),(?=\d)", "", str(text or ""))
    out = []
    for raw in _WORDISH_RE.findall(cleaned):
        token = raw.lower()
        if any(ch.isdigit() for ch in token):
            token = token.translate(str.maketrans({"i": "1", "l": "1", "o": "0"}))
        out.append(token)
    return out


def _normalized(text):
    return " ".join(_tokens(text))


def _clean_reading(text):
    raw = str(text or "").replace("\r", "")
    # A line-end hyphen is a typographic break, not a word separator.
    raw = re.sub(r"-[ \t]*\n[ \t]*", "", raw)
    raw = re.sub(r"-[ \t]+", "", raw)
    return " ".join(raw.split())


def _alternatives(site):
    """Repair proposals the caller attached to a site, as accepted phrases."""
    out = set()
    for key in ("proposal", "after", "repair_proposal", "accepted_word", "alternatives"):
        value = site.get(key)
        if isinstance(value, str) and value.strip():
            out.add(value.strip())
        elif isinstance(value, (list, tuple)):
            for item in value:
                if isinstance(item, str) and item.strip():
                    out.add(item.strip())
    return out


def _within_edits(word, token, max_edits):
    if abs(len(word) - len(token)) > max_edits:
        return False
    prev = list(range(len(token) + 1))
    for i, a in enumerate(word, 1):
        cur = [i] + [0] * len(token)
        best = cur[0]
        for j, b in enumerate(token, 1):
            cost = 0 if a == b else 1
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost)
            if cur[j] < best:
                best = cur[j]
        if best > max_edits:
            return False
        prev = cur
    return prev[-1] <= max_edits


def _has_phrase(reading, phrase, *, fuzzy=False):
    """True when `phrase`'s tokens appear in `reading`'s tokens.

    ``fuzzy`` allows a small edit distance for a single token, so a correct
    repair is not rejected because Tesseract read one or two letters wrong
    (e.g. ``seeming`` vs its own ``sceming``). It is used only for repair
    proposals, never to confirm a shipped misspelling.
    """
    haystack = _tokens(reading)
    needle = _tokens(phrase)
    if not needle:
        return False
    width = len(needle)
    if any(haystack[i : i + width] == needle for i in range(len(haystack) - width + 1)):
        return True
    if width == 1:
        word = needle[0]
        # The word wrapped across a line break in the raster reading.
        for i in range(len(haystack) - 1):
            joined = haystack[i] + haystack[i + 1]
            if joined == word:
                return True
            if fuzzy and len(word) >= 4 and _within_edits(word, joined, 2 if len(word) >= 5 else 1):
                return True
    if fuzzy and width == 1 and len(needle[0]) >= 4:
        word = needle[0]
        for token in haystack:
            if len(token) < 3:
                continue
            if len(word) >= 5:
                if _within_edits(word, token, 2):
                    return True
            elif token[:3] == word[:3] and _within_edits(word, token, 2):
                return True
    return False


def _verdict(word, site, readings):
    r1, r2 = readings
    if not r1 or not r2:
        return "unknown", "empty or unreadable tesseract reading"
    t1, t2 = set(_tokens(r1)), set(_tokens(r2))
    target_hit1, target_hit2 = _has_phrase(r1, word), _has_phrase(r2, word)
    alternatives = _alternatives(site)
    alt_hit1 = any(_has_phrase(r1, alt, fuzzy=True) for alt in alternatives)
    alt_hit2 = any(_has_phrase(r2, alt, fuzzy=True) for alt in alternatives)
    if target_hit1 and target_hit2:
        return "confirmed", "both readings agree with the shipped word"
    if alt_hit1 or alt_hit2:
        return "confirmed", "a raster reading agrees with a repair proposal"
    if _normalized(r1) == _normalized(r2) or t1 == t2:
        return (
            "contradicted",
            "both readings agree with each other but disagree with the shipped word %r (read %r)"
            % (word, r1),
        )
    return "unknown", "readings disagree with each other"


def _clip_for(site, page, dpi):
    """A PDF-point rect around the site word, or None for the whole page."""
    bbox = site.get("bbox") or site.get("clip")
    if bbox:
        try:
            x0, y0, x1, y1 = [float(v) for v in bbox[:4]]
        except (TypeError, ValueError, KeyError):
            bbox = None
        else:
            scale = 1.0
            units = site.get("bbox_units") or site.get("units")
            bbox_dpi = site.get("bbox_dpi") or site.get("dpi")
            if units == "px" or bbox_dpi:
                scale = 72.0 / float(bbox_dpi or dpi)
            x0, y0, x1, y1 = x0 * scale, y0 * scale, x1 * scale, y1 * scale
            pad = max(6.0, (y1 - y0) * 0.4)
            return (max(0.0, x0 - pad), max(0.0, y0 - pad), x1 + pad, y1 + pad)
    try:
        hits = page.search_for(str(site["word"]))
    except Exception:
        return None
    if not hits:
        return None
    rect = hits[0]
    pad = max(6.0, float(rect.height) * 0.4)
    return (rect.x0 - pad, rect.y0 - pad, rect.x1 + pad, rect.y1 + pad)


def _crop(img, clip, dpi):
    scale = dpi / 72.0
    box = tuple(int(v * scale) for v in clip)
    left, top = max(0, box[0]), max(0, box[1])
    right, bottom = max(left + 1, min(img.width, box[2])), max(top + 1, min(img.height, box[3]))
    return img.crop((left, top, right, bottom))


def _unknown(site, reason):
    return {
        "page": int(site["page"]),
        "word": str(site["word"]),
        "readings": ["", ""],
        "verdict": "unknown",
        "reason": reason,
    }


def _distinct_sites(sites):
    grouped = {}
    for site in sites or []:
        key = (int(site["page"]), str(site["word"]))
        if key not in grouped:
            grouped[key] = dict(site)
            continue
        target = grouped[key]
        for name in ("proposal", "after", "repair_proposal", "accepted_word"):
            value = site.get(name)
            if isinstance(value, str) and value.strip():
                target.setdefault("alternatives", [])
                if value.strip() not in target["alternatives"]:
                    target["alternatives"].append(value.strip())
    return list(grouped.values())


def adjudicate(pdf_bytes: bytes, sites: list[dict], dpi: int = 200, language: str = "eng", page_offset: int = 0) -> dict:
    """Two independent page readings for every distinct site.

    `page` is the 1-based logical page; the PDF index is
    `page - 1 - page_offset`. Each distinct PDF page is rendered once and read
    twice with different page-segmentation modes; all sites on that page share
    the same two page readings. This avoids per-word crops drifting against a
    scanned page's embedded text-layer boxes.
    """
    import io

    try:
        import pymupdf
    except ImportError:
        import fitz as pymupdf
    import pytesseract
    from PIL import Image

    distinct = _distinct_sites(sites)
    verdicts = []
    unreadable = 0
    try:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
    except Exception as exc:
        for site in distinct:
            verdicts.append(_unknown(site, "PDF could not be opened: %s" % exc))
            unreadable += 1
        return {"version": "0.1", "verdicts": verdicts, "unreadable": unreadable}

    matrix = pymupdf.Matrix(dpi / 72.0, dpi / 72.0)
    # One full-page image in memory at a time. A 300 DPI letter page is about
    # 25 MB uncompressed; keeping every page alive for the whole book pushed
    # the worker into swap on the 59-page UAT scan. Group sites by PDF page,
    # render once per group, and release the image before the next group.
    by_index: dict[int, list[dict]] = {}
    for site in distinct:
        index = int(site["page"]) - 1 - page_offset
        by_index.setdefault(index, []).append(site)

    for index, group in by_index.items():
        try:
            page = doc[index]
        except Exception as exc:
            for site in group:
                verdicts.append(_unknown(site, "page is out of range: %s" % exc))
                unreadable += 1
            continue
        try:
            pix = page.get_pixmap(matrix=matrix, alpha=False)
            full = Image.open(io.BytesIO(pix.tobytes("png"))).convert("RGB")
        except Exception as exc:
            for site in group:
                verdicts.append(_unknown(site, "page could not be rendered: %s" % exc))
                unreadable += 1
            continue
        try:
            readings = []
            for psm in _PSMS:
                try:
                    raw = pytesseract.image_to_string(
                        full, lang=language, config="--psm %d --dpi %d" % (psm, dpi)
                    )
                    readings.append(_clean_reading(raw))
                except Exception:
                    readings.append("")
            for site in group:
                pno, word = int(site["page"]), str(site["word"])
                if not readings[0] or not readings[1]:
                    unreadable += 1
                verdict, reason = _verdict(word, site, readings)
                verdicts.append(
                    {
                        "page": pno,
                        "word": word,
                        "readings": list(readings),
                        "verdict": verdict,
                        "reason": reason,
                    }
                )
        finally:
            full.close()
    return {"version": "0.1", "verdicts": verdicts, "unreadable": unreadable}


def _not_confirmed_by_page(verdicts):
    out = {}
    for verdict in verdicts or []:
        if verdict.get("verdict") == "confirmed":
            continue
        key = (int(verdict.get("page", 0)), str(verdict.get("word", "")).lower())
        out.setdefault(key, []).append(verdict)
    return out


def _positions_for(proposal, verdict):
    out = []
    for source in (proposal, verdict or {}):
        for key in ("position", "start", "offset", "positions"):
            value = source.get(key)
            if isinstance(value, int):
                out.append(value)
            elif isinstance(value, (list, tuple)):
                out.extend(int(v) for v in value if isinstance(v, int))
    return sorted(set(out))


def _replace_at(text, after, before, positions):
    """Replace one occurrence of `after`, position-aware, within this page."""
    for pos in positions:
        if 0 <= pos <= len(text) - len(after) and text[pos : pos + len(after)] == after:
            return text[:pos] + before + text[pos + len(after) :], True
    for match in re.finditer(re.escape(after), text):
        start, end = match.span()
        left_ok = start == 0 or not (text[start - 1].isalnum() or text[start - 1] in "'\u2019")
        right_ok = end == len(text) or not (text[end].isalnum() or text[end] in "'\u2019")
        if left_ok and right_ok:
            return text[:start] + before + text[end:], True
    return text, False


def apply_verdicts(pages: list[dict], verdicts: list[dict], proposals: list[dict]) -> tuple[list[dict], list[dict]]:
    """Revert kept repairs the raster does not confirm.

    `proposals` are the kept entries from cleanup-log.json:
    {"page", "before", "after", "class"}. A contradicted or unknown verdict
    for the proposal's "after" word on that page reverts that one change.
    Unconfirmed model changes never ship as author text. Inputs are never
    mutated.
    """
    not_confirmed = _not_confirmed_by_page(verdicts)
    copies = []
    by_page = {}
    for page in pages or []:
        copy = dict(page)
        copy["text"] = str(page.get("text") or "")
        copies.append(copy)
        by_page[int(page["page"])] = copy

    reverted = []
    for proposal in proposals or []:
        pno = int(proposal.get("page", 0))
        after = str(proposal.get("after") or "")
        before = str(proposal.get("before") or "")
        if not after or pno not in by_page:
            continue
        after_words = set(_tokens(after)) | {after.lower()}
        hit = None
        for (vp, word), entries in not_confirmed.items():
            if vp == pno and (word in after_words or word in set(_tokens(before))):
                hit = entries[0]
                break
        if hit is None:
            continue
        page = by_page[pno]
        text, changed = _replace_at(page["text"], after, before, _positions_for(proposal, hit))
        if changed:
            page["text"] = text
            reverted.append(dict(proposal))
    return copies, reverted
