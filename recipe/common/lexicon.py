"""Operator pronunciation lexicon for the annotation/performance layer (#352).

Per-book operator input lives in the book package as optional W3C PLS 1.0
(`lexicon.pls`) or JSON glossary (`lexicon.json`) files. Entries are validated
against the clean narrator script and compiled into the annotated script's
pronunciation component: metadata keyed by segment ID and clean-script word
span. The clean script and EPUB are never edited; readings are rendered only
when the recipe composes the TTS input (principle 3).

Engine uptake is declared per recipe in `engine/capabilities.yaml`
(`pronunciation:`): a declared phoneme path applies phonemes inline; alias
respelling is allowed only when an engine has no phoneme path and explicitly
declares alias respelling support. An entry the engine cannot honor is an
error, never a silent drop.

Parser structure adapted with credit from tonyjbala-ui's prototype in fork
commit 27125e75eada9c74cca03d18bca14716a29f9d78 (`recipe/common/lexicon.py`,
tonyjbala-ui/audiobook-pipeline-rev2). The prototype's `apply_aliases()`
text-substitution mechanism is deliberately NOT used: substitution there
rewrote the text sent to TTS outside the performance component, which would
violate principle 3.
"""

from __future__ import annotations

import json
import pathlib
import re
from dataclasses import dataclass
from typing import Any
from xml.etree import ElementTree as ET

import yaml

__all__ = [
    "LEXICON_FILENAMES",
    "Lexeme",
    "LexiconError",
    "LexiconIssue",
    "PronunciationEntry",
    "PronunciationUptake",
    "apply_pronunciation",
    "build_pronunciation_component",
    "discover_lexicon_files",
    "lexicon_summary",
    "load_book_lexicon",
    "load_lexicon",
    "load_pronunciation_component",
    "parse_json_lexicon",
    "parse_pls_xml",
    "render_occurrence_text",
    "selected_occurrences",
]

# Canonical optional filenames in the per-book package (/input).
LEXICON_FILENAMES = ("lexicon.pls", "lexicon.json")

_WORD_RE = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_GRAPHEME_RE = re.compile(
    r"^[^\W_]+(?:['’][^\W_]+)*(?:\s+[^\W_]+(?:['’][^\W_]+)*)*$",
    re.UNICODE,
)
_PHONEME_SPLIT_RE = re.compile(r"[\s.]+")
_SUPPORTED_RENDERERS = frozenset({"bracket_tokens", "angle_inline"})
_ALPHABET_ALIASES = {
    "cmu": "cmu",
    "cmu-arpabet": "cmu",
    "arpabet": "cmu",
    "pinyin": "pinyin",
    "kana": "kana",
    "ipa": "ipa",
}


@dataclass(frozen=True)
class Lexeme:
    """One operator lexicon entry (grapheme + alias and/or phoneme)."""

    grapheme: str
    alias: str | None = None
    phoneme: str | None = None
    alphabet: str = ""
    case_sensitive: bool = False
    source: str = ""


@dataclass(frozen=True)
class LexiconIssue:
    """One loud validation/uptake failure; never silently shipped."""

    code: str
    grapheme: str
    message: str

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "grapheme": self.grapheme, "message": self.message}


class LexiconError(Exception):
    """The operator lexicon is invalid or cannot be honored by the recipe."""

    def __init__(self, issues: list[LexiconIssue] | tuple[LexiconIssue, ...]):
        self.issues = tuple(issues)
        detail = "; ".join(f"{i.code} [{i.grapheme}]: {i.message}" for i in self.issues)
        super().__init__(detail or "pronunciation lexicon validation failed")


@dataclass(frozen=True)
class PronunciationEntry:
    """A validated entry compiled into the annotated-script component."""

    grapheme: str
    reading_kind: str          # "phoneme" | "alias"
    reading: str
    renderer: str = ""         # "bracket_tokens" | "angle_inline" for phonemes
    template: str = ""
    alphabet: str = ""
    case_sensitive: bool = False
    occurrences: tuple[dict[str, Any], ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {
            "grapheme": self.grapheme,
            "reading_kind": self.reading_kind,
            "reading": self.reading,
            "renderer": self.renderer or None,
            "template": self.template or None,
            "alphabet": self.alphabet or None,
            "case_sensitive": self.case_sensitive,
            "occurrences": list(self.occurrences),
        }


@dataclass(frozen=True)
class PronunciationUptake:
    """The recipe's declared pronunciation uptake (`capabilities.yaml`)."""

    engine: str = ""
    phoneme_supported: bool = False
    phoneme_renderer: str = ""
    phoneme_template: str = ""
    phoneme_alphabets: tuple[str, ...] = ()
    alias_respelling_supported: bool = False
    phoneme_declared: bool = False
    alias_respelling_declared: bool = False
    notes: tuple[str, ...] = ()

    @property
    def declared(self) -> bool:
        return self.phoneme_declared or self.alias_respelling_declared

    @classmethod
    def from_capabilities(cls, capabilities_path: str | pathlib.Path) -> "PronunciationUptake":
        path = pathlib.Path(capabilities_path)
        if not path.exists():
            return cls()
        data = yaml.safe_load(path.read_text()) or {}
        block = data.get("pronunciation") or {}
        phoneme = block.get("phoneme") or {}
        alias = block.get("alias_respelling") or {}
        phoneme_declared = isinstance(block.get("phoneme"), dict)
        alias_declared = isinstance(block.get("alias_respelling"), dict)
        alphabets = tuple(
            _normalize_alphabet(str(a))
            for a in (phoneme.get("alphabets") or [])
            if str(a).strip()
        )
        notes: list[str] = []
        for part in (phoneme, alias):
            if isinstance(part, dict) and part.get("reason"):
                notes.append(str(part["reason"]).strip())
        return cls(
            engine=str(data.get("engine", "")).strip(),
            phoneme_supported=bool(phoneme.get("supported", False)),
            phoneme_renderer=str(phoneme.get("renderer", "")).strip(),
            phoneme_template=str(phoneme.get("template", "")).strip(),
            phoneme_alphabets=alphabets,
            alias_respelling_supported=bool(alias.get("supported", False)),
            phoneme_declared=phoneme_declared,
            alias_respelling_declared=alias_declared,
            notes=tuple(notes),
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "engine": self.engine,
            "phoneme": {
                "supported": self.phoneme_supported,
                "renderer": self.phoneme_renderer or None,
                "template": self.phoneme_template or None,
                "alphabets": list(self.phoneme_alphabets),
                "declared": self.phoneme_declared,
            },
            "alias_respelling": {
                "supported": self.alias_respelling_supported,
                "declared": self.alias_respelling_declared,
            },
            "declared": self.declared,
        }


def _normalize_alphabet(value: str) -> str:
    text = (value or "").strip().lower()
    return _ALPHABET_ALIASES.get(text, text)


def _tag_local(tag: str) -> str:
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def parse_pls_xml(xml_text: str, *, source: str = "<pls>") -> list[Lexeme]:
    """Parse a W3C Pronunciation Lexicon Specification (PLS 1.0) XML string."""
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as exc:
        raise LexiconError([LexiconIssue("parse_error", source, f"invalid PLS XML: {exc}")]) from exc

    root_alphabet = _normalize_alphabet(root.get("alphabet") or "")
    out: list[Lexeme] = []
    for el in root.iter():
        if _tag_local(el.tag) != "lexeme":
            continue
        graphemes: list[str] = []
        alias: str | None = None
        phoneme: str | None = None
        alphabet = ""
        case_sensitive = False
        for child in el:
            name = _tag_local(child.tag)
            txt = (child.text or "").strip()
            if name == "grapheme":
                if txt:
                    graphemes.append(txt)
                if str(child.get("case_sensitive", "")).lower() in ("true", "1"):
                    case_sensitive = True
            elif name == "alias" and alias is None:
                alias = txt or None
            elif name == "phoneme" and phoneme is None:
                phoneme = txt or (child.get("ph") or "").strip() or None
                alphabet = _normalize_alphabet(child.get("alphabet") or root_alphabet)
        for graph in graphemes:
            out.append(
                Lexeme(
                    grapheme=graph,
                    alias=alias,
                    phoneme=phoneme,
                    alphabet=alphabet,
                    case_sensitive=case_sensitive,
                    source=source,
                )
            )
    return out


def _lexeme_from_json_entry(
    grapheme: str,
    value: Any,
    *,
    source: str,
    inherited: dict[str, Any] | None = None,
) -> Lexeme | None:
    g_clean = str(grapheme or "").strip()
    if not g_clean:
        return None
    inherited = inherited or {}
    if isinstance(value, str):
        alias = value.strip() or None
        return Lexeme(
            grapheme=g_clean,
            alias=alias,
            alphabet=_normalize_alphabet(str(inherited.get("alphabet") or "")),
            case_sensitive=bool(inherited.get("case_sensitive", False)),
            source=source,
        )
    if isinstance(value, dict):
        alias = str(value["alias"]).strip() if value.get("alias") is not None else None
        phoneme = str(value["phoneme"]).strip() if value.get("phoneme") is not None else None
        return Lexeme(
            grapheme=g_clean,
            alias=alias or None,
            phoneme=phoneme or None,
            alphabet=_normalize_alphabet(str(value.get("alphabet") or inherited.get("alphabet") or "")),
            case_sensitive=bool(value.get("case_sensitive", inherited.get("case_sensitive", False))),
            source=source,
        )
    raise LexiconError([
        LexiconIssue("parse_error", g_clean, f"JSON glossary value must be a string or object, got {type(value).__name__}")
    ])


def parse_json_lexicon(data: Any, *, source: str = "<json>") -> list[Lexeme]:
    """Parse a JSON glossary.

    Accepted shapes:
      - ``{"Sidhe": "Shee", "Inishark": {"phoneme": "IH1 N IH0 SH AA0 RK", "alphabet": "cmu"}}``
      - ``[{"grapheme": "Sidhe", "alias": "Shee", "phoneme": "...", "case_sensitive": false}]``
      - ``{"entries": [{...}]}`` (optional top-level glossary metadata)
    """
    out: list[Lexeme] = []
    if isinstance(data, dict):
        if isinstance(data.get("entries"), list):
            inherited = {k: v for k, v in data.items() if k in ("alphabet", "case_sensitive")}
            for item in data["entries"]:
                if not isinstance(item, dict):
                    raise LexiconError([
                        LexiconIssue("parse_error", source, "JSON glossary entries must be objects")
                    ])
                lexeme = _lexeme_from_json_entry(
                    str(item.get("grapheme") or ""),
                    item,
                    source=source,
                    inherited=inherited,
                )
                if lexeme is not None:
                    out.append(lexeme)
            return out
        for g, val in data.items():
            lexeme = _lexeme_from_json_entry(str(g), val, source=source)
            if lexeme is not None:
                out.append(lexeme)
        return out
    if isinstance(data, list):
        for item in data:
            if not isinstance(item, dict):
                raise LexiconError([
                    LexiconIssue("parse_error", source, "JSON glossary entries must be objects")
                ])
            lexeme = _lexeme_from_json_entry(str(item.get("grapheme") or ""), item, source=source)
            if lexeme is not None:
                out.append(lexeme)
        return out
    raise LexiconError([
        LexiconIssue("parse_error", source, f"JSON glossary must be an object or array, got {type(data).__name__}")
    ])


def load_lexicon(path: str | pathlib.Path) -> list[Lexeme]:
    """Load a lexicon from a ``.pls``/``.xml`` or ``.json`` file."""
    p = pathlib.Path(path)
    raw = p.read_text(encoding="utf-8")
    suffix = p.suffix.lower()
    if suffix in {".pls", ".xml"}:
        return parse_pls_xml(raw, source=str(p))
    if suffix == ".json":
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise LexiconError([LexiconIssue("parse_error", str(p), f"invalid JSON: {exc}")]) from exc
        return parse_json_lexicon(data, source=str(p))
    raise LexiconError([
        LexiconIssue("parse_error", str(p), f"unsupported lexicon format {p.suffix!r} (expected .pls, .xml, or .json)")
    ])


def discover_lexicon_files(input_dir: str | pathlib.Path) -> list[pathlib.Path]:
    """The operator lexicon files present in the per-book package directory."""
    root = pathlib.Path(input_dir)
    return [root / name for name in LEXICON_FILENAMES if (root / name).is_file()]


def load_book_lexicon(input_dir: str | pathlib.Path) -> list[Lexeme]:
    """Load all optional operator lexicon files from the book package."""
    out: list[Lexeme] = []
    for path in discover_lexicon_files(input_dir):
        out.extend(load_lexicon(path))
    return out


def _word_tokens(text: str) -> list[tuple[int, int, str]]:
    return [(m.start(), m.end(), m.group(0)) for m in _WORD_RE.finditer(text or "")]


def _grapheme_tokens(grapheme: str) -> list[str]:
    return [m.group(0) for m in _WORD_RE.finditer(grapheme or "")]


def _iter_script_segments(script: dict[str, Any]) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for chapter in script.get("chapters") or []:
        if not isinstance(chapter, dict):
            continue
        for index, seg in enumerate(chapter.get("segments") or []):
            if not isinstance(seg, dict):
                continue
            seg_id = str(seg.get("id") or f"seg-{index:03d}")
            out.append((seg_id, str(seg.get("text") or "")))
    return out


def _match_grapheme_in_segment(
    grapheme: str,
    grapheme_tokens: list[str],
    case_sensitive: bool,
    segment_id: str,
    text: str,
) -> list[dict[str, Any]]:
    tokens = _word_tokens(text)
    if not grapheme_tokens or len(tokens) < len(grapheme_tokens):
        return []
    normalize = (lambda s: s) if case_sensitive else (lambda s: s.casefold())
    target = [normalize(t) for t in grapheme_tokens]
    hits: list[dict[str, Any]] = []
    for i in range(0, len(tokens) - len(target) + 1):
        window = tokens[i : i + len(target)]
        if [normalize(tok[2]) for tok in window] != target:
            continue
        char_start = window[0][0]
        char_end = window[-1][1]
        # Validate the raw word surfaces at the span are the clean-script words.
        span_tokens = [t[2] for t in _word_tokens(text[char_start:char_end])]
        if [normalize(t) for t in span_tokens] != target:
            continue
        hits.append(
            {
                "segment_id": segment_id,
                "char_start": char_start,
                "char_end": char_end,
                "word_index": i,
                "word_count": len(target),
                "surface": text[char_start:char_end],
            }
        )
    return hits


def _alphabet_supported(alphabet: str, uptake: PronunciationUptake) -> bool:
    if not alphabet:
        return True
    if not uptake.phoneme_alphabets:
        return True
    norm = _normalize_alphabet(alphabet)
    return norm in uptake.phoneme_alphabets


def _validate_unique_entries(lexemes: list[Lexeme], uptake: PronunciationUptake) -> tuple[list[Lexeme], list[LexiconIssue]]:
    issues: list[LexiconIssue] = []
    unique: dict[str, Lexeme] = {}
    order: list[str] = []
    for lx in lexemes:
        grapheme = str(lx.grapheme or "").strip()
        if not grapheme:
            issues.append(LexiconIssue("word_validation", "", "entry has an empty grapheme"))
            continue
        if not _GRAPHEME_RE.fullmatch(grapheme):
            issues.append(
                LexiconIssue(
                    "word_validation",
                    grapheme,
                    "grapheme must be whole words (letters/apostrophes, optional spaces); punctuation is not replaced",
                )
            )
            continue
        if not lx.alias and not lx.phoneme:
            issues.append(LexiconIssue("missing_reading", grapheme, "entry has neither alias nor phoneme"))
            continue
        key = grapheme.casefold()
        existing = unique.get(key)
        if existing is None:
            unique[key] = lx
            order.append(key)
            continue
        same = (
            (existing.alias or None) == (lx.alias or None)
            and (existing.phoneme or None) == (lx.phoneme or None)
            and _normalize_alphabet(existing.alphabet or "") == _normalize_alphabet(lx.alphabet or "")
            and existing.case_sensitive == lx.case_sensitive
        )
        if not same:
            issues.append(
                LexiconIssue(
                    "conflict",
                    grapheme,
                    f"conflicting entries: {existing.source} -> alias={existing.alias!r} phoneme={existing.phoneme!r} "
                    f"vs {lx.source} -> alias={lx.alias!r} phoneme={lx.phoneme!r}",
                )
            )
    return [unique[k] for k in order], issues


def _resolve_reading(lx: Lexeme, uptake: PronunciationUptake) -> tuple[PronunciationEntry | None, list[LexiconIssue]]:
    grapheme = str(lx.grapheme).strip()
    issues: list[LexiconIssue] = []
    if uptake.phoneme_supported and lx.phoneme:
        alphabet = _normalize_alphabet(lx.alphabet or "")
        if not _alphabet_supported(alphabet, uptake):
            issues.append(
                LexiconIssue(
                    "unsupported_alphabet",
                    grapheme,
                    f"phoneme alphabet {alphabet or '<unset>'!r} is not declared supported by {uptake.engine or 'this recipe'} "
                    f"(declared: {list(uptake.phoneme_alphabets)})",
                )
            )
            return None, issues
        renderer = uptake.phoneme_renderer
        if renderer not in _SUPPORTED_RENDERERS:
            issues.append(
                LexiconIssue(
                    "unsupported_reading",
                    grapheme,
                    f"phoneme renderer {renderer!r} is not supported (declared in capabilities.yaml pronunciation.phoneme.renderer)",
                )
            )
            return None, issues
        template = uptake.phoneme_template
        if renderer == "angle_inline":
            template = template or "<{word}|{reading}>"
            if "{word}" not in template or "{reading}" not in template:
                issues.append(
                    LexiconIssue(
                        "unsupported_reading",
                        grapheme,
                        f"angle_inline template {template!r} must contain {{word}} and {{reading}}",
                    )
                )
                return None, issues
        if any(ch in lx.phoneme for ch in "<>|\n"):
            issues.append(
                LexiconIssue("unsupported_reading", grapheme, "phoneme reading contains forbidden markup characters")
            )
            return None, issues
        return (
            PronunciationEntry(
                grapheme=grapheme,
                reading_kind="phoneme",
                reading=str(lx.phoneme).strip(),
                renderer=renderer,
                template=template,
                alphabet=alphabet,
                case_sensitive=lx.case_sensitive,
            ),
            [],
        )
    if not uptake.phoneme_supported and uptake.alias_respelling_supported and lx.alias:
        if any(ch in lx.alias for ch in "<>|\n"):
            issues.append(
                LexiconIssue("unsupported_reading", grapheme, "alias respelling contains forbidden markup characters")
            )
            return None, issues
        return (
            PronunciationEntry(
                grapheme=grapheme,
                reading_kind="alias",
                reading=str(lx.alias).strip(),
                case_sensitive=lx.case_sensitive,
            ),
            [],
        )
    if lx.phoneme and not uptake.phoneme_supported:
        reason = (
            "engine declares alias respelling only (no phoneme path)"
            if uptake.alias_respelling_supported
            else "engine declares no phoneme path"
        )
        issues.append(
            LexiconIssue(
                "unsupported_reading",
                grapheme,
                f"phoneme entry cannot be honored: {reason}",
            )
        )
    elif lx.alias and uptake.phoneme_supported:
        issues.append(
            LexiconIssue(
                "unsupported_reading",
                grapheme,
                "alias-only entry cannot be honored: engine has a phoneme path; supply a phoneme reading",
            )
        )
    elif lx.alias and not uptake.alias_respelling_supported:
        issues.append(
            LexiconIssue(
                "unsupported_reading",
                grapheme,
                "alias respelling is not declared supported by this recipe's capabilities.yaml",
            )
        )
    else:
        issues.append(LexiconIssue("unsupported_reading", grapheme, "engine cannot honor this entry"))
    return None, issues


def build_pronunciation_component(
    lexemes: list[Lexeme],
    script: dict[str, Any],
    uptake: PronunciationUptake,
) -> dict[str, Any]:
    """Validate the lexicon against the clean script and build the
    annotated-script pronunciation component.

    Raises LexiconError on conflicts, malformed entries, entries matching
    nothing, or entries the recipe engine cannot honor. The script dict is
    read-only here and is never modified.
    """
    unique, issues = _validate_unique_entries(lexemes, uptake)
    segments = _iter_script_segments(script)
    entries: list[PronunciationEntry] = []
    for lx in unique:
        grapheme = str(lx.grapheme).strip()
        resolved, read_issues = _resolve_reading(lx, uptake)
        issues.extend(read_issues)
        if resolved is None:
            continue
        grapheme_tokens = _grapheme_tokens(grapheme)
        if not grapheme_tokens:
            issues.append(LexiconIssue("word_validation", grapheme, "grapheme has no word tokens"))
            continue
        occurrences: list[dict[str, Any]] = []
        for seg_id, text in segments:
            occurrences.extend(
                _match_grapheme_in_segment(
                    grapheme, grapheme_tokens, lx.case_sensitive, seg_id, text
                )
            )
        if not occurrences:
            issues.append(
                LexiconIssue(
                    "no_match",
                    grapheme,
                    "entry matches no words in the clean narrator script",
                )
            )
            continue
        entries.append(
            PronunciationEntry(
                grapheme=resolved.grapheme,
                reading_kind=resolved.reading_kind,
                reading=resolved.reading,
                renderer=resolved.renderer,
                template=resolved.template,
                alphabet=resolved.alphabet,
                case_sensitive=resolved.case_sensitive,
                occurrences=tuple(occurrences),
            )
        )
    if issues:
        raise LexiconError(issues)
    return {
        "engine": uptake.engine,
        "uptake": uptake.as_dict(),
        "applied": entries[0].reading_kind if entries else "none",
        "entries": [entry.as_dict() for entry in entries],
        "errors": [],
    }


def _render_phoneme(word: str, reading: str, renderer: str, template: str) -> str:
    if renderer == "bracket_tokens":
        tokens = [tok for tok in _PHONEME_SPLIT_RE.split(reading.strip()) if tok]
        rendered = []
        for tok in tokens:
            core = tok[1:-1] if tok.startswith("[") and tok.endswith("]") else tok
            if not core:
                continue
            rendered.append(f"[{core}]")
        if not rendered:
            raise LexiconError([
                LexiconIssue("word_validation", word, f"phoneme reading {reading!r} has no tokens")
            ])
        return "".join(rendered)
    if renderer == "angle_inline":
        tpl = template or "<{word}|{reading}>"
        return tpl.replace("{word}", word).replace("{reading}", reading.strip())
    raise LexiconError([
        LexiconIssue("unsupported_reading", word, f"unknown phoneme renderer {renderer!r}")
    ])


def _component_entries(component: dict[str, Any] | None) -> list[dict[str, Any]]:
    if not isinstance(component, dict):
        return []
    entries = component.get("entries")
    return entries if isinstance(entries, list) else []


def selected_occurrences(
    component: dict[str, Any] | None,
    segment_id: str,
) -> list[tuple[int, int, dict[str, Any]]]:
    """Non-overlapping occurrences for one segment, longest-first resolved.

    Returns ``(char_start, char_end, entry)`` sorted by char_start. An
    occurrence's span is anchored to the clean-script words; overlapping
    shorter entries are skipped in favor of the longest match.
    """
    candidates: list[tuple[int, int, dict[str, Any]]] = []
    for entry in _component_entries(component):
        if not isinstance(entry, dict):
            continue
        for occ in entry.get("occurrences") or []:
            if not isinstance(occ, dict) or str(occ.get("segment_id")) != segment_id:
                continue
            candidates.append((int(occ["char_start"]), int(occ["char_end"]), entry))
    candidates.sort(key=lambda item: (-(item[1] - item[0]), item[0]))
    chosen: list[tuple[int, int, dict[str, Any]]] = []
    for candidate in candidates:
        s, e, _ = candidate
        if all(e <= cs or s >= ce for cs, ce, _ in chosen):
            chosen.append(candidate)
    chosen.sort(key=lambda item: item[0])
    return chosen


def render_occurrence_text(surface: str, entry: dict[str, Any]) -> str:
    """Render one occurrence's reading for the performance layer only."""
    if entry.get("reading_kind") == "phoneme":
        return _render_phoneme(
            surface,
            str(entry.get("reading") or ""),
            str(entry.get("renderer") or ""),
            str(entry.get("template") or ""),
        )
    return str(entry.get("reading") or "")


def apply_pronunciation(
    text: str,
    component: dict[str, Any] | None,
    segment_id: str,
) -> str:
    """Render this segment's performance-layer TTS input.

    ``text`` is the clean-script segment text; this returns a new string with
    phoneme markup or alias respellings applied. The clean script is never
    mutated.
    """
    spans = selected_occurrences(component, segment_id)
    if not spans:
        return text
    out: list[str] = []
    pos = 0
    for start, end, entry in spans:
        if start < pos:
            continue
        out.append(text[pos:start])
        out.append(render_occurrence_text(text[start:end], entry))
        pos = end
    out.append(text[pos:])
    return "".join(out)


def load_pronunciation_component(
    input_dir: str | pathlib.Path,
    script: dict[str, Any],
    capabilities_path: str | pathlib.Path,
) -> dict[str, Any]:
    """Recipe entry helper: load per-book lexicon files, validate against the
    clean script, and compile the annotated-script pronunciation component."""
    uptake = PronunciationUptake.from_capabilities(capabilities_path)
    lexemes = load_book_lexicon(input_dir)
    return build_pronunciation_component(lexemes, script, uptake)


def lexicon_summary(component: dict[str, Any] | None) -> dict[str, Any]:
    """Compact QC-report summary for the pronunciation component."""
    entries = _component_entries(component)
    return {
        "engine": (component or {}).get("engine"),
        "applied": (component or {}).get("applied", "none"),
        "entries": len(entries),
        "occurrences": sum(len(e.get("occurrences") or []) for e in entries if isinstance(e, dict)),
        "uptake": (component or {}).get("uptake"),
        "errors": (component or {}).get("errors") or [],
    }
