---
name: audiobook-sandbox
description: Use for any issue work or dev/test verification in audiobook-pipeline-rev2: request a coordinator-worker VM pair from vm-manager, run tests inside the VMs, renew the lease, and release it when done
---

# Sandbox dev/test VMs

Read `AGENTS.md` first. Read [`sandbox/README.md`](../../../sandbox/README.md)
for host topology and image details.

For issue work, check out a pair before running tests. Do not run tests on the
OpenCode host or a shared deployment environment.

## Boundary

- Never SSH into `5060`, call `incus`, or read the Incus certificate or private
  key under `~/.config/opencode/incus/`.
- Only the `vm-manager` subagent holds control-plane authority. Request VMs
  through it; do not provision or delete instances yourself.
- Never use a `ProxyCommand` through `5060` to reach a VM.

## Request a pair

Ask the `vm-manager` subagent (the `subagent` tool with agent `vm-manager`)
for a `checkout` with:

- the issue or task reference
- how long you need the pair
- the coordinator and worker roles if you need specific behavior

Include the request context so VM-Manager can scope the lease. A successful
checkout returns a lease ID, direct addresses for the coordinator and worker
VMs, the SSH user, the key path, and the expiry. Do not ask for or accept
private keys, Incus certificates, or host credentials.

## Connect and test

All coding agents run on the tailnet. VM-Manager returns direct tailnet-routable
`10.77.0.x` addresses; use the long-term sandbox key directly against them:

```bash
ssh -i ~/.ssh/id_audiobook_sandbox -o StrictHostKeyChecking=accept-new \
  agent@<returned-address>
```

Each VM gets fresh host keys on boot, and addresses can be reused after
release. If SSH warns that the host key changed for a recycled address, remove
the old entry with `ssh-keygen -R <returned-address>` before reconnecting.

Inside a VM:

- user `agent` has passwordless sudo and is in the `docker` group
- Python 3.11 with pip, venv, dev headers, and build tools is installed
- Docker Engine and Compose are installed and enabled
- `git`, `ffmpeg`, `tesseract-ocr`, `postgresql-client`, and `redis-tools` are
  available
- a 1 GiB swap file is active
- the repo is not checked out; copy or clone the revision you are testing

Run tests inside the VM, not on the shared host. Use isolated test Postgres and
Redis services inside the VM, never a live deployment.

## Renew and release

- Ask `vm-manager` to `renew` with the lease ID before the expiry if the work
  is still running.
- Ask `vm-manager` to `release` with the lease ID when finished, including
  after failures.
- Release deletes and purges both VMs. Do not reuse a released VM or try to
  recreate it; request a fresh checkout instead.

If VM-Manager rejects the request, the lease is unavailable, or checkout
fails, stop and report the blocker. Do not fall back to raw host access,
Incus commands, shared keys, or manually addressed SSH.
