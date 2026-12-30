"""OCR quality judgment and LLM-based cleanup for low-quality pages.

Thresholds and prompts are read from worker-prep.yaml config (ocr section),
not hardcoded.
"""

from __future__ import annotations

import bisect
import difflib
import logging
import re
import string
from dataclasses import dataclass, field

from worker.prep import ocr_signals

logger = logging.getLogger(__name__)


@dataclass
class OcrQualitySettings:
    """OCR quality settings from config."""

    min_confidence: float = 85.0
    min_dict_share: float = 0.90
    min_chars: int = 10
    # A lowercase fragment continuing after terminal punctuation mid-line
    # ('fight. ry did not' — a scan-edge clipped line) is junk on any page:
    # more than this many flags the page for LLM cleanup. 0 = any occurrence.
    max_mid_line_lower_restarts: int = 0
    # Tokens mixing digits and letters ('1x', a misread roman-numeral footer)
    # are junk on any page: more than this many flags the page. 0 = any.
    max_digit_letter_tokens: int = 0
    language: str = "eng"
    llm_cleanup_enabled: bool = True
    # TurkuNLP ACL-2025 Optuna optimum for English OCR post-correction
    # (temp 0.26, top_k 65, top_p 0.66); 0.1 is too cold for this task.
    llm_cleanup_temperature: float = 0.26
    llm_cleanup_max_tokens: int = 4096
    llm_cleanup_system_prompt: str = ""
    # Verify-and-revert (#65): accept only defect-attributed repairs.
    # False restores verbatim acceptance of the model output.
    llm_cleanup_verify: bool = True
    # #339: one batched chat_json call over enumerated damage sites instead
    # of one chat_text call per gate-flagged page. The three per-page inference
    # loops stand down when this is true.
    site_batched: bool = True

    @classmethod
    def from_config(cls, config: dict) -> "OcrQualitySettings":
        """Create settings from worker-prep.yaml ocr section."""
        ocr = config.get("ocr", {})
        llm_cleanup = ocr.get("llm_cleanup", {})
        return cls(
            min_confidence=float(ocr.get("min_confidence", 85.0)),
            min_dict_share=float(ocr.get("min_dict_share", 0.90)),
            min_chars=int(ocr.get("min_chars", 10)),
            max_mid_line_lower_restarts=int(ocr.get("max_mid_line_lower_restarts", 0)),
            max_digit_letter_tokens=int(ocr.get("max_digit_letter_tokens", 0)),
            language=str(ocr.get("language", "eng")),
            llm_cleanup_enabled=bool(llm_cleanup.get("enabled", True)),
            llm_cleanup_temperature=float(llm_cleanup.get("temperature", 0.26)),
            llm_cleanup_max_tokens=int(llm_cleanup.get("max_tokens", 4096)),
            llm_cleanup_system_prompt=str(llm_cleanup.get("system_prompt", "")).strip(),
            llm_cleanup_verify=bool(llm_cleanup.get("verify", True)),
            site_batched=bool(llm_cleanup.get("site_batched", True)),
        )


def default_ocr_language(config: dict) -> str:
    """Default OCR language from worker-prep.yaml ocr.language (eng fallback)."""
    return str(((config or {}).get("ocr") or {}).get("language") or "eng").strip() or "eng"


def judge_ocr_quality(ocr_result: dict, settings: OcrQualitySettings) -> dict:
    """Judge the quality of an OCR result.

    Args:
        ocr_result: Result from ocr_page() with text, confidence, words, low_conf_words.
        settings: OCR quality settings from config.

    Returns:
        Dictionary with:
            - passed: True if quality is acceptable
            - confidence: mean confidence
            - dict_share: percentage of words found in language dictionary
            - reasons: list of failure reasons
    """
    text = ocr_result.get("text", "")
    confidence = ocr_result.get("confidence", 0.0)
    reasons = []

    # Check minimum characters
    chars = len(re.sub(r"\s", "", text))
    if chars < settings.min_chars:
        reasons.append(f"too_few_chars ({chars} < {settings.min_chars})")

    # Check confidence
    if confidence < settings.min_confidence:
        reasons.append(f"low_confidence ({confidence:.1f} < {settings.min_confidence})")

    # Check dictionary share (the real measure from dicts.py — the same one
    # the old pipeline used for its page quality check). An absent or
    # unreadable list raises DictionaryUnavailableError (#227/#228).
    dict_share = _dictionary_share(
        text,
        settings.language,
        page=ocr_result.get("page"),
    )
    if dict_share < settings.min_dict_share:
        reasons.append(f"low_dict_share ({dict_share:.2f} < {settings.min_dict_share})")

    # A lowercase fragment continuing after terminal punctuation mid-line:
    # the signature of a scan-edge clipped line ('fight. ry did not').
    # Verified on Unfinished Victory: 1 on damaged p.22, 0 on every clean page.
    restarts = sum(len(_MID_LINE_LOWER_RESTART_RE.findall(ln)) for ln in text.split("\n"))
    if restarts > settings.max_mid_line_lower_restarts:
        reasons.append(f"mid_line_lower_restart ({restarts} > {settings.max_mid_line_lower_restarts})")

    # Tokens mixing digits and letters ('1x' — a misread roman-numeral
    # footer). Real numbers ('1940') have no letters and stay unflagged.
    digit_letter = len(_DIGIT_LETTER_TOKEN_RE.findall(text))
    if digit_letter > settings.max_digit_letter_tokens:
        reasons.append(f"digit_letter_token ({digit_letter} > {settings.max_digit_letter_tokens})")

    return {
        "passed": len(reasons) == 0,
        "confidence": confidence,
        "dict_share": round(dict_share, 3),
        "chars": chars,
        "reasons": reasons,
    }


_MID_LINE_LOWER_RESTART_RE = re.compile(r"[.!?]\s+[a-z]")
_DIGIT_LETTER_TOKEN_RE = re.compile(r"(?=\w*\d)(?=\w*[A-Za-z])\w+")


def _dictionary_error(
    site: str,
    language: str,
    exc: Exception,
    page: int | None = None,
    fragment: str | None = None,
) -> None:
    """Raise DictionaryUnavailableError with page and fragment context (#228)."""
    from worker.prep.cleanup import DictionaryUnavailableError

    message = f"dictionary unavailable for language {language!r}: {site} failed"
    if page is not None:
        message += f" at page {page}"
    if fragment:
        message += f" (fragment {fragment!r})"
    message += f": {exc}"
    logger.error(message)
    raise DictionaryUnavailableError(message) from exc


def _dictionary_share(text: str, language: str = "eng", page: int | None = None) -> float:
    """Fraction of the text's words found in the language's word list.

    Uses dicts.py — the Debian word lists (wamerican-large et al.), the
    same measure the old pipeline used for the page quality check. An
    absent or unreadable list raises DictionaryUnavailableError (#227/#228).
    """
    from worker.prep import dicts

    if not text.strip():
        return 0.0
    try:
        return dicts.share(text, language)
    except (OSError, ValueError) as e:
        _dictionary_error(
            "dictionary share check", language, e, page=page, fragment=text[:40]
        )


def needs_llm_cleanup(ocr_result: dict, settings: OcrQualitySettings) -> bool:
    """Check if an OCR result needs LLM cleanup."""
    if not settings.llm_cleanup_enabled:
        return False
    judgment = judge_ocr_quality(ocr_result, settings)
    return not judgment["passed"]


def _excerpt(lines: list[str], limit: int = 120) -> str:
    return " / ".join(lines)[:limit]


def _clipped_word_index(orig_line: str) -> int | None:
    """Index in the line's words of the fragment word of a clipped line, if any.

    The scan-edge clip signature is a lowercase fragment continuing after
    terminal punctuation mid-line ('fight. ry did not' — 'ry' is the tail of
    the clipped word).
    """
    match = _MID_LINE_LOWER_RESTART_RE.search(orig_line)
    if not match:
        return None
    # The regex has no capture group; the fragment word begins at the
    # matched lowercase letter (match.end() - 1).
    return len(orig_line[: match.end() - 1].split())


def _core_token(word: str) -> str:
    """A token stripped of surrounding punctuation, for signature tests.

    The gate's findall matches junk inside flowing text ('IQI4.' is
    digit-letter damage); word-level tests must strip the punctuation the
    sentence glued on, or punctuated junk escapes attribution.
    """
    return ocr_signals.core_token(word)


def _token_is_ocr_corrupt(word: str) -> bool:
    if ocr_signals.is_corrupt_token(word):
        return True
    core = ocr_signals.core_token(word)
    if (
        len(core) >= 3
        and core.isalpha()
        and not core.isupper()
        and not any(v in core.lower() for v in "aeiou")
    ):
        return True
    return False


def _is_adjacent_transposition(a: str, b: str) -> bool:
    if len(a) != len(b) or a == b:
        return False
    diffs = [i for i, (x, y) in enumerate(zip(a, b)) if x != y]
    return (
        len(diffs) == 2
        and diffs[1] == diffs[0] + 1
        and a[diffs[0]] == b[diffs[1]]
        and a[diffs[1]] == b[diffs[0]]
    )


def _repair_class(
    orig_span: list[str],
    new_span: list[str],
    clipped_index: int | None,
    span_covers: tuple[int, int],
    line_cleared: bool,
    flagged_words: set[str] | None = None,
    dictionary=None,
) -> str | None:
    """Damage class a replaced span repairs, or None if it is not attributable.

    A change is defect-attributed only when it removes a token with a
    deterministic damage signature (#65):

    - ``digit_letter`` — the span is pure junk: EVERY original word in it
      mixes digits and letters (punctuation stripped, as the gate's own
      findall sees them) and no replacement word does. A span mixing a
      junk token with an unattributed edit reverts whole — no partial trust.
    - ``clipped_line`` — the span contains the clipped fragment word and the
      repaired line clears the clip signature. The opening region of a
      clipped line was destroyed, so the reconstruction of that region is
      accepted and logged (the image-verification pass, #66, can later
      confirm it against the raster).
    - ``ocr_corruption`` — every original word in the span has a deterministic
      OCR corruption signature (symbol/digit/case damage or a vowel-less
      alphabetic collision) and no replacement word does.
    - ``transposition`` — a single word repaired by swapping two adjacent
      letters ('teh' -> 'the').
    - ``flagged_word_site`` — scanned-embedded-OCR only: every original word
      was flagged by word-site-check as a non-dictionary site and the
      replacement removes the flagged word(s) with dictionary words.

    Word substitutions with no signature (the period-spelling 'fix' class)
    return None and revert.
    """
    if orig_span and all(_DIGIT_LETTER_TOKEN_RE.fullmatch(_core_token(w)) for w in orig_span) and not any(
        _DIGIT_LETTER_TOKEN_RE.fullmatch(_core_token(w)) for w in new_span
    ):
        return "digit_letter"
    if (
        clipped_index is not None
        and line_cleared
        and span_covers[0] <= clipped_index < span_covers[1]
    ):
        return "clipped_line"
    if (
        orig_span
        and all(_token_is_ocr_corrupt(w) for w in orig_span)
        and not any(_token_is_ocr_corrupt(w) for w in new_span)
    ):
        return "ocr_corruption"
    if len(orig_span) == 1 and len(new_span) == 1:
        a = _core_token(orig_span[0]).lower()
        b = _core_token(new_span[0]).lower()
        if _is_adjacent_transposition(a, b):
            return "transposition"
    if flagged_words:
        orig_cores = [_core_token(w).lower() for w in orig_span]
        new_cores = [_core_token(w).lower() for w in new_span]
        orig_cores = [c for c in orig_cores if c]
        new_cores = [c for c in new_cores if c]
        if (
            orig_cores
            and new_cores
            and all(c in flagged_words for c in orig_cores)
            and not any(c in flagged_words for c in new_cores)
        ):
            def _is_dict(core: str) -> bool:
                # The raster adjudication pass owns content truth; the judge
                # only attributes the damage class, so any alphabetic/digit
                # replacement is provisionally accepted here.
                if core.isalpha() or core.isdigit():
                    return True
                if dictionary is None:
                    return False
                return core in dictionary or core.split("'")[0] in dictionary

            if all(_is_dict(c) for c in new_cores):
                return "flagged_word_site"
    return None


def _verify_line(
    orig_line: str,
    new_line: str,
    record: dict,
    flagged_words: set[str] | None = None,
    dictionary=None,
) -> str:
    """Filter one changed line to its defect-attributed word changes."""
    if orig_line == new_line:
        return orig_line
    indent = orig_line[: len(orig_line) - len(orig_line.lstrip())]
    orig_words = orig_line.split()
    new_words = new_line.split()
    if not orig_words or not new_words:
        if orig_line != new_line:
            record["reverted"].append({"class": "whitespace_change", "before": _excerpt([orig_line])})
        return orig_line
    clipped_index = _clipped_word_index(orig_line)
    line_cleared = _MID_LINE_LOWER_RESTART_RE.search(new_line) is None
    matcher = difflib.SequenceMatcher(None, orig_words, new_words, autojunk=False)
    out: list[str] = []
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            out.extend(orig_words[i1:i2])
            continue
        before = " ".join(orig_words[i1:i2])
        after = " ".join(new_words[j1:j2])
        if tag == "replace":
            cls = _repair_class(
                orig_words[i1:i2],
                new_words[j1:j2],
                clipped_index,
                (i1, i2),
                line_cleared,
                flagged_words=flagged_words,
                dictionary=dictionary,
            )
            if cls:
                out.extend(new_words[j1:j2])
                record["kept"].append({"class": cls, "before": _excerpt([before]), "after": _excerpt([after])})
                continue
        out.extend(orig_words[i1:i2])
        record["reverted"].append({"class": tag, "before": _excerpt([before]), "after": _excerpt([after])})
    return indent + " ".join(out)


def verify_cleanup(
    page_number: int,
    ocr_text: str,
    cleaned_text: str,
    settings: OcrQualitySettings,
    flagged_words: set[str] | None = None,
    failure_reason: str | None = None,
    languages: list[str] | None = None,
) -> tuple[str, dict]:
    """Filter an LLM cleanup result down to defect-attributed repairs (#65).

    Default-revert: the cleaned text is accepted only change-by-change, and a
    change is kept only when it repairs a site with a deterministic damage
    signature:

    - ``digit_letter`` — the original word mixed digits and letters (a
      misread token like '10' for 'no') and the replacement clears it;
    - ``clipped_line`` — the original line carried a lowercase fragment
      continuing after terminal punctuation mid-line (the scan-edge clip
      signature) and the repaired line clears that signature;
    - ``ocr_corruption`` / ``transposition`` — the original token carries a
      deterministic OCR corruption signature;
    - ``flagged_word_site`` — a scanned-embedded-OCR page's word-site-check
      flagged the original word and the model replaced it with a dictionary
      word.

    Everything else reverts to the OCR text: word substitutions (the
    period-spelling 'fix' class), inserted or deleted words, whole-line
    deletions, hyphen edits (hyphenation is owned downstream by
    ``cleanup.join_hyphen`` with the full-book corpus), line insertions, and
    leading-space changes (line structure is the paragraph witness — the
    com-modities rupture class).

    An empty/non-string model reply is never accepted: the original text is
    preserved and ``record["failure_reason"]`` says why.

    Returns ``(final_text, record)``; ``record`` is the per-page entry for the
    package's cleanup-log.json. ``llm_cleanup_verify: false`` restores
    verbatim acceptance.
    """
    record: dict = {"page": page_number, "kept": [], "reverted": [], "structural_revert": False}
    if failure_reason:
        record["failure_reason"] = failure_reason
    if not isinstance(cleaned_text, str) or not cleaned_text.strip():
        record["failure_reason"] = failure_reason or (
            "empty_llm_response: LLM cleanup returned empty content; original preserved"
        )
        return ocr_text, record
    if not settings.llm_cleanup_verify:
        record["verify"] = False
        return cleaned_text, record
    if cleaned_text == ocr_text:
        return ocr_text, record

    flagged_lower = {str(w).lower() for w in (flagged_words or set()) if str(w).strip()}
    dictionary = None
    if flagged_lower or languages:
        try:
            from worker.prep import dicts

            langs = languages or [settings.language]
            words = set()
            for lang in langs:
                words.update(dicts.words(dicts.normalize_language(lang)))
            dictionary = frozenset(words)
        except (OSError, ValueError):
            dictionary = None

    orig_lines = ocr_text.split("\n")
    new_lines = cleaned_text.split("\n")
    opcodes = difflib.SequenceMatcher(None, orig_lines, new_lines, autojunk=False).get_opcodes()

    # Structure invariant: the line sequence is the paragraph witness. A line
    # insertion, a merge/split of unequal length, or an indent-only edit is
    # never defect-attributed — the whole page reverts.
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "insert":
            record["structural_revert"] = True
            record["reverted"].append({"class": "line_inserted", "before": _excerpt(new_lines[j1:j2])})
            record.setdefault(
                "failure_reason",
                "structural_validation_failed: inserted line rejected; original preserved",
            )
            return ocr_text, record
        if tag == "replace" and i2 - i1 != j2 - j1:
            record["structural_revert"] = True
            record["reverted"].append(
                {
                    "class": "line_structure_changed",
                    "before": _excerpt(orig_lines[i1:i2]),
                    "after": _excerpt(new_lines[j1:j2]),
                }
            )
            record.setdefault(
                "failure_reason",
                "structural_validation_failed: line structure changed; original preserved",
            )
            return ocr_text, record
        if tag == "replace" and i2 - i1 == 1 and j2 - j1 == 1:
            a, b = orig_lines[i1], new_lines[j1]
            if a != b and a.lstrip() == b.lstrip():
                record["structural_revert"] = True
                record["reverted"].append({"class": "indent_changed", "before": _excerpt([a])})
                record.setdefault(
                    "failure_reason",
                    "structural_validation_failed: indent changed; original preserved",
                )
                return ocr_text, record

    final_lines: list[str] = []
    for tag, i1, i2, j1, j2 in opcodes:
        if tag == "equal":
            final_lines.extend(orig_lines[i1:i2])
        elif tag == "delete":
            # Whole-line deletions (header/footer removal) have no damage
            # signature: keep the line, record the attempted deletion.
            for line in orig_lines[i1:i2]:
                record["reverted"].append({"class": "line_deleted", "before": _excerpt([line])})
            final_lines.extend(orig_lines[i1:i2])
        else:  # replace, equal counts (enforced above)
            for k in range(i2 - i1):
                final_lines.append(
                    _verify_line(
                        orig_lines[i1 + k],
                        new_lines[j1 + k],
                        record,
                        flagged_words=flagged_lower,
                        dictionary=dictionary,
                    )
                )

    if not record["kept"] and not record["reverted"]:
        record.setdefault(
            "failure_reason",
            "invalid_llm_reply: no line changes could be validated; original preserved",
        )
        return ocr_text, record
    final_text = "\n".join(final_lines)
    if not record["kept"]:
        record.setdefault(
            "failure_reason",
            "validation_rejected: all LLM changes reverted; original preserved",
        )
        final_text = ocr_text
    return final_text, record


def is_ocr_eligible_page(page: dict) -> bool:
    """True when a page's text is OCR-derived (Tesseract or embedded scan OCR).

    Born-digital text-layer pages (no full-page scan raster backing) are not
    OCR-eligible: their non-dictionary words are author intent and never
    rewritten (#328).
    """
    return bool(
        page.get("ocr_quality")
        or page.get("embedded_ocr")
        or page.get("source") == "embedded-ocr"
    )


def declare_page_words(page_number: int, text: str, language: str = "eng") -> list[dict]:
    """Non-dictionary words on a page — declared unknowns (#68).

    Declaration, never repair: a non-dictionary word is either damage the
    signals cannot see ('almos' for 'almost' — a page-gate-blind, confident
    misread) or the author's own word (a period spelling, a proper noun).
    The fidelity report counts them and the image-verification pass (#66)
    adjudicates; nothing ships silently undeclared.

    Tokenization is dicts.py's (words of two letters or more) — the same
    measure the dict-share gate uses, one definition. An absent or unreadable
    word list raises DictionaryUnavailableError (#227/#228).
    """
    from worker.prep import dicts

    try:
        dictionary = dicts.words(language)
    except (OSError, ValueError) as e:
        # #226/#227: a dictionary failure is recorded and fails the job; it is
        # never turned into zero flags and an empty log.
        _dictionary_error(
            "word-level declaration", language, e, page=page_number, fragment=text[:40]
        )
    lowered = text.lower()
    counts: dict[str, int] = {}
    first_pos: dict[str, int] = {}
    for token in dicts.counted(text):
        if token in dictionary or token.split("'")[0] in dictionary:
            continue
        counts[token] = counts.get(token, 0) + 1
        if token not in first_pos:
            first_pos[token] = lowered.find(token)
    sites: list[dict] = []
    for token, count in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])):
        pos = first_pos.get(token, -1)
        excerpt = ("…" + text[max(0, pos - 40):pos + 50] + "…") if pos >= 0 else token
        sites.append({"page": page_number, "word": token, "count": count, "excerpt": excerpt})
    return sites


# Minimum length for a fragment-completion candidate (#70): two-letter
# fragments ('im', 'ery') are overwhelmingly ambiguous noise.
_MIN_FRAGMENT_LEN = 3


def repair_fragment_completions(pages: list[dict], language: str = "eng") -> list[dict]:
    """Deterministic tail-completion repairs for declared fragment words (#70).

    Consumes the #68 declarations as repair input. An OCR page's
    non-dictionary word is repaired in place iff:

      1. it is a strict prefix of EXACTLY ONE dictionary word — ambiguity
         means no repair, ever ('scon' stays declared next to six
         candidates while the print says 'soon');
      2. the completion is witnessed in the book's own parsed text (the
         author demonstrably uses it — 'almos' completes to 'almost',
         which occurs nine times in the same book);
      3. the fragment is at least _MIN_FRAGMENT_LEN letters.

    Tail-extension only — the clipped-word damage shape. Substitutions
    (slaid -> laid) are not completions and stay unattributable forever.
    Only OCR-eligible pages are touched (Tesseract OCR, or a scanned page's
    embedded OCR layer). Born-digital text-layer pages carry the book's own
    typeset text — a non-dictionary word there is the author's, not damage.
    All pages contribute to the witness corpus.

    Returns per-page records for the package fidelity log; each repaired
    page's "text" is updated in place and its "fragment_repairs" set.
    """
    from worker.prep import dicts

    try:
        dictionary = dicts.words(language)
    except (OSError, ValueError) as e:
        # #227: a missing dictionary fails the job; it is never a silent skip.
        first = pages[0] if pages else {}
        _dictionary_error(
            "fragment completion",
            language,
            e,
            page=first.get("page"),
            fragment=(first.get("text") or "")[:40] or None,
        )
    sorted_words = sorted(dictionary)
    corpus_words = set()
    for p in pages:
        corpus_words.update(dicts.counted(p.get("text", "")))

    def _unique_completion(token: str) -> str | None:
        found: list[str] = []
        i = bisect.bisect_left(sorted_words, token)
        while i < len(sorted_words) and sorted_words[i].startswith(token):
            word = sorted_words[i]
            if len(word) > len(token):
                found.append(word)
                if len(found) > 1:
                    return None
            i += 1
        return found[0] if len(found) == 1 else None

    records: list[dict] = []
    for p in pages:
        # Born-digital text-layer pages are the book's own typeset text — never repaired.
        if not is_ocr_eligible_page(p):
            continue
        text = p.get("text", "")
        if not text:
            continue
        counts: dict[str, int] = {}
        for token in dicts.counted(text):
            if len(token) < _MIN_FRAGMENT_LEN or token in dictionary or token.split("'")[0] in dictionary:
                continue
            counts[token] = counts.get(token, 0) + 1
        repairs: dict[str, str] = {}
        for token in counts:
            completion = _unique_completion(token)
            if completion and completion in corpus_words:
                repairs[token] = completion
        if not repairs:
            p["fragment_repairs"] = None
            continue
        for token, completion in repairs.items():
            pattern = re.compile(r"\b" + re.escape(token) + r"\b", re.IGNORECASE)

            def _sub(match, completion=completion):
                found = match.group(0)
                return completion.capitalize() if found[:1].isupper() else completion

            text = pattern.sub(_sub, text)
            records.append(
                {
                    "page": p.get("page"),
                    "word": token,
                    "completion": completion,
                    "count": counts.get(token, 0),
                }
            )
        p["text"] = text
        p["fragment_repairs"] = [r for r in records if r.get("page") == p.get("page")]
    return records


# Minimum total length for a joined-words candidate (#72): the observed
# class is five letters and up ('didso', 'anend', 'himnoharm').
_MIN_JOINED_LEN = 5

# Productive English prefixes (#72 disposition): a decomposition led by one
# of these is an author coinage until proven otherwise ('ungladly' —
# human-confirmed author intent — decomposes un|gladly and must ship
# solid). One definition, used by the joined-words repair only.
_PRODUCTIVE_PREFIXES = frozenset(
    (
        "un", "out", "over", "under", "up", "down", "non", "dis", "mis",
        "re", "pre", "post", "sub", "co", "anti", "semi",
    )
)

# Roman-numeral letters (#72): a token composed only of these is a folio
# in roman numerals, possibly OCR-garbled ('xxvil' = XXVII) — never a
# joined-word candidate.
_ROMAN_LETTERS = frozenset("ivxlcdm")


def _dict_substring_hit(token: str, dictionary) -> bool:
    """True when a longer dictionary word contains the token (#72 guard).

    A fragment of a real word ('sideration' in reconsideration, 'hardie'
    in foolhardier, 'livered' in redelivered) is a truncated word, not a
    scan-join. Refusal is fail-closed: a true join caught here merely
    ships solid and declared instead of being split.
    """
    t = token.lower()
    return any(len(w) > len(t) + 1 and t in w for w in dictionary)


def repair_joined_words(pages: list[dict], language: str = "eng") -> list[dict]:
    """Deterministic missing-space repairs for joined dictionary words (#72).

    A declared (non-dictionary) word on an OCR page is repaired in place iff
    it has EXACTLY ONE book-witnessed full decomposition into dictionary
    words — every segment at least two letters and witnessed in the book's
    own parsed text:

        'didso' -> did | so        'anend' -> an | end
        'himnoharm' -> him | no | harm

    The witness check PRUNES candidate decompositions before uniqueness is
    judged: dictionary word-lists carry junk fragments ('ane', 'nd'), and a
    split the book itself never writes ('anend' -> ane|nd) must not veto a
    true repair (an|end). Two BOOK-WITNESSED decompositions still refuses,
    ever ('formore' splits for|more AND form|ore — it stays declared).
    Words that do not decompose (proper nouns, substitution-shaped damage
    like 'scon') stay declared for #66's image pass. Only OCR pages are
    touched; scanned embedded-OCR pages are eligible, while born-digital
    text-layer pages are the book's own typeset text. Returns per-page
    records; each repaired page's "text" is updated in place and
    "joined_repairs" set.
    """
    from worker.prep import dicts

    try:
        dictionary = dicts.words(language)
    except (OSError, ValueError) as e:
        # #227: a missing dictionary fails the job; it is never a silent skip.
        first = pages[0] if pages else {}
        _dictionary_error(
            "joined-word repair",
            language,
            e,
            page=first.get("page"),
            fragment=(first.get("text") or "")[:40] or None,
        )
    corpus_words = set()
    for p in pages:
        corpus_words.update(dicts.counted(p.get("text", "")))

    def _unique_decomposition(token: str) -> list[str] | None:
        memo: dict[int, list[list[str]]] = {}

        def decompose(start: int) -> list[list[str]]:
            if start in memo:
                return memo[start]
            results: list[list[str]] = []
            if start == len(token):
                results = [[]]
            else:
                for end in range(start + 2, len(token) + 1):
                    if token[start:end] in dictionary:
                        for rest in decompose(end):
                            results.append([token[start:end]] + rest)
            memo[start] = results
            return results

        # Enumerate EVERYTHING before pruning: a truncated enumeration
        # (stop at two ways) lets an unwitnessed garbage split that happens
        # to enumerate first veto a true repair that comes later — exactly
        # the 'himnoharm' defect. The cap only guards pathological
        # word-lists: 64 decompositions of one token means refuse.
        all_ways = decompose(0)
        if len(all_ways) > 64:
            return None
        ways = [
            w
            for w in all_ways
            if len(w) > 1 and all(seg in corpus_words for seg in w)
        ]
        if len(ways) == 1:
            return ways[0]
        return None

    records: list[dict] = []
    for p in pages:
        # Born-digital text-layer pages are the book's own typeset text — never repaired.
        if not is_ocr_eligible_page(p):
            continue
        text = p.get("text", "")
        if not text:
            continue
        counts: dict[str, int] = {}
        for token in dicts.counted(text):
            if len(token) < _MIN_JOINED_LEN or token in dictionary or token.split("'")[0] in dictionary:
                continue
            counts[token] = counts.get(token, 0) + 1
        repairs: dict[str, list[str]] = {}
        for token in counts:
            parts = _unique_decomposition(token)
            if not parts:
                continue
            # Prefix guard (#72 disposition, resolved 2026-11-20): a split
            # led by a productive English prefix is refused — 'un'-style
            # author coinages ('ungladly', human-confirmed author intent)
            # always decompose into dictionary words and would always be
            # falsely split. True joins keep their leading segments
            # ('did', 'an', 'him') outside the prefix set.
            if parts[0].lower() in _PRODUCTIVE_PREFIXES:
                continue
            # Roman-folio guard: 'xxvil' is a garbled XXVII folio, not a
            # joined word — refuse by shape before any dictionary work.
            if set(token.lower()) <= _ROMAN_LETTERS:
                continue
            # Fragment guard: a token contained in a longer dictionary
            # word is a truncated word ('sideration', 'hardie', 'livered'),
            # not a scan-join. Fail-closed: refusals ship solid, declared.
            if _dict_substring_hit(token, dictionary):
                continue
            repairs[token] = parts
        if not repairs:
            p["joined_repairs"] = None
            continue
        for token, parts in repairs.items():
            replacement = " ".join(parts)
            pattern = re.compile(r"\b" + re.escape(token) + r"\b", re.IGNORECASE)

            def _sub(match, replacement=replacement):
                found = match.group(0)
                return replacement.capitalize() if found[:1].isupper() else replacement

            text = pattern.sub(_sub, text)
            records.append(
                {
                    "page": p.get("page"),
                    "word": token,
                    "words": parts,
                    "count": counts.get(token, 0),
                }
            )
        p["text"] = text
        p["joined_repairs"] = [r for r in records if r.get("page") == p.get("page")]
    return records


# How each gate reason is explained to the cleanup model. A generic
# 'fix obvious OCR errors' does not engage the model: at 27B the damage
# passes through unchanged. With the damage CLASS described (verified
# live on Unfinished Victory p.22 against Qwen3.8-27B: 'ry did not' ->
# 'Germany did not' and '10 other' -> 'no other' only when the
# instruction named the class), the same model repairs both (#50).
REASON_INSTRUCTIONS = {
    "mid_line_lower_restart": (
        "A lowercase fragment continuing after terminal punctuation mid-line "
        "(like 'fight. ry did not') is a line whose opening was clipped by the "
        "scan edge: reconstruct the missing opening word(s) from context - the "
        "fragment itself may be the tail of the clipped word"
    ),
    "digit_letter_token": (
        "Tokens mixing digits and letters are OCR misreads of printed words "
        "(a common case is 'no' read as '10'); infer and restore the printed "
        "word from the sentence"
    ),
    "low_dict_share": (
        "Words not found in the dictionary may be broken OCR of real words: "
        "repair the clearly broken ones, but keep proper nouns, place names "
        "and period spellings as printed"
    ),
    "low_confidence": (
        "Overall recognition confidence is low for this page: read carefully "
        "for misrecognized characters and broken words"
    ),
    "word_site_flags": (
        "The dictionary word-site check flagged non-dictionary tokens on this "
        "scanned page: repair clearly broken OCR words (garbled/alphabetic "
        "corruptions and joined or split words) to their printed forms, but "
        "keep proper nouns, place names and period spellings as printed"
    ),
}


def _repair_instructions(reasons: list[str]) -> list[str]:
    """Concrete repair instructions for the reasons the gate reported."""
    out = []
    for reason in reasons:
        instruction = REASON_INSTRUCTIONS.get(reason.split(" ")[0])
        if instruction and instruction not in out:
            out.append(instruction)
    return out


async def cleanup_page_with_llm(
    llm_client,
    page_number: int,
    ocr_text: str,
    quality: dict,
    settings: OcrQualitySettings,
    failure_record: dict | None = None,
) -> str:
    """Send a low-quality OCR page to the LLM for cleanup.

    Args:
        llm_client: LLM client instance.
        page_number: Page number (1-based).
        ocr_text: Raw OCR text.
        quality: Quality judgment from judge_ocr_quality().
        settings: OCR quality settings from config.
        failure_record: Optional dict populated with ``reason`` when the call
            fails or returns empty/truncated/invalid content.

    Returns:
        Cleaned text, or original text if LLM cleanup fails.
    """
    def _fail(reason: str, message: str) -> str:
        if failure_record is not None:
            failure_record["reason"] = reason
        logger.warning("LLM cleanup for page %d %s", page_number, message)
        return ocr_text
    system_prompt = settings.llm_cleanup_system_prompt or _DEFAULT_SYSTEM_PROMPT

    repairs = _repair_instructions(quality.get("reasons", []))
    repairs_text = ("\nThis page's specific damage — repair it:\n"
                    + "\n".join("- " + r for r in repairs) + "\n"
                    if repairs else "")

    prompt = f"""Clean up the following OCR-extracted text from page {page_number} of a book.

Mean confidence: {quality['confidence']:.1f}%
Dictionary share: {quality['dict_share']:.1%}
{repairs_text}
Rules:
- Repair ONLY the damaged sites described above. Every other word, spelling,
  and punctuation must remain EXACTLY as printed, even if it looks unusual —
  period spellings and proper nouns are the author's; do not modernize them.
- Do NOT remove or reorder lines; headers, footers, and hyphenation are
  repaired by later deterministic stages, not here.
- CRITICAL: preserve each line's leading spaces EXACTLY as given and keep the
  same line breaks — leading spaces encode paragraph indentation. Do not
  reflow, re-wrap, or merge lines.
- Return ONLY the cleaned text, no explanations

OCR text:
---
{ocr_text}
---

Cleaned text:"""

    try:
        # LLMClient.chat_text is a plain-text completion (chat_json would
        # force a JSON response format). Sync call inside this async
        # wrapper: parse_pdf drives it via asyncio.run per page.
        cleaned = llm_client.chat_text(
            system=system_prompt,
            user=prompt,
            temperature=settings.llm_cleanup_temperature,
            max_tokens=settings.llm_cleanup_max_tokens,
        )
        if cleaned is None or not isinstance(cleaned, str):
            return _fail(
                "empty_llm_response: LLM returned no text content; original preserved",
                "returned empty/non-string content; keeping original text",
            )
        # Keep the first content line's leading spaces (paragraph
        # indentation, #46): strip only trailing whitespace and any
        # blank lines the model put before the text.
        cleaned = cleaned.rstrip()
        cleaned = re.sub(r"^\s*\n", "", cleaned, count=1)
        if not cleaned.strip():
            return _fail(
                "empty_llm_response: LLM returned empty content; original preserved",
                "returned empty content; keeping original text",
            )
        if len(cleaned) <= len(ocr_text) * 0.5:
            return _fail(
                f"truncated_llm_response: LLM returned {len(cleaned)} chars for a "
                f"{len(ocr_text)}-char page; original preserved",
                "returned suspiciously short result; keeping original text",
            )
        logger.info("LLM cleanup for page %d: %d -> %d chars", page_number, len(ocr_text), len(cleaned))
        return cleaned
    except Exception as e:
        return _fail(
            f"llm_error: {e}; original preserved",
            f"failed: {e}",
        )


def repair_page_with_llm(
    llm_client,
    page_number: int,
    text: str,
    quality: dict,
    settings: OcrQualitySettings,
    flagged_words: set[str] | None = None,
) -> tuple[str, dict]:
    """Run one LLM repair call and apply verify-and-revert (#65/#328).

    Returns ``(final_text, cleanup_record)``. Empty/broken replies keep the
    original text and put a clear failure reason in the record.
    """
    import asyncio

    failure: dict = {}
    cleaned = asyncio.run(
        cleanup_page_with_llm(
            llm_client,
            page_number,
            text,
            quality,
            settings,
            failure_record=failure,
        )
    )
    return verify_cleanup(
        page_number,
        text,
        cleaned,
        settings,
        flagged_words=flagged_words,
        failure_reason=failure.get("reason"),
    )


_DEFAULT_SYSTEM_PROMPT = """You are an OCR text cleanup specialist. Repair ONLY the damaged sites the
user message describes. Every other word, spelling, and punctuation must
remain EXACTLY as printed, even if it looks unusual — period spellings and
proper nouns are the author's; never modernize them.

Rules:
- Do NOT remove or reorder lines; headers, footers, and hyphenation are
  repaired by later deterministic stages, not here
- Preserve the original meaning and wording
- Do NOT add content that isn't in the original
- Return ONLY the cleaned text, no explanations or markdown"""
