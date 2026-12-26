# Dictionary process

The dictionary is one shared measure, not a pile of lists. Five language lists
are installed in the prep image: English (`eng` → `wamerican-large`), British
English (`eng-gb` → `wbritish-large`), French (`fra` → `wfrench`), German
(`deu` → `wngerman`) and Spanish (`spa` → `wspanish`). They are installed by
`deploy/worker-prep.Dockerfile` in one apt layer, declared by
`worker/prep/dicts.py`, and opened lazily through the cached `_words` loader.
Tesseract language packs for the same languages live in the same layer; a
`+`-joined spec such as `eng+fra+deu` is normalized by
`worker/prep/ocr.py:52-71`. One source of truth, no second list anywhere.

## Just-in-time language admission

English is always first. `dicts.declared_languages()` reads operator-supplied
`metadata.languages`, which wins when known. When a book carries foreign
passages the operator did not declare, `dicts.detect_languages()` finds them
deterministically over the distinct declared vocabulary, not over the whole
book (PRINCIPLES 6). `LANGUAGE_SIGNALS` in `dicts.py` holds the diacritics and
function-word cues for each secondary language. `language_signals()` returns
candidate languages; only those lists are opened, and a language is confirmed
when a candidate token is actually in that list and not in English. Detection
and damage-queue admission use the same lists, so there is no classifier and
no second registry. Word lists are never downloaded at job time. A language
with a signal but no installed list raises `DictionaryUnavailableError`.

Dictionary admission protects shipped text. Tesseract still OCRs foreign spans
with the language spec it is given, so a combined `-l eng+fra+deu` second-pass
reading in `worker/prep/adjudication.py` is where recognition of those spans
improves.

## Where the list comes from

`worker/prep/dicts.py` reads the lists from `AUDIOBOOK_DICT_DIR` (falling back to
`STAGE1_DICT_DIR`, then `/usr/share/dict`). `LANGUAGES` and `FILES` in
`dicts.py` are the single definition of the supported codes and file names.
`normalize_language()` maps 639-1/BCP-47 tags (`en`, `EN`, `fr`, `fr-FR`-style
variants) to the internal code; an unreadable list fails closed and an
unsupported code raises `ValueError`.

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
- **Word-level declaration** (`worker/prep/ocr_cleanup.py:511`,
  `declare_page_words`): every non-dictionary word in shipped text is declared
  for the fidelity report (#68) — never rewritten silently.
- **Declared inventory** (`worker/prep/inventory.py`,
  `declared_inventory`): every distinct declared site is persisted in the
  package with occurrence positions, damage class and per-word OCR
  confidence. The tokenizer is digit-aware and excludes words found in any
  declared language's list (#336/#338).
- **Fragment completion** (`worker/prep/ocr_cleanup.py:556`,
  `repair_fragment_completions`): a declared fragment word on an OCR-eligible
  page (Tesseract OCR or scanned embedded OCR) is repaired in place iff it is
  a strict prefix of EXACTLY ONE dictionary word (#70).
- **Joined-word repair** (`worker/prep/ocr_cleanup.py:686`,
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
