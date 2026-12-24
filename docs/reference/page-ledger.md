# Page Ledger

The page ledger is the **page parity guarantee**. It accounts for every page in the source document, ensuring nothing is silently dropped during conversion.

## Purpose

- Prove that every page in the source PDF was seen and accounted for
- Document why pages were kept or skipped
- Provide a map of the document's structure (sections, chapters)
- Enable debugging and quality control
- Support partial reprocessing (know which pages belong to which chapter)

## Format: PDF Source

```json
{
  "source_format": "pdf",
  "source_file": "book.pdf",
  "total_pages": 342,
  "pages": [
    {
      "page": 1,
      "action": "kept",
      "reason": "title page",
      "section": "frontmatter-title",
      "narrated": false
    },
    {
      "page": 2,
      "action": "kept",
      "reason": "copyright",
      "section": "frontmatter-copyright",
      "narrated": false
    },
    {
      "page": 3,
      "action": "skipped",
      "reason": "blank",
      "section": "unassigned",
      "narrated": false
    },
    {
      "page": 4,
      "action": "skipped",
      "reason": "illustration only",
      "section": "unassigned",
      "narrated": false
    },
    {
      "page": 5,
      "action": "kept",
      "reason": "table of contents",
      "section": "frontmatter-toc",
      "narrated": false
    },
    {
      "page": 6,
      "action": "kept",
      "reason": "chapter heading",
      "section": "chapter-1",
      "narrated": true
    },
    {
      "page": 7,
      "action": "kept",
      "reason": "body text",
      "section": "chapter-1",
      "narrated": true
    },
    {
      "page": 8,
      "action": "kept",
      "reason": "chapter heading",
      "section": "chapter-2",
      "narrated": true
    },
    ...
    {
      "page": 340,
      "action": "kept",
      "reason": "index",
      "section": "backmatter-index",
      "narrated": false
    },
    {
      "page": 341,
      "action": "kept",
      "reason": "publisher ad",
      "section": "backmatter-publisher-ad",
      "narrated": false
    },
    {
      "page": 342,
      "action": "kept",
      "reason": "colophon",
      "section": "backmatter-colophon",
      "narrated": false
    }
  ],
  "structure": [
    {
      "section": "frontmatter-title",
      "title": "Title Page",
      "pages": [1]
    },
    {
      "section": "frontmatter-copyright",
      "title": "Copyright",
      "pages": [2]
    },
    {
      "section": "frontmatter-toc",
      "title": "Table Of Contents",
      "pages": [5]
    },
    {
      "section": "chapter-1",
      "number": 1,
      "title": "The Arrival",
      "pages": [6, 7]
    },
    {
      "section": "chapter-2",
      "number": 2,
      "title": "The Gate",
      "pages": [8, 9, 10, 11]
    },
    ...
    {
      "section": "backmatter-index",
      "title": "Index",
      "pages": [340]
    },
    {
      "section": "backmatter-publisher-ad",
      "title": "Publisher Ad",
      "pages": [341]
    },
    {
      "section": "backmatter-colophon",
      "title": "Colophon",
      "pages": [342]
    },
    {
      "section": "unassigned",
      "title": "Unassigned",
      "pages": [3, 4]
    }
  ],
  "summary": {
    "total": 342,
    "kept": 318,
    "skipped": 24,
    "skipped_breakdown": {
      "blank": 8,
      "illustration only": 5,
      "scan-junk": 11
    }
  },
  "created_at": "2026-11-17T10:00:00Z"
}
```

## Format: EPUB Source

EPUBs don't have pages, so the ledger accounts for **items** (XHTML files, images, etc.):

```json
{
  "source_format": "epub",
  "source_file": "book.epub",
  "total_items": 45,
  "items": [
    {
      "item": "OEBPS/title.xhtml",
      "action": "kept",
      "reason": "title page",
      "section": "frontmatter-title",
      "narrated": false
    },
    {
      "item": "OEBPS/copyright.xhtml",
      "action": "kept",
      "reason": "copyright",
      "section": "frontmatter-copyright",
      "narrated": false
    },
    {
      "item": "OEBPS/toc.xhtml",
      "action": "kept",
      "reason": "table of contents",
      "section": "frontmatter-toc",
      "narrated": false
    },
    {
      "item": "OEBPS/chapter-001.xhtml",
      "action": "kept",
      "reason": "body text",
      "section": "chapter-1",
      "narrated": true
    },
    {
      "item": "OEBPS/chapter-002.xhtml",
      "action": "kept",
      "reason": "body text",
      "section": "chapter-2",
      "narrated": true
    },
    {
      "item": "OEBPS/images/castle.xhtml",
      "action": "skipped",
      "reason": "illustration only",
      "section": "chapter-3",
      "narrated": false
    },
    ...
  ],
  "structure": [
    {
      "section": "frontmatter-title",
      "title": "Title Page",
      "items": ["OEBPS/title.xhtml"]
    },
    {
      "section": "frontmatter-copyright",
      "title": "Copyright",
      "items": ["OEBPS/copyright.xhtml"]
    },
    {
      "section": "frontmatter-toc",
      "title": "Table Of Contents",
      "items": ["OEBPS/toc.xhtml"]
    },
    {
      "section": "chapter-1",
      "number": 1,
      "title": "The Arrival",
      "items": ["OEBPS/chapter-001.xhtml"]
    },
    ...
  ],
  "summary": {
    "total": 45,
    "kept": 38,
    "skipped": 7,
    "skipped_breakdown": {
      "blank": 2,
      "illustration only": 5
    }
  },
  "created_at": "2026-11-17T10:00:00Z"
}
```

## Field Definitions

### Page/Item Entry

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `page` or `item` | int/string | Yes | Page number (PDF) or item path (EPUB) |
| `action` | string | Yes | `kept` or `skipped` |
| `reason` | string | Yes | Human-readable explanation |
| `section` | string | Yes | Section ID (e.g., `frontmatter-title`, `chapter-1`, `section-preface`, `backmatter-index`) |
| `narrated` | boolean | No | Whether the page/item is included in `script.json` (prep emits this on every entry; issue #257) |
| `note` | string | No | Additional context (optional) |

### Action Values

| Action | Meaning |
|--------|---------|
| `kept` | Content included in the output EPUB (may still be non-narrated) |
| `skipped` | Intentionally excluded, with documented reason |

`kept` controls EPUB inclusion; `narrated` controls audiobook narration.
Non-spoken frontmatter/backmatter (title page, copyright, TOC, indexes,
bibliography, etc.) are `action: kept` with `narrated: false`: they ship as
proper EPUB sections but are omitted from `script.json`. Spoken frontmatter
such as dedication and epigraph is both kept and narrated.

### Reason Values

This is the complete set of `reason` strings emitted by prep classification
and frontmatter labeling.

| Reason | Description |
|--------|-------------|
| `title page` | Book title, author |
| `copyright` | Legal/copyright information |
| `dedication` | Dedication page |
| `table of contents` | TOC |
| `epigraph` | Epigraph page (quote with attribution) |
| `body text` | Main narrative content |
| `chapter heading` | Chapter title/number |
| `backmatter` | Backmatter heading detected by the page classifier |
| `acknowledgments` | Author's acknowledgments |
| `bibliography` | References/bibliography |
| `index` | Index pages |
| `glossary` | Glossary |
| `about the author` | About the author/narrator page |
| `colophon` | Production information |
| `publisher ad` | Advertising content |
| `blank` | Empty page |
| `illustration only` | Image-only page |
| `scan-junk` | Leading scan/library utility page, skipped before frontmatter detection |
| `unclassified-frontmatter` | Short pre-TOC leaf that both the deterministic frontmatter rules and the optional LLM fallback left unclassified; skipped instead of left as an orphaned kept page (issue #316) |
| `frontmatter` | Fallback label for an unrecognized frontmatter/backmatter section |

### Section Values

Sections use the granular frontmatter/backmatter labels emitted by
`worker/prep/frontmatter.py`, detected chapter names from
`worker/prep/pdf_parser.py`, and `unassigned` from `worker/prep/page_ledger.py`.

| Section | Description |
|---------|-------------|
| `frontmatter-title` | Title page |
| `frontmatter-copyright` | Copyright page |
| `frontmatter-toc` | Table of contents |
| `frontmatter-dedication` | Dedication (spoken frontmatter) |
| `frontmatter-epigraph` | Epigraph (spoken frontmatter) |
| `backmatter-index` | Index |
| `backmatter-bibliography` | Bibliography/references |
| `backmatter-glossary` | Glossary |
| `backmatter-acknowledgments` | Acknowledgments |
| `backmatter-about-author` | About the author/narrator |
| `backmatter-colophon` | Colophon |
| `backmatter-publisher-ad` | Publisher advertisements / also-by pages |
| `chapter-N` | Numbered chapters (N = detected chapter number) |
| `section-{slug}` | Unnumbered named sections from their printed label (for example `section-preface`, `section-introduction`, `section-part-ii`, `section-appendix-a`) |
| `unassigned` | Pages outside every detected section (for example leading scan-junk pages or gaps before the first chapter) |

## Validation Rules

A page ledger is valid if and only if:

1. **Completeness**: `len(pages)` equals `total_pages` (PDF) or `len(items)` equals `total_items` (EPUB)
2. **No gaps**: PDF pages form one contiguous run with no gaps or duplicates (a mid-book range starting after page 1 is valid)
3. **Actions valid**: Every entry has `action` of `kept` or `skipped`
4. **Reasons present**: Every entry has a non-empty `reason`
5. **Sections present**: Every entry has a non-empty `section`
6. **Structure matches**: The `structure` array agrees with the individual entries:
   - every structure item's `pages` (PDF) or `items` (EPUB) list exists and every listed page/item is in the entries;
   - each listed page/item appears under the same `section` as its entry, appears in only one structure item, and is not duplicated;
   - every entry appears in `structure` under its entry's section (no missing section, page, or item);
   - wrong section labels, missing sections, wrong page ranges/counts, and out-of-range pages or unknown items fail validation.
7. **Summary accurate**: `summary.kept` and `summary.skipped` match the actual entry counts, and if `narrated` is present on an entry it is a boolean.

## Frontmatter Fallback Record (PDF)

For PDF sources, an optional top-level `frontmatter_fallback` object appears
on the ledger when the pre-TOC fallback (issue #316) classified or skipped
any page. It records the decisions that deterministic rules alone did not
make, so missed classifications stay visible:

```json
{
  "frontmatter_fallback": {
    "llm_reclassified": {"3": "frontmatter-epigraph"},
    "skipped_unclassified": [4]
  }
}
```

- `llm_reclassified`: pages (between the title page and the first contents
  page) that an optional LLM call classified into a frontmatter section; for
  spoken sections (`dedication`, `epigraph`) the page text is the LLM's clean
  reading.
- `skipped_unclassified`: short pre-TOC leaves still unclassified after both
  passes, recorded as `action: skipped` with `reason:
  unclassified-frontmatter` instead of being left as orphaned kept pages.
  The key is absent when the fallback decided nothing. The same record is
  carried in `manifest.statistics.frontmatter_fallback`.

## Validation Code (Reference)

```python
def validate_page_ledger(ledger, source_page_count):
    errors = []

    if ledger["source_format"] == "pdf":
        entries = ledger.get("pages", [])
        entry_key = "page"
        expected_count = source_page_count
    else:
        entries = ledger.get("items", [])
        entry_key = "item"
        expected_count = ledger.get("total_items", len(entries))

    # 1. Completeness
    if len(entries) != expected_count:
        errors.append(f"Expected {expected_count} entries, got {len(entries)}")

    # 2. No gaps (PDF only)
    if ledger["source_format"] == "pdf":
        page_numbers = [e["page"] for e in entries]
        if page_numbers:
            first = min(page_numbers)
            if sorted(page_numbers) != list(range(first, first + expected_count)):
                errors.append("Page numbers have gaps or duplicates")

    # 3-5. Field validation
    for e in entries:
        if e["action"] not in ("kept", "skipped"):
            errors.append(f"Invalid action: {e['action']}")
        if not e.get("reason"):
            errors.append(f"Missing reason for {entry_key} {e[entry_key]}")
        if not e.get("section"):
            errors.append(f"Missing section for {entry_key} {e[entry_key]}")
        if "narrated" in e and not isinstance(e["narrated"], bool):
            errors.append(f"Invalid narrated flag for {entry_key} {e[entry_key]}")

    # 6. Structure matches (see _validate_structure)
    errors.extend(_validate_structure(entries, entry_key, ledger))

    # 7. Summary accuracy
    summary = ledger.get("summary", {})
    kept = sum(1 for e in entries if e["action"] == "kept")
    skipped = sum(1 for e in entries if e["action"] == "skipped")
    if summary.get("kept") != kept:
        errors.append(f"Summary kept ({summary.get('kept')}) != actual ({kept})")
    if summary.get("skipped") != skipped:
        errors.append(f"Summary skipped ({summary.get('skipped')}) != actual ({skipped})")

    return errors
```
