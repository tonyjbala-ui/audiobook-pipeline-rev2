# Book Package

The book package is the **output of the prep stage** and the **input to the TTS stage**. It is a voice-agnostic bundle that contains everything needed to produce an audiobook, except the voice itself.

## Structure

```
s3://bucket/packages/{job_id}/
├── book.epub              ← Clean, Kindle-ready EPUB
├── script.json            ← Base narrator script
├── page-ledger.json       ← Page parity manifest
├── cover.jpg              ← Cover art (extracted, found, or placeholder)
├── metadata.json          ← Book metadata (title, author, subject, etc.)
├── llm-analysis.json      ← LLM analysis (subject, tone, style/recipe notes)
├── cleanup-log.json       ← Per-page cleanup decisions
├── fidelity-report.json   ← Cleanup fidelity metrics
├── ocr-quality.json       ← Per-page OCR quality records
├── abbyy-quality.json     ← ABBYY quality summary (when ABBYY OCR was used)
├── generated-lexicon.json ← System-generated pronunciation lexicon (JSON glossary, #352)
├── lexicon.pls           ← Optional operator override pronunciation lexicon (W3C PLS 1.0, #352)
├── lexicon.json          ← Optional operator override pronunciation lexicon (JSON glossary, #352)
└── manifest.json          ← Package metadata, artifacts, checksums, validation
```

There is no `images/` directory or `artifacts.images` entry: extracted
figures are out of scope for the package contract. Cover art is embedded in
`book.epub` (`OEBPS/cover.jpg` / `OEBPS/cover.xhtml`) and also stored as the
top-level `cover.jpg`.

## Manifest

```json
{
  "package_id": "uuid",
  "job_id": "uuid",
  "version": "1.0",
  "created_at": "2026-11-17T10:05:00Z",
  "quality_profile": "high",
  "source": {
    "format": "pdf",
    "url": "s3://bucket/inputs/{job_id}/source.pdf",
    "page_count": 342
  },
  "book": {
    "title": "The Castle",
    "author": "Jane Doe",
    "language": "en"
  },
  "cover": {
    "source": "extracted"
  },
  "artifacts": {
    "epub": "book.epub",
    "script": "script.json",
    "page_ledger": "page-ledger.json",
    "cover": "cover.jpg",
    "metadata": "metadata.json",
    "llm_analysis": "llm-analysis.json",
    "cleanup_log": "cleanup-log.json",
    "fidelity_report": "fidelity-report.json",
    "ocr_quality": "ocr-quality.json",
    "abbyy_quality": "abbyy-quality.json"
  },
  "checksums": {
    "book.epub": "sha256-hex",
    "script.json": "sha256-hex",
    "page-ledger.json": "sha256-hex",
    "cover.jpg": "sha256-hex",
    "metadata.json": "sha256-hex",
    "llm-analysis.json": "sha256-hex",
    "cleanup-log.json": "sha256-hex",
    "fidelity-report.json": "sha256-hex",
    "ocr-quality.json": "sha256-hex",
    "abbyy-quality.json": "sha256-hex"
  },
  "statistics": {
    "total_pages": 342,
    "kept_pages": 318,
    "skipped_pages": 24,
    "total_segments": 1250,
    "total_chapters": 12,
    "word_count": 85000,
    "frontmatter_fallback": {
      "llm_reclassified": {},
      "skipped_unclassified": [3]
    },
    "cleanup_fidelity": {
      "changes_kept": 14,
      "changes_reverted": 3,
      "low_conf_word_sites": 2,
      "declared_word_sites": 41,
      "fragment_completions_applied": 1,
      "joined_words_applied": 0,
      "engine_flagged_sites": 4,
      "unattributed_changes": 0
    }
  },
  "validation": {
    "page_parity": true,
    "epub_valid": true,
    "script_valid": true,
    "abbyy_used": false,
    "ocr_used": true,
    "validated_at": "2026-11-17T10:05:00Z"
  }
}
```

- `source` carries `format`, `url`, and `page_count`; it does not carry a
  `file` field.
- `cover.source` is one of `extracted`, `searched`, or `placeholder` (see
  [Cover Art](#cover-art)).
- `artifacts` maps logical artifact names to the top-level package filenames,
  and `checksums` stores the SHA-256 of every package file except
  `manifest.json`. `abbyy_quality` / `abbyy-quality.json` appears only when
  ABBYY quality data or an ABBYY run was present.
- `statistics` carries the fields above plus `cleanup_fidelity` counters.
  `frontmatter_fallback` records the pre-TOC fallback decisions of the prep
  run (`llm_reclassified`, `skipped_unclassified`; empty when nothing fired —
  see [Page Ledger](page-ledger.md)).
  The estimated duration is not in the manifest; read
  `metadata.estimated_duration_minutes` from `script.json`.
- `validation` records the prep-side flags actually computed before
  packaging. Cross-reference, chapter-consistency, manifest, and checksum
  checks are enforced by the package-contract gate (see [Validation](#validation)).

## Cover Art

The cover art is part of the book package, produced by the prep worker's
cover cascade and always stored as `cover.jpg`:

1. **Extract from source** (`extracted`): Try to extract the cover image from
   the PDF/EPUB.
2. **Search the internet** (`searched`): If not found in the source, search
   Open Library for the book's cover by title and author.
3. **Generate placeholder** (`placeholder`): If not found, generate a
   placeholder cover from the title and author.

The winning source is recorded as `manifest.cover.source`. The generated
`cover.jpg` is also embedded in `book.epub` by `epub_builder.py`.

## Metadata

The `metadata.json` file contains the book's metadata, extracted or found by
the prep worker:

```json
{
  "title": "The Castle",
  "author": "Jane Doe",
  "subject": "A mystery set in a remote castle",
  "language": "en",
  "isbn": null,
  "year": "2026",
  "publisher": null
}
```

Metadata extraction is best-effort; enrichment fields (`isbn`, `year`,
`publisher`) are populated only when found. The metadata contract does not
include `genre` or `description` fields.

**Metadata extraction strategy:**
1. Extract from PDF/EPUB metadata (PyMuPDF `doc.metadata`, XMP stream)
2. Extract ISBN from the first 10-15 pages, look up metadata via isbnlib (Google Books, Open Library)
3. First-page typography/text analysis for title and author
4. Open Library search by title + author when extraction fails

## LLM Analysis

The `llm-analysis.json` file contains the LLM's analysis of the book:

```json
{
  "subject_summary": "A mystery novel set in a remote castle on the Scottish Highlands. The protagonist, a detective, investigates a series of disappearances.",
  "author_tone": "The author's tone is dark and atmospheric, with a slow build of tension. The prose is literary and descriptive, with long sentences and rich imagery.",
  "narration_style_recommendations": [
    {
      "style": "noir-mystery",
      "reason": "The dark, atmospheric tone and slow build of tension suit a noir-mystery narration style with a slow, gravelly delivery.",
      "confidence": "high"
    }
  ],
  "suggested_voice_recipes": [
    {
      "recipe": "narrator-deep-male-v2",
      "style": "noir-mystery",
      "reason": "A deep male voice with a noir-mystery style would complement the dark, atmospheric tone."
    }
  ],
  "chapters": [
    {
      "section": "chapter-1",
      "title": "The Arrival",
      "start_page": 6,
      "summary": "The detective arrives at the castle.",
      "tone_note": "Quiet tension with long descriptive passages."
    }
  ]
}
```

`chapters` is the optional per-chapter summary/tone enrichment; failed or
skipped chapter analysis leaves it empty. The coordinator currently
presence-checks `llm-analysis.json` at convert admission; it does not read
the analysis contents to suggest voice recipes, and there is no
recipe-suggestion endpoint.

## Other Package Artifacts

- `cleanup-log.json` — per-page cleanup decision records (kept/reverted
  changes and verification state).
- `fidelity-report.json` — book-level cleanup fidelity counters, including
  declared unknown word sites and unattributed-change invariant.
- `ocr-quality.json` — per-page OCR quality records.
- `abbyy-quality.json` — ABBYY quality summaries, written conditionally when
  ABBYY OCR was used.
- `declared-inventory.json` — every distinct non-dictionary site in the
  shipped text, with page, token, occurrence positions, damage class and
  per-word OCR confidence where the source exposes it. Digit-mixed tokens are
  visible. Words found in any declared language's list are excluded, so the
  author's British spellings and foreign-language passages never enter the
  damage queue.
- `adjudication.json` — two independent Tesseract readings of each declared
  site and kept repair, and the resulting `confirmed`, `contradicted` or
  `unknown` verdict. Born-digital sources (EPUB/DOCX) have no page raster to
  read, so the file records `"applicable": false` with no verdicts. A
  contradicted repair is reverted and logged in `cleanup-log.json`.
- `generated-lexicon.json` — the system-generated per-book pronunciation
  lexicon (#352), in the JSON glossary format `recipe/common/lexicon.py`
  consumes. Prep selects candidates only from `declared-inventory.json`
  (alphabetic dictionary-miss sites), runs one or more LLM calls over those
  candidates with book context using the job's coordinator-owned LLM endpoint,
  and writes proposed alias respellings and phonemes where reliably producible.
  Its `report` array records generation-time drops/skips (including
  `llm_unavailable` when no endpoint answers); these never fail the prep job.
  Generation is best-effort, not a publication requirement: the artifact is
  optional in the package contract.
- `lexicon.pls` / `lexicon.json` — optional operator-authored override
  pronunciation lexicons (W3C PLS 1.0 and JSON glossary forms; #352). Absence is
  the normal path. When present, override entries win over generated entries
  for the same grapheme and keep fail-loud validation. All three lexicon files
  are admitted as optional package artifacts and consumed only by the recipe's
  performance layer: entries become the annotated script's pronunciation
  component, the clean script and EPUB are never edited, and engine uptake is
  declared per recipe in `engine/capabilities.yaml` (`pronunciation:`).

## EPUB Requirements

The EPUB in the book package must be:

- Valid EPUB 3.0+
- Kindle-compatible (no proprietary extensions)
- Clean structure (proper `<nav>`, `<section>`, headings)
- No scanner artifacts or garbage content
- Table of contents matching the actual chapter structure
- One contents facility: `nav.xhtml` and `toc.ncx` list the sections. The
  OCR'd printed contents page is not shipped; its dot leaders, running
  headers, folios and registered-mark noise never reach rendered paragraphs.

Non-narrated frontmatter/backmatter sections remain in the EPUB as proper
sections even though they are absent from `script.json` (issue #257).

## Script Requirements

See [narrator-script.md](narrator-script.md) for the full format.

## Page Ledger Requirements

See [page-ledger.md](page-ledger.md) for the full format.

## Validation

Before a book package is marked complete, the prep worker and the shared
package-contract gate validate:

1. **Page parity**: The page ledger accounts for every page/item in the source, has consistent entries and summary counts, and its `structure` matches the individual entries.
2. **EPUB validity**: `book.epub` opens without errors, is valid XML, and has the required EPUB structure/metadata.
3. **Script validity**: All segments have unique IDs, non-empty text, and valid source references; every chapter has at least one segment.
4. **Cross-references**:
   - Every `source_ref` in `script.json` resolves in `page-ledger.json`.
   - Every kept **narrated** page/item in the ledger is referenced by a script segment or chapter range.
   - Kept non-narrated frontmatter/backmatter pages/items are accounted for by the page ledger and EPUB; they need not appear in `script.json`.
5. **Chapter consistency**: Narrated chapter count, order, and titles agree across `book.epub`, `script.json`, and `page-ledger.json`. Non-narrated frontmatter/backmatter sections in `book.epub` and the ledger are expected and excluded from parity with `script.json`.
6. **Manifest/artifact integrity**: Required/conditional artifacts for the quality profile are present, listed in `artifacts`, and match their recorded SHA-256 checksums; JSON artifacts parse.
   Optional `generated-lexicon.json` / `lexicon.pls` / `lexicon.json` artifacts
   are integrity-checked when present; the recipe validates their entries
   against `script.json` before synthesis. Operator override entries fail loudly
   on entries that match nothing, conflict, fail word validation, or cannot be
   honored by the recipe engine; generated entries failing validation are
   dropped with a report entry and never fail the job.
7. **Publication quality bar**: `quality_gate.evaluate` reads `book.epub`, `declared-inventory.json`, `adjudication.json` and `cleanup-log.json`. It computes `unattributed_changes` from kept repairs without a confirmed verdict, counts declared sites with no verdict or a contradicted verdict as typos when raster adjudication applies (the signal defaults to applicable when absent), and does not count no-verdict sites when the source declares `"applicable": false` (born-digital EPUB/DOCX). Unknown verdicts keep their existing non-typo behavior at site level. It also scans the XHTML for scanner debris. A book fails with `quality_bar_failed` when typos exceed `validation.quality_bar.max_minor_typos` (3), when garbage is present and `allow_garbage` is false, when a kept repair has no verdict, or when a contradicted proposal was not reverted. Errors name the failing sites. The prep worker runs this gate before any upload and before `/complete`; it is not part of convert admission.

If any validation fails, the job is marked `failed` with detailed error
messages, nothing is uploaded, and the coordinator's admission gate rejects
the package before a convert job is queued.

## Consumption by TTS Workers

TTS workers consume the book package as follows:

1. Download the package from S3
2. Read `manifest.json` to understand the package
3. Read `script.json` to get the text to narrate — its clean segment text is
   also the word-count authority for the recipe's duration-vs-word-count QC
   gate (annotations and pronunciation respellings never change the count)
4. Read `cover.jpg` for the cover art
5. Read `metadata.json` for the book metadata
6. Read optional `generated-lexicon.json` plus any optional operator override
   `lexicon.pls` / `lexicon.json`, validate entries against the clean script,
   and render readings only in the TTS performance layer per the recipe's
   declared `pronunciation` uptake (never edit `script.json` or `book.epub`).
   Override entries win and fail loud; generated entries failing validation
   are dropped with a report entry
7. Apply the voice recipe and performance style to each segment
8. Produce the audiobook package

The TTS worker does **not** need the EPUB or page ledger for audio generation. Those are for the reader and the audit trail, respectively.
