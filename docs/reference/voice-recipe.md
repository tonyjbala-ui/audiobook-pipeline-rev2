# Voice Recipe

A voice recipe is a **self-contained bundle** that defines everything needed to produce a finished audiobook for a specific voice. It covers LLM annotation, TTS generation, audio mastering, and final packaging. It is deployable to any worker meeting the minimum hardware requirements and produces consistent, reproducible output.

## Purpose

- Ensure any worker produces identical output for the same input + recipe
- Encapsulate voice-specific parameters (model, engine, preprocessing)
- Encapsulate engine capabilities and annotation markup examples
- Encapsulate performance style prompts
- Encapsulate mastering parameters (EQ, compression, loudness, noise floor)
- Encapsulate packaging parameters (formats, codec, chapters, metadata, cover art)
- Enable versioning and rollback
- Support multiple TTS stacks (CosyVoice 3, Higgs V3, Piper, etc.)

## GPU-less API recipe (`openai-tts`, #188/#303)

The `openai-tts` recipe is the ONE GPU-less exception to the
GPU-or-fail rule (#103): synthesis runs through a pre-supplied
OpenAI-compatible `/v1/audio/speech` endpoint, so a GPU-less worker can
run convert. A job names the recipe from the coordinator manifest (for
example `voice_recipe: {"name": "openai-tts"}`); `engine == "api"` is the
only signal that a resolved recipe needs no GPU; everything else stays
GPU-or-fail.

The recipe declares `min_hardware.gpu: false`, `stack: openai-tts-api`, and
`model: {source: endpoint, id: fish_audio}`. The coordinator owns the live
TTS endpoint collection: an operator announces endpoints at
`POST /api/v1/tts-endpoints`, the coordinator interrogates `/v1/models` and
`/v1/audio/voices?model=...`, and enables recipes whose model is live in the
manifest at `GET /api/v1/recipes`. The endpoint, voice and credentials are
**not** in the recipe and not on the node — the coordinator hands the resolved
recipe and endpoint details to the worker on the authenticated claim response,
and the worker configures the recipe container with `TTS_API_*` env vars
(`TTS_API_BASE_URL`, `TTS_API_KEY`, `TTS_API_MODEL`, `TTS_API_VOICE`,
`TTS_API_RESPONSE_FORMAT` default `wav`, `TTS_API_TIMEOUT_SECONDS` default
`120`, optional `TTS_API_CHUNK_SIZE` when the endpoint declares a
`chunk_size` override). A GPU-less node keeps the `convert` queue while the
coordinator has a live endpoint model.

### Resilience, chunk sizing, and resumability (#362, #363)

- **Chunk sizing:** precedence is endpoint `chunk_size` (claim handoff to
  `TTS_API_CHUNK_SIZE`) > `recipe.yaml tts.chunk_size` > 1200 chars. The
  default was raised from 300 to 1200: field data (Snow-Shoe Thompson, 11,859
  words, one chapter) made 330+ calls at 300 chars and could not fit a
  Google Tier 1 100 req/day allowance; 1200 chars brings that book to roughly
  80-100 calls and stays under the 4096-char OpenAI speech input limit.
  Larger chunks improve call count/quota and seam prosody but lose more audio
  per failed call; per-chunk checkpoints and retry cap that loss. Fragments
  under `tts.min_chunk_chars` (default 35) merge into a neighbour chunk while
  the result stays within `min(tts.hard_max_chars, chunk_size +
  min_chunk_chars)` (`hard_max_chars` default 4096), and common abbreviations/initials
  (`Mr.`, `Dr.`, `U.S.`, `John A.`) do not force boundaries. The abbreviation
  guard is heuristic; a real sentence end after an abbreviation is kept with
  the next sentence, while the word-boundary split still enforces the size
  limit.
- **Retry/backoff:** HTTP 429 and 5xx responses retry up to
  `tts.retry.max_retries` (default 4 retries, 5 attempts) with capped
  exponential backoff (`base_delay_seconds` 1.0, `max_delay_seconds` 30.0),
  overridable via `TTS_API_MAX_RETRIES`, `TTS_API_RETRY_BASE_SECONDS`, and
  `TTS_API_RETRY_MAX_SECONDS`. A valid `Retry-After` header (seconds or
  HTTP-date) is honored exactly; non-transient 4xx is not retried. Exhaustion
  fails loudly with status, attempts, max retries, last Retry-After/backoff,
  and body detail.
- **Per-chunk checkpoints:** each completed chunk is written atomically to
  `CHECKPOINT_DIR/chapter-NNN-chunk-IIII-<hash>.wav`; the hash covers chunk
  text and audio-determining config (model, voice, base URL, response format,
  sample rate). Resume skips completed chunks and never re-calls them; stale
  hashes are invalidated loudly and only affected chunks are re-called. The
  flat `chapter-*.wav` names ride the existing worker checkpoint
  persistence/restore. When a chapter masters, chunks roll up into mastered
  `chapter-NNN.wav` and are removed; existing chapter checkpoints still load
  and orphan chunk files are cleaned.

## Storage

Voice recipes live in a **separate git repo** from the pipeline code. This enables both systems to iterate independently.

The recipe **schema** is fixed and versioned. The schema is defined in this repo's docs. Individual recipes conform to the schema and are versioned independently in their own repo.

| Asset | Location |
|-------|----------|
| Recipe source (yaml, scripts, Dockerfile) | Separate git repo |
| Built Docker images | Docker registry (pinned by digest) |
| Model weights | S3 or HuggingFace (checksummed) |
| base.wav samples | With recipe (Git LFS or S3) |

## Structure

```
voice-recipe/
├── recipe.yaml              ← Metadata + instructions
├── base.wav                 ← Reference voice sample (if needed)
├── model/                   ← Model weights (or pointer)
│   ├── model.bin
│   └── config.json
├── engine/
│   ├── capabilities.yaml    ← Engine capabilities (prosody, emotion, pauses, emphasis)
│   ├── markup-examples.md   ← Examples of annotation markup for this engine
│   └── annotation-prompt.j2 ← LLM prompt template for annotation
├── styles/
│   ├── neutral.j2           ← Performance style prompt: neutral narration
│   ├── childrens-story.j2   ← Performance style prompt: children's story
│   ├── noir-mystery.j2      ← Performance style prompt: noir mystery
│   └── action-thriller.j2   ← Performance style prompt: action thriller
├── mastering-chain.yaml     ← DSP chain configuration
├── packaging.yaml           ← M4B/MP3 packaging configuration
├── Dockerfile               ← Exact runtime environment (TTS + LLM + FFmpeg + tools)
└── checksums.sha256         ← Verify integrity
```

## Recipe YAML

```yaml
name: "narrator-deep-male-v2"
version: "2.1.0"
stack: "cosyvoice3"        # TTS engine: cosyvoice3, higgs-v3, piper, etc.

# Hardware requirements
min_hardware:
  gpu: true
  vram_gb: 8
  ram_gb: 16
  disk_gb: 20

# Model source
model:
  source: "huggingface"
  repo: "myorg/deep-male-voice"
  revision: "abc123def"
  files:
    - "model.bin"
    - "config.json"
  checksum: "sha256:abc123..."

# Engine capabilities and annotation
engine:
  capabilities: "engine/capabilities.yaml"
  markup_examples: "engine/markup-examples.md"
  annotation_prompt: "engine/annotation-prompt.j2"
  chunk_size: "paragraph"    # paragraph, or sentence_count with value

# Performance styles
styles:
  - name: "neutral"
    description: "Even delivery, neutral tone, conversational register"
    prompt: "styles/neutral.j2"
    
  - name: "childrens-story"
    description: "Bright, energetic, playful tone, light mood"
    prompt: "styles/childrens-story.j2"
    
  - name: "noir-mystery"
    description: "Slow, gravelly, ominous tone, dark mood, elevated register"
    prompt: "styles/noir-mystery.j2"
    
  - name: "action-thriller"
    description: "Fast-paced, intense, urgent tone, high energy"
    prompt: "styles/action-thriller.j2"

# TTS parameters
tts:
  sample_rate: 44100
  bitrate: "192k"
  format: "mp3"
  chunk_size: 300           # Characters per TTS call
  overlap_ms: 200           # Crossfade between chunks

# Mastering chain (applied to TTS output before packaging)
mastering:
  config: "mastering-chain.yaml"
  target_rms_db: -20.0      # ACX target: -23 to -18 dB
  max_peak_db: -3.5         # True peak ceiling (safety margin below -3 dB)
  max_noise_floor_db: -60   # ACX requirement: ≤ -60 dB RMS
  room_tone_ms:
    head: 1000              # 1–5 seconds of room tone at chapter start
    tail: 3000              # 1–5 seconds of room tone at chapter end

# Packaging (final audiobook assembly)
packaging:
  config: "packaging.yaml"
  formats:
    - type: "m4b"           # For direct playback (Apple Music, VLC, Google)
      codec: "aac"
      bitrate: "96k"
      chapters:
        style: "both"       # quicktime (Apple Books), nero (VLC/Android), or both
        read_header: true   # Read chapter title aloud at start of each chapter
    - type: "mp3"           # For platform submission (Spotify, ACX)
      codec: "mp3"
      bitrate: "192k"
      cbr: true
  metadata:
    template: "metadata-template.j2"  # Jinja2 template for metadata
  cover_art:
    required: true
    min_size: 600           # Minimum square pixels
    max_size: 1400
    format: "jpeg"

# Quality control
qc:
  reference_hash: "sha256:abc123..."
  acx_compliant: true       # Run full ACX spec check before accepting
  wpm_band:                 # Finished audio duration vs clean script words
    min_wpm: 90             # Default 90; inclusive lower bound
    max_wpm: 220            # Default 220; inclusive upper bound

# Docker image (pre-built, versioned)
image:
  registry: "registry.example.com"
  repo: "audiobook/voice-deep-male-v2"
  tag: "2.1.0"
  digest: "sha256:def456..."
```

## Field Definitions

### Top Level

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | Yes | Human-readable voice name |
| `version` | string | Yes | Semantic version |
| `stack` | string | Yes | TTS engine identifier |

### min_hardware

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `gpu` | bool | Yes | Requires GPU |
| `vram_gb` | int | Yes | Minimum GPU VRAM |
| `ram_gb` | int | Yes | Minimum system RAM |
| `disk_gb` | int | Yes | Minimum disk space |

### model

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `source` | string | Yes | `huggingface`, `s3`, `url`, or `endpoint` for a coordinator-owned TTS endpoint model |
| `id` | string | endpoint only | Model id advertised by the endpoint (for example `fish_audio`); the recipe is enabled only while that model is live |
| `repo` | string | local only | Repository/URL |
| `revision` | string | No | Specific revision/commit |
| `files` | array | local only | Files to download |
| `checksum` | string | local only | SHA-256 of model files |

### engine

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `capabilities` | string | Yes | Path to engine capabilities YAML |
| `markup_examples` | string | Yes | Path to markup examples document |
| `annotation_prompt` | string | Yes | Path to LLM annotation prompt template |
| `chunk_size` | string | Yes | Chunking strategy: `paragraph` or `sentence_count` |

### Pronunciation lexicon uptake (#352)

Each recipe's `engine/capabilities.yaml` declares a `pronunciation` block so
uptake is explicit, never implied by text edits:

```yaml
pronunciation:
  phoneme:
    supported: true
    renderer: "angle_inline"          # "bracket_tokens" (CosyVoice) or "angle_inline" (IndexTTS)
    template: "<{word}|{reading}>"    # angle_inline only
    alphabets: ["cmu", "pinyin", "kana"]
  alias_respelling:
    supported: false
    reason: "phoneme path exists; alias-only entries are rejected loudly"
```

- **Per-book input:** prep writes a system-generated
  `generated-lexicon.json` from the declared inventory (candidates only, book
  context, job LLM endpoint; #352 generation half). Optional operator-authored
  `lexicon.pls` (W3C PLS 1.0) and/or `lexicon.json` (JSON glossary mapping or
  list of entries) are override files only: absence is the normal path, and
  override entries win over generated entries for the same grapheme. All three
  are optional top-level artifacts in the package contract. No per-recipe or
  global lexicon layer is defined.
- **Performance-layer only (principle 3):** entries are validated against the
  clean narrator script, compiled into the annotated script's `pronunciation`
  component (metadata keyed by segment ID and clean-script word span with a
  declared `uptake` record), and rendered only when the recipe composes TTS
  input. The clean script, book EPUB, and narrator script are never edited;
  cues never reach the EPUB.
- **Uptake:** if `phoneme.supported` is true, entries must supply a phoneme
  reading in a declared alphabet and it is rendered by the declared renderer
  (`bracket_tokens` wraps each phoneme token for CosyVoice; `angle_inline`
  renders `<word|reading>` for IndexTTS). Alias respelling is applied only
  when the engine declares no phoneme path and `alias_respelling.supported`
  is true — currently `openai-tts`, whose plain-text `/v1/audio/speech` request
  has no phoneme or instruct channel. That decision is explicit in its
  capabilities, never silent text editing.
- **Validation:** operator override entries fail loud — malformed files,
  conflicting entries (same grapheme with different readings), entries with
  invalid word surfaces, entries matching nothing in the clean script,
  unsupported phoneme alphabets, and entries the recipe engine cannot honor
  fail the recipe before synthesis. Generated entries are best-effort: an
  entry failing conflict/no-match/unhonorable/word validation is dropped with a
  report entry (and an unavailable LLM endpoint skips generation with a report
  entry in `generated-lexicon.json`), never failing the job. The successful
  run records a compact `pronunciation` summary (entry/occurrence counts,
  uptake, and dropped report entries) in `qc-report.json` and the full
  component in `annotated-script.json`.
- **Real-engine quality:** phoneme rendering and generated readings are
  verified by mocked-LLM unit/integration tests on the bridge; audible
  pronunciation quality of generated readings still requires an ear verdict on
  a GPU/sandbox run.

### styles

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | Yes | Style identifier (e.g., `neutral`, `noir-mystery`) |
| `description` | string | Yes | Human-readable description |
| `prompt` | string | Yes | Path to performance style prompt template |

### tts

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `sample_rate` | int | Yes | Audio sample rate (Hz) |
| `bitrate` | string | Yes | Audio bitrate |
| `format` | string | Yes | Output format: `mp3`, `wav`, `m4a` |
| `chunk_size` | int | No | Characters per TTS call (openai-tts default 1200; GPU recipes default 300; endpoint override wins for openai-tts) |
| `min_chunk_chars` | int | No | Merge shorter fragments into a neighbour chunk (openai-tts default 35; 0 disables) |
| `hard_max_chars` | int | No | Absolute ceiling for a merged chunk (openai-tts default 4096) |
| `overlap_ms` | int | No | Crossfade between chunks |
| `retry.max_retries` | int | No | Retries after the first attempt on HTTP 429/5xx (openai-tts default 4) |
| `retry.base_delay_seconds` | float | No | Exponential backoff base (openai-tts default 1.0) |
| `retry.max_delay_seconds` | float | No | Exponential backoff cap (openai-tts default 30.0; explicit Retry-After is honored as-is) |

### mastering

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `config` | string | Yes | Path to mastering chain YAML (DSP parameters) |
| `target_rms_db` | float | Yes | Target RMS loudness in dB (ACX: -23 to -18) |
| `max_peak_db` | float | Yes | True peak ceiling in dB (ACX: ≤ -3) |
| `max_noise_floor_db` | float | Yes | Maximum noise floor in dB RMS (ACX: ≤ -60), measured as the 10th-percentile 0.1 s window RMS over non-digital-zero audio |
| `room_tone_ms.head` | int | Yes | Room tone duration at chapter start (ms) |
| `room_tone_ms.tail` | int | Yes | Room tone duration at chapter end (ms) |

### packaging

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `config` | string | Yes | Path to packaging YAML (container parameters) |
| `formats` | array | Yes | List of output formats (m4b, mp3) |
| `formats[].type` | string | Yes | Format type: `m4b`, `mp3` |
| `formats[].codec` | string | Yes | Audio codec: `aac`, `mp3` |
| `formats[].bitrate` | string | Yes | Codec bitrate |
| `formats[].cbr` | bool | No | Constant bit rate (for MP3) |
| `formats[].chapters.style` | string | No | Chapter marker style: `quicktime`, `nero`, `both` |
| `formats[].chapters.read_header` | bool | No | Read chapter title aloud at start |
| `metadata.template` | string | Yes | Jinja2 template for metadata |
| `cover_art.required` | bool | Yes | Whether cover art is mandatory |
| `cover_art.min_size` | int | No | Minimum cover art size in pixels |
| `cover_art.max_size` | int | No | Maximum cover art size in pixels |
| `cover_art.format` | string | No | Cover art format: `jpeg`, `png` |

### qc

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `wpm_band.min_wpm` | number | No | Inclusive lower bound for the duration-vs-word-count gate; default `90` |
| `wpm_band.max_wpm` | number | No | Inclusive upper bound for the duration-vs-word-count gate; default `220` |

The recipe's `qc.wpm_band` configures the deterministic duration gate
(`common/qc.py`, #366): finished audio duration is compared with the clean
narrator-script word count per chapter and for the whole book. The band is a
recipe property because speaking rate varies by engine and voice; absent
configuration uses the documented 90–220 WPM default, while invalid config
(non-positive, non-numeric, non-finite, or `min_wpm >= max_wpm`) fails the job
loudly rather than defaulting. Bounds are inclusive.

Each produced chapter is measured from its finished mastered WAV and the
whole book from the finished `full.wav`; the clean script (`script.json`
segment text) is the word authority — annotated or pronunciation-rendered TTS
text is never counted. Word count uses Unicode word-core tokens (letters or
digits with internal apostrophes); punctuation and markup add none and
hyphenated compounds count as two. Zero/missing words or duration fails closed. Chapters
with fewer than 25 clean words (e.g. title-only) are exempt from the lower
bound because room tone dominates their duration, but remain subject to the
upper bound and remain in the whole-book totals where the band applies
unconditionally. `qc-report.json` records the `duration_gate` verdict per
chapter and whole book (word count, duration, measured WPM, band, pass/fail
and reason). A failure in either a chapter or the whole book fails the job;
the worker's output validator additionally refuses to mark complete unless
`duration_gate.passed` is true.

### image

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `registry` | string | Yes | Docker registry URL |
| `repo` | string | Yes | Image repository |
| `tag` | string | Yes | Image tag |
| `digest` | string | Yes | Image digest (pinned) |

## Worker Execution Flow

The TTS worker runs the full pipeline inside the recipe's Docker container: LLM annotation → TTS generation → mastering → packaging.

```python
def process_with_recipe(job, recipe):
    # 1. Pull the exact Docker image (pinned by digest)
    docker.pull(f"{recipe['image']['registry']}/{recipe['image']['repo']}@{recipe['image']['digest']}")
    
    # 2. Verify model checksum
    download_model(recipe['model'], '/models/')
    verify_checksum('/models/', recipe['model']['checksum'])
    
    # 3. Run the container
    #    - Mounts the book package + cover art
    #    - Container has everything: TTS model, LLM, engine docs, FFmpeg, mastering tools
    #    - Runs: LLM annotation → TTS generation → mastering → packaging
    docker.run(
        image=f"{recipe['image']['registry']}/{recipe['image']['repo']}@{recipe['image']['digest']}",
        volumes={
            '/jobs/input': {'bind': '/input', 'mode': 'ro'},
            '/jobs/output': {'bind': '/output', 'mode': 'rw'}
        },
        environment={
            'RECIPE_VERSION': recipe['version'],
            'BASE_WAV': '/input/base.wav',
            'COVER_ART': '/input/cover.jpg',
            'PERFORMANCE_STYLE': job['performance_style']
        },
        devices=['/dev/nvidia0'] if recipe['min_hardware']['gpu'] else []
    )
    
    # 4. Quality check (ACX compliance + duration-vs-word-count gate)
    verify_qc('/jobs/output/', recipe['qc'], recipe['qc'].get('wpm_band'))
    
    # 5. Report success
```

### Internal Container Flow

```
1. LLM Annotation (GPU/CPU, LLM)
   - Load clean script from book package
   - Split into chapters (parallel) → chunks (serial within chapter)
   - For each chapter (parallel across chapters):
     - For each chunk (serial):
       - Assemble prompt: engine capabilities + markup examples + style prompt + previous chunk state + chunk text
       - LLM produces engine-specific markup
       - Validate chunk text against source (exact match required)
       - Capture ending state for next chunk
   - Chapters are emotional reset points (state resets at chapter boundaries)
   - Output: annotated script (engine-specific markup per chunk)

2. TTS Generation (GPU)
   - Load annotated script
   - Generate audio per chunk using the TTS engine
   - Assemble chunks into chapters
   - Chapters run in parallel; chunks within a chapter run serially

3. Mastering (CPU, FFmpeg/DSP)
   - Apply mastering chain (HPF, EQ, compression, de-esser, noise reduction)
   - True-peak limiting to recipe ceiling
   - Normalize to target RMS
   - Insert room tone at chapter boundaries
   - Measure and verify: RMS, peaks, noise floor
   - Measure finished duration vs clean script words per chapter and whole
     book against `qc.wpm_band` (default 90–220 WPM inclusive); out-of-band,
     zero, or missing inputs fail closed and cannot mark the job complete
   - Reject chapters that fail QC

4. Packaging (CPU, FFmpeg/MP4 tools)
   - Encode chapters to final codecs (AAC for M4B, MP3 for submission)
   - Assemble M4B container with:
     - QuickTime chapter track (Apple Books)
     - Nero chpl atom (VLC/Android)
     - Metadata (title, author, narrator, genre, description)
     - Cover art (embedded JPEG)
     - stik=2 (audiobook flag)
     - M4B ftyp brand
   - Assemble MP3 chapter files (192 kbps CBR, 44.1 kHz)
   - Generate opening/closing credits
   - Generate retail sample (1–5 min)
   - Validate final package (ffprobe, chapter count, metadata)
```

## Consistency Guarantees

1. **Pinned Docker image** — Same OS, libraries, TTS harness, LLM, FFmpeg version
2. **Pinned model weights** — Checksum verified, no drift
3. **Deterministic preprocessing** — Script decoration is code, not manual
4. **Fixed TTS parameters** — Sample rate, bitrate, chunk size all in recipe
5. **Fixed mastering chain** — DSP parameters in recipe, not worker-dependent
6. **Fixed packaging** — Format, codec, chapter style, metadata template all in recipe
7. **Quality check** — Worker verifies output against ACX spec and the recipe's duration-vs-word-count gate (`duration_gate.passed` must be true) before accepting/completing

**Any worker, anywhere, with sufficient hardware, produces byte-identical output** for the same input + recipe.

## Versioning

- Recipes use semantic versioning (MAJOR.MINOR.PATCH)
- MAJOR: Incompatible voice change (different voice actor, different style)
- MINOR: Improvement (better model, fixed artifacts, new performance style)
- PATCH: Bug fix (no audible change)

## MVP Note

For the MVP/POC, voice selection is **hardcoded** in the coordinator. The voice recipe system is designed but not yet implemented as a customer-facing feature. The POC uses a single voice recipe for all conversions.
