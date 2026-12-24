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
| Golden image recipe | `sandbox/golden/cloud-init.yaml.tmpl` | Reproducible generic image contents baked before first boot |
| Storage golden image recipe | `sandbox/golden/storage-cloud-init.yaml.tmpl` | Separate MinIO storage image baked on top of the generic image |
| S3 storage VM | `sandbox-storage` (`10.78.0.10`, profile `sandbox-storage`) | Persistent shared S3 resource outside the lease lifecycle |
| Incus config | `sandbox/incus/` | Restricted project limits, bridge network, lease profile, and storage profile |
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

Docker builds on lease VMs need the golden image's IPv6 bridge setting (#300).
`sandbox-net` gives lease VMs an IPv6 route to the internet but no IPv4 route,
and Docker's default bridge is IPv4-only, so `RUN pip install` inside
`docker build` could not reach PyPI and `install.sh` image builds failed. The
base golden image therefore writes `/etc/docker/daemon.json` with IPv6 enabled
on the default bridge (`fixed-cidr-v6: fd00:dead:beef::/64`, `ip6tables: true`),
and Docker NAT66s container traffic to the VM's IPv6 address. The golden image smoke check
confirms the bridge has an IPv6 subnet, that a default-bridge container reaches
PyPI, and that a default
`docker build` with a `pip install` step exits 0; see the smoke check in
[`sandbox/README.md`](../../sandbox/README.md).

## Shared S3 storage

A separate persistent VM, `sandbox-storage`, provides a MinIO-backed S3
endpoint at `10.78.0.10:9000` on `sandbox-net`. Its own golden image,
`audiobook-sandbox-storage`, is derived from the generic base image and bakes
the pinned MinIO server, `mc`, systemd unit, credentials, and the
`audiobook-pipeline` bucket. The MinIO browser console is disabled; only the
S3 API is exposed. The well-known values live in `sandbox/storage/s3.env`;
they are sandbox-only credentials shared by every lease.

The storage VM is S3-only for dev/test agents. It removes the base image's
`agent` user and sandbox public key and accepts only the separate maintenance
SSH key (user `maint`) for operator maintenance. Issue agents have no SSH or
sudo access to it, just as with an external S3 service.

The storage VM is outside the lease lifecycle: checkout, renew, release, and
reconcile never create or delete it, and its 20 GiB root disk persists across
leases and reboots. Leases share the bucket, so tests use unique job IDs or
prefixes and remove their own objects. See
[ADR-007](../decisions/007-sandbox-s3-storage-vm.md).

## Network path

VMs attach to `sandbox-net`, an Incus bridge on `10.78.0.1/24` with NAT. All
coding agents run on the tailnet, so `5060` acts as a Tailscale subnet router
advertising `10.78.0.0/24`. Agents SSH directly to the returned `10.78.0.x`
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
