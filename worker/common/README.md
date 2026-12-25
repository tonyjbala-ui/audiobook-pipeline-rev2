# Worker Common

Shared support for the prep and TTS workers: settings loading (`settings.py`), the OpenAI-compatible LLM client (`llm_client.py`), and storage helpers and backends (`storage.py`, `storage_backend.py`). `llm_client.py` builds `LLMSettings` from the coordinator-supplied endpoint snapshot on the claimed job (including `model`, `api_key`, `reasoning_effort`, and timeout/retry/slot settings), with `llm_env()` forwarding them to recipe containers (#327).

Storage backends and credentials are supplied by the installation and environment configuration; no secrets belong in this repository.

## Verify

Run `python3 -m pytest worker/common/tests/` after changes here, then smoke-test the affected worker with its smallest fixture.
