# OpenAI-compatible TTS API recipe

Synthesis runs through a pre-supplied OpenAI-compatible `/v1/audio/speech`
endpoint — no local GPU, no engine weights, no torch. One recipe = one
image = one engine; this recipe owns synthesis only, and reuses
`recipe/common/` for the downstream pipeline (chunking, crossfade join,
ACX mastering, M4B/MP3 packaging, credits, retail sample).

## Configuration (coordinator-owned endpoint)

The coordinator owns the live TTS endpoint collection (#303). This recipe
declares `model: {source: endpoint, id: fish_audio}` and is enabled only while
an announced endpoint advertises that model. An endpoint may also declare an
optional `chunk_size` override, forwarded to the recipe as
`TTS_API_CHUNK_SIZE`. An operator announces the endpoint at
`POST /api/v1/tts-endpoints`; the coordinator interrogates
`/v1/models` and `/v1/audio/voices?model=...`, serves the resulting voice
manifest at `GET /api/v1/recipes`, and hands the resolved recipe and endpoint
details to the TTS worker over the authenticated claim response.

The worker configures the recipe container with `TTS_API_*` env vars from that
claim handoff; no node-level endpoint config exists.

| Env var | Default | Meaning |
|---|---|---|
| `TTS_API_BASE_URL` | (required) | Base URL of the OpenAI-compatible endpoint |
| `TTS_API_KEY` | (none) | Bearer token when the endpoint requires one |
| `TTS_API_MODEL` | (required) | Model id the endpoint expects |
| `TTS_API_VOICE` | (none) | Optional named voice id; the endpoint's default voice is used when unset |
| `TTS_API_RESPONSE_FORMAT` | `wav` | Audio response format |
| `TTS_API_TIMEOUT_SECONDS` | `120` | Per-request timeout |
| `TTS_API_CHUNK_SIZE` | (recipe default) | Optional per-endpoint chunk size override from the coordinator claim handoff; takes precedence over `recipe.yaml tts.chunk_size` |
| `TTS_API_MAX_RETRIES` | `4` | Retries after the first attempt on HTTP 429/5xx (`recipe.yaml tts.retry.max_retries` default) |
| `TTS_API_RETRY_BASE_SECONDS` | `1.0` | Base delay for capped exponential backoff |
| `TTS_API_RETRY_MAX_SECONDS` | `30.0` | Cap for computed exponential backoff (explicit `Retry-After` is honored as-is) |
| `TTS_API_RETAIN_CHUNK_WAVS` | `false` | Keep raw per-chunk WAVs after rollup (#374). Precedence: this env override > `recipe.yaml tts.retain_chunk_wavs` > `false`. The worker sets it to `1`/`0` from convert job `metadata.retain_chunk_wavs`. |

## Job shape

A convert job names the recipe from the coordinator manifest, for example
`metadata.voice_recipe: {"name": "openai-tts"}`. The coordinator resolves the
recipe image, engine and endpoint, then hands the resolved recipe to the
worker at claim time. `engine == "api"` is the ONE signal that a recipe needs
no GPU (skips the GPU device request and the GPU-or-fail check, #103).
Everything else stays GPU-or-fail.

## Contract

- One speech call per packed chunk (#373). Chunk size precedence is endpoint
  override (`TTS_API_CHUNK_SIZE` from the coordinator claim `chunk_size`) >
  `recipe.yaml tts.chunk_size` > 1200 chars. The default was raised from 300
  to 1200 chars (#363): field data from Snow-Shoe Thompson (11,859 words, one
  chapter) showed 330+ API calls at 300 chars (~1 req/3 s on OpenRouter) and
  could not finish within a direct Google Tier 1 100 req/day allowance.
  At 1200 chars the same book made 142 body calls (63,864 chars) before
  packing; packing consecutive same-style segments brings that to about 54
  body calls (plus 2 credits), with fewer seams and well under the 4096-char
  OpenAI `/v1/audio/speech` input limit. Tradeoff: call count/quota and seam
  prosody improve with larger chunks while failure granularity grows;
  per-chunk checkpoints and retry/backoff bound the loss to the in-flight
  packed chunk. Operators on endpoints with a lower input cap can set
  `chunk_size` on the endpoint or in `recipe.yaml`.
- Packing rules (#373): consecutive segments with identical performance style
  and direction are packed into one speech call up to `chunk_size`, the
  smaller of the configured `tts.chunk_size` and `tts.hard_max_chars`.
  Packing never crosses chapter, style, or direction boundaries; opening and
  closing credits stay separate standalone calls, and non-narrated
  frontmatter/backmatter is filtered before planning. `chunk_size` is a
  strict cap measured on the rendered endpoint input (post-pronunciation text,
  including the single spaces inserted between packed segments). A single
  segment longer than the cap still splits within itself at sentence/word
  boundaries. Pronunciation lexicon rendering happens per constituent segment
  before packing, so each segment's spans apply at their own offsets and the
  clean script/EPUB are never edited. `annotated-script.json` records a
  `chunks` list (`chapter`, `index`, `segment_ids`, `style`, `direction`,
  `checkpoint`) mapping every packed call back to its constituent segment IDs.
- Short fragments (under `tts.min_chunk_chars`, default 35 chars) merge into
  a neighbouring chunk only within the same style/direction group and never
  past the configured chunk cap (the smaller of `tts.chunk_size` and
  `tts.hard_max_chars`; `tts.hard_max_chars` defaults to 4096, the OpenAI
  speech input limit). If the cap leaves no room, the fragment stays separate
  rather than exceeding it. Chunk splitting uses a feasible abbreviation guard
  so `Mr.`, `Dr.`, `U.S.`, `e.g.`, and initials such as `John A. Smith` do
  not force a boundary. The guard is heuristic: a period after a listed
  abbreviation or initial that truly ends a sentence is kept with the next
  text; the word-boundary split still enforces the size cap.
- Response bytes are converted to mono WAV at 24000 Hz with ffmpeg before
  the standard mastering chain.
- Retry/backoff (#363): HTTP 429 and 5xx responses retry up to
  `tts.retry.max_retries` (default 4 retries, 5 attempts total) with capped
  exponential backoff (`base_delay_seconds` 1.0, `max_delay_seconds` 30.0).
  A valid `Retry-After` header (delta-seconds or HTTP-date) is honored
  exactly instead of the computed backoff. Non-transient 4xx responses are
  never retried. Exhaustion fails loudly with HTTP status, attempt count,
  max retries, last Retry-After/backoff, and response detail; no chunk is
  silently skipped and partial audio is never returned as success.
- Per-chunk checkpoints (#362, #373): each completed packed chunk is written
  atomically (write-then-rename) to a flat
  `CHECKPOINT_DIR/chapter-NNN-chunk-IIII-<hash>.wav` file before the next call.
  A packed chunk is one checkpoint unit. The identity hash (v2) covers the
  rendered packed chunk text, its constituent `segment_ids`, style, direction,
  and audio-determining config (model, voice, base URL, response format,
  output sample rate), so changed script text, packing, chunk_size,
  style/direction, lexicon rendering, recipe, voice, or endpoint config never
  silently reuses stale audio; mismatched files are invalidated with a warning
  and only affected packed chunks are re-called. Re-planning with the same
  inputs/config is deterministic and reuses completed packed chunks on resume.
  Pre-packing v1 per-chunk checkpoints (including those left by an in-flight
  job on upgrade) are invalidated and re-called, never reused under the new
  packed identity; completed mastered `chapter-NNN.wav` checkpoints use the
  unchanged format/name and still load. The flat `chapter-*.wav` naming is
  persisted/restored by the existing worker checkpoint mechanism. Once a
  chapter masters, the chunk files roll up into the existing mastered
  `chapter-NNN.wav` checkpoint and are removed by default; loading an existing
  chapter checkpoint ignores chunk files and cleans orphans.
- Raw chunk retention (#374): off by default. Enable per convert job with
  `metadata.retain_chunk_wavs: true` (the worker forwards it as
  `TTS_API_RETAIN_CHUNK_WAVS=1`; `false` forwards `0`), or change the declared
  `recipe.yaml tts.retain_chunk_wavs: false` default in a rebuilt recipe image.
  When on, rollup copies each raw packed chunk WAV to the job's output artifact
  tree at `/output/retained-chunks/chapter-NNN-chunk-IIII-<hash>.wav` (host/S3:
  `audio/{job_id}/retained-chunks/`), keeping the existing chunk checkpoint
  name, chapter number `NNN`, zero-based packed chunk index `IIII`, and cache
  hash. `retained-chunks/manifest.json` records chapter association, chunk
  order, per-file bytes, join parameters (`overlap_ms`, sample rate, pack
  rate), and mastering targets/room-tone settings. `qc-report.json` gains a
  `retained_chunks` block with `count`, `bytes`, `location`, and `manifest`
  only when retention is on; with it off the report and disk behavior are
  unchanged. Retained chunks are never auto-deleted. Prune them explicitly
  with `prune_retained_chunks(output_dir)` or the recipe CLI:
  `python3 recipe/openai-tts/run.py --prune-retained-chunks <job_output_dir>`
  (or in the container, `docker run --rm -v <job_output_dir>:/out
  audiobook-recipe-openai-tts:local --prune-retained-chunks /out`). Prune
  removes only files matching the retained-chunk naming plus the manifest,
  and leaves every other artifact untouched.
  The retained chunks + manifest are sufficient for an operator to re-master
  each chapter with zero TTS calls: load `manifest.json`, call
  `common.audio.crossfade_join` on each chapter's ordered `chunks[].file` with
  `join.overlap_ms`, then `common.audio.master_wav` with
  `mastering.target_lufs`, `join.pack_sample_rate`, and
  `room_tone_af(mastering.room_tone_head_ms, mastering.room_tone_tail_ms)`.
  This delivers the sufficiency path, not a one-command full re-package; the
  opening/closing credits are synthesized separately and are not chunk
  checkpoints. This is openai-tts chunk retention only; the general
  artifact-retention policy remains #123.
- Pronunciation lexicon uptake (#352) is declared explicitly in
  `engine/capabilities.yaml`: this plain-text-only endpoint has no phoneme or
  instruct channel, so operator alias respellings are applied in the
  performance layer only; phoneme entries fail loudly. Lexicon spans are
  applied per constituent segment when composing a packed TTS chunk, so
  offsets and override/generated behavior are unchanged by packing. The clean
  script and EPUB are never edited.
- Fail loudly (nonzero exit) on missing config or a failed speech call; the
  worker reports the endpoint's HTTP status code through `/jobs/{id}/fail`.
- Run the shared duration-vs-word-count QC gate (#366): finished chapter and
  whole-book duration vs clean script words (never pronunciation respellings)
  must sit inside `recipe.yaml qc.wpm_band` (default 90–220 WPM inclusive;
  invalid config fails loud). The verdict is recorded in `qc-report.json` as
  `duration_gate`; an out-of-band, zero, or missing result exits nonzero and
  cannot mark the job complete. Chapters under 25 words are exempt from only
  the lower bound; the upper bound and whole-book gate still apply.
- Run the shared per-chunk leveling and seam QA (#376, `common/chunk_qc.py`):
  each chunk's active-speech RMS is gained toward `qc.chunk_leveling`
  `target_rms_db` (default −20 dBFS) within `max_boost_db` / `max_attenuation_db`
  clamps and a `peak_ceiling_db` (default −1 dBFS) so scaling never clips;
  near-silent or post-leveling-far-below-target chunks are flagged dropout.
  After leveling, every join is checked for a level jump ≥ `seam_gate.max_jump_db`
  (default 6 dB) and a silence gap > `seam_gate.max_silence_gap_ms` (default
  1000 ms). Leveling runs on temporary leveled copies, so raw per-chunk
  checkpoints are untouched and re-leveling on resume is idempotent.
  `seam_gate.mode` defaults to `flag` (flags recorded in `qc-report.json` under
  `chunk_leveling` / `seam_gate`; the job completes); `mode: fail` writes the
  report and exits nonzero with the seam stats in the error. Invalid config
  fails before synthesis.
- Because this recipe is stateless, it wires the shared bounded retry
  (`qc.seam_gate.retry_attempts`, default 1): a chunk flagged for a level jump
  or dropout is re-synthesized, the better take is kept, and that chunk's
  checkpoint is updated atomically so resume stays correct. Silence-gap flags
  are flag-only. The GPU recipes remain flag-only because re-synthesis would
  change the chapter chain's priming reference.
- Mastering stays the pipeline-standard shared chain — no per-recipe mastering
  hook; leveling/seam QA is pre-join chunk processing + QC.

### Re-mastering from retained chunks (zero TTS calls)

After a run with retention on, rejoin and re-master each chapter from the
retained raw chunks without calling TTS:

```python
import json, pathlib, sys
sys.path.insert(0, "recipe")  # repo checkout, or container /opt/recipe
from common.audio import crossfade_join, master_wav, room_tone_af

out = pathlib.Path("/var/lib/audiobook/audio/<job_id>")
manifest = json.loads((out / "retained-chunks" / "manifest.json").read_text())
join, mastering = manifest["join"], manifest["mastering"]
dest = out / "remaster"
for chapter in manifest["chapters"]:
    chunks = [out / chunk["file"] for chunk in chapter["chunks"]]
    joined = dest / f"chapter-{chapter['chapter']:03d}-joined.wav"
    crossfade_join(chunks, joined, join["overlap_ms"])
    master_wav(
        joined,
        dest / f"chapter-{chapter['chapter']:03d}.wav",
        mastering["target_lufs"],
        join["pack_sample_rate"],
        room_tone_af(mastering["room_tone_head_ms"], mastering["room_tone_tail_ms"]),
    )
```

The existing `metadata.json`, credits, and packaging inputs remain in the job
output tree for repackaging. Retained chunks are narrated chapter chunks;
opening/closing credits are not chunk checkpoints.

## Build and test

```bash
docker build -f deploy/recipe-openai-tts.Dockerfile \
    -t audiobook-recipe-openai-tts:local .

cd recipe/openai-tts && PYTHONPATH=. python3 -m pytest tests/
```

## GPU-less node install

A node without a GPU can be installed with the `convert` queue without
building the heavy GPU recipe images:

```bash
sudo sh install.sh node --coordinator-url <url> --operator-api-key <key> \
    --node-id <id> --redis-password <password> --llm-url <llm endpoint> \
    --queues prep,convert
```

Then announce the TTS endpoint to the coordinator with the operator key:

```bash
curl -X POST http://<coordinator>:8000/api/v1/tts-endpoints \
  -H "Authorization: Bearer <operator key>" \
  -H "Content-Type: application/json" \
  -d '{"endpoint_id": "fish", "base_url": "http://tts:8080/v1", "api_key": "<tts api key>", "model": "fish_audio"}'
```

GPU recipe images are skipped by default (`gpu_images: false` in the state
file); pass `--gpu-images` to opt in. `AUDIOBOOK_SKIP_GPU_IMAGES=1` is
rendered into `/etc/audiobook/node.env` and reaches `deploy/build-images.sh`
through the systemd unit's `EnvironmentFile=`, so the GPU recipe builds are
skipped on a cold boot. Do not hand-edit node.env without editing the state
file; the state file is the source of truth.
