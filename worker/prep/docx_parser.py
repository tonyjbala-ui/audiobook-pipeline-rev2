"""Zero-dependency stdlib parser for Word .docx documents."""

from __future__ import annotations

import io
import re
import zipfile
from xml.etree import ElementTree as ET

from worker.common.errors import NonRetryableError

DOCX_MEDIA_TYPE = (
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
)

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_DC_NS = "http://purl.org/dc/elements/1.1/"

_W_BODY = f"{{{_W_NS}}}body"
_W_P = f"{{{_W_NS}}}p"
_W_PPR = f"{{{_W_NS}}}pPr"
_W_PSTYLE = f"{{{_W_NS}}}pStyle"
_W_VAL = f"{{{_W_NS}}}val"
_W_T = f"{{{_W_NS}}}t"
_W_TAB = f"{{{_W_NS}}}tab"
_W_BR = f"{{{_W_NS}}}br"
_W_CR = f"{{{_W_NS}}}cr"
_W_DEL = f"{{{_W_NS}}}del"

_HEADING_STYLES = frozenset({"heading1", "heading2", "heading 1", "heading 2"})
_CHAPTER_HEADING_RE = re.compile(
    r"^(?:chapter|part|book|prologue|epilogue|introduction|preface)\b",
    re.IGNORECASE,
)
_BY_AUTHOR_RE = re.compile(r"^By\s+(.+)$", re.IGNORECASE)
_MAX_HEADING_LEN = 100
_MAX_FALLBACK_TITLE_LEN = 120


def _iter_body_paragraphs(elem: ET.Element):
    """Yield w:p elements inside w:body in document order without descending into a yielded w:p."""
    for child in elem:
        if child.tag == _W_P:
            yield child
        elif child.tag != _W_DEL:
            yield from _iter_body_paragraphs(child)


def _paragraph_style(paragraph: ET.Element) -> str:
    """Return the paragraph style name from w:pPr/w:pStyle/@w:val, or ''."""
    ppr = paragraph.find(_W_PPR)
    if ppr is None:
        return ""
    pstyle = ppr.find(_W_PSTYLE)
    if pstyle is None:
        return ""
    return (pstyle.get(_W_VAL) or pstyle.get("val") or "").strip()


def _collect_text_parts(elem: ET.Element, parts: list[str]) -> None:
    """Recursively collect text fragments from a w:p element."""
    for child in elem:
        tag = child.tag
        if tag == _W_DEL:
            continue
        if tag == _W_T:
            if child.text:
                parts.append(child.text)
        elif tag == _W_TAB:
            parts.append(" ")
        elif tag in (_W_BR, _W_CR):
            parts.append("\n")
        else:
            _collect_text_parts(child, parts)


def _normalize_whitespace(raw: str) -> str:
    """Normalize horizontal whitespace while preserving line breaks, quotes, and punctuation."""
    raw = raw.replace("\u00a0", " ")
    lines = [re.sub(r"[ \t\r\f\v]+", " ", line).strip() for line in raw.split("\n")]
    return "\n".join(line for line in lines if line)


def _extract_paragraph_text(paragraph: ET.Element) -> str:
    parts: list[str] = []
    _collect_text_parts(paragraph, parts)
    return _normalize_whitespace("".join(parts))


def _is_section_heading(text: str, style: str) -> bool:
    norm_style = style.strip().lower()
    if norm_style in _HEADING_STYLES:
        return True
    if norm_style == "title":
        return False
    return len(text) <= _MAX_HEADING_LEN and bool(_CHAPTER_HEADING_RE.match(text))


def _parse_core_metadata(zf: zipfile.ZipFile, names: set[str]) -> dict[str, str]:
    meta = {"title": "", "author": "", "subject": "", "language": ""}
    if "docProps/core.xml" not in names:
        return meta
    try:
        root = ET.fromstring(zf.read("docProps/core.xml"))
    except (ET.ParseError, KeyError, zipfile.BadZipFile):
        return meta

    def _dc(tag: str) -> str:
        el = root.find(f".//{{{_DC_NS}}}{tag}")
        if el is not None and el.text:
            return el.text.strip()
        return ""

    meta["title"] = _dc("title")
    meta["author"] = _dc("creator")
    meta["subject"] = _dc("subject")
    meta["language"] = _dc("language")
    return meta


def parse_docx(data: bytes) -> dict:
    """Parse Word .docx bytes into a structured document dict matching parse_epub() shape."""
    try:
        zf_ctx = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError, TypeError) as exc:
        raise NonRetryableError(f"Invalid DOCX: not a valid ZIP archive ({exc})", error_code="corrupt_input") from exc

    with zf_ctx as zf:
        names = set(zf.namelist())
        if "word/document.xml" not in names:
            raise NonRetryableError("Invalid DOCX: missing word/document.xml", error_code="corrupt_input")

        try:
            doc_root = ET.fromstring(zf.read("word/document.xml"))
        except (ET.ParseError, KeyError, zipfile.BadZipFile) as exc:
            raise NonRetryableError(f"Invalid DOCX: unreadable word/document.xml ({exc})", error_code="corrupt_input") from exc

        metadata = _parse_core_metadata(zf, names)

    body = doc_root.find(_W_BODY)
    if body is None:
        body = doc_root.find(f".//{_W_BODY}")
    if body is None:
        raise NonRetryableError("Invalid DOCX: missing w:body in word/document.xml", error_code="corrupt_input")

    entries: list[tuple[str, str]] = []
    for paragraph in _iter_body_paragraphs(body):
        text = _extract_paragraph_text(paragraph)
        if not text:
            continue
        style = _paragraph_style(paragraph)
        entries.append((text, style))

    # Locate the first chapter/section heading to identify leading frontmatter paragraphs.
    first_heading_idx = next(
        (i for i, (text, style) in enumerate(entries) if _is_section_heading(text, style)),
        len(entries),
    )
    leading = entries[:first_heading_idx]

    title = metadata["title"]
    author = metadata["author"]
    subject = metadata["subject"]
    language = metadata["language"]

    if not author:
        for text, _style in leading:
            match = _BY_AUTHOR_RE.match(text)
            if match:
                author = match.group(1).strip()
                break

    if not title:
        for text, style in leading:
            if style.strip().lower() == "title":
                title = text
                break
    if not title:
        for text, style in entries:
            if style.strip().lower() == "title":
                title = text
                break
    if not title:
        for text, _style in leading:
            if _BY_AUTHOR_RE.match(text):
                continue
            if len(text) <= _MAX_FALLBACK_TITLE_LEN:
                title = text
                break

    sections: list[list[str]] = []
    current: list[str] = []
    for text, style in entries:
        if _is_section_heading(text, style):
            if current:
                sections.append(current)
            current = [text]
        else:
            current.append(text)
    if current:
        sections.append(current)

    pages = [
        {
            "page": idx,
            "item": f"section-{idx:02d}",
            "text": "\n".join(paras),
            "paragraphs": paras,
            "images": 0,
            "media_type": DOCX_MEDIA_TYPE,
        }
        for idx, paras in enumerate(sections, start=1)
    ]

    return {
        "format": "docx",
        "total_pages": len(pages),
        "pages": pages,
        "metadata": {
            "title": title,
            "author": author,
            "subject": subject,
            "language": language,
        },
        "cover": None,
    }


def classify_docx_item(page: dict) -> tuple[str, str]:
    """Classify a single DOCX section. Returns (action, reason)."""
    if not (page.get("text") or "").strip():
        return "skipped", "blank page"
    return "kept", "body text"
