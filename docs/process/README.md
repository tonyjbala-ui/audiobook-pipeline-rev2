# Process of record

Agent process that every harness working this repository follows. One
canonical file per process; harness-specific skill and rule files point here
and never carry their own copy (the one-definition rule, PRINCIPLES #7,
applied to process text).

- [`issue-sop.md`](issue-sop.md) — the GitHub board SOP: ty's per-action
  approval for every write, evidence standards, role routing, and the
  verification steps for each issue write. Consumers:
  `.opencode/skills/audiobook-issue-sop/` (pointer) and the Hermes-side
  instruction set.

Harness mechanics (agent definitions, permission policies, bot identities)
stay in their own harness directories; they describe *how* a harness
executes, never *what* to do.
