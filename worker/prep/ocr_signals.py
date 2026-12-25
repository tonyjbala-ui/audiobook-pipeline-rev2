"""Deterministic OCR corruption signals shared by prep stages.

One definition of what a visually/typographically corrupted OCR token looks
like and of the cheap dictionary-shape checks used to identify alphabetic OCR
damage (near-dictionary tokens, vowel-less OCR collisions, joined words)
without a language model.
"""

from __future__ import annotations

import re
import string

# Tokens with OCR symbol corruption inside/touching letters (e.g. "$ho", "tha{",
# "Universil]"), digit/letter collisions (e.g. "responsibili4t", "t4t", "wu1"),
# or mid-word case switches (e.g. "CoPYRICHT", "ertetLsion").
OCR_SYMBOL_CORRUPTION_RE = re.compile(r"[A-Za-z][\[\]{}\\|$~^`_]|[\[\]{}\\|$~^`_][A-Za-z]")
OCR_DIGIT_LETTER_RE = re.compile(r"(?=\w*\d)(?=\w*[A-Za-z])\w+")
OCR_MID_CASE_RE = re.compile(r"[a-z][A-Z][a-z]|[A-Z]{2,}[a-z][A-Z]")

_SENTENCE_PUNCT = ".,;:!?\"'()"
_ALPHABET = "abcdefghijklmnopqrstuvwxyz"


def core_token(word: str) -> str:
    """A token stripped of surrounding punctuation, for signature tests."""
    return word.strip(string.punctuation)


def token_corruption_kind(word: str) -> str | None:
    """Return the deterministic corruption kind of a token, or None."""
    raw = (word or "").strip()
    if not raw:
        return None
    if OCR_SYMBOL_CORRUPTION_RE.search(raw):
        return "symbol"
    core = raw.strip(_SENTENCE_PUNCT)
    if OCR_DIGIT_LETTER_RE.fullmatch(core):
        return "digit_letter"
    if OCR_MID_CASE_RE.search(core):
        return "mid_case"
    return None


def is_corrupt_token(word: str) -> bool:
    return token_corruption_kind(word) is not None


def junk_token_ratio(text: str) -> float:
    """Fraction of whitespace tokens showing clear OCR character corruption."""
    tokens = text.split()
    if not tokens:
        return 0.0
    junk = sum(1 for tok in tokens if is_corrupt_token(tok))
    return junk / len(tokens)


def _plain_word(token: str) -> str:
    return token.strip(_SENTENCE_PUNCT).lower().replace("\u2019", "'")


def is_dictionary_word(token: str, dictionary) -> bool:
    word = _plain_word(token)
    if not word:
        return True
    return word in dictionary or word.split("'")[0] in dictionary


def _within_one_edit(word: str, dictionary) -> bool:
    """True if a single edit (sub/del/ins/transpose) yields a dictionary word."""
    if len(word) < 3 or len(word) > 24 or not word.isalpha():
        return False
    # transpositions and deletions first (the commonest scanner confusions)
    for i in range(len(word) - 1):
        swapped = word[:i] + word[i + 1] + word[i] + word[i + 2:]
        if swapped in dictionary:
            return True
    for i in range(len(word)):
        if word[:i] + word[i + 1:] in dictionary:
            return True
    for i, ch in enumerate(word):
        for repl in _ALPHABET:
            if repl != ch and word[:i] + repl + word[i + 1:] in dictionary:
                return True
    for i in range(len(word) + 1):
        for repl in _ALPHABET:
            if word[:i] + repl + word[i:] in dictionary:
                return True
    return False


def decomposes_to_dictionary_words(token: str, dictionary) -> bool:
    """True if a token of 5+ letters splits into 2+ dictionary words."""
    word = _plain_word(token)
    if len(word) < 5 or not word.isalpha():
        return False
    memo: dict[int, bool] = {}

    def split(start: int) -> bool:
        if start == len(word):
            return True
        if start in memo:
            return memo[start]
        for end in range(start + 2, len(word) + 1):
            if word[start:end] in dictionary and split(end):
                memo[start] = True
                return True
        memo[start] = False
        return False

    return split(0)


def looks_like_alphabetic_ocr_damage(token: str, dictionary) -> bool:
    """Cheap deterministic screen for a non-dictionary token that looks damaged.

    Catches vowel-less letter collisions ("thcy"), near-dictionary tokens one
    edit away from a real word ("almos", "teh"), and joined dictionary words
    ("didso"). Used only to decide that a scanned page needs attention; it
    never rewrites text.
    """
    word = _plain_word(token)
    if len(word) < 3 or not word.isalpha():
        return False
    if word in dictionary:
        return False
    if not word.isupper() and not any(v in word for v in "aeiou"):
        return True
    if _within_one_edit(word, dictionary):
        return True
    if decomposes_to_dictionary_words(word, dictionary):
        return True
    return False
