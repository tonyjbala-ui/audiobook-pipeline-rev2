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


def build_epub(
    title: str,
    author: str,
    language: str,
    pages: list[dict],
    chapters: list[dict],
    cover: bytes | None = None,
    fm_sections: dict[int, str] | None = None,
) -> bytes:
    """Build a valid EPUB 3 from parsed pages, chapters and frontmatter labels."""
    identifier = _identifier(title, author, language)
    sections = _build_sections(pages, chapters, fm_sections or {})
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
    for section in sections:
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
    for i, section in enumerate(sections, 1):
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
            para = para.strip()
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
