"""Publication gate for the author-intent EPUB (#340).

Consumes the declared inventory (#336) and raster adjudication verdicts
(#335), plus the shipped EPUB and cleanup-log. Fails the job before /complete
when typos exceed the minor-typo budget, when scanner garbage is still in the
XHTML, or when a chapter, front-matter or OCR defect remains (a kept repair
with no verdict, or a contradicted proposal that was not reverted).

Only stdlib: zipfile, re, html, io, collections.
"""

from __future__ import annotations

import html
import io
import re
import zipfile
from collections import OrderedDict

_ROMAN = r"[ivxlcdmIVXLCDM]{2,7}"

# A running header followed by its roman folio ("HISTORIAN'S TESTAMENT xxvii").
_RUNNING_HEADER_RE = re.compile(
    r"(?m)^[ \t]*([A-Z][A-Z'\u2019\-]*(?:[ \t]+[A-Z][A-Z'\u2019\-]*){1,8})[ \t]+(" + _ROMAN + r")[ \t]*$"
)
# Printed contents dot leaders: ".........." or ". . . . .".
_DOT_LEADER_RE = re.compile(r"(?:\.[ \t]*){5,}")
_TIM_MARK_RE = re.compile(r"TIM\s*(?:\u00ae|\u24c7|R\)|\(R\))", re.IGNORECASE)
# A folio on its own line, inline in the prose.
_FOLIO_LINE_RE = re.compile(r"(?m)^[ \t]*(?:" + _ROMAN + r"|\d{1,3})[ \t]*$")
# "H I S T O R Y" — spaced-letter OCR debris (#218).
_SPACED_LETTERS_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:[A-Za-z][ \t]+){3,}[A-Za-z](?![A-Za-z0-9])"
)

_XHTML_SUFFIXES = (".xhtml", ".html", ".htm")


def _xhtml_text(raw):
    """Visible text of an XHTML section, with tags as line breaks."""
    text = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", raw)
    text = re.sub(r"(?s)<[^>]+>", "\n", text)
    return html.unescape(text)


def _garbage_in_xhtml(name, text):
    found = []
    for pattern, label in (
        (_RUNNING_HEADER_RE, "running header plus roman folio"),
        (_DOT_LEADER_RE, "dot-leader run"),
        (_TIM_MARK_RE, "TIM(R) scanner mark"),
        (_FOLIO_LINE_RE, "stray inline folio line"),
        (_SPACED_LETTERS_RE, "spaced-letter debris"),
    ):
        for match in pattern.finditer(text):
            snippet = " ".join(match.group(0).split())
            if snippet:
                found.append("%s: %s %r" % (name, label, snippet))
    return found


def _scan_garbage(epub_bytes):
    """Scanner debris strings found inside the EPUB's XHTML sections."""
    found = []
    try:
        with zipfile.ZipFile(io.BytesIO(epub_bytes)) as zf:
            for name in zf.namelist():
                if not name.lower().endswith(_XHTML_SUFFIXES):
                    continue
                if "nav" in name.lower():
                    continue
                raw = zf.read(name).decode("utf-8", errors="replace")
                found.extend(_garbage_in_xhtml(name, _xhtml_text(raw)))
    except (zipfile.BadZipFile, OSError, ValueError) as exc:
        found.append("EPUB is not a readable zip: %s" % exc)
    # Stable order, no duplicate strings.
    return list(OrderedDict.fromkeys(found))


def _word_keys(value):
    """Verdict words that could stand for a kept-entry before/after span."""
    keys = {str(value or "").strip().lower()}
    keys.update(_tokens(value))
    return {k for k in keys if k}


def _tokens(value):
    return [t.lower() for t in re.findall(r"[^\W_]+", str(value or ""), re.UNICODE)]


def _kept_entries(cleanup_records):
    """Flat kept proposals from the cleanup-log records."""
    kept = []
    for record in cleanup_records or []:
        if not isinstance(record, dict):
            continue
        pno = int(record.get("page", 0))
        entries = record.get("kept")
        if entries is None and "after" in record:
            entries = [record]
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            kept.append(
                {
                    "page": pno,
                    "before": str(entry.get("before") or ""),
                    "after": str(entry.get("after") or ""),
                    "class": entry.get("class"),
                }
            )
    return kept


def _revert_keys(cleanup_records):
    """(page, before, after) facts the cleanup-log says were reverted."""
    keys = set()
    for record in cleanup_records or []:
        if not isinstance(record, dict):
            continue
        pno = int(record.get("page", 0))
        for entry in (record.get("reverted") or []) + (record.get("adjudication_reverted") or []):
            if not isinstance(entry, dict):
                continue
            before = str(entry.get("before") or "").lower()
            after = str(entry.get("after") or "").lower()
            # A revert may be logged in either orientation: as the change that
            # was undone, or as the undo itself (before/after swapped).
            keys.add((pno, before, after))
            keys.add((pno, after, before))
    return keys


def evaluate(epub_bytes: bytes, inventory: dict, adjudication: dict, cleanup_records: list[dict], limits: dict | None = None) -> dict:
    """Decide whether the package meets the publication bar."""
    limits = limits or {}
    max_typos = int(limits.get("max_minor_typos", 3))
    allow_garbage = bool(limits.get("allow_garbage", False))
    errors = []

    sites = list((inventory or {}).get("sites") or [])
    verdicts = list((adjudication or {}).get("verdicts") or [])
    verdict_by_key = {}
    for verdict in verdicts:
        key = (int(verdict.get("page", 0)), str(verdict.get("word", "")).lower())
        verdict_by_key[key] = verdict

    garbage = _scan_garbage(epub_bytes)
    if garbage and not allow_garbage:
        errors.append(
            "garbage content in XHTML (%d): %s" % (len(garbage), "; ".join(garbage[:10]))
        )

    typos = []
    # When raster adjudication actually ran, every un-verdicted site is a
    # defect. On born-digital EPUBs there are no scanned page images to
    # adjudicate (verdict_by_key is empty), so un-verdicted dictionary misses
    # (years, British spellings, proper nouns) must not fail the gate.
    has_adjudication = bool(verdict_by_key)
    for site in sites:
        word = str(site["word"]).lower()
        if word.isdigit():
            continue
        key = (int(site["page"]), word)
        verdict = verdict_by_key.get(key)
        status = (verdict or {}).get("verdict", "unknown")
        if status == "contradicted" or (verdict is None and has_adjudication):
            typos.append("page %d %r (%s)" % (key[0], key[1], "no verdict" if verdict is None else status))
    if len(typos) > max_typos:
        errors.append(
            "typos %d exceed max_minor_typos=%d: %s" % (len(typos), max_typos, "; ".join(typos[:20]))
        )

    kept = _kept_entries(cleanup_records)
    reverted = _revert_keys(cleanup_records)
    unattributed = []
    no_verdict = []
    contradicted_not_reverted = []
    for entry in kept:
        candidates = _word_keys(entry["after"]) | _word_keys(entry["before"])
        matched = [
            verdict_by_key[(entry["page"], candidate)]
            for candidate in candidates
            if (entry["page"], candidate) in verdict_by_key
        ]
        label = "page %d %r -> %r" % (entry["page"], entry["before"], entry["after"])
        if not matched:
            no_verdict.append(label)
        if not any(v.get("verdict") == "confirmed" for v in matched):
            unattributed.append(label)
        shipped_words = _word_keys(entry["after"])
        for verdict in matched:
            if verdict.get("verdict") != "contradicted":
                continue
            if str(verdict.get("word", "")).lower() not in shipped_words:
                continue
            was_reverted = (
                entry["page"],
                entry["after"].lower(),
                entry["before"].lower(),
            ) in reverted
            if not was_reverted:
                contradicted_not_reverted.append(label)

    if no_verdict:
        errors.append("kept repair with no adjudication verdict: " + "; ".join(no_verdict[:20]))
    if unattributed:
        errors.append(
            "unattributed_changes=%d (no confirmed adjudication verdict): %s"
            % (len(unattributed), "; ".join(unattributed[:20]))
        )
    if contradicted_not_reverted:
        errors.append(
            "contradicted proposal was not reverted: " + "; ".join(contradicted_not_reverted[:20])
        )

    verdicts_unknown = sum(1 for v in verdicts if v.get("verdict") == "unknown")
    adjudicated = len({(int(v.get("page", 0)), str(v.get("word", "")).lower()) for v in verdicts})
    result = {
        "passed": not errors,
        "errors": errors,
        "typos": len(typos),
        "garbage": garbage,
        "unattributed_changes": len(unattributed),
        "declared_sites": len(sites),
        "adjudicated": adjudicated,
        "verdicts_unknown": verdicts_unknown,
    }
    return result


def describe(result: dict) -> str:
    """One-line summary for logs and error messages."""
    state = "PASS" if result.get("passed") else "FAIL"
    line = (
        "quality gate %s typos=%s garbage=%s unattributed_changes=%s "
        "declared_sites=%s adjudicated=%s verdicts_unknown=%s"
        % (
            state,
            result.get("typos", 0),
            len(result.get("garbage") or []),
            result.get("unattributed_changes", 0),
            result.get("declared_sites", 0),
            result.get("adjudicated", 0),
            result.get("verdicts_unknown", 0),
        )
    )
    errors = result.get("errors") or []
    if errors:
        line += " | " + " | ".join(errors)
    return " ".join(line.split())
