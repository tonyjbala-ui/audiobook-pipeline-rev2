"""Deterministic duration-vs-word-count QC gate (#366).

A truncated audiobook can still be loudness-compliant, have clean chapters,
and pass every other gate: the Snow-Shoe Thompson field job (94bb0371)
shipped 13m43s for 11,786 words (~860 WPM) with ``acx_compliant: true`` and
``failed_segments: 0``. This module is the missing net: finished audio
duration is compared with the clean script word count per chapter and for
the whole book, and anything outside the recipe's plausible WPM band fails
the job (the recipe returns nonzero and the worker refuses to mark complete).

The band is a recipe property (speaking rate differs by engine/voice):
``recipe.yaml`` -> ``qc.wpm_band.{min_wpm,max_wpm}``, default 90–220 WPM.
Bounds are inclusive. Invalid band configuration raises ``WpmBandError``;
it never silently falls back to the default.

Word counts are taken from the CLEAN narrator script segment text — never
from annotated or pronunciation-rendered TTS text, whose phoneme tags and
alias respellings would inflate or deflate the count. A word is a Unicode
word-core token (letters/digits with internal apostrophes); punctuation and
markup contribute no words, and hyphenated compounds count as two tokens.

Edge cases fail closed: zero/missing word count or zero/missing/non-finite
duration fails with a reason, never divides by zero and never passes.
Chapters with fewer than ``SHORT_CHAPTER_MAX_WORDS`` clean words (for
example a title-only chapter) are exempt from the lower-WPM bound because
head/tail room tone dominates such small durations; they still must have
positive words and duration, are still checked against the upper bound
(catching truncation), and remain in the whole-book totals where the band
applies unconditionally.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Iterable

DEFAULT_MIN_WPM = 90.0
DEFAULT_MAX_WPM = 220.0
SHORT_CHAPTER_MAX_WORDS = 25

_WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)


class WpmBandError(ValueError):
    """The recipe's declared QC WPM band is invalid."""


@dataclass(frozen=True)
class WpmBand:
    """Inclusive plausible narration pace band in words per minute."""

    min_wpm: float = DEFAULT_MIN_WPM
    max_wpm: float = DEFAULT_MAX_WPM

    def as_dict(self) -> dict[str, float]:
        return {"min_wpm": self.min_wpm, "max_wpm": self.max_wpm}


def _positive_number(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise WpmBandError(f"{field} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise WpmBandError(f"{field} must be finite, got {value!r}")
    if number <= 0:
        raise WpmBandError(f"{field} must be positive, got {value!r}")
    return number


def parse_wpm_band(config: Any) -> WpmBand:
    """Validate one ``qc.wpm_band`` mapping; fail loud on invalid config."""
    if not isinstance(config, dict):
        raise WpmBandError(
            "qc.wpm_band must be a mapping with min_wpm and max_wpm, "
            f"got {type(config).__name__}"
        )
    missing = [key for key in ("min_wpm", "max_wpm") if key not in config]
    if missing:
        raise WpmBandError(
            "qc.wpm_band missing required field(s): " + ", ".join(missing)
        )
    min_wpm = _positive_number(config["min_wpm"], "qc.wpm_band.min_wpm")
    max_wpm = _positive_number(config["max_wpm"], "qc.wpm_band.max_wpm")
    if min_wpm >= max_wpm:
        raise WpmBandError(
            f"qc.wpm_band.min_wpm ({min_wpm:g}) must be less than "
            f"max_wpm ({max_wpm:g})"
        )
    return WpmBand(min_wpm=min_wpm, max_wpm=max_wpm)


def load_wpm_band(manifest: dict[str, Any] | None) -> WpmBand:
    """Read the declared band from recipe.yaml, or the documented default.

    An absent ``qc``/``wpm_band`` block uses the default 90–220 WPM. A
    present but invalid block raises ``WpmBandError`` instead of silently
    defaulting.
    """
    if manifest is None:
        return WpmBand()
    if not isinstance(manifest, dict):
        raise WpmBandError(
            f"recipe manifest must be a mapping, got {type(manifest).__name__}"
        )
    if "qc" not in manifest:
        return WpmBand()
    qc = manifest["qc"]
    if not isinstance(qc, dict):
        raise WpmBandError(
            f"recipe qc section must be a mapping, got {type(qc).__name__}"
        )
    if "wpm_band" not in qc:
        return WpmBand()
    return parse_wpm_band(qc["wpm_band"])


def count_words(text: str) -> int:
    """Clean prose word-core count; call with script text, never TTS text."""
    return len(_WORD_RE.findall(text or ""))


def chapter_word_count(chapter: dict[str, Any]) -> int:
    """Clean narrated word count for one script chapter's segments."""
    total = 0
    for segment in chapter.get("segments") or []:
        if isinstance(segment, dict):
            total += count_words(str(segment.get("text") or ""))
    return total


def _number_or_none(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _assess_scope(
    *,
    scope_label: str,
    word_count: Any,
    duration_seconds: Any,
    band: WpmBand,
    allow_short_lower_exempt: bool,
) -> dict[str, Any]:
    words_number = _number_or_none(word_count)
    words = int(words_number) if words_number is not None and words_number.is_integer() else None
    duration = _number_or_none(duration_seconds)
    result: dict[str, Any] = {
        "word_count": words,
        "duration_seconds": None if duration is None else round(duration, 3),
        "wpm": None,
        "min_wpm": band.min_wpm,
        "max_wpm": band.max_wpm,
        "passed": False,
        "reason": None,
        "short_chapter_exempt": False,
    }
    short_exempt = False
    if allow_short_lower_exempt and words is not None and 0 < words < SHORT_CHAPTER_MAX_WORDS:
        short_exempt = True
    result["short_chapter_exempt"] = short_exempt

    if words is None:
        result["reason"] = f"{scope_label} word_count is missing or invalid ({word_count!r})"
        return result
    if words <= 0:
        result["reason"] = f"{scope_label} has no narrated words (word_count={words})"
        return result
    if duration is None:
        result["reason"] = (
            f"{scope_label} duration_seconds is missing or non-finite "
            f"({duration_seconds!r})"
        )
        return result
    if duration <= 0:
        result["reason"] = (
            f"{scope_label} duration_seconds is zero or negative ({duration!r})"
        )
        return result

    wpm = words * 60.0 / duration
    result["wpm"] = round(wpm, 2)
    if wpm > band.max_wpm:
        result["reason"] = (
            f"{scope_label} measured {wpm:.2f} WPM, above max {band.max_wpm:g} WPM "
            "(possible audio truncation)"
        )
        return result
    if wpm < band.min_wpm:
        if short_exempt:
            result["passed"] = True
            result["note"] = (
                f"short chapter (<{SHORT_CHAPTER_MAX_WORDS} words): lower bound "
                f"{band.min_wpm:g} WPM not applied; upper bound {band.max_wpm:g} WPM "
                "and whole-book gate still apply"
            )
            return result
        result["reason"] = (
            f"{scope_label} measured {wpm:.2f} WPM, below min {band.min_wpm:g} WPM "
            "(possible missing audio or wrong duration)"
        )
        return result

    result["passed"] = True
    return result


def evaluate_duration_gate(
    chapters: Iterable[dict[str, Any]],
    whole_book_duration: Any,
    band: WpmBand | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Evaluate per-chapter and whole-book duration-vs-word-count gates.

    ``chapters`` entries carry ``chapter``, ``title``, clean ``word_count``,
    and finished ``duration_seconds``. ``whole_book_duration`` is the
    finished full-book audio duration. Returns a JSON-serializable report;
    ``passed`` is True only when every chapter AND the whole book pass.
    """
    if band is None:
        resolved_band = WpmBand()
    elif isinstance(band, WpmBand):
        resolved_band = band
    else:
        resolved_band = parse_wpm_band(band)

    chapter_results: list[dict[str, Any]] = []
    failures: list[str] = []
    total_words = 0
    word_sum_valid = True

    for chapter in chapters:
        numbers = _number_or_none(chapter.get("word_count"))
        if numbers is not None and numbers >= 0 and numbers.is_integer():
            total_words += int(numbers)
        else:
            word_sum_valid = False
        chapter_number = chapter.get("chapter")
        title = str(chapter.get("title") or f"Chapter {chapter_number}")
        assessed = _assess_scope(
            scope_label=f"chapter {chapter_number}",
            word_count=chapter.get("word_count"),
            duration_seconds=chapter.get("duration_seconds"),
            band=resolved_band,
            allow_short_lower_exempt=True,
        )
        entry = {
            "chapter": chapter_number,
            "title": title,
            **assessed,
        }
        chapter_results.append(entry)
        if not entry["passed"]:
            failures.append(f"chapter {chapter_number}: {entry['reason']}")

    whole_words: Any = total_words if word_sum_valid else None
    whole = _assess_scope(
        scope_label="whole book",
        word_count=whole_words,
        duration_seconds=whole_book_duration,
        band=resolved_band,
        allow_short_lower_exempt=False,
    )
    whole_entry = {"scope": "whole_book", **whole}
    if not whole_entry["passed"]:
        failures.append(f"whole book: {whole_entry['reason']}")

    passed = bool(chapter_results) and all(c["passed"] for c in chapter_results) and whole_entry["passed"]
    if not chapter_results and not failures:
        failures.append("whole book: no chapters were produced")
    return {
        "passed": passed,
        "reason": "; ".join(failures) if failures else None,
        "failures": failures,
        "band": resolved_band.as_dict(),
        "short_chapter_max_words": SHORT_CHAPTER_MAX_WORDS,
        "chapters": chapter_results,
        "whole_book": whole_entry,
    }
