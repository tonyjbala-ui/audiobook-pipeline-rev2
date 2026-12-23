# OpenAI-compatible TTS API recipe

Synthesis runs through a pre-supplied OpenAI-compatible `/v1/audio/speech`
endpoint — no local GPU, no engine weights, no torch. One recipe = one
image = one engine; this recipe owns synthesis only, and reuses
`recipe/common/` for the downstream pipeline (chunking, crossfade join,
ACX mastering, M4B/MP3 packaging, credits, retail sample).

## Configuration (out of band, owned by the supervisor)

The supervisor owns the TTS API config (`config/supervisor.yaml` `tts_api:`
block, provisioned out of band like the LLM endpoint) and injects it into
the TTS worker as `TTS_API_*` env vars; the worker forwards them into this
recipe container with a prefix rule. Never put a worker-side copy in
`worker-tts.yaml`.

| Env var | Default | Meaning |
|---|---|---|
| `TTS_API_BASE_URL` | (required) | Base URL of the OpenAI-compatible endpoint |
| `TTS_API_KEY` | (none) | Bearer token when the endpoint requires one |
| `TTS_API_MODEL` | (required) | Model id the endpoint expects |
| `TTS_API_VOICE` | (none) | Optional named voice id; the endpoint's default voice is used when unset |
| `TTS_API_RESPONSE_FORMAT` | `wav` | Audio response format |
| `TTS_API_TIMEOUT_SECONDS` | `120` | Per-request timeout |

## Job shape

`voice_recipe: {"image": "audiobook-recipe-openai-tts:local", "engine": "api"}`
— `engine == "api"` is the ONE signal that a recipe needs no GPU (skips the
GPU device request and the GPU-or-fail check, #103). Everything else stays
GPU-or-fail.

## Contract

- One speech call per chunk (`tts.chunk_size`, default 300 chars).
- Response bytes are converted to mono WAV at 24000 Hz with ffmpeg before
  the standard mastering chain.
- Fail loudly (nonzero exit) on missing config or a failed speech call.

## Build and test

```bash
docker build -f deploy/recipe-openai-tts.Dockerfile \
    -t audiobook-recipe-openai-tts:local .

cd recipe/openai-tts && PYTHONPATH=. python3 -m pytest tests/
```

## Install flags (GPU-less path)

A node without a GPU can be installed with the `convert` queue through the
OpenAI-compatible TTS API without building the heavy GPU recipe images:

```bash
sudo sh install.sh node --coordinator-url <url> --operator-api-key <key> \
    --node-id <id> --redis-password <password> --llm-url <llm endpoint> \
    --tts-api-url <tts endpoint> --tts-api-model <model id> \
    --tts-api-key <key> --tts-api-voice <voice id>   # key/voice optional
```

GPU recipe images are skipped by default (`gpu_images: false` in the state
file); pass `--gpu-images` to opt in. `AUDIOBOOK_SKIP_GPU_IMAGES=1` is
rendered into `/etc/audiobook/node.env` and reaches `deploy/build-images.sh`
through the systemd unit's `EnvironmentFile=`, so the GPU recipe builds are
skipped on a cold boot. On a GPU-less host, `install.sh` defaults the
standalone `--queues` to `prep,convert` when `--tts-api-url` is supplied
(otherwise it stays `prep`). Set `--queues prep,convert` explicitly if you
want the convert queue without the install-time default. Do not hand-edit
node.env without editing the state file; the state file is the source of
truth.
