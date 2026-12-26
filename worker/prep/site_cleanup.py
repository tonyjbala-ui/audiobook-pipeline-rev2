"""Site-batched stage 3 inference (#339, production shape from #77).

Deterministic site enumeration → shape + confidence routing → ONE batched
``chat_json`` call → position-based apply → the existing ``verify_cleanup``
judge. Cost scales with damage, not book length: only deterministic damage
shapes become sites, and one inference call serves the whole book.

A site is an INSTANCE of printed damage, never just a distinct token::

    {"site_id", "page", "line", "start", "end", "word", "class",
     "context", "confidence"}

``line`` is an index into ``text.split("\\n")``; ``start``/``end`` are exact
character offsets in that line. ``site_id`` encodes the position
(``p22-l3-12-14``) so a proposal can be applied by span without string-find
and without a side table. ``context`` is ±3 printed lines around the site.

The two routers from #77 run before inference sees anything: roman/digit-mixed
marginal folios are shape-routed, sites read below 55% confidence are
confidence-routed. The existing verify judge is unchanged; routed and refused
sites are returned for the declared inventory (#336) and raster pass (#335).
"""

from __future__ import annotations

import logging
import re

from worker.prep import dicts, ocr_cleanup, ocr_signals

logger = logging.getLogger(__name__)

# #77: the wrong "1s" site read at conf 24; every correct repair's site at 70+.
CONFIDENCE_FLOOR = 55.0
# Paragraph scope proved better than sentence pairs in #77.
CONTEXT_LINES = 3
# Bound the model reply: without a cap a reasoning loop consumes the whole
# context window and the job times out with nothing applied.
MAX_REPLY_TOKENS = 32768
# Batch sites so a long book keeps each inference call focused; one call still
# covers the whole batch when the book has only a few damage sites.
SITE_BATCH_SIZE = 32

# Site class -> the gate reason whose instruction describes that damage.
_CLASS_GATE_REASON = {
    "digit_letter": "digit_letter_token",
    "clipped_line": "mid_line_lower_restart",
    "ocr_corruption": "low_dict_share",
    "transposition": "low_dict_share",
    "flagged_word_site": "word_site_flags",
}

# Digit-aware, matching dicts.SITE_TOKEN_RE. Spans come from the raw line so
# apply_proposals always addresses the shipped text exactly.
_SITE_TOKEN_RE = re.compile(r"(?:\d{1,3}(?:,\d{3})+|[^\W_]+)(?:['\u2019][^\W_]+)?", re.UNICODE)
_SITE_ID_RE = re.compile(r"p(-?\d+)-l(\d+)-(\d+)-(\d+)")
_ROMAN_DIGIT_MIXED_RE = re.compile(r"(?=.*\d)(?=.*[ivxlcdm])[ivxlcdm0-9]+", re.IGNORECASE)
_ROMAN_FOLIO_RE = re.compile(r"[ivxlcdm]+", re.IGNORECASE)
_BARE_ORDINAL_RE = re.compile(r"\d+(?:st|nd|rd|th)", re.IGNORECASE)
_AMBIGUOUS_FOLIO_RE = re.compile(r"\d+[a-z]", re.IGNORECASE)


def _lower(token: str) -> str:
    return str(token).lower().replace("\u2019", "'")


def _core(token: str) -> str:
    return ocr_cleanup._core_token(str(token)).lower()


def _folio_shape(token: str) -> bool:
    """Roman-numeral folio or bare ordinal ('XXI', '1st')."""
    core = _core(token)
    return bool(_ROMAN_FOLIO_RE.fullmatch(core) or _BARE_ORDINAL_RE.fullmatch(core))


def _roman_digit_mixed(token: str) -> bool:
    """Roman/digit-mixed marginal folio ('XX1', '1x')."""
    return bool(_ROMAN_DIGIT_MIXED_RE.fullmatch(_core(token)))


def _marginal_line(lines: list[str], line_no: int) -> bool:
    """A header/footer-like line: a bare folio, or a short line at a page edge."""
    line = lines[line_no].strip()
    if not line:
        return False
    if _folio_shape(line) or _roman_digit_mixed(line):
        return True
    printed = [i for i, ln in enumerate(lines) if ln.strip()]
    pos = printed.index(line_no)
    return (pos < 2 or pos >= len(printed) - 2) and len(line.split()) <= 4


def _context(lines: list[str], line_no: int) -> list[str]:
    printed = [(i, ln) for i, ln in enumerate(lines) if ln.strip()]
    pos = next((k for k, (i, _) in enumerate(printed) if i == line_no), None)
    if pos is None:
        return [lines[line_no]]
    return [ln for _, ln in printed[max(0, pos - CONTEXT_LINES):pos + CONTEXT_LINES + 1]]


def _dictionary(languages: list[str] | None) -> frozenset[str] | None:
    """Union of the declared language lists, or None when a list is unreadable.

    A missing list disables the dictionary-shaped classes instead of declaring
    every word damaged; the inventory pass owns the hard failure (#227/#228).
    """
    words: set[str] = set()
    for lang in languages or ["eng"]:
        try:
            words.update(dicts.words(dicts.normalize_language(lang)))
        except (OSError, ValueError) as e:
            logger.warning("site cleanup: word list for %r unavailable: %s", lang, e)
            return None
    return frozenset(words)


def _line_tokens(line: str) -> list[tuple[str, int, int, str]]:
    """(raw word, start, end, canonical token) for every site-shaped token.

    dicts.site_tokens owns the digit-aware token definition; the raw line's own
    matches own the offsets, so NFC normalization never shifts a span.
    """
    matches = [m for m in _SITE_TOKEN_RE.finditer(line) if len(m.group(0)) >= 2]
    canonical: list[str] | None = None
    tokenizer = getattr(dicts, "site_tokens", None)
    if tokenizer is not None:
        try:
            raw = list(tokenizer(line))
            if len(raw) == len(matches):
                canonical = [
                    str(item[0]) if isinstance(item, (list, tuple)) else str(item)
                    for item in raw
                ]
        except (OSError, TypeError, ValueError):
            pass
    return [
        (m.group(0), m.start(), m.end(), canonical[i] if canonical else _lower(m.group(0)))
        for i, m in enumerate(matches)
    ]


def _confidence_map(page: dict) -> dict[str, float]:
    if not page.get("word_conf"):
        return {}
    try:
        result = dicts.word_confidences(page)
    except (AttributeError, KeyError, TypeError, ValueError) as e:
        logger.warning("site cleanup: per-word confidence unavailable: %s", e)
        return {}
    if not isinstance(result, dict):
        return {}
    return {_lower(k): float(v) for k, v in result.items() if _is_number(v)}


def _is_number(value) -> bool:
    try:
        float(value)
    except (TypeError, ValueError):
        return False
    return True


def _confidence_for(word: str, canonical: str, confidences: dict[str, float]) -> float | None:
    for key in (canonical, _lower(word), _core(word)):
        if key in confidences:
            return confidences[key]
    return None


def _site_class(
    word: str,
    canonical: str,
    line: str,
    start: int,
    dictionary: frozenset[str] | None,
    marginal: bool,
) -> str | None:
    """Deterministic damage shape of one token instance, or None for author text."""
    core = _core(word)
    if marginal and _folio_shape(core):
        return "ordinal_folio"
    if ocr_cleanup._DIGIT_LETTER_TOKEN_RE.fullmatch(core):
        return "digit_letter"
    # Per-line clip semantics: the lowercase fragment after terminal
    # punctuation mid-line ('fight. ry did not') is the clipped-line site.
    restart = ocr_cleanup._MID_LINE_LOWER_RESTART_RE.search(line)
    if restart and start <= restart.end() - 1 < start + len(word):
        return "clipped_line"
    if ocr_cleanup._token_is_ocr_corrupt(word):
        return "ocr_corruption"
    if dictionary is None or ocr_signals.is_dictionary_word(canonical, dictionary):
        return None
    if canonical.isalpha():
        for i in range(len(canonical) - 1):
            swapped = canonical[:i] + canonical[i + 1] + canonical[i] + canonical[i + 2:]
            if swapped in dictionary and ocr_cleanup._is_adjacent_transposition(canonical, swapped):
                return "transposition"
    # Digit-aware declared sites the shapes above miss ('10' for 'no'). Four-digit
    # years are author intent, not ambiguous short numerals.
    digit_aware = not canonical.isalpha() and any(c.isdigit() for c in canonical) and len(canonical) <= 3
    if ocr_signals.looks_like_alphabetic_ocr_damage(canonical, dictionary) or digit_aware:
        return "flagged_word_site"
    return None


def enumerate_sites(pages: list[dict], languages: list[str] | None = None) -> list[dict]:
    """Every deterministic damage instance on raw or normalized page dicts.

    Instances are retained, not deduplicated. Confidence comes from
    ``dicts.word_confidences`` over ``page["word_conf"]`` when the source
    exposes per-word confidence; it is None otherwise.
    """
    dictionary = _dictionary(languages)
    sites: list[dict] = []
    for page in pages or []:
        pno = int(page.get("page", 0))
        lines = str(page.get("text") or "").split("\n")
        confidences = _confidence_map(page)
        for line_no, line in enumerate(lines):
            marginal = _marginal_line(lines, line_no)
            for word, start, end, canonical in _line_tokens(line):
                cls = _site_class(word, canonical, line, start, dictionary, marginal)
                if cls is None:
                    continue
                sites.append({
                    "site_id": f"p{pno}-l{line_no}-{start}-{end}",
                    "page": pno,
                    "line": line_no,
                    "start": start,
                    "end": end,
                    "word": word,
                    "class": cls,
                    "context": _context(lines, line_no),
                    "confidence": _confidence_for(word, canonical, confidences),
                })
    return sites


def _ambiguous_marginal_folio(site: dict, word: str) -> bool:
    """A '1s'-style digit-letter token sitting on a folio-like line."""
    if not _AMBIGUOUS_FOLIO_RE.fullmatch(word):
        return False
    pattern = re.compile(r"(?<!\w)" + re.escape(word) + r"(?!\w)", re.IGNORECASE)
    return any(
        pattern.search(str(ln)) and len(str(ln).strip().split()) <= 2
        for ln in site.get("context") or []
    )


def _route_reason(site: dict) -> str | None:
    word = _core(site.get("word", ""))
    if _roman_digit_mixed(word):
        return "roman_digit_marginal_folio"
    if _folio_shape(word) or site.get("class") == "ordinal_folio":
        return "ordinal_guard"
    if _ambiguous_marginal_folio(site, word):
        return "ambiguous_digit_letter_folio"
    confidence = site.get("confidence")
    if _is_number(confidence) and float(confidence) < CONFIDENCE_FLOOR:
        return "low_confidence"
    return None


def route_sites(sites: list[dict]) -> tuple[list[dict], list[dict]]:
    """Split sites into (inference_sites, routed_sites).

    Shape routing, the ordinal guard and confidence routing all run before
    inference sees anything. Each routed site carries ``route_reason``.
    """
    inference: list[dict] = []
    routed: list[dict] = []
    for site in sites or []:
        reason = _route_reason(site)
        if reason is None:
            inference.append(dict(site))
        else:
            routed.append(dict(site, route_reason=reason))
    return inference, routed


_SITE_SYSTEM_PROMPT = """You are an OCR text cleanup specialist repairing a book's printed text.
Every word, spelling and punctuation outside the listed damage sites is the author's:
never modernize it, never reorder lines, never add content that is not in the print.
{intent_rule}
Return ONLY a JSON object: {{"proposals": [{{"site_id": "<id>", "after": "<replacement text for the exact span>"}}]}}.
Put one entry per site you can repair from the paragraph context. Omit a site to decline it.
"after" replaces only the exact character span named by the site; it is not a whole line."""


def _span_text(pages: list[dict], site: dict):
    """The shipped text at the site's exact span — the proposal's 'before'."""
    for page in pages:
        if page.get("page") == site.get("page"):
            lines = str(page.get("text") or "").split("\n")
            line_no, start, end = site.get("line"), site.get("start"), site.get("end")
            if (
                isinstance(line_no, int) and isinstance(start, int) and isinstance(end, int)
                and 0 <= line_no < len(lines) and 0 <= start <= end <= len(lines[line_no])
            ):
                return lines[line_no][start:end]
    return None


# Prompt context: one sentence-scale window around the site so the whole-book
# batched call stays small enough for a local model endpoint to finish inside
# its request timeout. The ±CONTEXT_LINES paragraph window stays on each site
# record for audit and routing.
_PROMPT_CONTEXT_CHARS = 500
_SENTENCE_END_RE = re.compile(r"[.!?](?:\s|$)")


def _sentence_window(text: str, start: int, end: int) -> tuple[int, int]:
    """Return the sentence-scale (begin, finish) around a site's absolute span."""
    lo = max(0, start - _PROMPT_CONTEXT_CHARS)
    previous = None
    for match in _SENTENCE_END_RE.finditer(text, lo, start):
        previous = match
    begin = previous.end() if previous is not None else lo
    hi = min(len(text), end + _PROMPT_CONTEXT_CHARS)
    following = _SENTENCE_END_RE.search(text, end, hi)
    finish = following.end() if following is not None else hi
    if begin > 0 and text[begin - 1].isalnum():
        space = text.rfind(" ", lo, begin)
        if space != -1:
            begin = space + 1
    if finish < len(text) and text[finish].isalnum():
        space = text.find(" ", finish, min(len(text), finish + 80))
        if space != -1:
            finish = space
    return begin, finish


def _context_groups(sites: list[dict], pages: list[dict]) -> list[tuple[int, str, list[dict]]]:
    """Group sites by page and shared sentence-scale context.

    One context string is emitted per group, so multiple sites in the same
    sentence/paragraph share it once instead of repeating the text per site.
    """
    page_text = {int(page.get("page")): str(page.get("text") or "") for page in pages or []}
    page_starts = {}
    for pno, text in page_text.items():
        starts = [0]
        for line in text.split("\n")[:-1]:
            starts.append(starts[-1] + len(line) + 1)
        page_starts[pno] = starts

    spans_by_page: dict[int, list[tuple[int, int, dict]]] = {}
    for site in sites:
        pno = int(site["page"])
        text = page_text.get(pno, "")
        line_no = int(site.get("line", 0))
        starts = page_starts.get(pno) or [0]
        if 0 <= line_no < len(starts):
            line_start = starts[line_no]
            abs_start = line_start + int(site.get("start", 0))
            abs_end = line_start + int(site.get("end", len(str(site.get("word", "")))))
            begin, finish = _sentence_window(text, abs_start, abs_end)
        else:
            begin, finish = 0, len(text)
        spans_by_page.setdefault(pno, []).append((begin, finish, site))

    groups: list[tuple[int, str, list[dict]]] = []
    for pno in sorted(spans_by_page):
        entries = sorted(spans_by_page[pno], key=lambda item: (item[0], item[1]))
        current = None
        for begin, finish, site in entries:
            if current is not None and begin <= current["finish"]:
                current["finish"] = max(current["finish"], finish)
                current["sites"].append(site)
            else:
                if current is not None:
                    context = " ".join(page_text.get(pno, "")[current["begin"]:current["finish"]].split())
                    groups.append((pno, context, current["sites"]))
                current = {"begin": begin, "finish": finish, "sites": [site]}
        if current is not None:
            context = " ".join(page_text.get(pno, "")[current["begin"]:current["finish"]].split())
            groups.append((pno, context, current["sites"]))
    return groups


def _site_prompt(sites: list[dict], pages: list[dict], settings) -> tuple[str, str]:
    system = _SITE_SYSTEM_PROMPT.format(intent_rule=ocr_cleanup.REASON_INSTRUCTIONS["low_dict_share"])
    custom = str(getattr(settings, "llm_cleanup_system_prompt", "") or "").strip()
    if custom:
        system = custom + "\n\n" + system
    out = [
        f"Repair the printed text of a book at these {len(sites)} OCR damage sites.",
        "Each site is listed under the printed sentence context that surrounds it.",
        "Only the exact character span of a listed site may change.",
        "",
        "Damage classes:",
    ]
    instructions_by_class: dict[str, str] = {}
    for site in sites:
        cls = site.get("class")
        if cls in instructions_by_class:
            continue
        instructions = ocr_cleanup._repair_instructions(
            [_CLASS_GATE_REASON.get(cls, "word_site_flags")]
        )
        instructions_by_class[cls] = (
            instructions[0] if instructions else ocr_cleanup.REASON_INSTRUCTIONS["word_site_flags"]
        )
    for cls in sorted(instructions_by_class, key=str):
        out.append(f"- {cls}: {instructions_by_class[cls]}")
    for pno, context, group_sites in _context_groups(sites, pages):
        out.extend([
            "",
            f"[page {pno} context]",
            "  | " + context,
        ])
        for site in group_sites:
            out.append(
                f"[{site['site_id']}] line {site['line']} chars {site['start']}-{site['end']} "
                f"word={site['word']!r} class={site['class']} confidence={site.get('confidence')}"
            )
    out.append("")
    out.append('Return {"proposals": [{"site_id": "...", "after": "..."}]} with one entry per repaired site.')
    return system, "\n".join(out)


def _validate_reply(reply, sites: list[dict], pages: list[dict]) -> tuple[list[dict], str | None, list[dict]]:
    """Narrow the LLM boundary once; a bad entry no longer discards valid ones.

    Top-level malformed replies still yield no proposals. Inside ``proposals``
    each invalid entry is skipped and recorded in the returned rejection list,
    so the remaining valid proposals are applied.
    """
    if not isinstance(reply, dict):
        return [], "invalid_llm_reply: chat_json returned no JSON object; original preserved", []
    raw = reply.get("proposals")
    if not isinstance(raw, list):
        return [], "invalid_llm_reply: 'proposals' missing or not a list; original preserved", []
    if not raw:
        return [], "empty_llm_response: model returned no proposals; original preserved", []
    by_id = {site["site_id"]: site for site in sites}
    seen: set[str] = set()
    proposals: list[dict] = []
    rejected: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict):
            rejected.append({"site_id": None, "reason": "proposal is not a JSON object"})
            continue
        sid = entry.get("site_id")
        if not isinstance(sid, str) or sid not in by_id:
            rejected.append({"site_id": sid, "reason": f"unknown site_id {sid!r}"})
            continue
        if sid in seen:
            rejected.append({"site_id": sid, "reason": f"duplicate site_id {sid!r}"})
            continue
        after = entry.get("after")
        if not isinstance(after, str) or not after:
            rejected.append({"site_id": sid, "reason": f"empty 'after' for {sid!r}"})
            continue
        site = by_id[sid]
        before = _span_text(pages, site)
        if before is None or not isinstance(before, str):
            rejected.append({"site_id": sid, "reason": f"{sid!r} has no valid span"})
            continue
        seen.add(sid)
        proposals.append({
            "site_id": sid,
            "page": site["page"],
            "before": before,
            "after": after,
            "class": site["class"],
        })
    if rejected and not proposals:
        first = rejected[0]["reason"]
        return [], f"invalid_llm_reply: rejected {len(rejected)} proposal(s): {first}; original preserved", rejected
    return proposals, None, rejected


def cleanup_sites(llm_client, sites: list[dict], pages: list[dict], settings) -> tuple[list[dict], dict]:
    """Batched chat_json calls over the damage sites; return (proposals, stats).

    Sites are chunked into SITE_BATCH_SIZE groups so each prompt stays focused
    and a bad reply only loses its own batch.
    """
    stats = {
        "calls": 0, "prompt_chars": 0, "routed": 0, "failure_reason": None,
        "rejected_proposals": [],
    }
    if not sites:
        return [], stats
    proposals: list[dict] = []
    rejected_all: list[dict] = []
    failures: list[str] = []
    for start in range(0, len(sites), SITE_BATCH_SIZE):
        batch = sites[start : start + SITE_BATCH_SIZE]
        system, user = _site_prompt(batch, pages, settings)
        stats["calls"] += 1
        stats["prompt_chars"] += len(user)
        try:
            reply = llm_client.chat_json(
                system=system,
                user=user,
                temperature=getattr(settings, "llm_cleanup_temperature", 0.26),
                max_tokens=MAX_REPLY_TOKENS,
            )
        except Exception as e:  # noqa: BLE001 - containment; original ships declared
            failures.append(f"llm_error: {e}; original preserved")
            logger.warning("Site-batched LLM cleanup failed: %s", e)
            continue
        batch_proposals, reason, rejected = _validate_reply(reply, batch, pages)
        proposals.extend(batch_proposals)
        rejected_all.extend(rejected)
        if reason:
            failures.append(reason)
            logger.warning("Site-batched LLM cleanup rejected reply: %s", reason)
        elif rejected:
            logger.warning(
                "Site-batched LLM cleanup skipped %d invalid proposal(s), kept %d valid: %s",
                len(rejected), len(batch_proposals), rejected[:5],
            )
    stats["rejected_proposals"] = rejected_all
    if failures and not proposals:
        stats["failure_reason"] = failures[0]
    return proposals, stats


def _position(proposal: dict):
    """(page, line, start, end) from the site_id or explicit position keys."""
    if all(k in proposal for k in ("line", "start", "end")):
        try:
            return (int(proposal["page"]), int(proposal["line"]), int(proposal["start"]), int(proposal["end"]))
        except (KeyError, TypeError, ValueError):
            return None
    match = _SITE_ID_RE.fullmatch(str(proposal.get("site_id", "")))
    if not match:
        return None
    page = int(match.group(1))
    if int(proposal.get("page", page)) != page:
        return None
    return (page, int(match.group(2)), int(match.group(3)), int(match.group(4)))


def apply_proposals(pages: list[dict], proposals: list[dict]) -> list[dict]:
    """Apply proposals by exact span, never by string find.

    Copies each page. A span that no longer holds its ``before`` token is
    skipped and recorded on the returned page as ``site_cleanup_skipped``.
    """
    out = [dict(p) for p in pages]
    by_page = {p.get("page"): p for p in out}
    grouped: dict = {}
    for proposal in proposals:
        grouped.setdefault(proposal.get("page"), []).append(proposal)
    for pno, group in grouped.items():
        target = by_page.get(pno)
        if target is None:
            logger.warning("site cleanup: proposal for unknown page %r skipped", pno)
            continue
        lines = str(target.get("text") or "").split("\n")
        valid: list[tuple[int, int, int, dict]] = []
        skipped: list[dict] = []
        for proposal in group:
            pos = _position(proposal)
            reason = "unresolvable_span" if pos is None else None
            if pos is not None:
                _, line_no, start, end = pos
                if not (
                    0 <= line_no < len(lines)
                    and 0 <= start <= end <= len(lines[line_no])
                    and lines[line_no][start:end] == proposal.get("before")
                ):
                    reason = "span_mismatch"
                else:
                    valid.append((line_no, start, end, proposal))
            if reason:
                skipped.append({"site_id": proposal.get("site_id"), "reason": reason})
                logger.warning("site cleanup: %s skipped (%s)", proposal.get("site_id"), reason)
        # Right-to-left so earlier spans keep their offsets when lengths change.
        for line_no, start, end, proposal in sorted(valid, key=lambda v: (v[0], v[1]), reverse=True):
            lines[line_no] = lines[line_no][:start] + proposal["after"] + lines[line_no][end:]
        target["text"] = "\n".join(lines)
        if skipped:
            target["site_cleanup_skipped"] = skipped
    return out


def run_site_cleanup(llm_client, pages, settings, languages=None) -> tuple[list[dict], dict]:
    """Enumerate, route, infer once, apply, then run the existing verify judge.

    Returns ``(pages, {"sites", "inference_sites", "routed_sites", "records",
    "stats"})``. Records are per-page cleanup records with today's
    kept/reverted/verify/failure_reason shape. ``stats`` carries the call count,
    user-prompt chars, routed count and refused site ids for the inventory.
    """
    stats = {
        "calls": 0, "prompt_chars": 0, "routed": 0, "failure_reason": None,
        "sites": 0, "inference_sites": 0, "refused_site_ids": [], "rejected_proposals": [],
    }
    result = {"sites": [], "inference_sites": [], "routed_sites": [], "records": [], "stats": stats}
    if llm_client is None:
        stats["failure_reason"] = "llm_client_unavailable: no LLM client; original preserved"
        return pages, result
    if not getattr(settings, "llm_cleanup_enabled", True):
        stats["failure_reason"] = "llm_cleanup_disabled: site cleanup disabled; original preserved"
        return pages, result

    sites = enumerate_sites(pages, languages)
    inference, routed = route_sites(sites)
    result["sites"], result["inference_sites"], result["routed_sites"] = sites, inference, routed
    stats["sites"], stats["inference_sites"], stats["routed"] = len(sites), len(inference), len(routed)
    proposals, call_stats = cleanup_sites(llm_client, inference, pages, settings)
    stats.update(call_stats)
    stats["routed"] = len(routed)

    cleaned = apply_proposals(pages, proposals) if proposals else [dict(p) for p in pages]
    originals = {p.get("page"): str(p.get("text") or "") for p in pages}
    by_page = {p.get("page"): p for p in cleaned}
    page_nums = sorted({s.get("page") for s in inference} | {p.get("page") for p in proposals})
    records = []
    for pno in page_nums:
        target = by_page.get(pno)
        if target is None:
            continue
        flagged = {
            str(p["before"]).lower() for p in proposals
            if p.get("page") == pno
        }
        final_text, record = ocr_cleanup.verify_cleanup(
            pno,
            originals.get(pno, ""),
            str(target.get("text") or ""),
            settings,
            flagged_words=flagged,
            failure_reason=stats["failure_reason"],
            languages=languages,
        )
        target["text"] = final_text
        # page_decision_records merges p["cleanup"] into cleanup-log.json.
        target["cleanup"] = record
        if final_text != originals.get(pno, ""):
            target["paragraphs"] = [ln for ln in final_text.split("\n") if ln.strip()]
        records.append(record)
    result["records"] = records

    refused = []
    if proposals:
        final_lines = {pno: str(p.get("text") or "").split("\n") for pno, p in by_page.items()}
        for proposal in proposals:
            pos = _position(proposal)
            lines = final_lines.get(proposal.get("page"), [])
            line_no = pos[1] if pos else -1
            if line_no < 0 or line_no >= len(lines) or proposal["after"] not in lines[line_no]:
                refused.append(proposal["site_id"])
    stats["refused_site_ids"] = refused
    stats["kept"] = sum(len(r.get("kept", [])) for r in records)
    stats["reverted"] = sum(len(r.get("reverted", [])) for r in records)
    return cleaned, result
