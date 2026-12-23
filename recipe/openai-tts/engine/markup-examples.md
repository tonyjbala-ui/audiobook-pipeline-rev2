# OpenAI-compatible TTS API markup examples

This engine has **no inline narrative tags** — the request body carries
only plain text, a named voice id, a model id and a response format:

```json
{ "model": "tts-1", "input": "The quick brown fox.", "voice": "alloy", "response_format": "wav" }
```

The response body is audio bytes (default `wav`). There is no instruct
channel and no emotion vocabulary: delivery comes from the endpoint's own
voice. The response is converted to mono WAV at the declared sample rate
(24000 Hz) before the pipeline's standard mastering chain runs.
