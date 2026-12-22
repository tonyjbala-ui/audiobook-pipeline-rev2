# Sandbox dev/test VMs

The sandbox gives an issue agent a fresh coordinator and worker VM for the
length of a test task, then destroys both so the next task starts clean from a
golden image. The design separates agent instructions, deterministic
lifecycle, and host configuration so each lives where it can be maintained.

## Components

| Piece | Where | Role |
| --- | --- | --- |
| Gatekeeper agent | `.opencode/agents/vm-manager.md` | Only holder of Incus control-plane authority; handles checkout, renew, release, reconcile requests |
| Dev-agent skill | `.opencode/skills/audiobook-sandbox/SKILL.md` | How issue agents request a pair, connect over SSH, test, and release |
| Lifecycle automation | `cli/vm/` via `python3 -m cli vm ...` | Lease state, cloud-init injection, pair creation, readiness checks, purge, TTL reconcile |
| Golden image recipe | `sandbox/golden/cloud-init.yaml.tmpl` | Reproducible image contents baked before first boot |
| Incus config | `sandbox/incus/` | Restricted project limits, bridge network, and VM profile |
| Operator runbook | `sandbox/README.md` | Host facts, image rebuild and smoke steps, network path, trust boundary |

## Trust boundary

Dev agents run code in the VMs and need SSH, but they do not hold host or
control-plane credentials. VM-Manager holds a client certificate restricted to
Incus project `sandbox`; that certificate can manage sandbox instances but
cannot see default-project resources. The certificate stays on the OpenCode
host and is never returned to a requesting agent.

The VM SSH key is deliberately different from the control-plane credential. The
private sandbox key stays on the OpenCode host at `~/.ssh/id_audiobook_sandbox`,
and its public half is baked into the golden image. VM-Manager returns the key
path, not key material. This trades per-lease revocation for a simpler handoff;
key rotation means rebuilding the image.

## Image versus lease configuration

The golden image carries what every agent VM needs before any task starts:
SSH hardening, the `agent` user with sudo, the sandbox public key, Python
tooling, Docker and Compose, common OCR and media tools, database and Redis
clients, and a 1 GiB swap file. The image is sanitized before publish so each
boot generates fresh machine-id and SSH host keys.

Per-lease cloud-init carries what changes per checkout: hostname, lease ID,
role, expiry, and later any role-specific settings. Repo code and secrets are
not baked into the image; agents clone or copy code and install task
dependencies inside the VM.

## Network path

VMs attach to `sandbox-net`, an Incus bridge on `10.77.0.1/24` with NAT. All
coding agents run on the tailnet, so `5060` acts as a Tailscale subnet router
advertising `10.77.0.0/24`. Agents SSH directly to the returned `10.77.0.x`
addresses over the tailnet once the route is approved. VMs do not run Tailscale
and no per-VM auth keys are injected.

A direct path from the current OpenCode container to a freshly booted VM was
also verified without a proxy hop. Agents must never use a `ProxyCommand`
through `5060`. Per-VM Tailscale enrollment was rejected because the subnet
router covers every VM without adding per-VM secrets and node cleanup.

## Lease lifecycle

Checkout creates one coordinator and one worker VM under a lease ID and TTL.
Renew extends the TTL without moving VMs. Release deletes both instances and
invalidates the lease; released VMs are never returned to a pool. Reconcile
expires leases past TTL and purges orphans, while checkout stays request-driven.
Only VM-Manager and its lifecycle automation mutate lease state, so concurrent
agents cannot create or release the same pair.

The CLI stores lease records under `~/.local/state/audiobook-sandbox/leases.json`
on the gatekeeper host and serializes mutations with a file lock. Instance
labels `user.audiobook.lease_id` and per-lease `/etc/audiobook/lease.json`
carry lease identity into Incus and the VM so reconcile can find orphans even
without a complete state record.

See [ADR-006](../decisions/006-sandbox-vm-provisioning.md) for the decision
record and alternatives, and [`sandbox/README.md`](../../sandbox/README.md) for
the operator runbook.
