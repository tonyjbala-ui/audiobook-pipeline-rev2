"""System-generated pronunciation lexicon from prep's declared inventory (#352).

The operator's correction (2026-12-28) makes the lexicon system-generated:
candidates come only from the already-computed declared inventory of
dictionary-miss sites (proper nouns, foreign terms, period names), never a new
scan of the book. One or more LLM calls over those candidates (plus book
context) propose alias respellings and phonemes where reliably producible; the
result is written as the JSON glossary artifact #360 consumes.

Best-effort by design: a missing/unavailable LLM endpoint, a malformed reply,
or an individual entry that fails generation-side validation is recorded in
the artifact's report rather than failing the prep job. Recipe-time validation
still applies the operator-override fail-loud rules and drops invalid generated
entries with a report entry (#360).
"""

from __future__ import annotations

import re
from typing import Any

GENERATED_LEXICON_FILENAME = "generated-lexicon.json"

# Candidate words are alphabetic surfaces (Unicode letters + internal
# apostrophes). Digit-bearing tokens in the inventory are OCR/damage sites, not
# pronunciation targets; they stay declared in the inventory.
_CANDIDATE_RE = re.compile(r"^[^\W\d_]+(?:['’][^\W\d_]+)*$", re.UNICODE)
# Matches #360's whole-word grapheme validation (letters/apostrophes, optional
# spaces); punctuation is never silently replaced.
_GRAPHEME_RE = re.compile(
    r"^[^\W_]+(?:['’][^\W_]+)*(?:\s+[^\W_]+(?:['’][^\W_]+)*)*$",
    re.UNICODE,
)
_FORBIDDEN_READING_CHARS = "<>|\n"

_SYSTEM_PROMPT = """You propose pronunciation readings for an audiobook production pipeline.
You receive book context and a list of candidate words from the book's declared
non-dictionary inventory (proper nouns, foreign terms, period names). Return a
single JSON object with exactly one key, "entries", an array of objects with:
- grapheme: string, copied exactly from the candidate list
- alias: string, a plain-text respelling a TTS voice can read
- phoneme: string, phonemes separated by spaces (e.g. CMU ARPAbet "SH IY1")
- alphabet: string, the phoneme alphabet ("cmu" for CMU ARPAbet)

Propose only readings you can produce reliably from the book context and the
word itself. Omit uncertain candidates rather than guessing; an empty entries
array is valid. Every entry must name a grapheme from the candidate list; never
invent candidates. Include alias and phoneme whenever each is reliably
producible; include only the reading(s) you are confident in. Do not include
markdown or keys outside this schema.
"""


def _report_entry(
    code: str,
    grapheme: str,
    message: str,
    **extra: Any,
) -> dict[str, Any]:
    entry = {"code": code, "grapheme": grapheme, "message": message}
    entry.update({key: value for key, value in extra.items() if value is not None})
    return entry


def select_pronunciation_candidates(inventory: dict | None) -> list[dict[str, Any]]:
    """Distinct alphabetic dictionary-miss words from the declared inventory.

    Reads only the already-computed inventory's sites list (#336) -- no new
    text scan and no page iteration. Deduplicates case-insensitively, carries
    the inventory's occurrence count/pages/damage class as LLM context, and
    preserves a deterministic sorted order.
    """
    grouped: dict[str, dict[str, Any]] = {}
    for site in (inventory or {}).get("sites") or []:
        if not isinstance(site, dict):
            continue
        word = str(site.get("word") or "").strip().casefold()
        if not word or not _CANDIDATE_RE.fullmatch(word):
            continue
        slot = grouped.get(word)
        if slot is None:
            slot = {"word": word, "count": 0, "pages": set(), "classes": set()}
            grouped[word] = slot
        count = site.get("count")
        if count is None:
            positions = site.get("positions")
            count = len(positions) if isinstance(positions, list) and positions else 1
        try:
            slot["count"] += max(0, int(count))
        except (TypeError, ValueError):
            slot["count"] += 1
        page = site.get("page")
        if isinstance(page, int) and not isinstance(page, bool):
            slot["pages"].add(page)
        damage_class = str(site.get("class") or "").strip()
        if damage_class:
            slot["classes"].add(damage_class)
    candidates = []
    for word in sorted(grouped):
        slot = grouped[word]
        candidates.append({
            "word": word,
            "count": slot["count"],
            "pages": sorted(slot["pages"]),
            "classes": sorted(slot["classes"]),
        })
    return candidates


def build_lexicon_prompt(
    *,
    title: str,
    author: str,
    language: str,
    candidates: list[dict[str, Any]],
    context: dict[str, Any] | None = None,
) -> str:
    """User prompt for one candidate batch with book context."""
    context = context or {}
    lines = [
        f"Book: {title}",
        f"Author: {author}",
        f"Language: {language}",
    ]
    for label, key in (("Subject", "subject_summary"), ("Tone", "author_tone")):
        value = str(context.get(key) or "").strip()
        if value:
            lines.append(f"{label}: {value}")
    lines.append("Candidate words from the declared inventory:")
    for candidate in candidates:
        pages = ", ".join(str(p) for p in candidate.get("pages") or [])
        classes = ", ".join(candidate.get("classes") or [])
        suffix = [f"{candidate.get('count', 0)} occurrence(s)"]
        if pages:
            suffix.append(f"pages {pages}")
        if classes:
            suffix.append(f"class {classes}")
        lines.append(f"- {candidate['word']} ({'; '.join(suffix)})")
    return "\n".join(lines) + "\n"


def _same_reading(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return (
        (left.get("alias") or None) == (right.get("alias") or None)
        and (left.get("phoneme") or None) == (right.get("phoneme") or None)
        and (left.get("alphabet") or "").strip().lower()
        == (right.get("alphabet") or "").strip().lower()
        and bool(left.get("case_sensitive", False)) == bool(right.get("case_sensitive", False))
    )


def _normalize_entries(
    raw_batches: list[Any],
    candidates: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Validate LLM-proposed entries; keep only candidate readings, report drops."""
    report: list[dict[str, Any]] = []
    by_candidate = {c["word"].casefold(): c["word"] for c in candidates}
    proposed: dict[str, dict[str, Any]] = {}
    conflicts: set[str] = set()

    for raw in raw_batches:
        if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
            report.append(_report_entry(
                "invalid_llm_reply",
                "",
                "LLM reply had no entries array; generated lexicon skipped this reply",
            ))
            continue
        for item in raw.get("entries") or []:
            if not isinstance(item, dict):
                report.append(_report_entry(
                    "invalid_entry",
                    "",
                    f"LLM entry must be an object, got {type(item).__name__}",
                ))
                continue
            raw_grapheme = str(item.get("grapheme") or "").strip()
            key = raw_grapheme.casefold()
            if not raw_grapheme or key not in by_candidate:
                report.append(_report_entry(
                    "not_candidate",
                    raw_grapheme,
                    "LLM proposed a grapheme that is not in the declared inventory candidates; dropped",
                ))
                continue
            grapheme = by_candidate[key]
            if not _GRAPHEME_RE.fullmatch(grapheme):
                report.append(_report_entry(
                    "word_validation",
                    grapheme,
                    "grapheme must be whole words (letters/apostrophes); dropped",
                ))
                continue
            alias_raw = item.get("alias")
            phoneme_raw = item.get("phoneme")
            if alias_raw is not None and not isinstance(alias_raw, str):
                report.append(_report_entry(
                    "invalid_entry", grapheme, "alias must be a string; dropped",
                ))
                continue
            if phoneme_raw is not None and not isinstance(phoneme_raw, str):
                report.append(_report_entry(
                    "invalid_entry", grapheme, "phoneme must be a string; dropped",
                ))
                continue
            alias = str(alias_raw).strip() if alias_raw is not None else ""
            phoneme = str(phoneme_raw).strip() if phoneme_raw is not None else ""
            if not alias and not phoneme:
                report.append(_report_entry(
                    "missing_reading",
                    grapheme,
                    "entry has neither alias nor phoneme; dropped",
                ))
                continue
            if (alias and any(ch in alias for ch in _FORBIDDEN_READING_CHARS)) or (
                phoneme and any(ch in phoneme for ch in _FORBIDDEN_READING_CHARS)
            ):
                report.append(_report_entry(
                    "unsupported_reading",
                    grapheme,
                    "reading contains forbidden markup characters; dropped",
                ))
                continue
            alphabet = str(item.get("alphabet") or "").strip().lower()
            entry = {
                "grapheme": grapheme,
                "alias": alias or None,
                "phoneme": phoneme or None,
                "alphabet": alphabet or None,
                "case_sensitive": False,
            }
            existing = proposed.get(grapheme)
            if existing is None:
                proposed[grapheme] = entry
                continue
            if not _same_reading(existing, entry):
                conflicts.add(grapheme)
                report.append(_report_entry(
                    "conflict",
                    grapheme,
                    "conflicting generated readings; dropped both",
                ))
    entries = []
    for grapheme in sorted(proposed):
        if grapheme in conflicts:
            continue
        entry = proposed[grapheme]
        entries.append({key: value for key, value in entry.items() if value is not None})
    return entries, report


def _client_configured(llm_client: Any) -> bool:
    if llm_client is None or not callable(getattr(llm_client, "chat_json", None)):
        return False
    settings = getattr(llm_client, "settings", None)
    if settings is None:
        return True
    configured = getattr(settings, "configured", None)
    if configured is not None:
        return bool(configured)
    return bool(str(getattr(settings, "base_url", "") or "").strip())


def generate_pronunciation_lexicon(
    *,
    inventory: dict | None,
    title: str,
    author: str,
    language: str,
    context: dict[str, Any] | None = None,
    llm_client: Any = None,
    max_candidates_per_call: int = 100,
) -> dict[str, Any]:
    """Generate the per-book pronunciation lexicon artifact from the inventory.

    Uses the job's existing LLM client (the same coordinator-owned endpoint the
    other prep LLM stages use) over candidates only. Never raises for LLM
    availability, transport, or reply-shape problems: those become report
    entries in an otherwise valid (possibly empty) JSON glossary artifact.
    """
    candidates = select_pronunciation_candidates(inventory)
    artifact: dict[str, Any] = {
        "version": 1,
        "source": "system-generated",
        "generator": {
            "stage": "prep",
            "candidate_count": len(candidates),
            "llm_calls": 0,
            "prompt_chars": 0,
        },
        "entries": [],
        "report": [],
    }
    if not candidates:
        artifact["report"].append(_report_entry(
            "no_candidates",
            "",
            "declared inventory has no alphabetic dictionary-miss candidates",
        ))
        return artifact
    if not _client_configured(llm_client):
        artifact["report"].append(_report_entry(
            "llm_unavailable",
            "",
            "LLM endpoint unavailable; pronunciation lexicon generation skipped (best-effort)",
        ))
        return artifact

    settings = getattr(llm_client, "settings", None)
    model = str(getattr(settings, "model", "") or "").strip()
    if model:
        artifact["generator"]["model"] = model

    size = max(1, int(max_candidates_per_call or 100))
    raw_batches: list[Any] = []
    for start in range(0, len(candidates), size):
        batch = candidates[start : start + size]
        prompt = build_lexicon_prompt(
            title=title,
            author=author,
            language=language,
            candidates=batch,
            context=context,
        )
        artifact["generator"]["llm_calls"] += 1
        artifact["generator"]["prompt_chars"] += len(_SYSTEM_PROMPT) + len(prompt)
        try:
            raw_batches.append(llm_client.chat_json(system=_SYSTEM_PROMPT, user=prompt))
        except Exception as exc:  # noqa: BLE001 - generation is best-effort
            artifact["report"].append(_report_entry(
                "llm_error",
                "",
                f"LLM call failed; generation skipped (best-effort): {str(exc)[:300]}",
            ))
            break

    if not raw_batches:
        return artifact
    entries, report = _normalize_entries(raw_batches, candidates)
    artifact["entries"] = entries
    artifact["report"].extend(report)
    return artifact
