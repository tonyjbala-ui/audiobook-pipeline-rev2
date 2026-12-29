"""Post-TTS Whisper QA checks for chapter titles, repeats, and loops.

Complements ``recipe/common/leak_gate.py``: where ``leak_gate`` checks for
leaked system prompts/instructions, this module verifies that each rendered
chapter actually opens with its expected title, does not repeat its title
back-to-back, and does not contain a TTS n-gram repetition loop.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

__all__ = [
    "ChapterIssue",
    "audit_chapter_transcript",
    "detect_repeated_opening_title",
    "detect_repetition_loop",
    "title_matches_opening",
]

_WORD_RE = re.compile(r"[a-z0-9]+")


@dataclass(frozen=True)
class ChapterIssue:
    chapter: int
    kind: str
    message: str


def _words(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").casefold())


def _strip_chapter_prefix(words: list[str]) -> list[str]:
    """Drop leading 'chapter <token>' words so titles compare cleanly."""
    if len(words) >= 2 and words[0] == "chapter":
        return words[2:]
    return words


def detect_repeated_opening_title(transcript: str, title: str, window_words: int = 32) -> bool:
    """True when the chapter title is spoken twice near the start of audio.

    Catches defects like: 'Chapter 4. The Evil Eye. The Evil Eye.'
    """
    t_words = _strip_chapter_prefix(_words(title))
    if len(t_words) < 2:
        return False
    head = _words(transcript)[: max(window_words, len(t_words) * 4)]
    span = len(t_words)
    hits = 0
    i = 0
    while i <= len(head) - span:
        candidate = head[i : i + span]
        ratio = difflib.SequenceMatcher(None, candidate, t_words).ratio()
        if candidate == t_words or ratio >= 0.9:
            hits += 1
            if hits >= 2:
                return True
            i += span
        else:
            i += 1
    return False


def title_matches_opening(
    transcript: str,
    title: str,
    *,
    window_words: int = 30,
    min_ratio: float = 0.65,
) -> bool:
    """True when the expected title appears (allowing minor ASR variance) in the opening."""
    t_words = _strip_chapter_prefix(_words(title))
    if not t_words:
        return True
    head = _words(transcript)[:window_words]
    if not head:
        return False
    span = len(t_words)
    if len(head) < span:
        return difflib.SequenceMatcher(None, head, t_words).ratio() >= min_ratio
    best = 0.0
    for i in range(len(head) - span + 1):
        ratio = difflib.SequenceMatcher(None, head[i : i + span], t_words).ratio()
        if ratio > best:
            best = ratio
            if best >= min_ratio:
                return True
    # Fallback: token overlap handles small insertions/deletions by Whisper.
    overlap = len(set(t_words) & set(head)) / len(set(t_words))
    return overlap >= min_ratio


def detect_repetition_loop(
    transcript: str,
    *,
    ngram_size: int = 5,
    min_consecutive_repeats: int = 3,
) -> str | None:
    """Return the looped phrase if the transcript repeats an n-gram consecutively."""
    words = _words(transcript)
    if ngram_size < 2 or len(words) < ngram_size * min_consecutive_repeats:
        return None
    i = 0
    while i <= len(words) - ngram_size:
        phrase = words[i : i + ngram_size]
        count = 1
        j = i + ngram_size
        while j + ngram_size <= len(words) and words[j : j + ngram_size] == phrase:
            count += 1
            j += ngram_size
        if count >= min_consecutive_repeats:
            return " ".join(phrase)
        i += 1
    return None


def audit_chapter_transcript(chapter: int, title: str, transcript: str) -> list[ChapterIssue]:
    """Run all opening/loop QA checks against one rendered chapter transcript."""
    issues: list[ChapterIssue] = []
    if not (transcript or "").strip():
        issues.append(ChapterIssue(chapter, "empty_transcript", f"Chapter {chapter} produced an empty transcript"))
        return issues

    if detect_repeated_opening_title(transcript, title):
        issues.append(
            ChapterIssue(
                chapter,
                "doubled_title",
                f"Chapter {chapter} speaks title {title!r} twice in the opening",
            )
        )
    if not title_matches_opening(transcript, title):
        issues.append(
            ChapterIssue(
                chapter,
                "title_mismatch",
                f"Chapter {chapter} opening audio does not match expected title {title!r}",
            )
        )
    loop = detect_repetition_loop(transcript)
    if loop:
        issues.append(
            ChapterIssue(
                chapter,
                "repetition_loop",
                f"Chapter {chapter} repeats phrase {loop!r} consecutively (possible TTS loop)",
            )
        )
    return issues
