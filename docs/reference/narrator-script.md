# Narrator Script

The narrator script is the **base text** for TTS generation. It is voice-agnostic — no voice-specific markup, no engine-specific parameters. It contains only the text to be narrated, structured by chapter and segment.

## Purpose

- Provide a clean, structured text source for any TTS engine
- Maintain page/item references for traceability
- Support chapter/section navigation
- Enable segment-level processing (parallel TTS, retry failed segments)

## Format

```json
{
  "book_id": "book-123",
  "job_id": "uuid",
  "title": "The Castle",
  "author": "Jane Doe",
  "source_format": "pdf",
  "source_file": "book.pdf",
  "language": "en",
  "chapters": [
    {
      "chapter": 1,
      "title": "The Arrival",
      "section": "chapter-1",
      "source_ref": "pages 6-12",
      "segments": [
        {
          "id": "seg-002",
          "text": "Chapter One. The Arrival.",
          "source_ref": "page 6",
          "section": "chapter-1",
          "content_type": "header"
        },
        {
          "id": "seg-003",
          "text": "The castle loomed against the gray sky.",
          "source_ref": "page 6",
          "section": "chapter-1",
          "content_type": "author"
        },
        {
          "id": "seg-004",
          "text": "He paused at the gate, his hand resting on the hilt of his sword.",
          "source_ref": "page 6",
          "section": "chapter-1",
          "content_type": "author"
        }
      ]
    },
    {
      "chapter": 2,
      "title": "The Gate",
      "section": "chapter-2",
      "source_ref": "pages 13-25",
      "segments": [
        {
          "id": "seg-005",
          "text": "Chapter Two. The Gate.",
          "source_ref": "page 13",
          "section": "chapter-2",
          "content_type": "header"
        },
        {
          "id": "seg-006",
          "text": "The gate creaked open as he pushed against it.",
          "source_ref": "page 13",
          "section": "chapter-2",
          "content_type": "author"
        }
      ]
    }
  ],
  "opening_credits": [
    {
      "id": "seg-001",
      "text": "This is The Castle, written by Jane Doe.",
      "source_ref": "credits",
      "section": "opening-credits",
      "content_type": "credits"
    }
  ],
  "closing_credits": [
    {
      "id": "seg-007",
      "text": "This is the end of The Castle, written by Jane Doe.",
      "source_ref": "credits",
      "section": "closing-credits",
      "content_type": "credits"
    }
  ],
  "metadata": {
    "total_segments": 5,
    "total_chapters": 2,
    "total_pages": 342,
    "narrated_pages": 295,
    "estimated_word_count": 85000,
    "estimated_duration_minutes": 410,
    "created_at": "2026-11-17T10:00:00Z"
  }
}
```

## Field Definitions

### Top Level

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `book_id` | string | Yes | Unique book identifier |
| `job_id` | string | Yes | Job that produced this script |
| `title` | string | Yes | Book title |
| `author` | string | Yes | Author name |
| `source_format` | string | Yes | `pdf`, `epub`, or `docx` |
| `source_file` | string | Yes | Original filename |
| `language` | string | Yes | ISO 639-1 language code |
| `chapters` | array | Yes | Narrated chapter/section array |
| `opening_credits` | array | Yes | Opening credit segments |
| `closing_credits` | array | Yes | Closing credit segments |
| `metadata` | object | Yes | Statistics and timestamps |

### Chapter

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `chapter` | int | Yes | Chapter number (`0` for a spoken frontmatter section) |
| `title` | string | Yes | Chapter or section title |
| `section` | string | Yes | Section ID (matches page ledger) |
| `source_ref` | string | Yes | Page range or item reference |
| `segments` | array | Yes | Segment array |

### Segment

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `id` | string | Yes | Unique segment ID (e.g., `seg-001`) |
| `text` | string | Yes | Text to be narrated |
| `source_ref` | string | Yes | Page number or item path |
| `section` | string | Yes | Section ID |
| `content_type` | string | Yes | Type of content |

### Content Types

These are the content types the prep worker currently emits:

| Type | Description |
|------|-------------|
| `author` | Verbatim book text (body and spoken frontmatter prose) |
| `header` | Spoken chapter or section heading |
| `credits` | Opening/closing credits |

Additional content types (such as `epigraph` in #121) will be added only
when a real feature/recipe consumes them; the script does not emit
speculative types.

## Default Narration Policy

EPUB inclusion and audiobook narration are decoupled (issue #257). The page
ledger records both `action` (`kept`/`skipped`) and `narrated`; a page may be
`kept` in the EPUB while `narrated` is false and therefore absent from
`script.json`.

| Page classification | EPUB (`book.epub`) | Narrator script (`script.json`) |
|---------------------|--------------------|----------------------------------|
| Body text and chapter/section headings | Kept as chapter/section | Narrated (`author`/`header`) |
| Spoken frontmatter — preface, foreword, introduction, prologue, epilogue, dedication, epigraph | Kept as proper frontmatter/section | Narrated (`author`/`header`) |
| Non-spoken frontmatter — title page, copyright page, table of contents | Kept as proper frontmatter section | Excluded |
| Non-spoken backmatter — acknowledgments, bibliography, index, glossary, about the author, publisher ads, colophon | Kept as proper backmatter section | Excluded |
| Blank pages, illustration-only pages, scanner artifacts | Skipped | Excluded |

Examples in prose:

- **Kept and narrated**: body text, chapter headings, section headings
  (preface, foreword, introduction, prologue, epilogue), dedication,
  epigraphs.
- **Kept but not narrated**: title page, copyright page, table of contents,
  acknowledgments, bibliography, index, glossary, about the author,
  publisher ads, colophon.
- **Skipped from both**: blank pages, illustration-only pages, scan junk.
- **Not specially classified**: footnotes, endnotes, sidebars, and author's
  notes are kept and narrated as ordinary body text unless a page matches
  one of the non-spoken classifications above.

## Segment Granularity

Segments are typically **one to three sentences**. This granularity:

- Enables parallel TTS processing
- Allows retrying failed segments without redoing the whole chapter
- Provides fine-grained progress tracking
- Keeps individual TTS calls within optimal length limits

## What's NOT in the Script

The base script is deliberately minimal. It does **not** contain:

- Voice assignments (narrator, character voices)
- Pacing instructions (pauses, speed changes)
- Emphasis markup
- TTS engine-specific parameters
- Audio descriptions for illustrations
- Chapter breaks or timing information
- Non-spoken frontmatter/backmatter text (kept only in the EPUB and ledger)

These are added by the **voice recipe** at the TTS stage. The script is the raw material; the recipe is the instruction set.

## Validation Rules

1. Every segment has a unique `id`
2. Every segment has non-empty `text`
3. Every segment has a valid `source_ref` that exists in the page ledger
4. Every chapter has at least one segment
5. `metadata.total_segments` equals the actual count
6. Segment IDs are sequential (`seg-001`, `seg-002`, ...)
7. Every kept **narrated** page in the page ledger is referenced by a script
   segment or chapter range; kept non-narrated pages are verified in the page
   ledger and EPUB and are not required in `script.json`. The same package
   contract check runs inside `validate_script()` before the LLM analysis
   stage, so a coverage gap fails the job without burning analysis calls
   (issue #316).
8. A chapter's first body segment must not repeat its chapter title after a
   `header` segment. `validate_script()` reports a duplicate-title error when
   the opening body text is the title itself or starts with the title followed
   by a delimiter (`:`, `.`, `—`, `–`, `-`). Header-only chapters are valid.
