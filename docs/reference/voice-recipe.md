# Voice Recipe

A voice recipe is a **self-contained bundle** that defines everything needed to produce a finished audiobook for a specific voice. It covers LLM annotation, TTS generation, audio mastering, and final packaging. It is deployable to any worker meeting the minimum hardware requirements and produces consistent, reproducible output.

## Purpose

- Ensure any worker produces identical output for the same input + recipe
- Encapsulate voice-specific parameters (model, engine, preprocessing)
- Encapsulate engine capabilities and annotation markup examples
- Encapsulate performance style prompts
- Declare per-recipe TTS/QC settings; mastering and packaging are pipeline-standard (`recipe/common/mastering-chain.yaml` and `recipe/common/pkg.py`)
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
`chunk_size` override, and `TTS_API_RETAIN_CHUNK_WAVS` when the convert job
sets `metadata.retain_chunk_wavs`, #374). A GPU-less node keeps the
`convert` queue while the coordinator has a live endpoint model.

### Resilience, chunk sizing, and resumability (#362, #363)

- **Chunk sizing and packing (#373):** precedence is endpoint `chunk_size`
  (claim handoff to `TTS_API_CHUNK_SIZE`) > `recipe.yaml tts.chunk_size` >
  1200 chars. The default was raised from 300 to 1200: field data (Snow-Shoe
  Thompson, 11,859 words, one chapter) made 330+ calls at 300 chars and could
  not fit a Google Tier 1 100 req/day allowance; 1200 chars made 142 body
  calls (63,864 chars) before packing, and packing consecutive same-style
  segments brings that to about 54 body calls (plus 2 credits), staying under
  the 4096-char OpenAI speech input limit. Consecutive segments with identical
  style and direction pack into one speech call up to the strict cap
  `min(tts.chunk_size, tts.hard_max_chars)`; packing never crosses chapter,
  style, or direction boundaries, and credits remain separate calls. The cap
  is measured on rendered endpoint input (post-pronunciation text including
  inter-segment spaces); a single oversized segment still splits within
  itself. Lexicon spans render per constituent segment before packing, and
  `annotated-script.json` records a `chunks` mapping from each packed chunk
  to its constituent segment IDs (chapter, index, segment_ids, style,
  direction, checkpoint). Larger chunks improve call count/quota and seam
  prosody but lose more audio per failed call; per-chunk checkpoints and retry
  cap that loss. Fragments under `tts.min_chunk_chars` (default 35) merge into
  a neighbour chunk only within the same style/direction group and never past
  the configured cap (`hard_max_chars` default 4096), and common
  abbreviations/initials (`Mr.`, `Dr.`, `U.S.`, `John A.`) do not force
  boundaries. The abbreviation guard is heuristic; a real sentence end after
  an abbreviation is kept with the next sentence, while the word-boundary
  split still enforces the size limit.
- **Retry/backoff:** HTTP 429 and 5xx responses retry up to
  `tts.retry.max_retries` (default 4 retries, 5 attempts) with capped
  exponential backoff (`base_delay_seconds` 1.0, `max_delay_seconds` 30.0),
  overridable via `TTS_API_MAX_RETRIES`, `TTS_API_RETRY_BASE_SECONDS`, and
  `TTS_API_RETRY_MAX_SECONDS`. A valid `Retry-After` header (seconds or
  HTTP-date) is honored exactly; non-transient 4xx is not retried. Exhaustion
  fails loudly with status, attempts, max retries, last Retry-After/backoff,
  and body detail.
- **Per-chunk checkpoints (#362, #373, #374):** each completed packed chunk is
  written atomically to `CHECKPOINT_DIR/chapter-NNN-chunk-IIII-<hash>.wav`; a
  packed chunk is one checkpoint unit. The identity hash (v2) covers the
  rendered packed chunk text, constituent segment IDs, style, direction, and
  audio-determining config (model, voice, base URL, response format, sample
  rate). Re-planning with the same inputs/config is deterministic and resume
  skips completed packed chunks without re-calling them; a changed text,
  chunk_size, style/direction, lexicon rendering, or endpoint config changes
  the hash and invalidates stale packed checkpoints loudly, so only affected
  chunks are re-called and stale audio is never silently reused. Pre-packing
  v1 per-chunk checkpoints (including an in-flight job's old checkpoints on
  upgrade) are invalidated and re-called; completed mastered `chapter-NNN.wav`
  checkpoints use the unchanged format/name and still load. The flat
  `chapter-*.wav` names ride the existing worker checkpoint persistence/
  restore. When a chapter masters, chunks roll up into mastered
  `chapter-NNN.wav` and are removed by default; existing chapter checkpoints
  still load and orphan chunk files are cleaned.
- **Optional raw chunk retention (#374):** `recipe.yaml tts.retain_chunk_wavs`
  defaults to `false`; a convert job can set `metadata.retain_chunk_wavs`
  (boolean, forwarded by the TTS worker as `TTS_API_RETAIN_CHUNK_WAVS=1/0`;
  env override > recipe declaration > off). When on, rollup retains the raw
  chunk WAVs instead of deleting them under the job output tree at
  `retained-chunks/chapter-NNN-chunk-IIII-<hash>.wav` (existing checkpoint
  name: chapter number, zero-based packed chunk index, cache hash).
  `retained-chunks/manifest.json` records chapter association, chunk order,
  file bytes, join parameters (`crossfade_join`, `overlap_ms`, sample rate,
  pack rate), and mastering targets/room-tone settings. When on,
  `qc-report.json` includes `retained_chunks` with `count`, `bytes`,
  `location`, and `manifest`; when off the report and behavior are unchanged.
  Retained chunks are never silently auto-deleted. Prune explicitly with
  `prune_retained_chunks(output_dir)` or
  `run.py --prune-retained-chunks <job_output_dir>`; prune removes only
  retained chunk files matching the documented naming plus the manifest and
  leaves all other artifacts untouched. Retained chunks plus the manifest are
  sufficient for an operator to re-master each chapter with zero TTS calls by
  rejoining ordered chunks with `overlap_ms` and re-running mastering with the
  manifest's targets (not a one-command full re-package; credits are not
  retained). Scope is openai-tts chunk retention only; the general
  artifact-retention policy remains #123.

## Storage

Voice recipes live in a **separate git repo** from the pipeline code. This enables both systems to iterate independently.

The recipe **schema** is fixed and versioned. The schema is defined in this repo's docs. Individual recipes conform to the schema and are versioned independently in their own repo.

| Asset | Location |
|-------|----------|
| Recipe source (yaml, scripts, Dockerfile) | Separate git repo |
| Built Docker images | Docker registry (pinned tag/digest) |
| Model weights | HuggingFace snapshot at the declared revision |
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
└── Dockerfile               ← Exact runtime environment (TTS + LLM + FFmpeg + tools)
```

The mastering chain is **not** a per-recipe file: every recipe reads the one
pipeline-standard `recipe/common/mastering-chain.yaml` through
`common/mastering.py`. Packaging parameters are likewise fixed in
`recipe/common/pkg.py`; `recipe.yaml` declares only an optional
`packaging.metadata.narrator` where `tts.voices` does not map it.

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

# Engine capabilities and annotation
engine:
  capabilities: "engine/capabilities.yaml"
  markup_examples: "engine/markup-examples.md"
  annotation_prompt: "engine/annotation-prompt.j2"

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

# TTS parameters
tts:
  sample_rate: 44100
  bitrate: "192k"
  chunk_size: 300           # Characters per TTS call
  overlap_ms: 200           # Crossfade between chunks
  retain_chunk_wavs: false  # Keep raw chunk WAVs after rollup (openai-tts, #374)

# Optional narrator display name where tts.voices does not map the voice.
# packaging:
#   metadata:
#     narrator: "Deep Male"

# Quality control
qc:
  wpm_band:                 # Finished audio duration vs clean script words
    min_wpm: 90             # Default 90; inclusive lower bound
    max_wpm: 220            # Default 220; inclusive upper bound
  chunk_leveling:           # Pre-join active-speech RMS leveling (#376)
    target_rms_db: -20.0
    max_boost_db: 18.0
    max_attenuation_db: 24.0
    peak_ceiling_db: -1.0
    silence_threshold_db: -40.0
    window_ms: 20
    dropout_margin_db: 12.0
  seam_gate:                # Per-join level jump / silence gap QA (#376)
    mode: "flag"            # "flag" (default) or "fail"
    max_jump_db: 6.0
    max_silence_gap_ms: 1000.0
    seam_window_ms: 100
    retry_attempts: 1

# Docker image (name/tag served by the coordinator)
image:
  name: "audiobook-recipe-deep-male"
  tag: "2.1.0"
```

Mastering is pipeline-standard and lives in
`recipe/common/mastering-chain.yaml`; it is not authored in `recipe.yaml`.
Packaging parameters are fixed in `recipe/common/pkg.py` and are not
per-recipe config.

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

### engine

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `capabilities` | string | Yes | Path to engine capabilities YAML |
| `markup_examples` | string | Yes | Path to markup examples document |
| `annotation_prompt` | string | Yes | Path to LLM annotation prompt template |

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
  input. When `openai-tts` packs consecutive same-style/direction segments
  (#373), each constituent segment's spans render at their own offsets before
  the packed call is composed, and `annotated-script.json` records the
  packed-chunk-to-segment-ID mapping in `chunks`. The clean script, book EPUB,
  and narrator script are never edited; cues never reach the EPUB.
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
| `prompt` | string | No | Path to performance style prompt template (declared where the recipe reads it) |

### tts

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `sample_rate` | int | Yes | Audio sample rate (Hz) |
| `bitrate` | string | No | Audio bitrate where the recipe reads it (ggardner/openai) |
| `chunk_size` | int | No | Characters per TTS call (openai-tts default 1200; GPU recipes default 300; endpoint override wins for openai-tts) |
| `min_chunk_chars` | int | No | Merge shorter fragments into a neighbour chunk within the same style/direction and chunk cap (openai-tts default 35; 0 disables) |
| `hard_max_chars` | int | No | Absolute ceiling for a packed/merged chunk; packing caps at `min(chunk_size, hard_max_chars)` (openai-tts default 4096) |
| `overlap_ms` | int | No | Crossfade between chunks |
| `retry.max_retries` | int | No | Retries after the first attempt on HTTP 429/5xx (openai-tts default 4) |
| `retry.base_delay_seconds` | float | No | Exponential backoff base (openai-tts default 1.0) |
| `retry.max_delay_seconds` | float | No | Exponential backoff cap (openai-tts default 30.0; explicit Retry-After is honored as-is) |
| `retain_chunk_wavs` | bool | No | Retain raw per-chunk WAVs under `retained-chunks/` after rollup instead of deleting them (openai-tts default `false`; env `TTS_API_RETAIN_CHUNK_WAVS` and job `metadata.retain_chunk_wavs` override; #374) |

### mastering

Mastering is pipeline-standard, not a `recipe.yaml` block:
`recipe/common/mastering-chain.yaml` is the one declaration every recipe
reads (`common/mastering.py`). It declares the shared loudnorm TP/LRA,
resample rate, limiter, ACX peak/noise-floor thresholds, room tone, and each
recipe's target loudness/linear entry.

### packaging

Packaging is pipeline-standard and fixed in `recipe/common/pkg.py` (M4B,
MP3, credits, retail sample, output layout). `recipe.yaml` carries only an
optional narrator name where `tts.voices` does not map it:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `packaging.metadata.narrator` | string | No | Narrator display name for the M4B metadata and metadata.json |

### qc

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `wpm_band.min_wpm` | number | No | Inclusive lower bound for the duration-vs-word-count gate; default `90` |
| `wpm_band.max_wpm` | number | No | Inclusive upper bound for the duration-vs-word-count gate; default `220` |
| `chunk_leveling.target_rms_db` | number | No | Active-speech RMS target per chunk before joining; default `-20.0` dBFS |
| `chunk_leveling.max_boost_db` | number | No | Maximum leveling boost; default `18.0` dB |
| `chunk_leveling.max_attenuation_db` | number | No | Maximum leveling attenuation; default `24.0` dB |
| `chunk_leveling.peak_ceiling_db` | number | No | Peak ceiling after leveling (never clips); default `-1.0` dBFS |
| `chunk_leveling.silence_threshold_db` | number | No | Frame RMS threshold below which audio is silence; default `-40.0` dBFS |
| `chunk_leveling.window_ms` | int | No | Measurement window for active RMS/silence detection; default `20` ms |
| `chunk_leveling.dropout_margin_db` | number | No | Flag a chunk as dropout when post-leveling active RMS is this far below target (or near-silent); default `12.0` dB |
| `seam_gate.mode` | string | No | `flag` (default) records flags and lets the job complete; `fail` fails the job after writing the report |
| `seam_gate.max_jump_db` | number | No | Flag a seam when post-leveling tail/head level jump is `>=` this value; default `6.0` dB |
| `seam_gate.max_silence_gap_ms` | number | No | Flag a seam when trailing+leading silence exceeds this value; default `1000.0` ms |
| `seam_gate.seam_window_ms` | number | No | Active-speech window used to measure tail/head level at a seam; default `100` ms |
| `seam_gate.retry_attempts` | int | No | Bounded re-synthesis attempts for a flagged level-jump/dropout chunk where retry is safe; default `1` (0 disables) |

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

### Chunk leveling and seam QA (#376)

Stateless TTS calls return chunks at different loudness and with different
leading/trailing pauses. Before joining, every recipe levels each chunk with
the shared `common/chunk_qc.py` pipeline (all three recipes declare identical
pipeline-standard defaults):

- **Active-speech leveling:** measure each chunk's frame RMS over
  `chunk_leveling.window_ms` windows, excluding frames below
  `silence_threshold_db` (so a chunk with long pauses is not over-amplified).
  Gain toward `target_rms_db` within `max_boost_db` / `max_attenuation_db`;
  `peak_ceiling_db` caps the gain so scaling never clips. A near-silent chunk
  is left unboosted and flagged as a dropout; a chunk whose post-leveling
  active RMS remains `dropout_margin_db` or more below target is also flagged.
  Leveling writes temporary leveled copies and never mutates raw chunk
  checkpoints, so re-leveling on resume is deterministic and idempotent.
- **Seam QA:** for every join, measure the post-leveling level jump between
  the tail of chunk N and the head of chunk N+1 over `seam_window_ms` of
  active speech (pre-leveling jump is recorded too) and the silence gap
  (trailing silence of N + leading silence of N+1 at `silence_threshold_db`).
  A seam is flagged when the jump is `>= max_jump_db` or the gap is
  `> max_silence_gap_ms`; dropout chunks are flagged separately.
- **Gate mode:** default `mode: flag` records flags in `qc-report.json`
  (`chunk_leveling` and `seam_gate` blocks: per-chapter and whole-book seam
  counts, worst jump, flagged seams, silence-gap count/worst gap, dropout
  chunks, gain range, gate mode/thresholds, retries attempted/succeeded) and
  lets the job complete. `mode: fail` writes the same report and then exits
  nonzero with the seam stats in the error. Invalid config fails loudly
  before synthesis.
- **Retry scope:** the stateless `openai-tts` recipe re-synthesizes a chunk
  flagged for a level jump or dropout up to `retry_attempts` times, keeps the
  better take (not a dropout, then smaller max adjacent jump), and replaces
  that chunk's checkpoint atomically so resume stays correct. Silence-gap
  flags are flag-only. The GPU recipes (`michael-cosyvoice`,
  `ggardner-indextts`) are flag-only: re-synthesizing a chunk inside the
  chapter chain would change the rolling-reference prime / chaining reference
  for every later chunk.
- **Mastering unchanged:** mastering remains the pipeline-standard shared
  chain (no per-recipe mastering hook); leveling and seam QA are pre-join
  chunk processing + QC, not a mastering fork.

### image

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | Yes | Image repository name (or `registry` + `repo`) |
| `tag` | string | Yes | Image tag |
| `digest` | string | No | Optional image digest pin (overrides tag in the resolved image reference) |

## Worker Execution Flow

The TTS worker runs the full pipeline inside the recipe's Docker container: LLM annotation → TTS generation → mastering → packaging.

```python
def process_with_recipe(job, recipe):
    # 1. Pull the resolved recipe image
    docker.pull(recipe['image'])
    
    # 2. Run the container
    #    - Mounts the book package + cover art
    #    - Container has everything: TTS model, LLM, engine docs, FFmpeg, mastering tools
    #    - Runs: LLM annotation → TTS generation → mastering → packaging
    docker.run(
        image=recipe['image'],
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
    
    # 3. Quality check (ACX compliance + duration-vs-word-count gate)
    verify_qc('/jobs/output/', recipe['qc'], recipe['qc'].get('wpm_band'))
    
    # 4. Report success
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
   - Level each chunk's active-speech RMS and run seam QA before joining (#376)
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
2. **Pinned model weights** — Snapshot downloaded at the declared revision, no drift
3. **Deterministic preprocessing** — Script decoration is code, not manual
4. **Fixed TTS parameters** — Sample rate, bitrate, chunk size in recipe
5. **Fixed mastering chain** — DSP parameters in the shared pipeline declaration, not worker-dependent
6. **Fixed packaging** — Format, codec, chapter style, and metadata fixed in `recipe/common/pkg.py`
7. **Quality check** — Worker verifies output against ACX spec and the recipe's duration-vs-word-count gate (`duration_gate.passed` must be true) before accepting/completing

**Any worker, anywhere, with sufficient hardware, produces byte-identical output** for the same input + recipe.

## Versioning

- Recipes use semantic versioning (MAJOR.MINOR.PATCH)
- MAJOR: Incompatible voice change (different voice actor, different style)
- MINOR: Improvement (better model, fixed artifacts, new performance style)
- PATCH: Bug fix (no audible change)

## MVP Note

For the MVP/POC, voice selection is **hardcoded** in the coordinator. The voice recipe system is designed but not yet implemented as a customer-facing feature. The POC uses a single voice recipe for all conversions.
