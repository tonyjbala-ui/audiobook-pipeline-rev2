---
name: audiobook-issue
description: Use when fixing issues, bugs, features, or tests in audiobook-pipeline-rev2
---

# Fix an issue in audiobook-pipeline-rev2

Read `AGENTS.md` before starting.

## Window

- Follow `AGENTS.md` for the worktree, push, merge/close, frozen-path, sandbox, issue-SOP, and secret rules.
- Work in a git worktree on a new branch from `origin/main`:
  `git fetch origin && git worktree add .worktrees/<topic> -b <topic> origin/main`.

## Understand and change

1. Read the issue and the relevant tests and code. Identify the target: Phase 1 (`worker/prep/`), Phase 2 (`worker/tts/`, `recipe/`), or Substrate (`coordinator/`, `supervisor/`, `cli/`, `deploy/`), and state how the change is verified against real behavior. CPU-only sandbox VMs can exercise Phase 2 API-TTS endpoints.
2. Follow `docs/explanation/PRINCIPLES.md` and the architecture doc for the area.
3. Make the smallest change that fixes the issue. Keep behavior in one place.
4. Add or update tests for the changed behavior.
5. Same-PR doc-sync gate: update any doc whose as-built behavior changed in the same PR, or state "Doc impact: none (<reason>)" in the PR body.

## Test

Load and follow the `audiobook-sandbox` skill for the coordinator-worker VM pair
and its release. Run the commands below inside that pair.

Coordinator tests use a real Postgres and Redis. The `clean_db` fixture truncates
tables and flushes Redis, so never point `DATABASE_URL` or Redis at a live
deployment.

Inside the VM, copy or clone the branch/worktree, start isolated loopback
services, then run the tests from the worktree:

```bash
docker run -d --rm --name abtest-pg \
  -e POSTGRES_USER=audiobook -e POSTGRES_PASSWORD=test \
  -e POSTGRES_DB=audiobook_test -p 127.0.0.1:55432:5432 postgres:16
docker run -d --rm --name abtest-redis \
  -p 127.0.0.1:6379:6379 redis:7 --requirepass audiobook-test

export DATABASE_URL=postgresql://audiobook:test@127.0.0.1:55432/audiobook_test
export REDIS_PASSWORD=audiobook-test

python3 -m pytest coordinator/tests -q
```

Check that port 6379 is free before starting the test Redis. Run the other
relevant test directories for the change, and the whole suite before handing
off:

```bash
python3 -m pytest tests/ supervisor/tests cli/tests coordinator/tests \
  worker/prep/tests worker/tts/tests recipe/ -q
```

Remove the test containers and release the VM pair when finished.

Changes that touch the install or deployment surface (`install.sh`, `cli/`
install or update flows, `deploy/` Dockerfiles/compose/units, or `supervisor/`
container lifecycle) are not proven by pytest alone. For those, follow the
`audiobook-sandbox` skill's "Official install path" section and run the real
install inside the VM pair, checking the installed build. A failing install
step is drafted for approval under `docs/process/issue-sop.md`, never something
to work around by hand.

### Live S3 test environment

Coordinator S3 integration tests (`test_storage_presign.py`,
`test_uploads_s3_213.py`, `test_storage_sigv4.py`) read S3 connection data
dynamically from the deployment's standard env vars: `S3_ENDPOINT`,
`S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, and optional `S3_REGION`
(default `us-east-1`). In the sandbox VM, source the sandbox deployment's own
`sandbox/storage/s3.env` from the checkout server-side (never print or commit
values):

```bash
set -a; . sandbox/storage/s3.env; set +a
```

Other deployments feed their test store through the same five names. With the
required vars unset, live S3 tests skip with a clear message; a partial
configuration fails. Objects use unique job/upload prefixes and are deleted in
teardown.

## Finish

- Commit on the branch, push it, and open a PR against `main`.
- PR/handoff report: branch, commit, sandbox lease ID, exact test command and
  output, and the doc-sync note.
