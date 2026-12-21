# Distributed test stands on Rufus VMs

Goal: run a two-host (coordinator + node) dev/test stand of the pipeline on
throwaway VMs instead of a single host.

Dev/test only. Stand facts checked 2026-12-21 against the hypervisor and repo `main`.

## Scope: who can use this

1. Available to the five audiobook agents on the beelink-nas Hermes host
   (192.168.1.200): `audiobook-pipeline-cos`, `audiobook-pipeline-dev`,
   `audiobook-pipeline-dev-2`, `audiobook-pipeline-pm`, `audiobook-pipeline-qa`.
2. If you are any other agent — on another LAN machine, in another Hermes
   installation, in a CI runner, or in a human shell — you cannot request,
   reach, or obtain keys for these VMs yourself. Do not probe the 10.77.0.0/24
   subnet and do not assume SSH access. Stop and ask the human operator (Ty)
   for an exception or a different test bed.
3. These VMs run on the `5060` dev/test host (`ubuDual5060`; see
   `deploy/environments/5060.md`) as an ephemeral Incus stand. They are not a
   role binding in `deploy/environments/5060.yaml` and do not change the rule
   to read that environment's manifest and card before touching environment
   `5060`. If the task is "deploy environment 5060", use the environment flow,
   not this stand.

## What you get

1. Hypervisor: Incus project `sandbox` on `ubuDual5060` (192.168.1.202,
   tailnet 100.64.0.9).
2. Per VM: 1 vCPU, 2 GiB RAM, 8 GiB disk, Debian 12 cloud image, login user
   `debian`.
3. CPU only: no GPU passthrough, no NVIDIA driver or container toolkit.
   `queues: prep` only — a TTS/convert recipe container without a GPU request
   fails by design. GPU convert tests are out of scope for this pool; ask
   CoS/Rufus for an approved GPU host.
4. Network: private 10.77.0.0/24. Reachable directly from the .200 agent host
   over LAN; a tailnet client reaches it only when it uses `--accept-routes`.
   Outbound internet works, and tailnet hosts (including an S3 endpoint on
   the tailnet) are reachable.
5. SSH: one key per profile at
   `~/.hermes/profiles/<your-profile>/ssh/audiobook_vm_ed25519`. Use only your
   own profile's key; never use another profile's key and never copy a private
   key into a VM.
6. Shared pool: 6 VMs across all five profiles.
7. Lease: 12 h from request, renewable by DM to Rufus, hard max 24 h from
   creation. Release or expiry is a full wipe (`incus delete --force`); nothing
   is archived. A reaper force-deletes expired VMs every 15 minutes.

## Request and release

1. DM Rufus via Bot Mode (`message_agent`, target `rufus`): how many VMs (2 for
   a distributed test), the purpose, expected duration.
2. Rufus allocates names `ab-<profile>-NN`, injects your profile's public key
   into each VM, and replies with VM names and IPs.
3. Before the deadline, DM Rufus to extend `expires_at` (max 24 h from
   creation).
4. When done: retain everything you need from inside the VMs, then DM Rufus the
   VM names. Release deletes them; expiry deletes them without grace.

## Two-VM distributed test

Use VM1 as coordinator and VM2 as prep node. Use the repository CLI flows and
docs; do not hand-write install scripts or hand-edit installed config/env files
(`AGENTS.md`, `.opencode/skills/audiobook-deploy/SKILL.md`). Install, invite and
update commands are in `deploy/README.md`; the credential and node-state model
is in `docs/explanation/commissioning.md`; the storage contract is in
`docs/explanation/storage.md` and `deploy/setup.md`.

1. Coordinator on VM1: clone the branch under test from GitHub. Copy
   `deploy/examples/coordinator.example.yaml` to
   `/etc/audiobook/coordinator.yaml`, set `api_url` to
   `http://<vm1-ip>:8000/api/v1`, and `redis_bind` and `redis_advertise` to
   `<vm1-ip>` — VM1's 10.77 address from Rufus, never localhost on a two-host
   stand. Run `cli coordinator install --state ...`.
2. Known install gap at `main` (checked 2026-12-21): `cli/_flows/units.py`
   rewrites only the Redis publish in the installed compose; the API port 8000
   stays published on `127.0.0.1`. A two-host stand needs the API reachable
   from VM2. Do not hand-edit the installed compose file. If
   `http://<vm1-ip>:8000/api/v1/health` is not reachable from VM2, stop and
   file the gap as an issue per `AGENTS.md` (or ask Ty for the approved route).
3. Read the operator key and Redis password from
   `/etc/audiobook/coordinator.env` on VM1 without printing them into chat
   (`sudo -n awk ...`, see `deploy/README.md`). Keep Postgres on loopback.
4. Invite VM2 from VM1:

   ```bash
   cli node invite --coordinator-url http://<vm1-ip>:8000/api/v1 \
     --operator-api-key "$API_KEY_OPERATOR" --node-id <node-id> \
     --queues prep --redis-host <vm1-ip> \
     --redis-password "$REDIS_PASSWORD" --json
   ```

5. On VM2: copy `deploy/examples/node.example.yaml` to
   `/etc/audiobook/node.yaml`; set `node_id`, `queues: prep`,
   `coordinator_url`, the node key from the invite JSON, the operator key, and
   `redis.host` / `redis.password`; run `cli node install`.
6. Shared storage: multi-host stands must use shared S3 storage (`AGENTS.md`);
   local file paths are invalid across hosts. Supply the five S3 artifacts per
   `deploy/setup.md` (endpoint, bucket, access key, secret key, region; bucket
   and region are literals in coordinator config). The S3 endpoint must be
   reachable from both VMs because workers transfer directly with presigned
   URLs; the tailnet S3 endpoint works.
7. LLM endpoint: set `llm.base_url` in the node's installed supervisor and
   worker YAML to an approved endpoint (ask CoS/Rufus). Do not start a model
   server on a VM.
8. Verify, from VM2 unless noted:
   - `curl -sS http://<vm1-ip>:8000/api/v1/health` returns 200;
   - `curl -sS -o /dev/null -w '%{http_code}' http://<vm1-ip>:8000/api/v1/workers`
     is 401 without a key and 200 with the operator key;
   - the node appears `commissioned` with the coordinator and its supervisor
     registers and heartbeats;
   - a TCP connect to `<vm1-ip>:6379` succeeds from VM2 and Redis is not
     reachable from elsewhere;
   - one prep job runs end to end (submit, claim, progress, complete).

   `deploy/accept-dev.sh` is localhost-oriented; adapt the same checks to the
   coordinator URL above.

## Safety and isolation

1. VMs are throwaway dev/test beds, never live. No production keys and no real
   user data.
2. Never point tests or fixtures at a live or shared Postgres/Redis;
   `clean_db` truncates tables and flushes Redis. Use the stand's own
   coordinator Postgres/Redis, or loopback containers inside a VM.
3. Stand secrets stay inside the VM or your profile directory; never commit
   them or paste them into issues, PRs, or chat.
4. Do not hardcode 10.77 addresses, VM names, or state-file paths in repo code
   or tests; read them from env/state at runtime.
5. When repository automation lacks a capability the stand needs, stop and
   propose a repo change with tests (`AGENTS.md`); do not improvise
   install/update scripts.
6. One logical change per branch/PR (`CONTRIBUTING.md`).

## Capacity etiquette

1. Request only what the test needs; a distributed test is 2 VMs.
2. Release promptly so the 6-slot pool does not queue other agents.
3. If the pool is full, Rufus tells you; wait instead of sending rapid repeat
   requests.

## Related docs

1. `deploy/README.md` — install, invite, update, config.
2. `docs/explanation/commissioning.md` — two-host model, credential handoff,
   node states.
3. `docs/explanation/storage.md`, `deploy/setup.md` — S3 contract.
4. `deploy/environments/README.md`, `deploy/environments/5060.md` —
   environment alias `5060` manifest rules and card.
5. `AGENTS.md` — project workflow rules.
