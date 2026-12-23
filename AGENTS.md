# Project instructions

These instructions apply to every agent working in `audiobook-pipeline-rev2`.
OpenCode loads this file automatically. Other tools should read it too.

## Workflow

- Never edit the shared primary checkout. Create a worktree on a branch from
  `origin/main`: `git worktree add .worktrees/<topic> -b <topic> origin/main`.
  After PRs merge, sync the shared checkout with `git merge --ff-only origin/main`
  there before starting new sessions. Project agents and skills load from the
  session directory: a stale checkout hides `vm-manager` and the sandbox skills
  from fresh sessions.
- Commit on the branch, push the branch, and open a PR against `main`. Never
  push directly to `main`.
- Do not merge PRs or close issues without Ty's approval. Use `Closes #N` only
  when Ty approved that close path.
- Every issue-board write on this repository (create, edit, comment, label,
  milestone, close, reopen) follows the issue SOP in
  `docs/process/issue-sop.md` (the `audiobook-issue-sop` skill points there):
  draft the exact title and body, show Ty, wait for his verbatim go, write
  once, read back. No approval, no write.
- Only Ty edits `.github/`, `.hermes/`, `AGENTS.md`, `CODEOWNERS`, and
  `docker-compose*.yml`. Agents may propose changes there, not apply them.
  `deploy/` changes go through the normal PR flow; TyTech99's `accepted` label
  still gates every merge.
- Follow `docs/explanation/PRINCIPLES.md`. Read `README.md` and the relevant architecture
  docs when unfamiliar with the area.
- All development must be verified in a dev/test environment. If you do not
  have a path to one, stop and escalate the question to the user or your
  coordinator — do not test against a live deployment or skip verification.

## Environments

- Environment topology lives in `deploy/environments/<alias>.yaml`.
  The manifest is the source of truth for machines and role bindings.
- Human-readable facts and snapshots live in
  `deploy/environments/<alias>.md`.
- When a task touches an environment, before running commands, read the
  manifest and card for the alias the user named. If no alias was named, ask
  the user which environment to use. If either file is missing, stop and tell
  the user instead of guessing.
- Machines in a manifest are SSH/tailnet aliases. Roles are capabilities bound
  to machines. One machine may hold multiple roles. Moving a role to another
  machine is a manifest edit; agent instructions do not change.
- Manifests hold role bindings and config references only, never secrets.
  Multi-host environments must use shared S3/MinIO storage; local `file://`
  storage is invalid across hosts.
- The card is a snapshot. Verify live state before changing it.
- Production is a separate environment and credential. Use it only with
  explicit human approval.

## Deployment

- Use `.opencode/skills/audiobook-deploy/SKILL.md` for build, deploy, and
  verification steps. Other agent systems can read the same file.
- Deploy only through repository-owned automation:
  `python3 -m cli env plan`, `env apply`, `env deploy`, `env status`, and
  `env smoke`. Do not invent install or update scripts, and do not run raw
  `ssh`, `docker`, `systemctl`, `rsync`, or target-host `git worktree` commands
  yourself.
- If repository automation lacks a capability you need, stop deployment and
  propose a repository change with tests. Do not work around it by hand.
- Deploy the exact committed revision from a clean checkout pushed to `origin`.
  The automation transfers code by git and leaves operator config and env files
  untouched.
- Deploy updates every role in the environment to one commit and runs only
  lightweight smoke checks. Do not run the full test suite as part of a deploy
  unless the user asks; testing belongs to the fix workflow or a separate
  request.
- If deployment automation fails, stop immediately. Do not retry with raw
  commands or another workaround. File a GitHub issue in this repository with
  the environment, host, role, commit, command, expected result, actual result,
  sanitized output, and resulting per-host revisions. Never include secrets.
  Record product bugs, automation failures, and environment-card drift as
  separate issues.

## Tests

- Coordinator tests use a real Postgres and Redis and `clean_db` truncates or
  flushes them. Always point tests at isolated test services, never at a live
  deployment.
- Run the tests relevant to the change and report the command and result.
- For issue work and dev/test verification, use a sandbox VM pair from the
  `vm-manager` subagent (see the `audiobook-sandbox` skill). Do not run tests
  on the OpenCode host or a shared deployment environment.
- When you verify a change through the official install path (`install.sh` or
  the CLI install commands), a failure of that path is a product issue to file
  with the failing step and sanitized output. Do not work around it by hand
  and do not proceed as if the install had succeeded.

## Secrets

- Never print `/etc/audiobook/*.env`, worker credentials, or other secrets into
  a cloud-model conversation. Read secrets server-side or switch to a local
  model. Do not copy secrets into the repo or an environment card.
