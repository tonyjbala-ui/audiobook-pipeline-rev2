# Prep Worker

CPU worker that ingests PDFs, EPUBs, and DOCX files and produces book packages.

## Purpose

The prep worker claims jobs from the Redis `prep:pending` queue (BLMOVE into `prep:processing`), processes the source document, and writes a book package to local storage or S3. The package contains a clean EPUB, narrator script, page ledger, cover art, metadata, and LLM analysis.

## Implementation status

Implemented (local `file://` and S3 modes: uploads use presigned PUTs when the queue message carries an `s3://` prefix). Parsing (PDF, EPUB, and DOCX), page ledger, narrator script, EPUB assembly, cover extraction/search, metadata enrichment (ISBN lookup), and LLM analysis are all implemented in-tree. The worker Dockerfile is at `deploy/worker-prep.Dockerfile` and is built at node install.

## How it runs

The supervisor JIT-starts the prep worker container when there is work on the `prep` queue. The container runs:

```bash
python -m worker.prep.worker
```

The worker reads `config/worker-prep.yaml` (path overridable via `PREP_WORKER_CONFIG`). Key config values:

- `redis.*`: Redis connection for the job queue
- `coordinator.url` and `coordinator.api_key`: for registration, heartbeats, completion reports, and fetching the coordinator-served voice manifest at `GET /api/v1/recipes` (#303); recommendations fail closed when that manifest is unavailable
- `storage.root`: local storage root (default `/var/lib/audiobook`)
- LLM config from the claimed job: the coordinator resolves the active/default (or per-job `llm_endpoint`) endpoint and the worker builds `LLMClient` from that claim payload, sending `model` and `reasoning_effort` when set (#327)

## Processing stages

1. **Ingestion**: reads the source document from the job's `input_url` — a `file://` URL, absolute path, or `s3://` URI fetched via claim-bound presigned GETs
2. **Parsing**: PyMuPDF for PDF (including PDF outline/bookmarks mapped to logical pages), built-in parser for EPUB and DOCX
3. **Chapter structure**: 3-tier detection cascade — PDF outline, then printed TOC reconciled by folio-to-PDF-page offset alignment, then in-body headings plus layout-geometry cues; see [chapter-detection.md](../../docs/explanation/chapter-detection.md)
4. **Normalization**: strips running headers/footers, repairs hyphenations, reconstructs paragraphs (PDF only). Tunable via `normalization:` config or per-job `metadata.normalization` overrides — see [TUNING.md](TUNING.md).
5. **Classification**: classifies each page (body text, TOC, front matter, etc.)
6. **Cover art**: extracts from source, searches Open Library, or generates a placeholder
7. **Metadata**: extracts from source, scans for ISBN, enriches via Open Library
8. **LLM analysis**: subject summary, tone analysis, style recommendations (required by default; register the endpoint on the coordinator with `POST /api/v1/llm-endpoints` — the coordinator fails job submission fast when no usable endpoint is configured)
9. **Package assembly**: builds EPUB, script, ledger, and writes all files to `packages/{job_id}/`

## File layout

```
worker/prep/
├── worker.py                  ← Main worker loop (Redis BLMOVE job claiming)
├── pdf_parser.py              ← PDF parsing with PyMuPDF
├── epub_parser.py             ← EPUB parsing
├── ocr.py                     ← OCR extraction (Tesseract)
├── cleanup.py                 ← Text normalization pipeline
├── pageparts.py               ← Header/footer/paragraph detection helpers
├── normalization_settings.py  ← Normalization settings dataclass
├── ocr_cleanup.py             ← LLM-based OCR quality cleanup
├── page_ledger.py             ← Page ledger build and validation
├── narrator_script.py         ← Narrator script build and validation
├── epub_builder.py            ← Clean EPUB assembly
├── cover.py                   ← Cover extraction, Open Library search, placeholder
├── metadata_enrich.py         ← ISBN scanning and Open Library lookup
├── llm/
│   ├── analyzer.py            ← LLM analysis (subject, tone, style recommendations)
│   └── prompts.py             ← LLM prompt templates
├── TUNING.md                  ← Normalization tuning reference
└── tests/                     ← 23 test files
```

The tree above names the main modules; the directory also carries supporting
modules — `bookio.py`, `docx_parser.py`, `frontmatter.py`, `structure.py`,
`page_types.py`, `metadata_extract.py`, `abbyy_xml.py`, `dicts.py`,
`textutils.py`, `pdftext.py`, `treatise.py` — under the same root.

## Dependencies

- Python 3.11+
- PyMuPDF (PDF parsing)
- Pillow (cover art)
- numpy
- redis-py
- httpx
- PyYAML
- isbnlib (ISBN lookup)
- pytesseract (OCR)
- pyspellchecker (OCR cleanup)
- boto3 (S3 transfers)

## See also

- [Book Package](../../docs/reference/book-package.md)
- [Page Ledger](../../docs/reference/page-ledger.md)
- [Narrator Script](../../docs/reference/narrator-script.md)
