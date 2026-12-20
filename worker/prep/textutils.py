"""Small text helpers shared by the stages."""

import math
import re

# Letters plus apostrophes and hyphens count as word characters, so
# "It's a T-Shirt" is not mistaken for spaced-letter debris.
_WORD_CHAR = r"A-Za-z'\u2019\u2010-\u2013-"

# OCR spaced-letter debris: "To Be H E N W E a S K E D T H E" (issue #218).
# Three or more consecutive single letters separated by spaces are never a
# readable spoken label; keeping one ships garbage into the TOC and credits.
_SPACED_LETTERS_RE = re.compile(rf"(?<![{_WORD_CHAR}])(?:[A-Za-z]\s+){{2,}}[A-Za-z](?![{_WORD_CHAR}])")


def label_from_heading_line(line):
    """Normalized spoken label from a raw heading line, or None if unreadable."""
    if not line:
        return None
    label = re.sub(r"\s+", " ", line.strip()).rstrip(".:")
    if not label or _SPACED_LETTERS_RE.search(label):
        return None
    return label


def has_spaced_letters(text):
    """True when OCR split a word into single spaced letters."""
    return bool(_SPACED_LETTERS_RE.search(text or ""))


def title_case(text):
    small = {"a", "an", "and", "as", "at", "but", "by", "for", "in", "of", "on", "or", "the", "to"}
    words = text.lower().split()
    out = []
    for i, w in enumerate(words):
        out.append(w if (w in small and 0 < i < len(words) - 1) else w[:1].upper() + w[1:])
    return " ".join(out)

class SpacedLetterDictionaryError(RuntimeError):
    """The real word list needed to segment spaced-letter OCR runs is missing (#227)."""


# A run of 3+ single letters separated by whitespace: OCR tracked-out text.
# Apostrophes and hyphens are word characters here, so "it's a T-shirt" is
# never read as the spaced run "s a T".
_SPACED_RUN_RE = re.compile(
    rf"(?<![{_WORD_CHAR}])(?:[A-Za-z][ \t]+){{2,}}[A-Za-z](?![{_WORD_CHAR}])"
)


def _load_dictionaries():
    """The real dictionaries prep already uses: pyspellchecker's bundled English
    corpus (with its word frequencies) and the distro word list (dicts.py,
    wamerican-large). No word list is defined here. If neither real dictionary
    can be loaded the lookup fails loudly instead of falling back to an
    invented list (#227).
    """
    from worker.prep import dicts

    freq = None
    dist = None
    try:
        freq = _spellchecker().word_frequency.dictionary
    except (ImportError, OSError, AttributeError):
        freq = None
    try:
        dist = dicts.words("eng")
    except (OSError, ValueError):
        dist = None
    if not freq and not dist:
        raise SpacedLetterDictionaryError(
            "dictionary unavailable: spaced-letter segmentation needs pyspellchecker's "
            "English corpus or the distro word list (" + dicts.dict_dir() + "/american-english-large)"
        )
    return freq or {}, dist or frozenset()


def _spellchecker():
    global _SPELLCHECKER
    if _SPELLCHECKER is None:
        from spellchecker import SpellChecker

        _SPELLCHECKER = SpellChecker()
    return _SPELLCHECKER


_SPELLCHECKER = None

# A two-letter first piece rarer than this is treated as a mis-split when the
# run starts with a lone capital ('E HEN...' segmented as 'EH EN...').
_RARE_TWO_LETTER_COUNT = 50000
# Short (2-3 letter) chunks join only when the joined word is common.
_SHORT_WORD_MIN_COUNT = 1000


def _segment_letters(letters: str, vocab) -> list[str] | None:
    """Split a single-spaced letter stream into known words.

    Viterbi segmentation maximising the unigram probability of the pieces
    under pyspellchecker's real word frequencies; words known only from the
    distro list or the book's own vocabulary get a small fixed probability.
    Pieces are words of two or more letters, or 'a'/'i'. Returns None when
    the stream cannot be split completely into known pieces.
    """
    freq, dist = _load_dictionaries()
    total = float(sum(freq.values())) or 1.0

    def known(piece: str) -> bool:
        key = piece.lower()
        return key in vocab or key in freq or key in dist

    def logp(piece: str) -> float | None:
        key = piece.lower()
        if not freq:
            # Distro-list-only mode has no frequencies: prefer fewer, longer
            # pieces, with the book's own vocabulary ranked first.
            if key in vocab:
                base = 3.0 * len(key) - 0.5
            elif key in dist:
                base = 2.0 * len(key) - 1.5
            else:
                return None
            # Tie-break: favour longer pieces earlier in the run, so
            # 'this is a test' beats 'this i sa test'.
            return base
            return None
        if key in vocab:
            return math.log(1e-4)
        count = freq.get(key, 0)
        if count:
            return math.log(count / total)
        if key in dist:
            return math.log(0.5 / total)
        return None

    def core(s: str):
        n = len(s)
        neg = float("-inf")
        best = [neg] * (n + 1)
        back: list[int | None] = [None] * (n + 1)
        best[0] = 0.0
        for i in range(n):
            if best[i] == neg:
                continue
            for j in range(i + 1, min(n, i + 24) + 1):
                piece = s[i:j]
                if len(piece) == 1 and piece.lower() not in ("a", "i"):
                    continue
                lp = logp(piece)
                if lp is None:
                    continue
                if best[i] + lp > best[j]:
                    best[j] = best[i] + lp
                    back[j] = i
        if best[n] == neg:
            return None, neg
        parts = []
        k = n
        while k > 0:
            parts.append(s[back[k]:k])
            k = back[k]
        return parts[::-1], best[n]

    full, full_score = core(letters)
    if len(letters) > 2 and letters[0].isupper() and letters[0].lower() not in ("a", "i"):
        rest, rest_score = core(letters[1:])
        if rest is not None and (
            full is None
            or (
                len(full[0]) == 2
                and freq.get(full[0].lower(), 0) < _RARE_TWO_LETTER_COUNT
                and rest_score > full_score
            )
        ):
            return [letters[0]] + rest
    if full is not None and len(full) == 1 and not known(full[0]):
        return None
    return full


def _collapse_chunk(letters: list[str], vocab, delimited: bool = False) -> str:
    """Collapse one single-spaced chunk of letters, or return it unchanged."""
    if len(letters) < 2:
        return " ".join(letters)
    word = "".join(letters)
    freq, dist = _load_dictionaries()

    def known(piece: str) -> bool:
        key = piece.lower()
        return key in vocab or key in freq or key in dist

    if len(word) <= 3:
        # Short runs ('G A M', 'N A R') are scanner debris unless the joined
        # letters are a real word; left spaced, drop_scanner_debris removes them.
        frequent = (
            freq.get(word.lower(), 0) >= _SHORT_WORD_MIN_COUNT if freq
            else not word.isupper()   # no frequencies: all-caps short runs stay debris
        )
        if known(word) and frequent:
            return word
        return " ".join(letters)
    if known(word):
        return word
    parts = _segment_letters(word, vocab)
    if parts and len(parts) >= 2:
        upper = word.isupper()
        return " ".join(p.upper() if upper else p for p in parts)
    if len(word) == 4 and not known(word):
        return " ".join(letters)
    return " ".join(letters)


def collapse_spaced_letters(text, inline=None):
    """Collapse OCR tracked-out letters into words (issue #218).

    Handles both 'E H E N' and 'm e t h o d s'. Double-space (or wider) gaps
    are word boundaries. A single-spaced run is segmented only with the real
    dictionaries plus the book's own vocabulary (`inline`), and is left alone
    when it cannot be split completely. Raises SpacedLetterDictionaryError
    when no real dictionary is available (#227).
    """
    if not text:
        return text
    vocab = {w.lower() for w in (inline or ())}

    def repl(match):
        run = match.group(0)
        tokens = re.split(r"(\s+)", run)
        letters = tokens[0::2]
        seps = tokens[1::2]
        chunks = [[letters[0]]]
        for sep, letter in zip(seps, letters[1:]):
            if sep == " ":
                chunks[-1].append(letter)
            else:
                chunks.append([letter])
        if len(chunks) > 1 and all(len(chunk) == 1 for chunk in chunks):
            # Double-spaced single letters ('I  a  m  h  e  r  e') are one
            # tracked-out run, not separate words.
            chunks = [letters]
        delimited = len(chunks) > 1
        return " ".join(_collapse_chunk(chunk, vocab, delimited) for chunk in chunks)

    return _SPACED_RUN_RE.sub(repl, text)


def has_spaced_letter_debris(text, min_letters=4):
    """True when text still carries a spaced-letter OCR run (issue #218).

    The package gate rejects residual debris of at least `min_letters`
    space-separated single letters (default 4) in shipped XHTML text.
    """
    if not text or min_letters < 2:
        return False
    pattern = re.compile(
        rf"(?<![{_WORD_CHAR}])(?:[A-Za-z][ \t]+){{{min_letters - 1},}}[A-Za-z](?![{_WORD_CHAR}])"
    )
    return bool(pattern.search(text))
