# Project instructions

These instructions apply to every agent working in `audiobook-pipeline-rev2`.
OpenCode loads this file automatically. Other tools should read it too.

## North star

- **Phase 1 — Recovery & Fidelity:** dirty, old, scratchy PDF (with or without OCR) -> Kindle-perfect, author-intended EPUB (`worker/prep/`). Quality bar: at most 3 minor typos per book; anything past minor typos, or any chapter, front-matter, or OCR defect, is a fail.
- **Phase 2 — Synthesis:** that EPUB -> Audible-quality audiobook (`worker/tts/`, `recipe/`).
- **Substrate:** distributed coordinator + supervisors + workers (`coordinator/`, `supervisor/`, `cli/`, `deploy/`).

## Areas and tests

| Area | Path | Test command |
| --- | --- | --- |
| Prep | `worker/prep/` | `python3 -m pytest worker/prep/tests -q` |
| TTS | `worker/tts/` | `python3 -m pytest worker/tts/tests -q` |
| Recipes | `recipe/` | `python3 -m pytest recipe/ -q` |
| Coordinator | `coordinator/` | `python3 -m pytest coordinator/tests -q` |
| Supervisor | `supervisor/` | `python3 -m pytest supervisor/tests -q` |
| CLI | `cli/` | `python3 -m pytest cli/tests -q` |
| End-to-end | `tests/` | `python3 -m pytest tests/ -q` |

Full suite:
`python3 -m pytest tests/ supervisor/tests cli/tests coordinator/tests worker/prep/tests worker/tts/tests recipe/ -q`

Coordinator tests use a real Postgres and Redis; `clean_db` truncates tables and flushes Redis. Point them only at isolated test services, never a live deployment. Run the tests relevant to the change and report the command and result.

Prep tests (`worker/prep/tests`) depend on `tesseract-ocr`, `poppler-utils`, the word-list dictionaries (`wamerican-large`, `wngerman`, `wspanish`), and `worker/prep/requirements.txt`, which live in `deploy/worker-prep.Dockerfile` rather than on the bare host OS. Run them inside the `audiobook-worker-prep:local` container (see `.opencode/skills/audiobook-sandbox/SKILL.md`), not by installing prep packages onto the VM host.

## Hard rails

- Worktree-only: `git worktree add .worktrees/<topic> -b <topic> origin/main`; never edit the shared primary checkout. After PRs merge, sync it with `git merge --ff-only origin/main` before new sessions; agents and skills load from the session directory, so a stale checkout hides `vm-manager` and sandbox skills. Commit on the branch, push the branch, open a PR against `main`.
- Never push `main`, force-push, merge, or apply "accepted". Do not close issues without Ty's approval; use `Closes #N` only when Ty approved that close path.
- Dev/test verification runs in leased Incus sandbox VM pairs (`audiobook-sandbox` skill / `vm-manager` subagent), never on the OpenCode host or a shared deployment environment; if you cannot get a pair, stop and escalate. `install.sh` is the prime directive for installing roles, and a failing step is never worked around by hand.
- Same-PR doc-sync gate: update any doc whose as-built behavior changed in the same PR, or state "Doc impact: none (<reason>)" in the PR body.
- GitHub issues (including install/deploy failures) are drafted for approval under `docs/process/issue-sop.md` (exact title and body, Ty's verbatim go, write once, read back), never filed directly. No approval, no write.
- Never expose secrets in cloud-model conversations: never print `/etc/audiobook/*.env`, worker credentials, or other secrets; read them server-side or switch to a local model; keep them out of the repo and environment cards.
- Only Ty edits agent-governance paths: `.github/`, `.hermes/`, `.opencode/`, `AGENTS.md`, `CODEOWNERS`. Agents may propose changes there, not apply them — an agent that can rewrite its own rails has no rails. `deploy/` and `docker-compose*.yml` changes go through the normal PR flow; Ty's review and merge are the gate, so no deployed pipeline changes outside a reviewed PR.
- Follow `docs/explanation/PRINCIPLES.md`; read `README.md` and the relevant architecture docs when unfamiliar with the area. Verify changes against real behavior.
- Persistent named environments are not set up yet. If Ty explicitly asks for a deploy to one, read `deploy/environments/README.md` first; never improvise with raw `ssh`, `docker`, `systemctl`, or `rsync`.
