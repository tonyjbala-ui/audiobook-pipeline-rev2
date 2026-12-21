---
name: audiobook-dev-quickstart
description: Use when starting ANY dev, test, or QA work in audiobook-pipeline-rev2 — the framing digest. Read this FIRST instead of re-reading README/docs. Carries the architecture map, the files that matter, the exact test-env recipe, the expected baseline, and the worktree quick-form.
category: devops
version: "1.1"
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [audiobook, quickstart, onboarding, testing, digest, rev2]
    related_skills: [audiobook-tts, audiobook-worktree-protocol]
---

# Audiobook dev quickstart — read this first

One read that replaces re-deriving the repo every session. Do **not** re-read
`README.md`, `docs/PRINCIPLES.md`, or the architecture docs each session — this
digest carries their working essence. Read those in full only on your first
session in this repo, or when a task touches ground this digest does not cover.

## What the pipeline is (one screen)

PDF/EPUB → audiobook, two job types, two stages, host-local storage:

1. **Prep** (CPU): source → book package (clean EPUB, narrator script, page
   ledger, cover, metadata, LLM analysis). Ends at `prep_complete`.
2. **Convert** (GPU): book package → audiobook via a voice-recipe container.
   Ends at `complete`. Convert submission requires `prep_job_id` and passes
   the **admission gate** (`coordinator/services/admission.py`) — the
   package is validated against the contract before enqueue (#126).

A **coordinator** (FastAPI, port :8000, Docker Compose) owns Postgres state +
Redis queues. **Workers** claim jobs off Redis (`blmove`), write heartbeat
claim records, and report back. A **reaper** reclaims stale jobs. Artifacts live
on whichever worker claimed the job, under `/var/lib/audiobook`.

## The files that matter

1. `coordinator/main.py` — app factory, lifespan, operator key hashes.
2. `coordinator/auth.py` — `Principal`; two bearer key classes: operator
   (static, in `/etc/audiobook/coordinator.env`) and node (one-time mint at
   invite). Per-route `get_principal` checks.
3. `coordinator/routers/jobs.py` — submit / read / start / progress /
   complete / fail endpoints. Completion currently stores caller-supplied
   paths (that is what #125 tightens).
4. `coordinator/routers/nodes.py` — operator-only invite, register, heartbeat.
5. `coordinator/services/jobs.py` — queue push, `_verify_claim_token`,
   completion paths, `PREP_QUEUE` / `CONVERT_QUEUE`.
6. `coordinator/services/nodes.py`, `services/reaper.py`, `services/rules.py`
   (`hash_key` sha256, node-id regex, queue names).
7. `coordinator/db/postgres.py` — connection pool; `db/schema.sql` — tables.
8. `worker/tts/worker.py` — claim loop, recipe-container launch, reporting.
   `worker/prep/worker.py` — OCR passes, LLM analysis, package build.
   `worker/common/llm_client.py` — LLM endpoint resolution.
9. Tests: `coordinator/tests/` (conftest harness: real PG + real Redis,
   `clean_db` fixture TRUNCATES — never point it at live state),
   `tests/test_e2e.py` (coordinator + prep worker end-to-end),
   `worker/prep/tests/test_prep.py`, `worker/tts/tests/test_tts.py`.
10. `package_contract/` — shared pure-stdlib contract package:
    `build_manifest()` (prep output), `validate_package_dir()` + `Violation`
    codes, `ARTIFACT_LOGICAL_NAMES` (11 logical names), `QUALITY_PROFILES`,
    pronunciation resolution (#75, validation only). One behavior, one place
    — imported by `worker/prep/worker.py` and
    `coordinator/services/admission.py` (convert gate: 404
    `package_not_found` / 409 `package_stale` / 422 incomplete, corrupt,
    version_unsupported, invalid).
11. `docs/api/openapi.json` — generated reference
    (`docs/api/generate_openapi.py`); `coordinator/tests/test_api_reference.py`
    fails on drift — regenerate after model changes.

## Test environment — dev/test VM only (#277)

There is no standing dev/test host. **Do NOT create a venv, run docker, or run
pytest in a worktree on the Hermes host**, and never point tests at a shared
or live Postgres/Redis (`clean_db` truncates/flushes).

1. Request throwaway VMs from rufus via Bot Mode (`message_agent`, target
   `rufus`) from your own Bot Chat session: how many (2 for coordinator + prep
   node), purpose, expected duration. A background workstream cannot make this
   request — the worker must ask from its own Bot Chat.
2. SSH as `debian@10.77.x` with only your profile's `ssh/audiobook_vm_ed25519`
   key. The VMs are CPU-only (`queues: prep`), lease 12 h (24 h max), and
   release or expiry wipes them.
3. Inside the VM, from your checkout root:

```bash
uv venv --python 3.12 .venv && source .venv/bin/activate
uv pip install -r coordinator/requirements.txt -r worker/prep/requirements.txt -r worker/tts/requirements.txt

# isolated PG + Redis INSIDE the VM — never the live ones (clean_db truncates/flushes)
docker run -d --name abtest-pg -e POSTGRES_PASSWORD=<pick> -p 127.0.0.1:55432:5432 postgres:16
docker exec abtest-pg createdb -U postgres audiobook_test   # or match conftest's user
docker run -d --name abtest-redis -p 127.0.0.1:6379:6379 redis:7

export DATABASE_URL='postgresql://<user>:<pick>@127.0.0.1:55432/audiobook_test'
# conftest honors DATABASE_URL; check coordinator/tests/conftest.py for the
# Redis env var it expects and point it at the VM's Redis.
pytest coordinator/tests -q
```

If you have no dev/test environment path, stop and escalate — do not test
against a live deployment and do not skip verification.

**Historical baselines (re-collect at your pinned commit — numbers move as main
advances; report the actual collected count):** 350 passed / 0 failed at
`4f5750d`; 427 passed / 0 failed / 0 skipped at #126 branch `adebebb`
(2026-12-06) over the whole repo:
`pytest tests/ supervisor/tests cli/tests coordinator/tests worker/prep/tests worker/tts/tests recipe/ -q`.
Set `DATABASE_URL` and `REDIS_PASSWORD` in the VM or ~71 fixture-dependent
tests silently skip.

## Deploy: shared top-level packages (#126 lesson)

Images build from the **prefix** context — the installed compose uses
`context: .` and the node's `build-images.sh` resolves `CONTEXT=prefix` —
not the repo root. A new top-level package (like `package_contract/`) needs
**all** of:

1. a `COPY <pkg>` line in every Dockerfile whose image imports it
   (`PYTHONPATH=/opt/audiobook` already resolves top-level packages);
2. sync in `cli/flows.py`: coordinator install (`_install_coordinator_files`)
   and update (`_update_coordinator`), node install
   (`_install_supervisor_files`) and update (`_update_node` packages map).

Miss any of these and the image build fails on the host with a missing
context path — a repo-checkout build never shows it. `cli/tests/test_flows.py`
covers the sync side (#126).

## Dev/test environments — learn them live

1. Deployment state **changes with every build** — never rely on remembered
   facts. Ask `@audiobook-pipeline-cos` (coordinates the deployment) or
   `@rufus` (DevOps lead), then verify what you're told: `docker ps`, the
   coordinator API, `gh`.
2. There is no standing dev/test host. For a distributed (two-host) test,
   request throwaway VMs from rufus via Bot Mode (`message_agent`, target
   `rufus`) from your Bot Chat session: how many (2 for coordinator + prep
   node), purpose, expected duration. Rufus replies with VM names and IPs.
   SSH as `debian@10.77.x` with only your profile's
   `ssh/audiobook_vm_ed25519` key. The VMs are CPU-only (`queues: prep`), the
   lease is 12 h (24 h max), and release or expiry wipes them.
3. NEVER point test fixtures at a shared Postgres/Redis — `clean_db`
   truncates; that destroys live state.

## Worktree quick-form (full protocol: audiobook-worktree-protocol)

```bash
git fetch origin
git worktree add .worktrees/<topic> -b <topic> origin/main
# work there; one logical change per branch; PR against main; never push main
git worktree remove .worktrees/<topic>   # after merge; delete the branch
```

## Operator principles (distilled from docs/PRINCIPLES.md)

Accurate narration is the end goal — every other rule serves it. Nothing the
author wrote is changed silently; every transformation is attributed.
Deterministic before heuristic before inference; cost scales with blast
radius; no logic fragmentation (one behavior, one place). Read the full doc
once on your first session — not every session.

## Maintenance rule

Changing the test harness, the claim/auth flow, or the architecture shape?
Update this skill **in the same PR**. A stale line here = every future session
inherits the confusion.