"""Book-wide pronunciation lexicon (W3C PLS 1.0 XML and JSON) helpers.

Provides deterministic, whole-book alias/pronunciation substitution so proper
nouns, Irish/foreign terms, and archaic words (e.g. "Sidhe", "Inishark",
"Puca", "rath") are sent to TTS consistently across every chapter.
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass
from xml.etree import ElementTree as ET

__all__ = [
    "Lexeme",
    "apply_aliases",
    "load_lexicon",
    "parse_json_lexicon",
    "parse_pls_xml",
]

_PLS_NS = "{http://www.w3.org/2005/01/pronunciation-lexicon}"


@dataclass(frozen=True)
class Lexeme:
    grapheme: str
    alias: str | None = None
    phoneme: str | None = None
    case_sensitive: bool = False


def _tag_local(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def parse_pls_xml(xml_text: str) -> list[Lexeme]:
    """Parse a W3C Pronunciation Lexicon Specification (PLS 1.0) XML string."""
    root = ET.fromstring(xml_text)
    out: list[Lexeme] = []
    for el in root.iter():
        if _tag_local(el.tag) != "lexeme":
            continue
        graphemes: list[str] = []
        alias: str | None = None
        phoneme: str | None = None
        for child in el:
            name = _tag_local(child.tag)
            txt = (child.text or "").strip()
            if not txt:
                continue
            if name == "grapheme":
                graphemes.append(txt)
            elif name == "alias" and alias is None:
                alias = txt
            elif name == "phoneme" and phoneme is None:
                phoneme = txt
        for g in graphemes:
            if alias is not None or phoneme is not None:
                out.append(Lexeme(grapheme=g, alias=alias, phoneme=phoneme))
    return out


def parse_json_lexicon(data: dict | list) -> list[Lexeme]:
    """Parse a simple JSON glossary mapping.

    Accepts either:
      - ``{"Sidhe": "Shee", "Inishark": "Inish-ark"}``
      - ``[{"grapheme": "Sidhe", "alias": "Shee", "phoneme": "..."}]``
    """
    out: list[Lexeme] = []
    if isinstance(data, dict):
        for g, val in data.items():
            g_clean = str(g).strip()
            if not g_clean:
                continue
            if isinstance(val, str):
                out.append(Lexeme(grapheme=g_clean, alias=val.strip()))
            elif isinstance(val, dict):
                out.append(
                    Lexeme(
                        grapheme=g_clean,
                        alias=str(val["alias"]).strip() if val.get("alias") else None,
                        phoneme=str(val["phoneme"]).strip() if val.get("phoneme") else None,
                        case_sensitive=bool(val.get("case_sensitive", False)),
                    )
                )
    elif isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                continue
            g_clean = str(item.get("grapheme") or "").strip()
            if not g_clean:
                continue
            alias = str(item["alias"]).strip() if item.get("alias") else None
            phoneme = str(item["phoneme"]).strip() if item.get("phoneme") else None
            if alias is not None or phoneme is not None:
                out.append(
                    Lexeme(
                        grapheme=g_clean,
                        alias=alias,
                        phoneme=phoneme,
                        case_sensitive=bool(item.get("case_sensitive", False)),
                    )
                )
    return out


def load_lexicon(path: str | pathlib.Path) -> list[Lexeme]:
    """Load a lexicon from a ``.pls``/``.xml`` or ``.json`` file."""
    p = pathlib.Path(path)
    raw = p.read_text(encoding="utf-8")
    if p.suffix.lower() in {".pls", ".xml"}:
        return parse_pls_xml(raw)
    if p.suffix.lower() == ".json":
        return parse_json_lexicon(json.loads(raw))
    raise ValueError(f"Unsupported lexicon format: {p.suffix!r} (expected .pls, .xml, or .json)")


def apply_aliases(text: str, lexemes: list[Lexeme]) -> str:
    """Replace graphemes with their spoken aliases using whole-word boundaries.

    Matches longest graphemes first in a single regex pass so earlier
    replacements never get re-matched by later rules.
    """
    alias_entries = [lx for lx in lexemes if lx.grapheme and lx.alias]
    if not text or not alias_entries:
        return text

    # Longest-first avoids partial shadowing (e.g. "Fairy Rath" before "Rath").
    ordered = sorted(alias_entries, key=lambda lx: len(lx.grapheme), reverse=True)
    exact_map: dict[str, str] = {}
    lower_map: dict[str, Lexeme] = {}
    parts: list[str] = []
    for lx in ordered:
        esc = re.escape(lx.grapheme)
        parts.append(rf"(?<!\w){esc}(?!\w)")
        if lx.case_sensitive:
            exact_map[lx.grapheme] = lx.alias  # type: ignore[assignment]
        else:
            lower_map[lx.grapheme.casefold()] = lx

    pattern = re.compile("|".join(parts), re.IGNORECASE)

    def _replace(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok in exact_map:
            return exact_map[tok]
        lx = lower_map.get(tok.casefold())
        if lx is None or lx.alias is None:
            return tok
        return lx.alias

    return pattern.sub(_replace, text)
