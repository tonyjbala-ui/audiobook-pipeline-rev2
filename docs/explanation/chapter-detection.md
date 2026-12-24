# Chapter Detection Cascade

Prep turns raw pages into chapter boundaries with a 3-tier evidence cascade
implemented in `worker/prep/pdf_parser.py` and `worker/prep/structure.py`
(issue #39). The strongest available structural signal wins, and weaker tiers
fill gaps instead of overriding cleaner evidence.

## Tier 1 — PDF outline / bookmarks

`parse_pdf()` reads `doc.get_toc()` (PyMuPDF bookmarks) and maps each entry to
a logical page, returning the list as `doc["outline"]`. On a 2-up spread one
physical page becomes two logical pages; the outline title is matched against
both halves' text so the entry lands on the side that carries its heading
(falling back to the left half). `detect_chapters()` passes the outline to
`structure.find_headings()`.

A real outline is used as the primary chapter boundary signal when it has 3+
chapter-like entries spanning 3+ distinct logical pages and each target page
carries body text. Navigation/backmatter rows (Contents, Title Page, List of
Illustrations, Index, Bibliography, Glossary, ...) are filtered out.

## Tier 2 — Printed TOC + folio-to-PDF-page offset alignment

Printed TOC pages are classified as `frontmatter-toc` and excluded from the
heading scan. `structure.parse_toc_entries()` extracts title/page rows from
dot-leader TOCs and columnar TOCs (for example `CHAPTER 4` / title / `28` or
`Introduction` / `5`), filtering non-chapter rows such as List of
Illustrations, Index, Bibliography, Glossary, and Table of Contents.

TOC reconciliation ALWAYS runs alongside in-body heading detection — it is not
gated on the absence of `CHAPTER N` headings. The reconciler:

1. Matches in-body headings (and unnumbered labels such as Introduction) to
   TOC rows; the cleaner printed TOC title replaces a noisy or OCR-truncated
   body title, while a TOC row that is only `Chapter N` or a bare section
   label does not replace a substantive body title.
2. Computes the folio offset `delta = pdf_page - printed_page` by consensus
   (mode/median, tolerating ±1–2 pages) from matched heading anchors and
   printed running-header/footer folio numbers. Two disagreeing anchors make
   the offset unreliable.
3. For each unresolved TOC row with a printed page, jumps to
   `printed_page + delta`, searches a ±2-page window for a fuzzy title match,
   then for a section break, and finally falls back to the top of the aligned
   page if the heading is unreadable. Mapped pages must be monotonic and must
   not steal a page already claimed by another TOC entry.
4. If the offset is unavailable or unreliable, falls back to scanning the
   body for standalone heading lines matching the remaining TOC titles.

## Tier 3 — In-body headings + layout geometry

When there is no outline and no printed TOC to reconcile, `find_headings()`
keeps the in-body detectors: `CHAPTER`/`Lesson`/numbered headings with OCR
damage tolerance, unnumbered sections (Introduction, Part I, Prologue,
Epilogue, ...), and bare Roman-numeral headings via `find_roman_headings()`.

On embedded-text PDFs that carry per-line geometry (`geom`: x, y, font size,
text from `pdf_parser._page_line_geom()`), `find_geometry_headings()` adds
typographic cues: font size relative to the weighted-median body size,
centered/indented x-position, and vertical gaps. It requires at least two
headings on distinct pages so a single display line never splits a book.

## Low-confidence escape hatch

If a printed TOC has 3+ entries and deterministic offset alignment, body-title
scanning, and section-break detection still leave entries unresolved, and an
LLM client is configured, prep makes ONE targeted LLM call containing the TOC
entries and short candidate page-opening snippets. The model returns JSON
mapping entries to PDF pages; malformed or failed calls are logged and ignored
so deterministic results are never lost. With no LLM client, the deterministic
result is returned as-is.
