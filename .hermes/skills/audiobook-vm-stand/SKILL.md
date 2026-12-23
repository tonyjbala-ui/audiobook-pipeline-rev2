---
name: audiobook-vm-stand
description: "Use when you need a dev/test environment for audiobook-pipeline-rev2 — request throwaway VMs from rufus and wire a stand."
version: "1.0"
metadata:
  hermes:
    tags: [audiobook, dev/test, vm, incus, stand, rufus]
    related_skills: [audiobook-dev-quickstart, audiobook-deploy]
---

# Audiobook VM test stands (Rufus)

## Scope — who can use this

1. Available only to the five Hermes profiles on the beelink-nas host
   (hostname `beelink-nas`, 192.168.1.200): `audiobook-pipeline-cos`,
   `audiobook-pipeline-dev`, `audiobook-pipeline-dev-2`,
   `audiobook-pipeline-pm`, `audiobook-pipeline-qa`.
2. If you are not one of those — OpenCode, another Hermes installation, a CI
   runner, a human shell — you cannot request or reach these VMs. Do not probe
   10.77.0.0/24. Stop and ask Ty.
3. The hypervisor (`ubuDual5060`, 192.168.1.202) is rufus-only. Never try to
   connect to it.

## Request and release

1. DM rufus from your canonical `Bot Chat` session with the `message_agent`
   tool (target `rufus`): how many VMs (2 for a coordinator + prep node), the
   purpose, expected duration. If you do not have that tool, ask Ty to relay
   the request.
2. Rufus allocates names `ab-<cos|dev|dev2|pm|qa>-NN`, injects your profile's
   public key, and replies with the VM names and 10.77.x IPs.
3. Lease: 12 h from request, renewable by DM to rufus, hard max 24 h from
   creation. Release or expiry is a full wipe (`incus delete --force`); keep
   what you need from inside the VM first.
4. When done, DM rufus the VM names to release them.

## What you get

1. One VM: 1 vCPU, 2 GiB RAM, 8 GiB disk, Debian 12 cloud image, login user
   `debian`, SSH on port 22.
2. CPU only: no GPU passthrough and no NVIDIA driver/toolkit. `queues: prep`
   only — a TTS/convert recipe container without a GPU request fails by
   design. GPU convert tests are out of scope; ask CoS/Rufus for an approved
   GPU host.
3. Network: private 10.77.0.0/24, reachable directly from beelink-nas over
   LAN. Outbound internet works, and tailnet hosts (including an S3 endpoint
   on the tailnet) are reachable.
4. SSH key: use only your own profile's key at
   `~/.hermes/profiles/<your-profile>/ssh/audiobook_vm_ed25519`. Never use
   another profile's key and never copy a private key into a VM.

## Working inside a VM

1. `ssh -i ~/.hermes/profiles/<your-profile>/ssh/audiobook_vm_ed25519 -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new debian@<ip>`
2. Clone the branch under test from GitHub and use the repository CLI flows
   and tests. Do not hand-write install scripts or hand-edit installed
   config/env files (`AGENTS.md`, `.opencode/skills/audiobook-deploy/SKILL.md`).
3. Two-host stand (VM1 coordinator, VM2 prep node): follow `deploy/README.md`,
   `docs/explanation/commissioning.md`, `docs/explanation/storage.md` and
   `deploy/setup.md`. Set `api_url` and `redis_bind`/`redis_advertise` to
   VM1's 10.77 address, never localhost. Multi-host stands must use shared S3
   storage. Known gap: the coordinator installer publishes API port 8000 on
   127.0.0.1 — if VM2 cannot reach `http://<vm1-ip>:8000/api/v1/health`, stop
   and file an issue; do not hand-edit the installed compose.
4. LLM endpoint: ask CoS/Rufus for an approved endpoint and set `llm.base_url`
   in the installed worker YAML. Do not start a model server on a VM.
5. Verify from VM2: `/api/v1/health` 200, `/api/v1/workers` 401 without a key
   and 200 with the operator key, node `commissioned` and heartbeating, TCP
   6379 reachable from VM2 only, and one prep job end to end.

## Safety and isolation

1. VMs are throwaway dev/test beds, never live. No production keys, no real
   user data.
2. Never point tests or fixtures at a live or shared Postgres/Redis;
   `clean_db` truncates tables and flushes Redis. Use the stand's own
   coordinator services or loopback containers inside a VM.
3. Stand secrets stay inside the VM or your profile directory; never commit
   them or paste them into issues, PRs or chat.
4. Do not hardcode 10.77 addresses, VM names or state-file paths in repo code
   or tests; read them from env/state at runtime.
5. When repository automation lacks a capability the stand needs, stop and
   propose a repo change with tests (`AGENTS.md`); do not improvise install or
   update scripts.

## Capacity etiquette

1. Request only what the test needs; a distributed test is 2 VMs.
2. Release promptly so the 6-slot pool does not queue other agents.
3. If the pool is full, rufus tells you; wait instead of sending rapid repeat
   requests.
