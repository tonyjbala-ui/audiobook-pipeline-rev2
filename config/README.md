# Config templates

YAML templates seeded into host configuration locations at install time. They contain placeholders only — real values and secrets live in host env files, never in this repository.

- `coordinator.yaml` — Coordinator service, Redis, Postgres, storage, job, and worker-timeout settings.
- `supervisor.yaml` — node identity and Coordinator connection settings. It carries no LLM or TTS endpoint configuration; both are coordinator-owned (#303, #327). Queue membership is coordinator-owned (`allowed_queues`/`effective_queues`).
- `worker-prep.yaml` — prep worker identity, connection, OCR, normalization, and validation settings.
- `worker-tts.yaml` — TTS worker identity and connection settings. Queues are coordinator-owned, and TTS endpoints, voices, and recipe selection belong to the coordinator (#303); nodes hold no TTS API config.

See the install and update flow in [`../deploy/README.md`](../deploy/README.md) and the environment manifests in [`../deploy/environments/`](../deploy/environments/README.md).
