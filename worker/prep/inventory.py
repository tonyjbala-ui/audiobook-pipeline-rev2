"""Full declared inventory of the shipped prep text (#336).

A site is a distinct (page, word) the pipeline did not recognize in any of the
book's declared languages. Declaration, never repair: this is the feeder for
raster adjudication (#335) and the publication gate (#340), and the package
artifact that replaces the 20-word sample in fidelity-report.json.

The digit-aware tokenizer, cross-language dictionary check and per-word OCR
confidence lookup belong to `worker.prep.dicts`; the deterministic damage
shapes belong to `worker.prep.ocr_cleanup`. Both are reached through small
adapters so this module stays importable on hosts without the word lists.
"""

from __future__ import annotations

import re

# Digit-aware: [^\W_] is a Unicode word character minus the underscore, so
# '1919', 'IQI4' and 'XX1' are tokens as well as 'almost'. dicts.WORD_RE is
# letters-only and cannot see them (#75/#336).
_SITE_TOKEN_RE = re.compile(r"(?:\d{1,3}(?:,\d{3})+|[^\W_]+)(?:['\u2019][^\W_]+)?", re.UNICODE)


def _fallback_site_tokens(text):
    return [(m.group(0), m.start()) for m in _SITE_TOKEN_RE.finditer(text)]


def _tokens_with_positions(text):
    """Normalize dicts.site_tokens(text) into (token, char offset) pairs.

    The word-list module owns tokenization; this adapter only copes with the
    shapes it may return (strings, pairs, dicts, match objects).
    """
    from worker.prep import dicts

    tokenizer = getattr(dicts, "site_tokens", None)
    if tokenizer is None:
        return _fallback_site_tokens(text)
    try:
        raw = list(tokenizer(text))
    except (OSError, ValueError, TypeError):
        return _fallback_site_tokens(text)

    out = []
    cursor = 0
    lowered = text.lower()
    for item in raw:
        token = None
        pos = None
        if isinstance(item, str):
            token = item
            pos = lowered.find(item.lower(), cursor)
            if pos < 0:
                pos = lowered.find(item.lower())
            if pos >= 0:
                cursor = pos + len(item)
        elif isinstance(item, dict):
            token = item.get("token") or item.get("word") or item.get("text")
            pos = item.get("position")
            if pos is None:
                pos = item.get("start")
            if pos is None:
                pos = item.get("offset")
        elif isinstance(item, (tuple, list)) and len(item) >= 2:
            token, pos = item[0], item[1]
        elif hasattr(item, "group") and hasattr(item, "start"):
            token, pos = item.group(0), item.start()
        if token is None:
            continue
        if pos is None:
            pos = lowered.find(str(token).lower(), cursor)
            if pos >= 0:
                cursor = pos + len(str(token))
        try:
            out.append((str(token), int(pos)))
        except (TypeError, ValueError):
            out.append((str(token), -1))
    return out


def _is_known(token, languages):
    """True when any declared language list contains the token (#336).

    Protects author intent: British spellings, French/German quotes and proper
    nouns that live in one of the declared word lists are not damage sites.
    """
    from worker.prep import dicts

    check = getattr(dicts, "known_in_any", None)
    if check is not None:
        try:
            return bool(check(token, languages))
        except TypeError:
            try:
                return bool(check(languages, token))
            except (TypeError, OSError, ValueError):
                pass
        except (OSError, ValueError):
            return False
    for lang in languages:
        try:
            words = dicts.words(lang)
        except (OSError, ValueError):
            continue
        if token in words or token.split("'")[0] in words:
            return True
    return False


def _confidence_map(words):
    """Normalize dicts.word_confidences(word_conf[page]) to {token: float}."""
    from worker.prep import dicts

    fn = getattr(dicts, "word_confidences", None)
    result = None
    if fn is not None:
        try:
            result = fn(words)
        except (TypeError, AttributeError, ValueError):
            result = None
    normalized = _as_confidence_map(result)
    if normalized is not None:
        return normalized
    return _confidence_map_from_words(words)


def _as_confidence_map(result):
    if result is None:
        return None
    out = {}
    if isinstance(result, dict):
        for token, conf in result.items():
            if isinstance(token, str):
                out[token.lower()] = conf
        return out or None
    if isinstance(result, (list, tuple)):
        for item in result:
            if isinstance(item, (list, tuple)) and len(item) >= 2 and isinstance(item[0], str):
                out[item[0].lower()] = item[1]
            elif isinstance(item, dict):
                token = item.get("text") or item.get("word") or item.get("token")
                conf = item.get("confidence")
                if conf is None:
                    conf = item.get("conf")
                if isinstance(token, str) and conf is not None:
                    out[token.lower()] = conf
        return out or None
    return None


def _confidence_map_from_words(words):
    out = {}
    for item in words or []:
        if not isinstance(item, dict):
            continue
        token = item.get("text") or item.get("word") or item.get("token")
        conf = item.get("confidence")
        if conf is None:
            conf = item.get("conf")
        if isinstance(token, str) and conf is not None:
            out.setdefault(token.lower(), conf)
    return out


def _confidence_for(token, conf_map):
    value = (conf_map or {}).get(token.lower())
    if value is None:
        value = (conf_map or {}).get(token)
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _class_for(token, text):
    """Damage class from the deterministic shapes in ocr_cleanup.py.

    `_repair_class([token], [], ...)` is the canonical classifier: it uses
    `_DIGIT_LETTER_TOKEN_RE`, `_token_is_ocr_corrupt` and
    `_is_adjacent_transposition`. `_MID_LINE_LOWER_RESTART_RE` adds the
    clipped-line shape. Anything else is genuinely unknown, which is the class
    the raster adjudication pass is for.
    """
    try:
        from worker.prep import ocr_cleanup as oc
    except ImportError:
        return "unknown"
    try:
        cls = oc._repair_class([token], [], None, (0, 1), False)
        if cls:
            return cls
        core = oc._core_token(token).lower()
        for line in (text or "").split("\n"):
            index = oc._clipped_word_index(line)
            if index is None:
                continue
            line_words = line.split()
            if index < len(line_words) and oc._core_token(line_words[index]).lower() == core:
                return "clipped_line"
    except (AttributeError, TypeError):
        return "unknown"
    return "unknown"


def declared_inventory(pages: list[dict], languages: list[str], word_conf: dict[int, list[dict]] | None = None) -> dict:
    """Every distinct non-dictionary (page, word) site in the shipped text.

    `pages` carry `page` (1-based) and `text`; `languages` are the book's
    declared language codes; `word_conf[page]` is the recognizing engine's
    per-word entries when the source exposes them.
    """
    langs = [str(lang) for lang in (languages or [])]
    word_conf = word_conf or {}
    grouped = {}
    for page in pages or []:
        pno = int(page["page"])
        text = str(page.get("text") or "")
        conf_map = _confidence_map(word_conf.get(pno) or [])
        for token, pos in _tokens_with_positions(text):
            word = token.lower()
            if not word or _is_known(word, langs):
                continue
            key = (pno, word)
            if key not in grouped:
                grouped[key] = {
                    "page": pno,
                    "word": word,
                    "count": 0,
                    "positions": [],
                    "class": _class_for(word, text),
                    "confidence": _confidence_for(word, conf_map),
                    "status": "declared",
                }
            grouped[key]["positions"].append(int(pos))
    sites = []
    for site in grouped.values():
        site["positions"] = sorted(p for p in set(site["positions"]) if p >= 0)
        site["count"] = len(site["positions"])
        sites.append(site)
    sites.sort(key=lambda s: (s["page"], s["word"]))
    return {"version": "0.1", "languages": langs, "sites": sites}


def inventory_sites(inventory: dict) -> list[dict]:
    """The sites list of a declared inventory document."""
    return list((inventory or {}).get("sites") or [])
