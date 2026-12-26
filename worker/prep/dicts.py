"""Word lists for the supported source languages. One measure, used for language choice and for
the page quality check: the share of a text's words found in a language's dictionary.
The lists are the Debian packages wamerican-large, wbritish-large, wngerman, wspanish and
wfrench, installed by deploy/worker-prep.Dockerfile — the same lists the stage 1
measurements used. Admission and language detection read these lists; there is no second
word list in the repo, and nothing is downloaded at runtime."""
import os
import re
import unicodedata
from functools import lru_cache

from worker.prep.ocr import normalize_tesseract_language

LANGUAGES = ("eng", "deu", "spa", "fra", "eng-gb")
FILES = {
    "eng": "american-english-large",
    "deu": "ngerman",
    "spa": "spanish",
    "fra": "french",
    "eng-gb": "british-english-large",
}
PACKAGES = {
    "eng": "wamerican-large",
    "deu": "wngerman",
    "spa": "wspanish",
    "fra": "wfrench",
    "eng-gb": "wbritish-large",
}
TESSERACT_PACKS = {
    "eng": "tesseract-ocr-eng",
    "deu": "tesseract-ocr-deu",
    "spa": "tesseract-ocr-spa",
    "fra": "tesseract-ocr-fra",
    "eng-gb": "tesseract-ocr-eng",
}
WORD_RE = re.compile(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)?")
# Inventory tokens admit digits ("L736", "1x", "1919"). WORD_RE and counted stay
# letter-only so the page-quality share measure does not change.
SITE_TOKEN_RE = re.compile(r"(?:\d{1,3}(?:,\d{3})+|[^\W_]+)(?:['\u2019][^\W_]+)?", re.UNICODE)

# One table of deterministic character signals and short stopword/affix tuples per
# secondary language. These are candidate signals, not a word list: a language is admitted
# only when its own Debian list confirms a distinct vocabulary token. A "-" prefix on a
# marker is a suffix check; other markers match the whole token stem.
LANGUAGE_SIGNALS = {
    "fra": {"chars": ("é", "è", "à", "ç", "œ", "ù"), "markers": ("le", "la", "les", "des", "une", "est", "pas", "que", "pour", "-ment")},
    # "ss" is the ß transliteration seen in the baseline ("zimmerstrasse", "diisseldorf").
    "deu": {"chars": ("ü", "ß", "ä", "ö", "ss"), "markers": ("der", "die", "das", "und", "ist", "nicht", "mit", "von", "sich", "-ung")},
    "spa": {"chars": ("ñ", "¿", "¡"), "markers": ("el", "los", "las", "del", "una", "por", "con", "que", "-ción")},
    "eng-gb": {"chars": (), "markers": ("-isation", "-ise", "-our", "-yse")},
}


def dict_dir():
    return os.environ.get("AUDIOBOOK_DICT_DIR") or os.environ.get("STAGE1_DICT_DIR") or "/usr/share/dict"


@lru_cache(None)
def _words(path):
    # A list with no read permission bits is unreadable even when the process
    # runs as root (the prep test container does): fail closed so callers turn
    # this into DictionaryUnavailableError instead of silently reading it.
    if not (os.stat(path).st_mode & 0o444):
        raise PermissionError(13, "Permission denied", path)
    with open(path, encoding="utf-8", errors="replace") as f:
        return frozenset(unicodedata.normalize("NFC", w.strip()).lower() for w in f if w.strip())


# ISO 639-1 / BCP-47 tags that job metadata may carry for the supported languages,
# derived from the single mapping table in ocr.py (#318). British English has no
# alias here: 'en-GB' must keep resolving to 'eng' for existing callers (#318),
# and its list is selected by the literal 'eng-gb' code or by affix detection.
_ALIASES = {code: normalize_tesseract_language(code) for code in ("en", "de", "es", "fr")}


def normalize_language(lang):
    """Map 'en', 'en-US', 'EN' to 'eng' (and de/es/fr likewise); other codes unchanged."""
    code = str(lang or "").strip().lower().replace("_", "-")
    if code in FILES:
        return code
    if code in _ALIASES:
        return _ALIASES[code]
    return _ALIASES.get(code.split("-", 1)[0], lang)


def words(lang):
    lang = normalize_language(lang)
    if lang not in FILES:
        raise ValueError("unsupported language %r (supported: %s)" % (lang, ", ".join(LANGUAGES)))
    path = os.path.join(dict_dir(), FILES[lang])
    if not os.path.exists(path):
        raise FileNotFoundError("word list for %s not found at %s (install %s, or set AUDIOBOOK_DICT_DIR)"
                                % (lang, path, PACKAGES[lang]))
    return _words(path)


def tokens(text):
    return [t.lower().replace("\u2019", "'") for t in WORD_RE.findall(unicodedata.normalize("NFC", text))]


def counted(text):
    """The tokens the share is taken over: words of two letters or more."""
    return [t for t in tokens(text) if len(t) > 1]


def share(text, lang):
    """Fraction of the text's words (two letters or more) found in the language's dictionary. 0.0 for no words.
    A word with an apostrophe also counts when the part before it is a word ("author's")."""
    toks = counted(text)
    if not toks:
        return 0.0
    d = words(lang)
    return sum(t in d or t.split("'")[0] in d for t in toks) / len(toks)


def shares(text):
    return {lang: share(text, lang) for lang in LANGUAGES}


def _normalize_token(token):
    text = unicodedata.normalize("NFC", str(token)).lower().replace("\u2019", "'")
    return re.sub(r"(?<=\d),(?=\d)", "", text)


def _in_dictionary(token, dictionary):
    return token in dictionary or token.split("'")[0] in dictionary


def _fail_closed(language, exc):
    """A missing or unreadable list is a named failure, never a silent 'no' (#227/#228)."""
    from worker.prep.ocr_cleanup import _dictionary_error

    _dictionary_error("dictionary admission", language, exc)


def declared_languages(metadata: dict, default: str = "eng") -> list[str]:
    """Supported languages for a book: operator-declared codes, normalized default first."""
    raw = metadata.get("languages") or metadata.get("declared_languages") or []
    if isinstance(raw, str):
        raw = raw.split(",")
    # The default may itself be a '+'-joined Tesseract spec ('en+fr').
    codes = [normalize_language(part) for part in normalize_tesseract_language(default).split("+")]
    codes += [normalize_language(item) for item in raw]
    result = []
    for code in codes:
        if code in FILES and code not in result:
            result.append(code)
    return result


def known_in_any(word: str, languages: list[str]) -> bool:
    """True when the token (or the part before an apostrophe) is in any declared list."""
    token = _normalize_token(word)
    dictionaries = []
    for lang in languages:
        try:
            dictionaries.append(words(lang))
        except (OSError, ValueError) as exc:
            _fail_closed(lang, exc)
    return any(_in_dictionary(token, dictionary) for dictionary in dictionaries)


def site_tokens(text: str) -> list[tuple[str, int]]:
    """Digit-aware (lowercased token, character offset) stream for the declared inventory.

    Offsets are into the NFC-normalized text. Words of two characters or more are kept,
    including digit-letter mixtures and pure digit tokens. The page-quality share measure
    uses counted() and stays letter-only.
    """
    normalized = unicodedata.normalize("NFC", text)
    return [
        (_normalize_token(match.group(0)), match.start())
        for match in SITE_TOKEN_RE.finditer(normalized)
        if len(match.group(0)) >= 2
    ]


def word_confidences(ocr_result: dict) -> dict[str, float]:
    """Lowest OCR confidence seen per normalized token; {} when there is no word_conf.

    Accepts the OCR result dict or the bare list of word_conf entries, so the
    inventory and site-cleanup wirings can pass what they already hold.
    """
    if isinstance(ocr_result, dict):
        entries = ocr_result.get("word_conf") or []
    else:
        entries = ocr_result or []
    result = {}
    for entry in entries:
        conf = float(entry["conf"])
        for token, _offset in site_tokens(str(entry["word"])):
            if token not in result or conf < result[token]:
                result[token] = conf
    return result


def _has_signals(stem: str, spec: dict) -> bool:
    if any(char in stem for char in spec["chars"]):
        return True
    for marker in spec["markers"]:
        if marker.startswith("-"):
            if stem.endswith(marker[1:]):
                return True
        elif stem == marker:
            return True
    return False


def language_signals(vocabulary: list[str]) -> dict[str, list[str]]:
    """Pure: candidate language codes -> the distinct vocabulary words that carry their signals.

    Cost scales with vocabulary richness, not book length: signals run once per distinct
    declared token. No list is opened here.
    """
    distinct = list(dict.fromkeys(_normalize_token(word) for word in vocabulary if word))
    signals: dict[str, list[str]] = {}
    for word in distinct:
        stem = word.split("'")[0]
        for lang, spec in LANGUAGE_SIGNALS.items():
            if _has_signals(stem, spec):
                signals.setdefault(lang, []).append(word)
    return signals


def detect_languages(vocabulary: list[str], default: str = "eng", metadata: dict | None = None) -> list[str]:
    """Languages admitted for a book, normalized default first.

    Operator declarations win. Candidate secondary languages come from character/affix
    signals over the distinct vocabulary; only a language with a signal has its word list
    opened, and it is admitted only when its own list confirms a vocabulary token absent
    from the primary list (#338, #336). Fail closed on a missing or unreadable list.
    """
    result = declared_languages(metadata or {}, default=default)
    signals = language_signals(vocabulary)
    if not signals:
        return result
    primary = result[0] if result else "eng"
    if not result:
        result.append(primary)
    distinct = list(dict.fromkeys(_normalize_token(word) for word in vocabulary if word))
    primary_words = None
    for lang in signals:
        if lang in result:
            continue
        try:
            language_words = words(lang)
            if primary_words is None:
                primary_words = words(primary)
        except (OSError, ValueError) as exc:
            _fail_closed(lang, exc)
        if any(
            _in_dictionary(token, language_words) and not _in_dictionary(token, primary_words)
            for token in distinct
        ):
            result.append(lang)
    return result
