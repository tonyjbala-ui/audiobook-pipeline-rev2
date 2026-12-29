# OpenAI-compatible TTS API recipe

Synthesis runs through a pre-supplied OpenAI-compatible `/v1/audio/speech`
endpoint — no local GPU, no engine weights, no torch. One recipe = one
image = one engine; this recipe owns synthesis only, and reuses
`recipe/common/` for the downstream pipeline (chunking, crossfade join,
ACX mastering, M4B/MP3 packaging, credits, retail sample).

## Configuration (coordinator-owned endpoint)

The coordinator owns the live TTS endpoint collection (#303). This recipe
declares `model: {source: endpoint, id: fish_audio}` and is enabled only while
an announced endpoint advertises that model. An operator announces the
endpoint at `POST /api/v1/tts-endpoints`; the coordinator interrogates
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

## Job shape

A convert job names the recipe from the coordinator manifest, for example
`metadata.voice_recipe: {"name": "openai-tts"}`. The coordinator resolves the
recipe image, engine and endpoint, then hands the resolved recipe to the
worker at claim time. `engine == "api"` is the ONE signal that a recipe needs
no GPU (skips the GPU device request and the GPU-or-fail check, #103).
Everything else stays GPU-or-fail.

## Contract

- One speech call per chunk (`tts.chunk_size`, default 300 chars).
- Response bytes are converted to mono WAV at 24000 Hz with ffmpeg before
  the standard mastering chain.
- Pronunciation lexicon uptake (#352) is declared explicitly in
  `engine/capabilities.yaml`: this plain-text-only endpoint has no phoneme or
  instruct channel, so operator alias respellings are applied in the
  performance layer only; phoneme entries fail loudly. The clean script and
  EPUB are never edited.
- Fail loudly (nonzero exit) on missing config or a failed speech call; the
  worker reports the endpoint's HTTP status code through `/jobs/{id}/fail`.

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
