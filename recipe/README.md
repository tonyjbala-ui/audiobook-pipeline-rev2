# Voice Recipes (`recipe/`)

A **voice recipe** defines one narrator: the TTS engine and its pinned model
weights, the reference voice, the performance styles, and the annotation
contract that turns the author's intent into delivery. Its scope runs from
the author's intent to narrator execution — the things that make great
narration happen — and then it plugs into the rest of the pipeline.

In this repo a recipe is also a Docker image: the TTS worker runs it as the
narration stage of a convert job — book package mounted read-only at `/input`,
audiobook package written to `/output`. The container executes the whole
convert flow, but only the narration layer is recipe-specific. The ACX
mastering chain and the retail packaging it runs are pipeline-standard
components, identical across recipes; they ride along in the recipe image
because the convert stage is fully containerized (see the Recipe scope
section below).

Three recipes ship today, plus the shared library every recipe image carries:

| Directory | What it is | Stack |
|---|---|---|
| [`michael-cosyvoice/`](michael-cosyvoice/) | CosyVoice 3 recipe (`FunAudioLLM/Fun-CosyVoice3-0.5B-2512`, Apache-2.0), reference voice Grover Gardner | `cosyvoice3` |
| [`ggardner-indextts/`](ggardner-indextts/) | IndexTTS-2.5 recipe (`IndexTeam/IndexTTS-2.5`, bilibili Model Use License) | `indextts2.5` |
| [`openai-tts/`](openai-tts/) | OpenAI-compatible TTS API recipe (`/v1/audio/speech` endpoint supplied out of band), no local GPU or weights | `openai-tts-api` |
| [`common/`](common/) | Engine-neutral library (annotation, text, audio, packaging) shipped into every recipe image — not a recipe itself | — |

This README is written for both humans and agents. It explains what a recipe
is, why the pipeline is organized around them, and the narration-industry
terms needed to create a recipe that performs like a human-class narrator
instead of a flat text-to-speech read.

The goal every recipe serves is **reproducing the author's intent**: the
audiobook must sound like the author reading their own work aloud — their
words, their intent, their pronunciations. That is the operator's locked
principle "the narration is the author's reading" (docs/explanation/PRINCIPLES.md,
wording locked 2026-11-19), and it cuts both ways: a recipe may never change
what is read, and it may never deliver a flat read that loses how the author
meant it. The recipe's scope is exactly the gap between those two duties —
author's intent to narrator execution.

## Recipe scope: intent to narrator execution

The concept is deliberately narrow. What makes a recipe a recipe is the
narration; the delivery machinery around it belongs to the pipeline.

| Recipe-specific (the narration) | Pipeline-standard (the delivery — not recipe identity) |
|---|---|
| The engine + pinned model weights (`model:`, the Dockerfile) | The ACX mastering chain (`recipe/common/mastering-chain.yaml` — one shared declaration) |
| The reference voice (`voices/`, `tts.voice`) | Retail packaging (`recipe/common/pkg.py` — per docs/reference/audiobook-package.md) |
| Performance styles (`styles/`, `recipe.yaml styles:`) | M4B/MP3 container parameters, chapter marker styles |
| The annotation contract (`engine/capabilities.yaml`) | Opening/closing credits, retail sample |
| TTS performance knobs: pacing, emotion channels, priming, seed | QC thresholds and `qc-report.json` |

The boundary is what makes the plug work: swapping an engine or a voice means
writing a new recipe, while the delivery standard changes once at the
pipeline level and applies to every recipe at the same time. The recipe hands
the pipeline narration that can pass the pipeline's own gates.

## Where a recipe sits in the pipeline

The pipeline has two job types:

1. **Prep** (CPU): a PDF/EPUB becomes a voice-agnostic **book package** —
   clean EPUB, narrator script, page ledger, cover art, metadata, LLM analysis.
   Nothing in the book package knows about voices or engines.
2. **Convert** (GPU unless the recipe is GPU-less): the recipe takes over. The TTS worker claims the convert
   job, runs the recipe's Docker image, and the recipe turns the book package
   into the finished audiobook package.

The convert job names a recipe from the coordinator-served manifest and a
**performance style**, which the coordinator validates against the recipe's
declared styles before queueing. The coordinator owns the live TTS endpoint
collection: endpoint-backed recipes declare `model: {source: endpoint, id: ...}`
and are enabled only while that model is available (#303). Once the user picks,
the coordinator hands the worker the resolved recipe image and endpoint details
on the authenticated claim response. The worker performs no recipe/image
fallback and has no silent default recipe.

Contract between the TTS worker and the recipe container:

- The book package is mounted read-only at `/input`; the recipe writes the
  audiobook package to `/output`.
- When the node provides a model cache, it is mounted at `/models` and
  `HF_HOME=/models/huggingface`, so engine weights download once per node,
  not once per job.
- **GPU is mandatory — one exception.** A TTS recipe launch without a GPU device request is a
  configuration error that fails loudly (GPU-or-fail, #103) — it never
  silently renders CPU-only. The exception is the `openai-tts` recipe: its
  resolved `engine` is `"api"`, which is the ONE signal that a recipe needs
  no GPU. Everything else stays GPU-or-fail.
- Environment passed in: `RECIPE_VERSION`, `PERFORMANCE_STYLE` (defaults to
  `neutral`), `COVER_ART=/input/cover.jpg`, the `LLM_*` variables when the
  node runs an annotation LLM, and the `TTS_API_*` variables (`TTS_API_BASE_URL`,
  `TTS_API_KEY`, `TTS_API_MODEL`, `TTS_API_VOICE`, `TTS_API_RESPONSE_FORMAT`,
  `TTS_API_TIMEOUT_SECONDS`, optional `TTS_API_CHUNK_SIZE` endpoint override,
  optional `TTS_API_RETAIN_CHUNK_WAVS` from convert `metadata.retain_chunk_wavs`
  (#374), and retry overrides `TTS_API_MAX_RETRIES` / `TTS_API_RETRY_BASE_SECONDS` /
  `TTS_API_RETRY_MAX_SECONDS`) for the `openai-tts` API engine — these come
  from the coordinator's claim-time endpoint handoff, not node config.

Inside the container, `run.py` runs four stages in order:

1. **LLM annotation** — optional; active when `LLM_BASE_URL` and `LLM_MODEL`
   are set. An LLM performance-director reads each chunk of the clean script
   and returns cues (declared inline tags, a delivery direction) per the
   engine's declared contract.
2. **TTS generation** — zero-shot voice cloning from the recipe's reference
   clip, one chunk per call, chapters in parallel and chunks serial inside a
   chapter.
3. **Mastering** — the pipeline-standard ACX chain (loudnorm, resample,
   mono; identical across recipes), measured and gated by QC thresholds.
4. **Packaging** — the pipeline-standard retail package: M4B assembly,
   per-chapter MP3s, credits, retail sample, metadata, QC report.

Output layout under `/output` (the pipeline's standard audiobook package):
`m4b/audiobook.m4b`, `mp3/chapter-NNN.mp3` with `opening-credits.mp3`,
`closing-credits.mp3`, `retail-sample.mp3`, `metadata.json`, `qc-report.json`,
and (only when the openai-tts recipe's raw chunk retention is enabled, #374)
`retained-chunks/` with `manifest.json` and raw `chapter-NNN-chunk-IIII-<hash>.wav`
files.

That is the whole plug: the pipeline hands the recipe a voice-agnostic book
package and a performance style; the recipe hands back narration that passes
the pipeline's delivery gates.

## Why recipes matter

1. **The recipe is the pluggable voice layer.** Prep is voice-agnostic on
   purpose (ADR-004, voice-agnostic prep): the narrator script carries no
   voice- or engine-specific markup. Everything voice-specific — engine,
   weights, styles, chunking, performance knobs — lives inside the recipe.
   Swapping or adding an engine means adding a recipe, not touching prep.
2. **Reproducibility.** Every take-defining choice is pinned inside the
   recipe: the model revision (downloaded via `snapshot_download` at a pinned
   SHA), the Docker image, the chunk size, the performance knobs, and a fixed
   seed that is re-applied before every inference call (an advancing RNG
   rotates the sampled speaker mid-take). The goal stated in the schema doc:
   any worker meeting `min_hardware` produces identical output for the same
   input + recipe.
3. **Fidelity to the author's words.** The recipe must not change what is
   read. "Not one of the author's words can be changed. Not one." The clean
   script is the single text authority; annotations are metadata keyed by
   segment ID, never a second copy of the text; each LLM-returned chunk is
   validated word-exact against the source and rejected and retried on
   mismatch; undeclared markup is dropped and counted, never spoken.
4. **Reproducing the author's intent.** Reading the right words is only half
   the contract. The recipe's whole performance apparatus — style prompts,
   the annotation contract's cues, pacing and pronunciation — exists to
   deliver the words *as the author meant them*, so the audiobook sounds like
   the author reading their own work aloud. Intent is served through
   delivery alone: cues never reach the EPUB, and anything that would change
   the spoken text belongs to prep, never to the recipe. This is the
   enforced form of the operator's principles: *accurate narration is the
   end goal*, and *the narration is the author's reading*.
5. **Retail-grade output, via the pipeline's standard.** A recipe does not
   end at "audio exists," but the delivery bar is not the recipe's to invent:
   it masters to the ACX spec and packages the standard audiobook package
   (M4B for playback, per-chapter CBR MP3 for platform submission, credits,
   retail sample, QC report) with the same chain every other recipe uses —
   distribution-ready, not a raw render.

## Anatomy of a recipe (as-built)

```
recipe/<name>/
├── recipe.yaml              ← Recipe manifest: stack, min_hardware, pinned model,
│                              engine paths, styles, tts, qc, image
├── run.py                   ← Container entry point: annotation → TTS → mastering → packaging
├── requirements.txt         ← Pinned engine dependencies (torch is installed in the image)
├── voices/                  ← Reference voice clip(s) + verbatim transcript(s)
│   ├── <voice>.wav
│   └── <voice>.wav.transcript.txt
├── engine/                  ← RECIPE-SPECIFIC: engine capabilities + the annotation contract
│   ├── capabilities.yaml
│   ├── markup-examples.md
│   └── annotation-prompt.j2
├── styles/                  ← RECIPE-SPECIFIC: performance style prompts (one .j2 per style)
├── tests/                   ← Pure-helper unit tests (no engine install required)
└── image                    ← Built from deploy/recipe-<name>.Dockerfile
```

The pipeline-standard ACX chain lives once in
`recipe/common/mastering-chain.yaml` and is loaded by every recipe through
`common/mastering.py`; no recipe keeps a private mastering or packaging
config file. Packaging parameters are fixed in `common/pkg.py`.

`recipe.yaml` top-level blocks:

| Block | Declares |
|---|---|
| `name` / `version` / `stack` | Recipe identity, semantic version, TTS engine identifier |
| `min_hardware` | `gpu`, `vram_gb`, `ram_gb`, `disk_gb` the node must meet |
| `model` | Local weights (HuggingFace repo, pinned revision) or, for an endpoint model, `source: endpoint` and `id` |
| `engine` | Paths to capabilities, markup examples, annotation prompt |
| `styles` | Named performance styles (name, description, prompt template) |
| `tts` | Sample rate, voice clip, seed, chunk size, seam overlap, pacing and emotion knobs, engine flags, bitrate |
| `packaging.metadata.narrator` | Optional narrator display name where `tts.voices` does not map it (ggardner/openai) |
| `qc` | `wpm_band` for the duration-vs-word-count gate |
| `image` | Image name/tag served by the coordinator |

The narration blocks (`model`, `engine`, `styles`, `tts`) are the recipe;
mastering and packaging are pipeline-standard and read from shared code or
the one shared mastering declaration, not authored per recipe.

Field-by-field tables for the schema live in
[docs/reference/voice-recipe.md](../docs/reference/voice-recipe.md);
that doc is the schema reference, this README describes the as-built.

## The shared library: `recipe/common/`

Every recipe image ships `recipe/common` at `/opt/recipe/common` (see the
`deploy/recipe-*.Dockerfile` lines: `COPY recipe/common /opt/recipe/common`,
`PYTHONPATH` includes `/opt/recipe`), so recipe code imports
`common.annotation` rather than keeping per-recipe copies. One behavior, one
definition:

1. `common/annotation.py` — builds the LLM annotation prompt **from the
   engine's declared capabilities** (`engine/capabilities.yaml` → the
   `annotation_contract` block, #112): engine vocabulary + markup examples +
   style prompt + previous chunk state + chunk text. The prompt is never
   hardcoded per recipe; swap engines and the prompt follows the declaration.
2. `common/annotate_exec.py` — the engine-neutral annotation execution loop:
   serial segments with state passing inside a chapter, chapters as emotional
   reset points, reject-and-retry per the declared contract, chapter
   parallelism bounded by the declared LLM seats.
3. `common/text.py` — engine-neutral text helpers (sentence-boundary chunking,
   word-exact validation of LLM output against the source).
4. `common/audio.py` — engine-neutral audio measurement, crossfade joins, and
   mastering (all knobs passed in; nothing here reads a recipe.yaml).
5. `common/pkg.py` — engine-neutral packaging: M4B container, chapter MP3s,
   the fixed output layout (`m4b/audiobook.m4b`, `mp3/`, credits, retail
   sample, `metadata.json`, `qc-report.json`).
6. `common/lexicon.py` — pronunciation lexicon (#352): loads the prep-generated
   book-package `generated-lexicon.json` plus optional operator override
   `lexicon.pls` / `lexicon.json` files, validates entries against the clean
   script (overrides win and fail loud; invalid generated entries drop with a
   report entry), compiles the annotated script's pronunciation component, and
   renders readings in the performance layer per the recipe's declared engine
   uptake (`engine/capabilities.yaml`). Parsing structure adapted with credit
   from tonyjbala-ui's fork prototype commit `27125e7`; the prototype's
   text-substitution mechanism is not used.
7. `common/chunk_qc.py` — per-chunk active-speech RMS leveling and seam QA
   (#376): levels each chunk toward a declared target (clamped + peak-capped),
   measures post-leveling level jumps and silence gaps at every join, flags
   dropout chunks, defines the bounded retry decision/callback, and aggregates
   the `chunk_leveling` / `seam_gate` blocks of `qc-report.json`.

On the scope boundary: `annotation.py`, `annotate_exec.py`, and `text.py`
serve the narration side; `audio.py` and `pkg.py` carry the
pipeline-standard delivery side — one mastering/packaging definition shared
by every recipe, which is exactly why it is not recipe-specific.

## Industry terms for a human-class narrator recipe

ACX — Amazon's audiobook distribution marketplace (Audible's submission path)
— publishes the audio submission requirements retail audiobooks must pass.
Those requirements are written for human narrators — ACX requires human
narration unless it authorizes otherwise — so the practical bar for a
synthetic narrator is a performance that stands with a competent human read:
one consistent voice for the whole book and human prosody. The terms below
are the working vocabulary for getting there; each is grounded in where it
lives in this repo. The narration terms are recipe scope; the delivery terms
(ACX, packaging) are the pipeline's bar, included as context.

### Reproducing the author's intent

| Term | Meaning | In the recipe |
|---|---|---|
| **the author's reading** | The operator's locked bar (docs/explanation/PRINCIPLES.md, principle 3): the audiobook must sound like the author reading their own work aloud — their words, their intent, their pronunciations. Intent is reproduced through delivery — style, prosody, pacing, pronunciation — never by editing what is read | The purpose of the whole performance layer below: styles and annotation cues steer delivery, and the clean script is never edited to chase it |

### The voice

| Term | Meaning | In the recipe |
|---|---|---|
| **zero-shot voice cloning** | Cloning a voice from a short reference recording, with no per-voice training run | Both recipes; `tts.voice` + engine cloning mode |
| **reference clip** | The short recording the engine clones timbre (and some delivery) from; engines are trained on ~3–10 s references | `voices/*.wav`; the active clip is `tts.voice` |
| **transcript** | The verbatim text of the reference clip. CosyVoice's zero-shot mode requires it; IndexTTS needs no transcript; keep one on file either way for provenance | `voices/*.wav.transcript.txt` |
| **timbre** | The voice's identity/color — who it sounds like. Distinct from *delivery* (how a line is read); CosyVoice: timbre comes from the reference clip and is not instruct-controllable | `engine/capabilities.yaml` comments (notes only; not runtime config) |
| **performance style** | A named combination of tone, mood, register, and delivery instructions — the narrator's overall approach to the book | `styles/` + `recipe.yaml styles:`; the job's `performance_style` must be one of these names |
| **tone / mood / register / delivery** | Attitude toward the subject (serious, playful, ominous) / atmosphere (dark, light, tense) / formality and vocal quality (conversational, elevated, gravelly) / pacing, rhythm, emphasis | Style descriptions and `styles/*.j2` prompt text |
| **narrator** | The performing voice, credited as such in the retail metadata | `tts.voices` mapping (michael-cosyvoice) or `packaging.metadata.narrator` (ggardner/openai) |

The shipped reference clips are expressive human readings of public-domain
text (Grover Gardner reading the introduction to Machiavelli's *The Prince*),
with the verbatim transcript stored beside the clip. That is the norm for new
recipes: a licensed or public-domain reference, transcript on file.

### The performance layer (annotation)

| Term | Meaning | In the recipe |
|---|---|---|
| **annotation** | The LLM performance-director pass: it reads clean script chunks and returns performance cues without touching the text | `engine/annotation-prompt.j2`, `common/annotation.py`, `common/annotate_exec.py` |
| **annotation contract** | The declared statement of what ONE engine can consume — inline tag vocabulary, direction channel, punctuation rules, retries — from which the annotation prompt is built (#112). Swap engines, the prompt follows the declaration | `engine/capabilities.yaml` → `annotation_contract` |
| **chunk** | The unit of TTS work: a sentence-boundary slice of a chapter (openai-tts packs consecutive same-style/direction segments into one chunk up to the strict `min(chunk_size, hard_max_chars)` cap on rendered endpoint text, default 1200/4096, endpoint override wins; GPU recipes default to 300; never packs across chapter/style/direction/credits; abbreviations/initials don't force boundaries) | `tts.chunk_size`, `tts.min_chunk_chars`, `tts.hard_max_chars`, `recipe/openai-tts/run.py plan_chapter_chunks`, `common/text.py chunk_text` |
| **inline tags** | Engine-native in-text tokens interpreted, not spoken (`[breath]`, `[laughter]` on CosyVoice). IndexTTS-2.5 has none — any bracket would be read aloud, so its contract declares an empty vocabulary and the prompt forbids brackets | `annotation_contract.inline_tags`; `engine/markup-examples.md` |
| **instruct channel** | Natural-language delivery direction attached to the synthesis call (CosyVoice `inference_instruct2`: `You are a helpful assistant. <direction><|endofprompt|>`). Trained on SHORT directions — CosyVoice allows ≤ 12 words, IndexTTS ≤ 8; long comma-spliced instructs leak into the narration | `annotation_contract.instruct_channel`; the style templates are the instruct text on CosyVoice |
| **emotion channels** | IndexTTS-2.5 steers expression through three disentangled-from-timbre channels: `emo_text` (short natural-language emotion phrase, translated by the bundled QwenEmotion 0.6B), `emo_vector` (8 floats: happy, angry, sad, afraid, disgusted, melancholic, surprised, calm), `emo_audio` (a separate emotion-reference recording). `emo_alpha` (0–1) is the conditioning-strength knob | `recipe.yaml tts.emotion_mode`, `emotion_vector`, `emo_alpha`; notes in `engine/capabilities.yaml` |
| **cross-speaker style transfer** | Synthesizing speech that keeps the target speaker's timbre while performing the speaking style of a different source speaker — "speech samples that are perceived to have the identity of a target speaker and the speaking style of a supporting speaker" (Raitio & Sainio 2022). Speaking style is how speech is expressed — "in reading, chat, story-telling style, or in some emotional state such as happy and sad" (Pan & He 2021). It requires style/prosody disentangled from timbre, and its classic failure is **speaker leakage**: synthetic speech takes on the source speaker's voice identity rather than the target's. A narration-side engine capability, so it is recipe scope — declare it honestly per engine | IndexTTS-2.5 performs a bounded form of it: `emo_audio` transfers emotion from a separate emotion-reference recording, disentangled from timbre, scaled by `emo_alpha`. CosyVoice does not support it — timbre comes from the reference clip and style is steered descriptively via the instruct channel |
| **pronunciation lexicon** | System-generated per-book readings for names and terms the voice would mangle, in `generated-lexicon.json` (JSON glossary) produced by prep from the declared inventory; optional operator overrides `lexicon.pls` / `lexicon.json` win on shared graphemes and fail loudly on invalid entries whereas generated entries failing validation drop with a report entry. Entries become metadata in the annotated script's pronunciation component keyed by clean-script segment IDs and word spans — the clean script and EPUB are never edited. Uptake is declared per recipe: phonemes are rendered where `engine/capabilities.yaml pronunciation.phoneme` declares a path; alias respelling is allowed only where the engine has no phoneme path and explicitly declares `alias_respelling` (the plain-text `openai-tts` endpoint) | `common/lexicon.py`, `engine/capabilities.yaml pronunciation` |
| **prosody** | The music of speech — pacing, pauses, pitch contour, emphasis. Controlled per engine via punctuation rules, inline tags, or the instruct channel; never by silently editing the author's text | `annotation_contract.punctuation_rules`; notes in `engine/capabilities.yaml` |
| **pacing** | How fast or slow the narration moves. Engine speed knobs have OPPOSITE semantics: CosyVoice `speed` scales rendered duration (0.9 = slower); IndexTTS `duration_factor` is inverted (>1 slows, <1 speeds) | `tts.speed` vs `tts.duration_factor` comments |
| **priming / tone priming** | Keeping tone continuous across chunk seams by priming each chunk after a chapter's first from the previous chunk's tail (rolling-reference tone priming, #115); each chapter resets to the canonical reference clip. IndexTTS verdict (#119): chained engine-output references drift the voice within ~4 hops — canonical clip every chunk instead | `tts.priming`, `priming_tail_ms`; `RECIPE_PRIMING=0` kills it |
| **emotional reset point** | A boundary where performance state resets — chapters. Chapters annotate and synthesize in parallel; chunks within a chapter run serially with state passing | `common/annotate_exec.py`; both `run.py` docstrings |
| **seam / crossfade** | The join between two chunks, blended by a short overlap (`overlap_ms`, 200 ms in both recipes); IndexTTS also turns chunk joins into deliberate reader pauses (`seam_pause_ms`) | `tts.overlap_ms`, `tts.seam_pause_ms` |

### The delivery bar the pipeline enforces (ACX)

Not recipe vocabulary: these are the pipeline-standard gates every recipe's
narration must pass — the mastering chain is identical across recipes. They
are defined here because a human-class narrator has to clear them; the
recipe's job ends at narration that does.

| Term | Meaning | Where it is set (pipeline-standard) |
|---|---|---|
| **mastering** | Post-TTS audio processing: loudness normalization, peak limiting, resampling, channel format — applied with FFmpeg before packaging | `recipe/common/mastering-chain.yaml`; `recipe/common/mastering.py` |
| **ACX** | Amazon's audiobook distribution marketplace; its published audio submission requirements are the retail bar (table below) | `recipe/common/mastering-chain.yaml` qc thresholds; `recipe/common/audio.py` |
| **RMS / LUFS** | Average loudness over time. ACX measures RMS between −23 dB and −18 dB; this pipeline normalizes integrated loudness (LUFS) into that window — CosyVoice at −19.5 LUFS, IndexTTS/openai at −18, both inside the ACX band | `recipe/common/mastering-chain.yaml` loudness entries |
| **true peak (dBTP)** | The loudest single instant, ceiling −3 dB — headroom below clipping and for the store's re-encoding | shared `loudnorm.tp`, `qc.max_peak_db` |
| **LRA (loudness range)** | Variation between quiet and loud passages; the recipes target a moderate 11 LU for speech | shared `loudnorm.lra` |
| **noise floor** | 10th-percentile RMS across 0.1 s windows over non-digital-zero content; ACX requires ≤ −60 dB RMS. Padded digital-zero room tone is excluded so it cannot mask noise, and an all-silent file has no measurable floor and fails the gate (#367) | shared `qc.max_noise_floor_db` |
| **room tone** | Deliberate silence framing every chapter — 1–5 s at the head and tail, per the ACX file spec | shared `room_tone_ms.head/tail` |
| **QC** | Measured verification after mastering: loudness, peak, noise floor; chapters that fail are rejected | `recipe/common/audio.py acx_verdict`; `qc-report.json` |
| **duration / WPM gate** | Finished audio duration vs clean script word count, per chapter and whole book; outside the recipe's plausible WPM band the job fails and cannot mark complete. Default band is 90–220 WPM inclusive; per-recipe override in `recipe.yaml qc.wpm_band`; clean script words only (annotations and pronunciation respellings never change the count) | `recipe/common/qc.py`; `recipe.yaml qc.wpm_band`; `qc-report.json duration_gate` |
| **chunk leveling / seam QA** | Pre-join active-speech RMS leveling with boost/attenuation clamps and a peak ceiling; per-seam level-jump (default 6 dB) and silence-gap (default 1000 ms) flags; dropout chunk flags. `mode: flag` (default) completes with flags in `qc-report.json`; `mode: fail` fails after writing the report. OpenAI recipe bounds re-synthesis retries for level-jump/dropout chunks; GPU recipes are flag-only (chain priming determinism) | `recipe/common/chunk_qc.py`; `recipe.yaml qc.chunk_leveling` / `qc.seam_gate`; `qc-report.json chunk_leveling` / `seam_gate` |

The ACX numbers the pipeline enforces on every recipe's output:

| ACX requirement | Value | Where it is enforced (pipeline-standard) |
|---|---|---|
| RMS loudness | −23 dB to −18 dB | shared `loudness.<recipe>.target_rms_db` (−19.5 / −18 LUFS targets) |
| Peak level | ≤ −3 dB | shared `loudnorm.tp`, `qc.max_peak_db: -3.0` |
| Noise floor | ≤ −60 dB RMS | shared `qc.max_noise_floor_db: -60.0` |
| File format | 192 kbps or higher CBR MP3, 44.1 kHz, all mono or all stereo | `recipe/common/audio.py` MP3 encode (192k CBR, 44.1k, mono) |
| Room tone | 1–5 s at head and tail of each file | shared `room_tone_ms` |
| Credits | Opening and closing credits as separate files | `mp3/opening-credits.mp3`, `mp3/closing-credits.mp3` |
| Retail sample | 5 minutes or less, taken from the audiobook | `mp3/retail-sample.mp3` |

### Duration-vs-word-count sanity gate (#366)

Every recipe runs the deterministic duration gate in `common/qc.py` and
records the result in `qc-report.json` under `duration_gate` (per chapter and
whole book: word count, finished audio duration, measured WPM, band applied,
pass/fail and failure reason). The default plausible narration band is
**90–220 WPM inclusive**; speaking rate is a recipe property, so a recipe
overrides it in `recipe.yaml`:

```yaml
qc:
  wpm_band:
    min_wpm: 90
    max_wpm: 220
```

Invalid band config (non-positive, non-numeric, non-finite, or `min_wpm >=
max_wpm`) fails the job loudly before synthesis — it never silently defaults.
The word count comes from the **clean narrator script** (`script.json` segment
text), never annotated or pronunciation-rendered TTS text, so lexicon phoneme
tags or alias respellings cannot inflate or deflate it. A word is a Unicode
word-core token (letters/digits with internal apostrophes); punctuation and
markup contribute no words, and hyphenated compounds count as two tokens. The
whole-book gate compares total clean script words with the finished
`full.wav` duration.

Edge cases fail closed: zero/missing word count or duration fails with a
reason and never divides by zero. A chapter with fewer than 25 clean words
(for example a title-only chapter) is exempt from the **lower** WPM bound
because room tone dominates its short duration; it still must have positive
words and duration, is still checked against the upper bound, and still
contributes to the whole-book totals where the band applies unconditionally.

A chapter failure fails the job even when the whole-book average is in band,
and a whole-book failure fails the job even when every chapter passes. All
three recipes write the report and exit nonzero; the worker's output
validator also refuses to mark a job complete unless `duration_gate.passed`
is true.

### Per-chunk leveling and seam QA (#376)

Every recipe runs the shared pre-join leveling + seam QA in
`common/chunk_qc.py` (declared in `recipe.yaml` with identical defaults across
all three recipes). Each chunk's active-speech RMS is measured over 20 ms
windows, excluding frames below −40 dBFS so long pauses are not
over-amplified, and gained toward −20 dBFS within +18 / −24 dB clamps and a
−1 dBFS peak ceiling (never clips). After leveling, every seam is measured
for the tail/head level jump (100 ms active window; flagged at ≥6 dB) and the
silence gap (trailing + leading silence; flagged above 1000 ms). Near-silent
chunks and chunks still ≥12 dB below target after clamped leveling are
flagged dropout. Leveling writes temporary leveled copies; raw chunk
checkpoints are never re-leveled in place, so resume is deterministic and
idempotent.

```yaml
qc:
  chunk_leveling:
    target_rms_db: -20.0
    max_boost_db: 18.0
    max_attenuation_db: 24.0
    peak_ceiling_db: -1.0
    silence_threshold_db: -40.0
    window_ms: 20
    dropout_margin_db: 12.0
  seam_gate:
    mode: "flag"
    max_jump_db: 6.0
    max_silence_gap_ms: 1000.0
    seam_window_ms: 100
    retry_attempts: 1
```

Invalid config (unknown key, non-number, out-of-range, bad mode/retry count)
fails the job loudly before synthesis. `mode: flag` is the default: the job
completes and flags land in `qc-report.json` under `chunk_leveling` and
`seam_gate` (per chapter and whole-book seam count, worst jump, flagged seams,
silence-gap count/worst gap, dropout chunks, gain range, thresholds/mode,
retries attempted/succeeded). `mode: fail` writes the same report and then
exits nonzero with the seam stats in the error.

Retries are bounded by `seam_gate.retry_attempts` (default 1). The stateless
`openai-tts` recipe re-synthesizes a chunk flagged for a level jump or dropout,
keeps the better take, and replaces its checkpoint atomically so resume stays
correct. Silence-gap flags are never retried. The GPU recipes
(`michael-cosyvoice`, `ggardner-indextts`) are flag-only because re-synthesizing
a chunk inside a chapter chain changes the rolling-reference prime / chaining
reference for every later chunk. Mastering is unchanged: it remains the
pipeline-standard shared chain with no per-recipe mastering hook.

### Retail packaging (the pipeline's output spec)

The M4B/MP3 package is the pipeline's delivery format, defined in
docs/reference/audiobook-package.md — not recipe identity. The recipe
container assembles it; the formats, credits, and retail sample are the
pipeline's spec.

| Term | Meaning | Where it is set (pipeline-standard) |
|---|---|---|
| **M4B** | The audiobook container: MPEG-4 with `ftyp` brand `M4B `, `stik=2` (Apple's audiobook flag — resume position, chapter navigation, files under Books), embedded cover art, metadata | built by `common/pkg.py` |
| **chapter markers** | Embedded chapter navigation. Two styles: QuickTime chapter track (Apple Books) and Nero `chpl` atom (VLC/Android); the audiobook-package spec mandates both | `common/pkg.py` writes and validates both |
| **per-chapter MP3s** | One file per chapter (`chapter-001.mp3`, …) for platform submission — Spotify, ACX, aggregators | `common/pkg.py chapter_filename` |
| **opening / closing credits** | Spoken title, author, narrator at the start; "The End" at the finish, as separate files | `common/pkg.py output_layout` |
| **retail sample** | The store-preview excerpt (≤ 5 min; ACX asks for the first five minutes, no explicit material) | `mp3/retail-sample.mp3`; `RETAIL_SAMPLE_SECONDS` in each recipe |
| **metadata** | Package metadata describing the produced audiobook | `metadata.json` |
| **QC report** | The measured proof the output passed its gates | `qc-report.json` |

## Creating a new recipe (checklist for humans and agents)

1. Start by copying the recipe closest to your engine (`michael-cosyvoice/`
   for an instruct-channel LLM-based engine, `ggardner-indextts/` for an
   emotion-channel engine). One recipe = one directory = one Dockerfile.
2. **Declare the engine honestly in `engine/capabilities.yaml`** — with
   evidence (model card, paper sections, source revisions) for every claim.
   The `annotation_contract` block is what the system reads to build the
   LLM prompt: only tags you declare here survive into TTS input; undeclared
   brackets are dropped and counted. If the engine has no inline tags, declare
   an empty vocabulary.
3. **Record the reference voice with provenance**: a licensed or
   public-domain clip in `voices/`, the verbatim transcript beside it, and
   the rights note in the recipe README/comments.
4. **Pin everything**: model repo + revision; engine code revision in the
   Dockerfile; dependencies in `requirements.txt`.
5. **Declare `min_hardware` you have actually run** (GPU is required — the
   launch fails loudly without a GPU device request, #103).
6. **Write styles as delivery direction**, not scene lists: tone, mood,
   register, pacing, punctuation guidance. Keep instruct directions inside
   the engine's trained length (≤ 12 words CosyVoice, ≤ 8 IndexTTS).
7. **Inherit the delivery chain, don't author it.** `recipe/common/mastering-chain.yaml`
   and `recipe/common/pkg.py` are pipeline-standard: the ACX chain is one
   shared declaration and the packaging follows
   docs/reference/audiobook-package.md. Do not add per-recipe mastering or
   packaging config files.
8. **Let the QC gates judge the narration.** The inherited thresholds —
   loudness in band, peak ≤ −3 dBTP, noise floor ≤ −60 dB, room tone 1–5 s,
   and the duration-vs-word-count gate (default 90–220 WPM inclusive;
   `qc.wpm_band` in `recipe.yaml`) — reject what misses. Fix the narration,
   not the bar.
9. **Add pure-helper tests** under `tests/` (no engine install required) and
   run the shared suite too: `recipe/common/tests` bootstraps its import path
   via its `conftest.py`.
10. **Serve the author's intent, never rewrite it.** Annotations are
    metadata keyed by segment ID; the clean script is the single text
    authority; word-exact validation rejects and retries any LLM drift.
    Styles, cues, pacing, and pronunciation shape *how* the words are
    delivered — the goal is the author's reading, not an editor's. If a
    change to the spoken text seems necessary, that is prep-stage work,
    never recipe work.

Build and test (from the repo root — the Dockerfiles `COPY recipe/...`):

```bash
# Build a recipe image
docker build -f deploy/recipe-michael-cosyvoice.Dockerfile \
    -t audiobook-recipe-michael-cosyvoice:local .

# Per-recipe pure-helper tests (no torch/engine required)
cd recipe/michael-cosyvoice && PYTHONPATH=. python3 -m pytest tests/

# Shared library tests
python3 -m pytest recipe/common/tests
```

Version the recipe semantically: MAJOR for an incompatible voice change
(different voice actor or style), MINOR for an improvement (better model,
new performance style), PATCH for a fix with no audible change.

## Further reading

1. [docs/reference/voice-recipe.md](../docs/reference/voice-recipe.md) — the voice recipe schema: full field-definition tables, worker execution flow, consistency guarantees, versioning.
2. [docs/explanation/PRINCIPLES.md](../docs/explanation/PRINCIPLES.md) — the operator's principles; principle 3, "the narration is the author's reading", is the intent bar every recipe serves.
3. [docs/reference/narrator-script.md](../docs/reference/narrator-script.md) — the voice-agnostic script a recipe consumes.
4. [docs/reference/audiobook-package.md](../docs/reference/audiobook-package.md) — the pipeline's output spec the recipe container assembles.
5. [ggardner-indextts/engine/qwenemotion-safe-words.md](ggardner-indextts/engine/qwenemotion-safe-words.md) — empirically verified QwenEmotion safe-word mapping the IndexTTS annotation directions are grounded in.
6. [michael-cosyvoice/engine/annotation-prompt.j2](michael-cosyvoice/engine/annotation-prompt.j2) and [ggardner-indextts/engine/annotation-prompt.j2](ggardner-indextts/engine/annotation-prompt.j2) — the system-built annotation prompt templates (#112).
7. [michael-cosyvoice/README.md](michael-cosyvoice/README.md) — the per-recipe README pattern: engine pins, known limits, build and test.
8. [docs/explanation/overview.md](../docs/explanation/overview.md) — where the convert stage and recipe containers sit in the system.
9. ACX audio submission requirements: https://help.acx.com/s/article/what-are-the-acx-audio-submission-requirements
10. Cross-speaker style transfer — Pan & He, "Cross-Speaker Style Transfer with Prosody Bottleneck in Neural Speech Synthesis" (Interspeech 2021): https://www.isca-archive.org/interspeech_2021/pan21d_interspeech.pdf, and Raitio & Sainio, "Cross-speaker style transfer for text-to-speech using data augmentation" (2022): https://arxiv.org/abs/2202.05083
