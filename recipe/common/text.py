"""Engine-neutral text helpers — one definition, used by every recipe.

Moved from the CosyVoice recipe when the second engine arrived; the
CosyVoice run.py still carries its local copy pending the consolidation
issue (no logic fragmentation: the fix is to delete the per-copy, never
to edit it in place).
"""

from __future__ import annotations

import re
from typing import Any


# Common abbreviations whose trailing period does not end a sentence. This is
# a feasible guard, not a full NLP sentence segmenter: an abbreviation that
# genuinely ends a sentence (for example "He works for Acme Inc. Then he
# left.") is kept with the following text. The word-boundary split below still
# enforces the size limit, so a missed boundary can never produce an
# oversized TTS call.
_ABBREVIATIONS = frozenset({
    "mr", "mrs", "ms", "miss", "dr", "prof", "sr", "jr", "st", "mt",
    "rev", "gen", "col", "capt", "lt", "sgt", "gov", "sen", "rep",
    "pres", "hon", "vs", "etc", "eg", "ie", "cf", "fig", "figs",
    "ch", "vol", "pp", "p", "approx", "dept", "univ", "inc", "ltd", "co",
    "corp", "ave", "blvd", "rd", "ln", "ct", "apt", "supt", "messrs",
})
_TOKEN_BEFORE_PERIOD_RE = re.compile(r"([A-Za-z][A-Za-z.]*)$")


def _is_abbreviation_boundary(before_period: str) -> bool:
    """True when the period just seen follows an abbreviation or initial."""
    match = _TOKEN_BEFORE_PERIOD_RE.search(before_period)
    if not match:
        return False
    token = match.group(1)
    core = token.rstrip(".")
    if not core:
        return False
    # Dotted abbreviations and initials: U.S, e.g, i.e, Ph.D, a.m, John A.
    if "." in core and core.replace(".", "").isalpha():
        return True
    if len(core) == 1 and core.isupper():
        return True
    return core.casefold() in _ABBREVIATIONS


def _split_sentences(text: str, *, avoid_abbreviation_splits: bool) -> list[str]:
    text = text.strip()
    if not text:
        return []
    if not avoid_abbreviation_splits:
        return [s for s in re.split(r"(?<=[.!?])\s+", text) if s]
    parts: list[str] = []
    start = 0
    for match in re.finditer(r"([.!?])(\s+)", text):
        punctuation = match.group(1)
        if punctuation == "." and _is_abbreviation_boundary(text[: match.start()]):
            continue
        piece = text[start : match.start() + 1].strip()
        if piece:
            parts.append(piece)
        start = match.end()
    tail = text[start:].strip()
    if tail:
        parts.append(tail)
    return parts


def chunk_text(
    text: str,
    max_chars: int = 300,
    *,
    min_chunk_chars: int = 0,
    hard_max_chars: int | None = None,
    avoid_abbreviation_splits: bool = True,
) -> list[str]:
    """Split text into chunks at sentence boundaries, respecting max_chars.

    If a single sentence exceeds max_chars, split at word boundaries.
    Returns non-empty strings that concatenate (with spaces) to
    approximately the original text.

    ``avoid_abbreviation_splits`` keeps common abbreviations and initials
    ("Mr.", "Dr.", "John A.") from forcing a sentence boundary.

    ``min_chunk_chars`` enables fragment merging: a short fragment (shorter
    than this threshold) is merged into the previous chunk when the result
    fits within the merge ceiling ``min(hard_max_chars, max_chars +
    min_chunk_chars)``. ``max_chars`` is a soft packing target once merging
    is enabled; ``hard_max_chars`` is the absolute endpoint ceiling. A short
    leading fragment is merged into the following chunk under the same
    ceiling. If a configured hard ceiling leaves no room for a merge, the
    fragment stays separate rather than exceeding it.
    """
    max_chars = max(1, int(max_chars))
    min_chunk_chars = max(0, int(min_chunk_chars))
    if hard_max_chars is None:
        hard_max_chars = max_chars + min_chunk_chars
    hard_max_chars = max(max_chars, int(hard_max_chars))
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars:
        return [text]

    sentences = _split_sentences(
        text, avoid_abbreviation_splits=avoid_abbreviation_splits
    )
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        if not current:
            current = sentence
        elif len(current) + 1 + len(sentence) <= max_chars:
            current += " " + sentence
        else:
            chunks.append(current)
            current = sentence
    if current:
        chunks.append(current)

    final: list[str] = []
    for chunk in chunks:
        if len(chunk) <= max_chars:
            final.append(chunk)
            continue
        words = chunk.split()
        buf = ""
        for word in words:
            if not buf:
                buf = word
            elif len(buf) + 1 + len(word) <= max_chars:
                buf += " " + word
            else:
                final.append(buf)
                buf = word
        if buf:
            final.append(buf)

    return merge_short_fragments(
        final,
        max_chars=max_chars,
        min_chunk_chars=min_chunk_chars,
        hard_max_chars=hard_max_chars,
    )


def merge_short_fragments(
    chunks: list[str],
    max_chars: int = 300,
    *,
    min_chunk_chars: int = 0,
    hard_max_chars: int | None = None,
) -> list[str]:
    """Merge short fragments into a neighbour chunk within the size ceiling.

    ``min_chunk_chars == 0`` returns the chunks unchanged. Non-trailing short
    fragments merge into the previous chunk when they fit ``min(hard_max_chars,
    max_chars + min_chunk_chars)``; otherwise they attach to the next chunk.
    A trailing fragment may use the full ``hard_max_chars`` ceiling so a short
    tail is only left standalone when it would exceed the hard endpoint limit.
    """
    max_chars = max(1, int(max_chars))
    min_chunk_chars = max(0, int(min_chunk_chars))
    if hard_max_chars is None:
        hard_max_chars = max_chars + min_chunk_chars
    hard_max_chars = max(max_chars, int(hard_max_chars))
    final = [chunk for chunk in chunks if str(chunk).strip()]
    if min_chunk_chars <= 0 or len(final) <= 1:
        return final
    merge_ceiling = min(hard_max_chars, max_chars + min_chunk_chars)
    merged: list[str] = []
    for chunk in final:
        if (
            merged
            and len(chunk) < min_chunk_chars
            and len(merged[-1]) + 1 + len(chunk) <= merge_ceiling
        ):
            merged[-1] = merged[-1] + " " + chunk
        else:
            merged.append(chunk)
    # Leading and middle short fragments can attach to the following chunk.
    result: list[str] = []
    for index, chunk in enumerate(merged):
        if (
            len(chunk) < min_chunk_chars
            and index + 1 < len(merged)
            and len(chunk) + 1 + len(merged[index + 1]) <= merge_ceiling
        ):
            merged[index + 1] = chunk + " " + merged[index + 1]
        else:
            result.append(chunk)
    if (
        len(result) > 1
        and len(result[-1]) < min_chunk_chars
        and len(result[-2]) + 1 + len(result[-1]) <= hard_max_chars
    ):
        result[-2] = result[-2] + " " + result[-1]
        result.pop()
    return result


def split_sentences(text: str, *, avoid_abbreviation_splits: bool = True) -> list[str]:
    """Sentence fragments of a chunk, using chunk_text's own rule."""
    return _split_sentences(
        text, avoid_abbreviation_splits=avoid_abbreviation_splits
    )


def normalize_for_comparison(text: str) -> str:
    """Word cores only: lowercase, strip punctuation, keep intra-word
    apostrophes — hint-added punctuation must not break the word check."""
    words = re.findall(r"[a-z0-9]+(?:'[a-z0-9]+)*", text.lower())
    return " ".join(words)


def validate_annotation(source_text: str, annotated_text: str) -> bool:
    """Check that annotated text still contains all source words in order."""
    src_words = normalize_for_comparison(source_text).split()
    ann_words = normalize_for_comparison(annotated_text).split()
    if not src_words:
        return True
    it = iter(ann_words)
    return all(word in it for word in src_words)


def first_annotation_mismatch(source_text: str, annotated_text: str) -> str | None:
    """First source word the annotation does not preserve (for logging)."""
    src_words = normalize_for_comparison(source_text).split()
    ann_words = normalize_for_comparison(annotated_text).split()
    it = iter(ann_words)
    for word in src_words:
        if word not in it:
            return word
    return None


# Maintained in sync with package_contract.contract.NON_NARRATED_SECTIONS and
# worker/prep/page_types.NON_SPOKEN_SECTIONS (issue #257).
_NON_NARRATED_SECTIONS = frozenset({
    "frontmatter",
    "frontmatter-title",
    "frontmatter-copyright",
    "frontmatter-toc",
    "backmatter-index",
    "backmatter-bibliography",
    "backmatter-glossary",
    "backmatter-acknowledgments",
    "backmatter-about-author",
    "backmatter-colophon",
    "backmatter-publisher-ad",
})


def is_non_narrated_frontmatter(chapter: dict[str, Any]) -> bool:
    """Return True if a script chapter is non-narrated frontmatter/backmatter.

    Prep excludes non-spoken pages from script.json, but older scripts and
    defensive handling may still carry leading non-spoken pages as chapter 0
    (section="frontmatter" / frontmatter-toc etc.) to satisfy the package
    contract; Convert skips those so they are not narrated aloud. Spoken
    frontmatter sections (frontmatter-dedication, frontmatter-epigraph) are
    narrated normally.
    """
    if chapter.get("frontmatter") is True:
        return True
    section = str(chapter.get("section") or "").strip().lower()
    return section in _NON_NARRATED_SECTIONS


def filter_narrated_chapters(
    chapters: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Partition script chapters into (narrated, skipped) frontmatter lists."""
    narrated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for chapter in chapters:
        if is_non_narrated_frontmatter(chapter):
            skipped.append(chapter)
        else:
            narrated.append(chapter)
    return narrated, skipped

