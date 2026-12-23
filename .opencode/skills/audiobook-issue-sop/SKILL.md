---
name: audiobook-issue-sop
description: Use for ANY issue-board work on TyTech99/audiobook-pipeline-rev2 — create, update, reframe, triage, close, comment. The team SOP: ty's per-action approval for every write, evidence standards, role routing, and the verification steps for each issue write.
category: devops
version: "1.0"
author: Hermes Agent (mirrored for OpenCode agents by ty's direction, 2026-12-23)
license: MIT
metadata:
  canonical-source: .hermes/skills/audiobook-issue-sop/SKILL.md
  sync-rule: The .hermes original is canonical. Changes to either file go through ty; the two must not diverge.
---

# Audiobook issue SOP — GitHub board for TyTech99/audiobook-pipeline-rev2

The board is public. Every write to it — create, body edit, comment, label,
milestone, assign, close, reopen — is a public write and follows the operator's
hard rule: **ty's explicit per-action approval, with his verbatim words quoted
in the ask that carries it out.** No approval, no write. Read-only work
(listing, viewing) is always fine.

Showing ty the exact draft before filing is part of approval: the ask carries
the full title and body, ty says go in his own words, and only then does the
single write happen. After the write, read the issue back and report the URL.
A write that cannot be read back did not happen.

## Identity and tools

Board writes go through an authenticated machine identity, never TyTech99
personally. In this repo `gh` and `git push` authenticate as the GitHub App
`tytech99-hermes-bridge[bot]`. OpenCode agents normally use the `github` MCP
server (its app identity is configured in `opencode.json` on the host);
fall back to `gh` when MCP is unavailable. Never export `GH_TOKEN`, never use
`GH_AS_HUMAN=1`, and never apply the `accepted` label: only TyTech99 applies
it, and the merge gate checks who did. The Gitea tools never apply to this
repo.

## Who does what

1. **PM (`@audiobook-pipeline-pm`)** — owns issue content: drafts bodies,
   verifies claims, files/updates/closes after approval, and holds any write
   until it has ty's verbatim go (quote it in the ask).
2. **cos (`@audiobook-pipeline-cos`)** — routes: takes ty's instruction,
   passes it verbatim to the PM with what is approved, relays the result back.
   Never reword ty's approval.
3. **Devs** — reference the issue in the branch topic and PR body. "Closes #N"
   in a PR only when ty approved that close path for that issue.
4. **qa (`@audiobook-pipeline-qa`)** — its PASS verdict (with evidence) is the
   close evidence for the implementation issue it validated.

An OpenCode agent doing board work acts under the PM standard above,
whatever role it is playing.

## Create

1. Search first — never file a duplicate; if intent overlaps an open issue,
   say so and propose reframing it.
2. Draft the title + body and show ty before filing. The body carries:
   what's wrong / what's wanted, evidence (`file.py:line`, commands + outputs),
   a "required shape" acceptance section when it's an implementation issue
   (the pattern #125 set), scope boundaries, and the target milestone.
   Open with the scenario sentence ("the scenario is ..."), the pattern
   #228 and #287 set.
3. Never invent terms — every name, number, and file in a body must come from
   something read this turn.
4. File once, then read back and report the URL.

## Update / reframe

1. A reframe preserves the original text as history/context and carries: ty's
   verbatim governing intent, the approved fix spec, scope, and implementation
   notes (the pattern the #7 reframe set).
2. Label and milestone changes ride the same approval rule as body edits.

## Close

1. Close only with verified evidence in the close note: the commit/PR that
   fixed it, or the verification that it is stale — commands + outputs,
   `file.py:line` citations.
2. "Fixed along the way" is a claim, not a verdict: verify against `main` and
   the live deployment first. Per-issue verdict: open / stale / partial with
   citations. Partial stays open with a scope note; stale closes with the
   evidence.
3. Supersession: if issue A's intent is completed by issue B's implementation,
   A stays open until B lands; then close A referencing B's PR/commit.
4. After closing, read back and report the URL.

## Triage

1. Context before issues: read repo state and live-deployment facts first,
   then the board, then decide. An agent that opens the board first produces
   a triage it has to retract.
2. Triage output is per-issue verdicts with evidence, presented to ty for
   approval — the board itself is touched only after.
3. Any claim about issue state is backed by a fresh read this turn, never
   memory, never another bot's word unverified.

## Comments

Comments (including close notes) are public writes — same approval rule, same
evidence standard. A close note without evidence is not a close note.
