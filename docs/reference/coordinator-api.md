# Coordinator API

REST API for job submission, status tracking, and worker management.

## Base URL

```
http://coordinator:8000/api/v1
```

A machine-readable OpenAPI reference generated from the live app is checked
in at [`openapi.json`](openapi.json). Regenerate it with
`docs/reference/generate_openapi.py` after route or model changes; the test suite
(`coordinator/tests/test_api_reference.py`) fails if it drifts from the
implementation.

## Authentication

Callers send an API key in the `Authorization` header:

```
Authorization: Bearer <api-key>
```

Two classes, defined in [ADR-005](../decisions/005-node-commissioning.md):

| Class | Held by | Can call |
| --- | --- | --- |
| Operator | `/etc/audiobook/coordinator.env` as `API_KEY_OPERATOR` | Jobs, list and read endpoints, node invite, patch, probe, rotate-key, drain, decommission |
| Node | `/etc/audiobook/node.env` as `API_KEY` | Node register and heartbeat, worker register, heartbeat, and unregister, probe failure, job progress, job complete, job fail |

`GET /health` takes no key. It returns `coordinator_id` and no keys. Every other endpoint returns 401 when the key is missing, unknown, or the wrong class for that route.

A worker or supervisor cannot create a node. `POST /nodes` with an operator key is the only authorization. Register calls with a missing bearer, an operator key, or a key for a node that was never invited return 401 and write nothing.

The coordinator stores SHA-256 hashes of keys. Node keys are created by `POST /nodes` and are not listed in `config/coordinator.yaml`. Operator keys are `auth.operator_api_keys` in `config/coordinator.yaml`.

## TTS endpoints and voice manifest

The coordinator owns the live TTS endpoint collection (#303). One endpoint is
one TTS model; endpoint credentials never appear in the manifest or operator
job reads.

### Announce a TTS endpoint

```
POST /tts-endpoints
```

Operator key. The coordinator interrogates the endpoint (`GET /v1/models` and
`GET /v1/audio/voices?model=...`), records its model and voices, and enables
recipes bound to that model.

```json
{
  "endpoint_id": "fish",
  "base_url": "http://tts:8080/v1",
  "api_key": "…",
  "model": "fish_audio",
  "response_format": "wav",
  "timeout_seconds": 120,
  "chunk_size": 1200
}
```

`chunk_size` is optional (characters per speech call); when present it is
forwarded to the recipe as `TTS_API_CHUNK_SIZE` and overrides the recipe's
default (#363). `GET /tts-endpoints`, `GET /tts-endpoints/{id}`,
`POST /tts-endpoints/{id}/refresh`, and `DELETE /tts-endpoints/{id}` manage
the collection. A failed refresh marks the model unavailable and removes its
recipes from the served manifest.

### Voice/recipe manifest

```
GET /recipes
```

Readable by any authenticated key: operator, agent, or node. The coordinator
owns the recipe catalog, loaded from the human-authored `recipe/` directory;
workers fetch this manifest and never bake their own copy (#273).

**Response `200`:**

```json
{
  "recipes": [
    {
      "name": "openai-tts",
      "version": "…",
      "image": "…",
      "narrator": "…",
      "voice": "alloy",
      "voices": ["alloy"],
      "styles": [{"name": "neutral", "description": "…"}],
      "model": "…",
      "engine": "api",
      "min_hardware": {"gpu": false, "vram_gb": 0, "ram_gb": 0, "disk_gb": 0}
    }
  ]
}
```

| Field | Description |
| --- | --- |
| `name`, `version`, `image` | Recipe identity and the recipe container image the worker runs. |
| `narrator`, `voice`, `voices` | Default narrator and voice, and the supported voice list. Endpoint-backed recipes add the voices reported by their live endpoint. |
| `styles` | Supported performance styles, each with a `name` and `description`. |
| `model`, `engine` | Model the recipe targets and its engine; endpoint-backed recipes report `engine: "api"`. |
| `min_hardware` | Hardware floor (`gpu`, `vram_gb`, `ram_gb`, `disk_gb`) used by the claim-time GPU/VRAM gate (#305). |

Only enabled recipes are returned: an endpoint-backed recipe appears only
while its endpoint model is available, and a failed endpoint refresh removes
its recipes from the manifest. Endpoint credentials never appear in the
response. The payload is built by
`package_contract.recipe_catalog.manifest_from_catalog`.

## LLM endpoints

The coordinator owns the LLM endpoint configuration (#327). Register
OpenAI-compatible chat-completions endpoints once on the coordinator; workers
receive the full resolved endpoint (including `api_key`) in the authenticated
`POST /jobs/{job_id}/claim` response. Public job reads (`GET /jobs`,
`GET /jobs/{job_id}`) and logs never include `api_key`. Registrations persist
in PostgreSQL across coordinator restarts. All routes require an operator key;
unauthenticated, node, and agent keys return `401`.

### Register an LLM endpoint

```
POST /llm-endpoints
```

The coordinator probes `GET /v1/models` (with the bearer key when supplied)
and stores the endpoint. The first registered endpoint becomes the active
default unless `is_default` is set.

```json
{
  "endpoint_id": "local-llm",
  "base_url": "http://llm:8080/v1",
  "api_key": "…",
  "model": "local-model",
  "reasoning_effort": "low",
  "timeout_seconds": 120,
  "slots": 4,
  "retry_budget_seconds": 600,
  "is_default": true
}
```

Fields accepted: `endpoint_id` (generated when omitted), `base_url`
(required), optional `api_key`, optional `model` (sent in chat completions
when set), optional `reasoning_effort` (sent when set), `timeout_seconds`
(default 120), `slots`, `retry_budget_seconds` (default 600), and
`is_default` (alias `default`).

**Response `201`:** the public endpoint record. `api_key` is never returned;
`has_api_key` reports whether one is stored.

```json
{
  "endpoint_id": "local-llm",
  "base_url": "http://llm:8080/v1",
  "model": "local-model",
  "reasoning_effort": "low",
  "timeout_seconds": 120,
  "slots": 4,
  "retry_budget_seconds": 600,
  "is_default": true,
  "available": true,
  "status": "available",
  "last_error": "",
  "last_checked_at": "2026-12-25T00:00:00Z",
  "has_api_key": true
}
```

### Manage LLM endpoints

- `GET /llm-endpoints` — list public (redacted) endpoints.
- `GET /llm-endpoints/{endpoint_id}` — one public endpoint.
- `PATCH /llm-endpoints/{endpoint_id}` (also `PUT`) — update fields,
  including changing the active default with `{"is_default": true}`
  (alias `default` / `active`).
  Connection changes (`base_url`, `api_key`, `model`) re-probe the endpoint.
- `POST /llm-endpoints/{endpoint_id}/activate` — make this endpoint the active
  default.
- `POST /llm-endpoints/{endpoint_id}/refresh` (alias `/probe`) — health check;
  marks the endpoint `available` or `unavailable` (`model_unavailable` when a
  declared model is missing from `/v1/models`).
- `DELETE /llm-endpoints/{endpoint_id}` — remove; another endpoint is promoted
  to default when the removed one was active.

Swapping or updating the active endpoint takes effect on the next claimed job
without restarting or re-installing worker nodes.

## Jobs

### Submit a prep job

```
POST /jobs
```

Requires an **operator** key.

**Request:**

```json
{
  "type": "prep",
  "input_format": "pdf",
  "input_url": "file:///var/lib/audiobook/input/book.pdf",
  "metadata": {
    "title": "The Castle",
    "author": "Jane Doe",
    "customer_id": "customer-123"
  }
}
```

**Fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `type` | string | Yes | `prep` |
| `input_format` | string | Yes | `pdf` or `epub` |
| `input_url` | string | Yes | `file://` URL or absolute path to the source document |
| `metadata` | object | No | Optional metadata. Extracted from the source when omitted. |
| `metadata.title` | string | No | Book title hint (used for header detection) |
| `metadata.author` | string | No | Author name hint |
| `metadata.page_range` | [int, int] | No | 1-based inclusive page range to process (e.g., `[1, 20]`) |
| `metadata.normalization` | object | No | Per-job text normalization overrides. See [Tuning](../../worker/prep/TUNING.md). |
| `debug` | boolean | No | Per-job debug mode (default `false`). When `true`, the worker uploads structured job logs and intermediate working files/checkpoints under the job's `debug/` prefix on success and failure; `GET /jobs/{job_id}` returns it as `debug_prefix` (also aliased as `debug_s3_prefix`). |
| `llm_endpoint` | string | No | Optional LLM endpoint id override (also accepted as `metadata.llm_endpoint`); defaults to the coordinator's active/default endpoint. Submission fails fast with `400 llm_endpoint_unavailable` when no usable endpoint is configured. |

**Normalization override fields** (all optional, defaults from host config):

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `indent_pt` | float | 4.5 | Minimum indent (pt) for a new paragraph |
| `gap_pt` | float | 2.5 | Extra vertical gap (pt) for a paragraph break |
| `pitch_min_pt` | float | 6.0 | Minimum valid line spacing (pt) |
| `pitch_max_pt` | float | 40.0 | Maximum valid line spacing (pt) |
| `mid_sentence_min_words` | int | 6 | Min words before auto-joining mid-sentence breaks |
| `running_min_units` | int | 3 | Min pages a line must repeat to be a running header |
| `running_max_words` | int | 12 | Max words in a running header candidate |
| `header_title_similarity` | float | 0.9 | Min similarity to book title for header detection |

**Response (201):**

```json
{
  "job_id": "uuid",
  "status": "submitted",
  "created_at": "2026-11-17T10:00:00Z"
}
```

### Submit a convert job

```
POST /jobs
```

Requires an **operator** key. A convert job references the book package by `prep_job_id`: the coordinator runs the **package admission gate** (manifest version, quality profile, artifact completeness, checksum integrity, semantic cross-references) against the completed prep job's package before the job is queued. A job that fails admission is rejected and never reaches the recipe container.

**Request:**

```json
{
  "type": "convert",
  "prep_job_id": "{prep_job_id}",
  "metadata": {
    "performance_style": "neutral",
    "voice_recipe": {}
  }
}
```

**Fields:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `type` | string | Yes | `convert` |
| `prep_job_id` | string | Yes | The completed prep job whose package is converted |
| `metadata` | object | No | Optional. See below. |
| `metadata.performance_style` | string | No | Performance style (default `neutral`). Validated against the recipe's supported styles. |
| `metadata.voice_recipe` | object | Yes | Recipe selection from the manifest, e.g. `{"name": "openai-tts", "voice": "alloy"}`. Resolved by the coordinator; the worker receives the recipe image and endpoint details on the authenticated claim response. |
| `debug` | boolean | No | Per-job debug mode (default `false`). When `true`, the worker uploads structured job logs and intermediate working files/checkpoints under the job's `debug/` prefix on success and failure; `GET /jobs/{job_id}` returns it as `debug_prefix` (also aliased as `debug_s3_prefix`). |
| `llm_endpoint` | string | No | Optional LLM endpoint id override (also accepted as `metadata.llm_endpoint`); defaults to the coordinator's active/default endpoint. Submission fails fast with `400 llm_endpoint_unavailable` when no usable endpoint is configured. |

**Admission errors** (on top of the standard `400`/`401` errors):

| HTTP | `error.code` | Meaning |
|------|--------------|---------|
| 404 | `package_not_found` | No prep job with that id, or its package has no manifest |
| 409 | `package_stale` | The prep job has not reached `prep_complete` |
| 422 | `package_incomplete` | No package URL, not accessible on this host, or required artifacts missing |
| 422 | `package_corrupt` | Manifest or artifact failed checksum verification |
| 422 | `package_version_unsupported` | Manifest version is not supported |
| 422 | `package_invalid` | Package failed semantic or cross-artifact validation |

`error.details.violations` lists every contract violation (code + message).

**Response (201):**

```json
{
  "job_id": "uuid",
  "status": "submitted",
  "created_at": "2026-11-17T10:00:00Z"
}
```

### Get job status

```
GET /jobs/{job_id}
```

Requires an **operator** key.

**Response (200):**

```json
{
  "job_id": "uuid",
  "type": "prep",
  "status": "prep_complete",
  "input_format": "pdf",
  "input_url": "file:///var/lib/audiobook/input/book.pdf",
  "package_url": "file:///var/lib/audiobook/packages/{job_id}/",
  "output_url": null,
  "metadata": {},
  "prep": {
    "worker_id": "worker-abc",
    "started_at": "2026-11-17T10:00:00Z",
    "completed_at": "2026-11-17T10:05:00Z",
    "total_pages": 342,
    "kept_pages": 318,
    "skipped_pages": 24
  },
  "convert": {},
  "progress": {},
  "error": null,
  "retry_count": 0,
  "debug": false,
  "debug_prefix": null,
  "debug_s3_prefix": null,
  "created_at": "2026-11-17T09:59:00Z",
  "updated_at": "2026-11-17T10:05:00Z"
}
```

For a convert job, `status` is `complete` and `output_url` is set when finished.

Every job response includes `llm_endpoint` with the resolved non-secret
metadata (`endpoint_id`, `base_url`, `model`, `reasoning_effort`, timeout/slot
settings, `has_api_key`). `api_key` is omitted from `GET /jobs` and
`GET /jobs/{job_id}`; only the authenticated node claim response returns the
full resolved config including `api_key`.

### Get job attempt history

```
GET /jobs/{job_id}/attempts
```

Requires the `jobs:read` scope (operator or agent key). Returns every claim
attempt for the job in ascending `attempt` order. Rows come from the
append-only `job_attempts` table and are never deleted when `job_claims`
rotates, retries, or completes the job (#180).

**Response `200`:**

```json
{
  "job_id": "uuid",
  "attempts": [
    {
      "job_id": "uuid",
      "attempt": 1,
      "node_id": "prep-1",
      "worker_id": "uuid-a",
      "worker_type": "prep",
      "claimed_at": "2026-11-17T10:00:00Z",
      "ended_at": "2026-11-17T10:02:00Z",
      "outcome": "failed",
      "parse_ms": 12000,
      "analyze_ms": 8000,
      "convert_ms": null
    },
    {
      "job_id": "uuid",
      "attempt": 2,
      "node_id": "prep-1",
      "worker_id": "uuid-b",
      "worker_type": "prep",
      "claimed_at": "2026-11-17T10:02:05Z",
      "ended_at": "2026-11-17T10:08:00Z",
      "outcome": "completed",
      "parse_ms": 11000,
      "analyze_ms": 7500,
      "convert_ms": null
    }
  ],
  "total": 2
}
```

`outcome` is one of `claimed`, `in_progress`, `completed`, `failed`,
`cancelled`, or `abandoned` (claim lease expired/rotated). `parse_ms`,
`analyze_ms`, and `convert_ms` are integer milliseconds and stay `null`
until the worker reports them on `/progress`, `/complete`, or `/fail`.
On a failed attempt, `retryable` (boolean) and `error_code` (string) carry
the worker's failure classification from `/fail` (#317) and are `null`
otherwise. An unknown job returns `404 job_not_found`.

### List jobs

```
GET /jobs?status=prep_complete&limit=50&offset=0
```

Requires an **operator** key.

**Query Parameters:**

| Param | Type | Default | Description |
|-------|------|---------|-------------|
| `status` | string | all | Filter by status |
| `limit` | int | 50 | Max results (1-200) |
| `offset` | int | 0 | Pagination offset |
| `customer_id` | string | - | Filter by `metadata.customer_id` |

**Response (200):**

```json
{
  "jobs": [...],
  "total": 150,
  "limit": 50,
  "offset": 0
}
```

### Cancel a job

```
POST /jobs/{job_id}/cancel
```

Requires an **operator** key. Only jobs not in a terminal state can be cancelled.

**Response (200):**

```json
{
  "job_id": "uuid",
  "status": "cancelled"
}
```

## Workers

### Register a worker

```
POST /workers/register
```

Requires a **node** key. `node_id` must already be `commissioned` or `offline`. `pending`, `draining`, and `decommissioned` return 409. The coordinator ignores `working_hours` on this call and keeps the node record's copy. `queues` must be a subset of the node's `effective_queues`. A queue mismatch returns 409 with `error.details` carrying `reason: "queue_mismatch"`, `required_queue`, `requested_queues`, `allowed_queues`, and `effective_queues` so the worker can report an actionable error.

**Request:**

```json
{
  "worker_id": "unique-uuid",
  "node_id": "vps-1",
  "type": "prep",
  "capabilities": {
    "llm_slots": 4
  },
  "queues": ["prep"]
}
```

**Response (201):**

```json
{
  "worker_id": "unique-uuid",
  "registered_at": "2026-11-17T10:00:00Z"
}
```

### Worker heartbeat

```
POST /workers/{worker_id}/heartbeat
```

Requires the node key for the worker's `node_id`. A probe container sends `"status": "probe_ok"` once, then exits.

**Request:**

```json
{
  "status": "idle",
  "current_job": null,
  "queue_depth": 5
}
```

**Response (200):**

```json
{
  "status": "ok",
  "server_time": "2026-11-17T10:00:30Z"
}
```

### List workers

```
GET /workers?status=online&type=prep
```

Requires an **operator** key.

**Response (200):**

```json
{
  "workers": [
    {
      "worker_id": "worker-abc",
      "node_id": "vps-1",
      "type": "prep",
      "status": "online",
      "current_job": null,
      "last_heartbeat": "2026-11-17T10:00:30Z"
    }
  ],
  "total": 5
}
```

### Unregister a worker

```
DELETE /workers/{worker_id}
```

Requires the node key for that worker. This drops one container. It does not decommission the node. Use `DELETE /nodes/{node_id}` for that.

**Response (200):**

```json
{
  "worker_id": "worker-abc",
  "unregistered_at": "2026-11-17T10:00:00Z"
}
```

## Nodes

Node lifecycle, including install and removal order, is in [Commissioning](../explanation/commissioning.md).

### Invite a node

```
POST /nodes
```

Operator key. Creates a row in `pending` and returns the node API key once.

**Request:**

```json
{
  "node_id": "gpu-study",
  "display_name": "study GPU box",
  "allowed_queues": ["convert"],
  "working_hours": {
    "enabled": true,
    "start": "22:00",
    "end": "08:00",
    "timezone": "America/New_York"
  }
}
```

**Response (201):**

```json
{
  "node_id": "gpu-study",
  "state": "pending",
  "node_api_key": "shown-once",
  "created_at": "2026-11-17T10:00:00Z"
}
```

A second invite for a `decommissioned` id mints a new key and returns the row to `pending`. An id in any other state returns 409.

### Register a node

```
POST /nodes/{node_id}/register
```

Node key. Supervisor calls this on startup.

**Request:**

```json
{
  "queues": ["convert"],
  "hardware": {
    "cpu": 16,
    "ram_gb": 64,
    "gpu": {"model": "RTX 4090", "vram_gb": 24}
  },
  "working_hours": {
    "enabled": true,
    "start": "22:00",
    "end": "08:00",
    "timezone": "America/New_York"
  }
}
```

**Response (200):**

```json
{
  "node_id": "gpu-study",
  "state": "commissioned",
  "effective_queues": ["convert"]
}
```

`effective_queues` is the overlap of `allowed_queues` and what the hardware report and coordinator capability can run. No GPU drops `convert` unless a live TTS endpoint model is available for GPU-less API recipes (#303). The coordinator replaces `working_hours` with the body of this call so the supervisor config is what gets stored. Register is idempotent while the node is `pending`, `commissioned`, `offline`, or `draining`. A second register refreshes hardware and does not return 409 because a heartbeat arrived recently. `draining` stays `draining`. The other three become `commissioned`. `decommissioned` returns 401 because the key is gone.

### Node heartbeat

```
POST /nodes/{node_id}/heartbeat
```

Node key. Every 30 seconds. No request body.

**Response (200):**

```json
{
  "status": "ok",
  "server_time": "2026-11-17T10:00:30Z",
  "node_state": "commissioned",
  "command": "run"
}
```

`command` is `run`, `drain`, or `start_probe`. For `start_probe` the body also has `probe_id` and `worker_type`.

A missed heartbeat for 120 seconds moves `commissioned` to `offline`. The next successful heartbeat moves `offline` back to `commissioned`. `draining` and `decommissioned` do not change because of a heartbeat.

### Get a node

```
GET /nodes/{node_id}
```

Operator key.

**Response (200):**

```json
{
  "node_id": "gpu-study",
  "display_name": "study GPU box",
  "state": "commissioned",
  "allowed_queues": ["convert"],
  "effective_queues": ["convert"],
  "hardware": {
    "cpu": 16,
    "ram_gb": 64,
    "gpu": {"model": "RTX 4090", "vram_gb": 24}
  },
  "working_hours": {
    "enabled": true,
    "start": "22:00",
    "end": "08:00",
    "timezone": "America/New_York"
  },
  "last_heartbeat_at": "2026-11-17T10:00:30Z",
  "last_probe": {
    "probe_id": "uuid",
    "worker_type": "tts",
    "worker_id": "uuid",
    "result": "passed"
  }
}
```

### List nodes

```
GET /nodes?state=commissioned
```

Operator key. Same fields as get, without requiring `last_probe`. `state` is optional.

### Probe a node

```
POST /nodes/{node_id}/probe
```

Operator key. The node must be `commissioned`.

**Request:**

```json
{
  "worker_type": "tts"
}
```

**Response (202):**

```json
{
  "probe_id": "uuid",
  "node_id": "gpu-study",
  "worker_type": "tts",
  "status": "pending"
}
```

The supervisor learns about the probe from its next heartbeat. The probe container registers a worker, heartbeats `probe_ok`, and exits. It does not claim a job. A pending probe older than 90 seconds becomes `expired` on the next heartbeat, and the command returns to `run` or `drain`.

### Report a failed probe

```
POST /nodes/{node_id}/probes/{probe_id}
```

Node key.

**Request:**

```json
{
  "result": "failed",
  "detail": "container exited 1"
}
```

**Response (200):**

```json
{
  "probe_id": "uuid",
  "status": "failed"
}
```

### Patch a node

```
PATCH /nodes/{node_id}
```

Operator key. Changes `display_name`, `allowed_queues`, or `working_hours`. `effective_queues` is recomputed from the last hardware report. Omitted fields stay as they are.

### Rotate a node key

```
POST /nodes/{node_id}/rotate-key
```

Operator key. No request body.

**Response (200):**

```json
{
  "node_id": "gpu-study",
  "node_api_key": "shown-once",
  "previous_key_expires_at": "2026-11-17T10:10:00Z"
}
```

### Drain a node

```
POST /nodes/{node_id}/drain
```

Operator key. Sets state to `draining`. Heartbeats then return `command: drain`.

**Response (200):**

```json
{
  "node_id": "gpu-study",
  "state": "draining",
  "grace_deadline": "2026-11-17T11:00:00Z"
}
```

`grace_deadline` is 60 minutes after the call. After that the supervisor may `SIGKILL` containers that are still running.

### Decommission a node

```
DELETE /nodes/{node_id}
```

Operator key. Allowed from `pending`, `draining`, or `offline`. `pending` has no supervisor yet, so a bad invite can be thrown away without a drain. `commissioned` returns 409 until the operator drains it or the heartbeat times out into `offline`. Clears key hashes and sets `decommissioned`.

**Response (200):**

```json
{
  "node_id": "gpu-study",
  "state": "decommissioned",
  "decommissioned_at": "2026-11-17T11:05:00Z"
}
```

## Progress reporting

### Report job progress

```
POST /jobs/{job_id}/progress
```

Requires a **node** key. Only valid when the job is `in_progress` (prep) or `converting` (convert).

**Request:**

```json
{
  "stage": "prep",
  "percent": 45,
  "current_page": 154,
  "total_pages": 342,
  "message": "Processing chapter 5",
  "parse_ms": 12000
}
```

The optional `parse_ms`, `analyze_ms`, and `convert_ms` fields (non-negative
integers, milliseconds) update the current attempt's stage timings (#180).
They are stripped from the job's `progress` object.

**Response (200):**

```json
{
  "status": "ok"
}
```

### Complete a job

```
POST /jobs/{job_id}/complete
```

Requires a **node** key (or operator). Prep jobs send `package_url` and page counts. Convert jobs send `output_url`. Both may include optional `parse_ms`, `analyze_ms`, and `convert_ms` integer-millisecond stage timings for this attempt (#180).

**Prep request:**

```json
{
  "package_url": "file:///var/lib/audiobook/packages/{job_id}/",
  "total_pages": 342,
  "kept_pages": 318,
  "skipped_pages": 24,
  "parse_ms": 11000,
  "analyze_ms": 7500
}
```

**Convert request:**

```json
{
  "output_url": "file:///var/lib/audiobook/audio/{job_id}/",
  "convert_ms": 600000
}
```

**Response (200):**

```json
{
  "job_id": "uuid",
  "status": "prep_complete"
}
```

### Fail a job

```
POST /jobs/{job_id}/fail
```

Requires a **node** key (or operator). The coordinator retries up to `job.max_retries` (default 3) by requeueing. After max retries, the job is `failed` (prep) or `convert_failed` (convert).

A worker may declare a failure non-retryable (#317) with `"retryable": false` and an optional structured `"error_code"` (for example `package_invalid`). The coordinator then fails the job terminally on that attempt (`failed` for prep, `convert_failed` for convert) and pushes it to the failed queue instead of requeueing. Omitting `retryable`, or sending `true`, preserves the retry behavior above. The coordinator never infers retryability from the free-text `error`.

**Request:**

```json
{
  "error": "package validation failed: package_invalid: ...",
  "retryable": false,
  "error_code": "package_invalid",
  "parse_ms": 2000
}
```

Optional `parse_ms`, `analyze_ms`, and `convert_ms` timings are recorded on
the failed attempt before it is closed (#180), together with the attempt's
`retryable` classification and `error_code` (#317). The attempt row is retained.

**Response (200):**

```json
{
  "job_id": "uuid",
  "status": "submitted",
  "retry_count": 1
}
```

## Health

### Health check

```
GET /health
```

No API key. Process supervisors use this. It reports reachability of dependencies, not whether any node is commissioned. `coordinator_id` is the stable id nodes pin before they send a key. `s3` is `disabled` when no endpoint is configured, and `configured` when one is set. This check does not call S3.

**Response (200):**

```json
{
  "status": "healthy",
  "coordinator_id": "uuid",
  "redis": "connected",
  "postgres": "connected",
  "s3": "disabled",
  "workers_online": 5,
  "queue_depths": {
    "prep": 3,
    "convert": 2,
    "failed": 0
  }
}
```

## Error responses

All errors return a consistent format:

```json
{
  "error": {
    "code": "job_not_found",
    "message": "Job with id 'uuid' not found",
    "details": {}
  }
}
```

### Error codes

| Code | HTTP Status | Description |
|------|-------------|-------------|
| `invalid_request` | 400 | Malformed request body |
| `unauthorized` | 401 | Missing or invalid API key, or the key class cannot call this route |
| `forbidden` | 403 | Node key used against a different `node_id` than the one it was issued for |
| `job_not_found` | 404 | Job ID doesn't exist |
| `worker_not_found` | 404 | Worker ID doesn't exist |
| `node_not_found` | 404 | Node ID doesn't exist |
| `recipe_unavailable` | 400 | Convert recipe is unknown or its endpoint model is not available |
| `voice_unavailable` | 400 | Requested voice is not in the recipe's supported voices |
| `invalid_state` | 409 | Operation not valid for the current job, worker, or node state |
| `recipe_unresolved` | 409 | Convert claim has no coordinator-resolved recipe |
| `hardware_gpu_missing` | 409 | GPU recipe claim on a node that reported no GPU |
| `hardware_gpu_vram_missing` | 409 | GPU recipe claim on a node that reported no GPU VRAM |
| `hardware_gpu_vram_invalid` | 409 | GPU recipe claim with unparseable GPU VRAM |
| `hardware_gpu_vram_insufficient` | 409 | Node GPU VRAM is below the recipe `min_hardware.vram_gb` |
| `hardware_ram_invalid` | 409 | Reported node RAM is unparseable |
| `hardware_ram_insufficient` | 409 | Reported node RAM is below the recipe `min_hardware.ram_gb` |
| `endpoint_probe_failed` | 502 | Announced TTS or LLM endpoint could not be interrogated |
| `endpoint_exists` | 409 | LLM endpoint id is already registered |
| `endpoint_not_found` | 404 | TTS or LLM endpoint id does not exist |
| `llm_endpoint_unavailable` | 400 | Job submission or claim found no usable/registered LLM endpoint |
| `internal_error` | 500 | Unexpected server error |
