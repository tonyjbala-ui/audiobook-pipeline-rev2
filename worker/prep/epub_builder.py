"""EPUB builder. Produces a valid EPUB 3 from parsed content.

Includes the EPUB 2 NCX table of contents alongside the EPUB 3 nav
document (Kindle compatibility), embeds the cover image with proper
manifest metadata, and declares the epub: namespace on content that
uses epub:type.

EPUB inclusion is decoupled from narration (issue #257): every kept page
is rendered as a proper frontmatter/backmatter/chapter section, including
non-spoken pages that the narrator script omits.
"""

from __future__ import annotations

import io
import re
import uuid
import zipfile
from datetime import datetime, timezone

NS = "http://www.w3.org/1999/xhtml"
EPUB_NS = "http://www.idpf.org/2007/ops"
NCX_NS = "http://www.daisy.org/z3986/2005/ncx/"

_SECTION_EPUB_TYPES = {
    "frontmatter-title": "titlepage",
    "frontmatter-copyright": "copyright-page",
    "frontmatter-toc": "toc",
    "frontmatter-dedication": "dedication",
    "frontmatter-epigraph": "epigraph",
    "backmatter-index": "index",
    "backmatter-bibliography": "bibliography",
    "backmatter-glossary": "glossary",
    "backmatter-acknowledgments": "acknowledgments",
    "backmatter-about-author": "contributors",
    "backmatter-colophon": "colophon",
    "backmatter-publisher-ad": "advertisement",
}

# Printed-page furniture that is not the author's text (#337). Every rule
# below is line-local and requires a full-line match, so an ambiguous line
# or a line carrying prose is kept.
_ROMAN_FOLIO_RE = re.compile(
    r"m{0,3}(?:cm|cd|d?c{0,3})(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
)
_ROMAN_CHARS_RE = re.compile(r"[ivxlcdmIVXLCDM]+")
_ARABIC_FOLIO_RE = re.compile(r"\d{1,4}")
_PUBLICATION_YEAR_RE = re.compile(r"(?:1[89]\d{2}|20\d{2}|2100)")
_RUNNING_HEADER_FOLIO_RE = re.compile(
    r"(?P<header>(?:[A-Z][A-Z'\u2019\-]*\s+)+[A-Z][A-Z'\u2019\-]*)"
    r"\s+(?P<folio>[ivxlcdmIVXLCDM]+)"
)
_DOT_LEADER_RUN_RE = re.compile(r"[.\u2026\u2025\s\d]+")
_REGISTERED_MARK_RE = re.compile(r"[\u00ae\u24c7]")


def _is_roman_folio(token: str) -> bool:
    """True only for a canonical roman numeral, never a roman-looking word."""
    token = token.lower().rstrip(".")
    return bool(token) and _ROMAN_FOLIO_RE.fullmatch(token) is not None


def _is_running_header_folio(line: str) -> bool:
    """'HISTORIAN'S TESTAMENT xxvii' / 'UNFINISHED VICTORY xxxiv'."""
    match = _RUNNING_HEADER_FOLIO_RE.fullmatch(line)
    if match is None:
        return False
    return len(match.group("header").split()) <= 5 and _is_roman_folio(match.group("folio"))


def _is_dot_leader_run(line: str) -> bool:
    """A detached run of dot leaders, with or without a stray folio."""
    leaders = sum(1 for char in line if char in ".\u2026\u2025")
    return (
        leaders >= 3
        and not any(char.isalpha() for char in line)
        and _DOT_LEADER_RUN_RE.fullmatch(line) is not None
    )


def _is_page_number_line(line: str) -> bool:
    """A lone folio stranded inside a paragraph by OCR line ordering."""
    token = line.rstrip(".")
    if _ARABIC_FOLIO_RE.fullmatch(token):
        # A four-digit publication year is not a folio; keep it.
        return len(token) < 4 or _PUBLICATION_YEAR_RE.fullmatch(token) is None
    return (
        _ROMAN_CHARS_RE.fullmatch(token) is not None
        and _is_roman_folio(token)
        and (len(token) > 1 or token.islower())
    )


def strip_garbage_lines(text: str) -> str:
    """Strip printed-page furniture from one paragraph, line by line (#337).

    Drops running-header folios, detached dot leaders, standalone folios and
    registered-mark OCR noise on the line that carries it. Prose lines are
    never dropped, so a paragraph with prose left always survives.
    """
    kept: list[str] = []
    for raw in text.split("\n"):
        probe = raw.strip()
        if not probe:
            continue
        if (
            _is_running_header_folio(probe)
            or _is_dot_leader_run(probe)
            or _is_page_number_line(probe)
        ):
            continue
        line = _REGISTERED_MARK_RE.sub("", raw)
        if line.strip():
            kept.append(line)
    return "\n".join(kept)


def nav_sections(sections: list[dict]) -> list[dict]:
    """Sections that belong in the EPUB's navigation documents (#337).

    The OCR'd printed contents page is dropped from the book; nav.xhtml and
    toc.ncx are the single contents facility.
    """
    return [s for s in sections if s.get("section") != "frontmatter-toc"]


def build_epub(
    title: str,
    author: str,
    language: str,
    pages: list[dict],
    chapters: list[dict],
    cover: bytes | None = None,
    fm_sections: dict[int, str] | None = None,
    title_override: dict[str, str] | None = None,
) -> bytes:
    """Build a valid EPUB 3 from parsed pages, chapters and frontmatter labels.

    title_override maps section names to adjudicated chapter titles when a
    cleaner reading than the OCR title is available.
    """
    identifier = _identifier(title, author, language)
    sections = [
        section
        for section in _build_sections(pages, chapters, fm_sections or {})
        if section.get("section") != "frontmatter-toc"
    ]
    if title_override:
        for section in sections:
            override = title_override.get(section["section"])
            if isinstance(override, str) and override.strip():
                section["title"] = override
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        # mimetype must be the first, uncompressed entry.
        zf.writestr(zipfile.ZipInfo("mimetype"), "application/epub+zip", zipfile.ZIP_STORED)
        zf.writestr("META-INF/container.xml", _container_xml())
        zf.writestr("OEBPS/content.opf", _content_opf(identifier, title, author, language, sections, cover))
        zf.writestr("OEBPS/nav.xhtml", _nav_xml(title, sections))
        zf.writestr("OEBPS/toc.ncx", _ncx_xml(identifier, title, sections))
        if cover:
            zf.writestr("OEBPS/cover.jpg", cover)
            zf.writestr("OEBPS/cover.xhtml", _cover_xhtml(title))
        for section in sections:
            content = _section_xml(section, pages)
            zf.writestr(f"OEBPS/{section['section']}.xhtml", content)
    return buf.getvalue()


def _build_sections(
    pages: list[dict],
    chapters: list[dict],
    fm_sections: dict[int, str],
) -> list[dict]:
    """Ordered sections covering frontmatter, backmatter, chapters and leftovers.

    Frontmatter/backmatter classification takes precedence over chapter
    ranges, matching the page ledger. Kept pages not claimed by any chapter
    or frontmatter section are still rendered rather than silently dropped.
    """
    from worker.prep.frontmatter import get_frontmatter_reason

    page_by_num = {p["page"]: p for p in pages}
    sections: list[dict] = []
    covered: set[int] = set()

    fm_groups: dict[str, list[int]] = {}
    for page_num in sorted(fm_sections):
        fm_groups.setdefault(fm_sections[page_num], []).append(page_num)

    for label, page_nums in fm_groups.items():
        kind = "backmatter" if label.startswith("backmatter") else "frontmatter"
        sections.append(
            {
                "section": label,
                "title": get_frontmatter_reason(label).title(),
                "pages": page_nums,
                "kind": kind,
                "epub_type": _SECTION_EPUB_TYPES.get(label, kind),
            }
        )
        covered.update(page_nums)

    for ch in chapters:
        page_nums = [
            p for p in ch.get("pages", [])
            if p not in covered and p in page_by_num
        ]
        covered.update(ch.get("pages", []))
        if not page_nums:
            continue
        sections.append(
            {
                "section": ch["section"],
                "title": ch["title"],
                "pages": page_nums,
                "kind": "chapter",
                "epub_type": "chapter",
            }
        )

    unassigned = [
        p["page"] for p in pages
        if p["page"] not in covered and p.get("action", "kept") != "skipped"
    ]
    if unassigned:
        sections.append(
            {
                "section": "unassigned",
                "title": "Unassigned",
                "pages": sorted(unassigned),
                "kind": "frontmatter",
                "epub_type": "frontmatter",
            }
        )

    sections.sort(key=lambda s: (min(s["pages"]) if s["pages"] else float("inf")))
    return sections


def _identifier(title: str, author: str, language: str) -> str:
    """A real UUID: a package identifier is not a rendering of metadata (#218).

    Name-based (RFC 4122 version 5) over title, author and language, so the
    same book always gets the same identifier across rebuilds, while the
    identifier itself stays a parseable UUID rather than a metadata slug.
    """
    name = f"{title}|{author}|{language}"
    return f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, name)}"


def _container_xml() -> str:
    return """<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""


def _content_opf(identifier: str, title: str, author: str, language: str, sections: list[dict], cover: bytes | None) -> str:
    modified = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    items = [
        '<item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '<item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
    ]
    spine = []
    if cover:
        items.append('<item id="cover-image" href="cover.jpg" media-type="image/jpeg" properties="cover-image"/>')
        items.append('<item id="cover" href="cover.xhtml" media-type="application/xhtml+xml"/>')
        spine.append('<itemref idref="cover"/>')
    for i, section in enumerate(sections, 1):
        item_id = f"ch-{i}"
        items.append(f'<item id="{item_id}" href="{section["section"]}.xhtml" media-type="application/xhtml+xml"/>')
        spine.append(f'<itemref idref="{item_id}"/>')

    cover_meta = '<meta name="cover" content="cover-image"/>' if cover else ""
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="book-id" xml:lang="{language}">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="book-id">{_esc(identifier)}</dc:identifier>
    <dc:title>{_esc(title)}</dc:title>
    <dc:creator>{_esc(author)}</dc:creator>
    <dc:language>{language}</dc:language>
    <meta property="dcterms:modified">{modified}</meta>
    {cover_meta}
  </metadata>
  <manifest>
    {''.join(items)}
  </manifest>
  <spine toc="ncx">
    {''.join(spine)}
  </spine>
</package>
"""


def _nav_xml(title: str, sections: list[dict]) -> str:
    entries = []
    for section in nav_sections(sections):
        entries.append(f'<li><a href="{section["section"]}.xhtml">{_esc(section["title"])}</a></li>')
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="{NS}" xmlns:epub="{EPUB_NS}">
<head><title>{_esc(title)}</title></head>
<body>
<nav epub:type="toc" id="toc">
<h1>Table of Contents</h1>
<ol>
{''.join(entries)}
</ol>
</nav>
</body>
</html>
"""


def _ncx_xml(identifier: str, title: str, sections: list[dict]) -> str:
    """EPUB 2 table of contents for Kindle compatibility."""
    points = []
    for i, section in enumerate(nav_sections(sections), 1):
        points.append(
            f'<navPoint id="navpoint-{i}" playOrder="{i}">'
            f"<navLabel><text>{_esc(section['title'])}</text></navLabel>"
            f'<content src="{section["section"]}.xhtml"/>'
            f"</navPoint>"
        )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="{NCX_NS}" version="2005-1">
  <head>
    <meta name="dtb:uid" content="{_esc(identifier)}"/>
    <meta name="dtb:depth" content="1"/>
    <meta name="dtb:totalPageCount" content="0"/>
    <meta name="dtb:maxPageNumber" content="0"/>
  </head>
  <docTitle><text>{_esc(title)}</text></docTitle>
  <navMap>
    {''.join(points)}
  </navMap>
</ncx>
"""


def _cover_xhtml(title: str) -> str:
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="{NS}" xmlns:epub="{EPUB_NS}">
<head><title>{_esc(title)}</title></head>
<body>
<figure epub:type="cover" style="text-align: center; margin: 0;">
<img src="cover.jpg" alt="{_esc(title)}" style="max-width: 100%; max-height: 100%;"/>
</figure>
</body>
</html>
"""


def _section_xml(section: dict, pages: list[dict]) -> str:
    paragraphs = []
    for page_num in section["pages"]:
        page = next((p for p in pages if p["page"] == page_num), None)
        if page is None or not page["text"]:
            continue
        for para in page["text"].split("\n\n"):
            para = strip_garbage_lines(para.strip())
            if para:
                paragraphs.append(f"<p>{_esc(para)}</p>")

    kind = section.get("kind", "chapter")
    epub_type = section.get("epub_type", "chapter")
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<html xmlns="{NS}" xmlns:epub="{EPUB_NS}">
<head><title>{_esc(section["title"])}</title></head>
<body>
<section epub:type="{epub_type}" class="{kind}">
<h1>{_esc(section["title"])}</h1>
{''.join(paragraphs)}
</section>
</body>
</html>
"""


def _chapter_xml(chapter: dict, pages: list[dict]) -> str:
    """Backward-compatible helper for chapter-only section rendering."""
    section = {
        "section": chapter["section"],
        "title": chapter["title"],
        "pages": chapter["pages"],
        "kind": "chapter",
        "epub_type": "chapter",
    }
    return _section_xml(section, pages)


def _esc(text: str) -> str:
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
