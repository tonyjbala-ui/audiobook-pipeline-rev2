# Dictionary process

The dictionary is one shared measure, not three. Three languages are supported:
English (`eng` → Debian `wamerican-large`), German (`deu` → `wngerman`) and
Spanish (`spa` → `wspanish`). The lists are installed by
`deploy/worker-prep.Dockerfile:7-9` ("the page-quality dictionary", comment at
`deploy/worker-prep.Dockerfile:11-13`) and are declared by
`worker/prep/dicts.py:1-11` — one source of truth, no second list anywhere.

## Where the list comes from

`worker/prep/dicts.py` reads the lists from `AUDIOBOOK_DICT_DIR` (falling back to
`STAGE1_DICT_DIR`, then `/usr/share/dict`). The set of supported languages is
`LANGUAGES = ("eng", "deu", "spa")` and the file mapping is
`FILES = {"eng": "american-english-large", "deu": "ngerman", "spa": "spanish"}`.
`normalize_language()` maps 639-1/BCP-47 tags (`en`, `EN`, `pt-BR`-style
variants) to the internal code; unsupported codes raise `ValueError`.

## Where the dictionary is used

- **Page quality gate** (`worker/prep/pdf_parser.py:88,101` and
  `worker/prep/ocr_cleanup.py:148`): language choice and the share of a text's
  words found in the language's list — `dicts.share(text, lang)` and
  `dicts.shares(text)`. A below-threshold share fails the gate. Scanned pages
  carrying an embedded OCR text layer (full-page raster backing + text) are
  classified as `embedded-ocr`, not born-digital `text-layer`, so their
  degraded tokens are eligible for re-OCR and LLM repair with
  verify-and-revert (#328).
- **Cross-page hyphen repair** (`worker/prep/cleanup.py`,
  `join_cross_page_hyphens` and `is_dictionary_word()`): a hyphen fragment on
  a page-final line joins only when the joined word is in the list — otherwise
  both pages keep their text and the skip is logged (#218/#226).
- **Word-level declaration** (`worker/prep/ocr_cleanup.py:358`,
  `declare_page_words`): every non-dictionary word in shipped text is declared
  for the fidelity report (#68) — never rewritten silently.
- **Fragment completion** (`worker/prep/ocr_cleanup.py:403`,
  `repair_fragment_completions`): a declared fragment word on an OCR-eligible
  page (Tesseract OCR or scanned embedded OCR) is repaired in place iff it is
  a strict prefix of EXACTLY ONE dictionary word (#70).
- **Joined-word repair** (`worker/prep/ocr_cleanup.py:533`,
  `repair_joined_words`): a declared word on an OCR-eligible page is repaired
  in place iff it has EXACTLY ONE book-witnessed full decomposition into
  dictionary words (#72).
- **LLM repair with verify-and-revert** (`worker/prep/pdf_parser.py`,
  `worker/prep/ocr_cleanup.py`, `worker/prep/worker.py`): scanned embedded-OCR
  pages flagged by the quality gate or `word-site-check` go through LLM cleanup
  and defect-attributed verification; born-digital `text-layer` pages keep the
  conservative refusal so author-intended non-dictionary words are never
  rewritten (#328). Empty/broken LLM replies keep the original text and record
  a `failure_reason` in `cleanup-log.json`.
- **Spaced-letter segmentation** (`worker/prep/textutils.py`,
  `collapse_spaced_letters`): the a/an-form of a run of letter-separated
  tokens is segmented using the distro list (with pyspellchecker's bundled
  English corpus when present); a missing list raises
  `SpacedLetterDictionaryError` and fails the job.

## Failure behaviour

An absent or unreadable dictionary is a **failed job**, not a silent skip:
every dictionary-consumer site raises `DictionaryUnavailableError` naming the
missing list, and the prep job fails closed with a package that is never
published (#227). An unreadable list (e.g. `chmod 000`) raises the same
named error with page and fragment context — never a raw `PermissionError`
(#228). There is no `known() -> True` fallback: every lookup either returns a
real decision or fails loudly.
