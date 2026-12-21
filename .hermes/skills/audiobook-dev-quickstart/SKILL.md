---
name: audiobook-dev-quickstart
description: Use when starting ANY dev, test, or QA work in audiobook-pipeline-rev2 — the framing digest. Read this FIRST instead of re-reading README/docs. Carries the architecture map, the files that matter, the dev/test VM install-and-accept path, and the worktree quick-form.
category: devops
version: "1.2"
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

There is no standing dev/test host. Run the stand on throwaway VMs requested
for the test; the Hermes-host repo checkout is the edit source, and installation
and tests happen inside the requested VM.

1. Request throwaway VMs from rufus via Bot Mode (`message_agent`, target
   `rufus`) from your own Bot Chat session: how many (2 for coordinator + prep
   node), purpose, expected duration. The worker makes this request from its
   own Bot Chat session.
2. SSH as `debian@10.77.x` with only your profile's
   `ssh/audiobook_vm_ed25519` key. The VMs are CPU-only (`queues: prep`), lease
   12 h (24 h max), and release or expiry wipes them.
3. Inside the VM, install with the repository's official deployment path.
   Install/update mechanics live in `deploy/README.md` (generic for every
   deployment); the two-host model and credential/node-state rules are in
   `docs/explanation/commissioning.md`. Copy the chosen
   `deploy/examples/*.example.yaml` state file to `/etc/audiobook/`, set its
   fields, and run the CLI (`python3 -m cli standalone|coordinator|node install
   --state ...`). The installed supervisor/node unit builds the images via
   `deploy/build-images.sh` (ExecStartPre). Change installed config, env,
   compose, or unit files through the CLI's apply/update commands.
4. Test the installed build in the VM: coordinator `/health`, 401/200 auth and
   node-list accept, node `commissioned` and heartbeat, a prep probe, and one
   real prep job (`deploy/accept-dev.sh` is localhost-oriented; adapt its checks
   to the coordinator URL on two hosts). Point fixtures at the stand's own
   Postgres/Redis inside the VM (`clean_db` truncates/flushes them).

When no dev/test VM is available, stop and escalate to COS/Rufus before
continuing. Verify in the requested VM before reporting a result.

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
2. Dev/test VM location, request, SSH, and lease policy: see `## Test
   environment — dev/test VM only (#277)` above (single source).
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