"""Word lists for the three supported source languages. One measure, used for language choice and for
the page quality check: the share of a text's words found in a language's dictionary.
The lists are the Debian packages wamerican-large, wngerman and wspanish, installed by
deploy/worker-prep.Dockerfile:7-9 — the same lists the stage 1
measurements used."""
import os
import re
import unicodedata
from functools import lru_cache

from worker.prep.ocr import normalize_tesseract_language

LANGUAGES = ("eng", "deu", "spa")
FILES = {"eng": "american-english-large", "deu": "ngerman", "spa": "spanish"}
TESSERACT_PACKS = {"eng": "tesseract-ocr-eng", "deu": "tesseract-ocr-deu", "spa": "tesseract-ocr-spa"}
WORD_RE = re.compile(r"[^\W\d_]+(?:['\u2019][^\W\d_]+)?")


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
# derived from the single mapping table in ocr.py (#318).
_ALIASES = {code: normalize_tesseract_language(code) for code in ("en", "de", "es")}


def normalize_language(lang):
    """Map 'en', 'en-US', 'EN' to 'eng' (and de/es likewise); other codes unchanged."""
    code = str(lang or "").strip().lower().replace("_", "-")
    base = code.split("-", 1)[0]
    if code in FILES:
        return code
    return _ALIASES.get(base, lang)


def words(lang):
    lang = normalize_language(lang)
    if lang not in FILES:
        raise ValueError("unsupported language %r (supported: %s)" % (lang, ", ".join(LANGUAGES)))
    path = os.path.join(dict_dir(), FILES[lang])
    if not os.path.exists(path):
        raise FileNotFoundError("word list for %s not found at %s (install %s, or set AUDIOBOOK_DICT_DIR)"
                                % (lang, path, {"eng": "wamerican-large", "deu": "wngerman", "spa": "wspanish"}[lang]))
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
