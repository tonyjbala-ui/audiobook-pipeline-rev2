"""Pure functions for EPUB parsing. No I/O, no Redis, no Docker."""

from __future__ import annotations

import logging
import posixpath
import re
import zipfile
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from worker.common.errors import NonRetryableError

logger = logging.getLogger(__name__)


NS = {
    "opf": "http://www.idpf.org/2007/opf",
    "xhtml": "http://www.w3.org/1999/xhtml",
    "container": "urn:oasis:names:tc:opendocument:xmlns:container",
}


def parse_epub(data: bytes) -> dict:
    """Parse EPUB bytes into a structured document representation."""
    try:
        zf_obj = zipfile.ZipFile(__import__("io").BytesIO(data))
    except (zipfile.BadZipFile, OSError, TypeError) as exc:
        raise NonRetryableError(f"Invalid EPUB: not a valid ZIP archive ({exc})", error_code="corrupt_input") from exc
    with zf_obj as zf:
        try:
            container = ET.fromstring(zf.read("META-INF/container.xml"))
        except (KeyError, ET.ParseError, zipfile.BadZipFile) as exc:
            raise NonRetryableError(f"Invalid EPUB: unreadable META-INF/container.xml ({exc})", error_code="corrupt_input") from exc
        rootfile = container.find(".//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile")
        if rootfile is None:
            rootfile = container.find(".//rootfile")
        if rootfile is None:
            raise NonRetryableError("No rootfile in container.xml", error_code="corrupt_input")
        opf_path = rootfile.get("full-path")
        opf_dir = posixpath.dirname(opf_path) if opf_path else ""

        opf = ET.fromstring(zf.read(opf_path))
        metadata = _extract_metadata(opf)

        manifest = opf.find("opf:manifest", NS)
        items = {}
        if manifest is not None:
            for item in manifest.findall("opf:item", NS):
                items[item.get("id")] = {
                    "href": item.get("href"),
                    "media_type": item.get("media-type"),
                    "properties": item.get("properties", ""),
                }

        spine = opf.find("opf:spine", NS)
        spine_ids = []
        if spine is not None:
            for itemref in spine.findall("opf:itemref", NS):
                spine_ids.append(itemref.get("idref"))

        pages = []
        page_num = 1
        for item_id in spine_ids:
            item = items.get(item_id)
            if item is None:
                continue
            href = item["href"]
            media_type = item["media_type"] or ""
            if "html" not in media_type and "xhtml" not in media_type:
                pages.append(
                    {
                        "page": page_num,
                        "item": href,
                        "text": "",
                        "images": 0,
                        "media_type": media_type,
                    }
                )
                page_num += 1
                continue

            resolved = None
            try:
                # OCF hrefs are relative to the OPF file's directory, not the
                # zip root (issue #149): a standard EPUB keeps its chapters
                # under OEBPS/ or Text/. Strip any fragment, percent-decode,
                # and resolve against the OPF directory before reading.
                resolved = posixpath.normpath(
                    posixpath.join(opf_dir, unquote(href.split("#")[0]))
                )
                content = zf.read(resolved)
                root = ET.fromstring(content)
                text = _extract_text(root).strip()
                images = len(root.findall(".//xhtml:img", NS))
                pages.append(
                    {
                        "page": page_num,
                        "item": href,
                        "text": text,
                        "images": images,
                        "media_type": media_type,
                    }
                )
            except Exception as exc:
                logger.warning(
                    "EPUB chapter unreadable: manifest href %r resolved to %r: %s",
                    href,
                    resolved,
                    exc,
                )
                pages.append(
                    {
                        "page": page_num,
                        "item": href,
                        "text": "",
                        "images": 0,
                        "media_type": media_type,
                    }
                )
            page_num += 1

    if not any(page["text"] for page in pages):
        raise NonRetryableError(
            f"EPUB parsing produced no text: 0 of {len(pages)} pages had text. "
            "Manifest hrefs are resolved relative to the OPF directory; check "
            "the OPF location and the manifest hrefs.",
            error_code="corrupt_input",
        )

    return {
        "format": "epub",
        "pages": pages,
        "total_pages": len(pages),
        "metadata": metadata,
    }


def _extract_metadata(opf: ET.Element) -> dict:
    metadata_el = opf.find("opf:metadata", NS)
    if metadata_el is None:
        return {"title": "", "author": "", "subject": ""}

    dc_ns = "{http://purl.org/dc/elements/1.1/}"

    def _text(tag):
        el = metadata_el.find(f"{dc_ns}{tag}")
        if el is not None and el.text:
            return el.text.strip()
        return ""

    return {
        "title": _text("title"),
        "author": _text("creator"),
        "subject": _text("subject"),
    }


_SKIP_TAGS = frozenset({
    "head", "title", "script", "style", "meta", "link",
    "img", "svg", "noscript", "template",
})
_BLOCK_TAGS = frozenset({
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "div", "li", "blockquote", "section", "article",
    "header", "footer", "tr", "br", "hr", "dt", "dd", "figcaption",
})


def _local_tag(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    if "}" in tag:
        return tag.rsplit("}", 1)[-1].lower()
    return tag.lower()


def _extract_text(root: ET.Element) -> str:
    """Extract readable body text preserving block/heading boundaries.

    Skips non-spoken tags (<head>, <title>, <script>, <style>, <svg>, etc.)
    so EPUB <title> metadata is never read aloud before the chapter heading,
    and emits blank-line breaks around block elements so headings stay
    separate from the opening paragraph for downstream deduplication.
    """
    chunks: list[str] = []

    def _walk(el: ET.Element) -> None:
        tag = _local_tag(el.tag)
        if tag in _SKIP_TAGS:
            return
        is_block = tag in _BLOCK_TAGS
        if is_block:
            chunks.append("\n\n")
        if el.text:
            chunks.append(el.text)
        for child in el:
            _walk(child)
            if child.tail:
                chunks.append(child.tail)
        if is_block:
            chunks.append("\n\n")

    _walk(root)
    raw = "".join(chunks)
    # Collapse horizontal whitespace inside each block while keeping block breaks.
    paragraphs = []
    for block in re.split(r"\n\s*\n", raw):
        cleaned = re.sub(r"\s+", " ", block).strip()
        if cleaned:
            paragraphs.append(cleaned)
    return "\n\n".join(paragraphs)


def classify_epub_item(page: dict) -> tuple[str, str]:
    """Classify a single EPUB item. Returns (action, reason).

    Thin wrapper over page_types.classify_text_page — the canonical
    classifier shared with the PDF path (issue #42). Before the
    consolidation this twin had silently drifted from classify_page
    (missing the acknowledgments and backmatter rules, and the
    'For <word>' dedication bug fixed twice).
    """
    from worker.prep.page_types import classify_text_page

    return classify_text_page(page["text"], page.get("images", 0))
