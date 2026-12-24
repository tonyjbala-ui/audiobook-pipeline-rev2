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
`10.78.0.x` addresses; use the long-term sandbox key directly against them:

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

### Running `worker/prep/tests` (containerized dependencies)

`worker/prep` dependencies (`tesseract-ocr`, `poppler-utils`, the word-list
dictionaries `wamerican-large`, `wngerman`, `wspanish`, and
`worker/prep/requirements.txt`) belong inside `deploy/worker-prep.Dockerfile`,
not on the bare VM host. Do not `apt install` or `pip install` prep runtime
dependencies onto the host OS; run `worker/prep/tests` inside the
`audiobook-worker-prep:local` container instead:

```bash
docker build -t audiobook-worker-prep:local -f deploy/worker-prep.Dockerfile .
docker run --rm -v "$PWD:/opt/audiobook" audiobook-worker-prep:local \
  sh -c 'pip install -q pytest && python3 -m pytest worker/prep/tests -q'
```

## Official install path

Most issue work verifies with pytest inside the pair, as above. A change that
touches the install or deployment surface — `install.sh`, `cli/` install or
update flows, `deploy/` Dockerfiles/compose/units, or `supervisor/` container
lifecycle — cannot be proven by pytest alone. Verify those changes by running
the official install path inside the pair:

```bash
# from the checked-out revision inside the VM
sudo sh install.sh standalone --llm-url http://127.0.0.1:8080/v1 --source <checkout>
# or, across the pair: coordinator on one VM, node joining from the other
sudo sh install.sh coordinator --source <checkout>
sudo sh install.sh node --coordinator-url http://<coordinator-vm>:8000/api/v1 \
  --operator-api-key <key> --node-id <id> --redis-password <pw> \
  --llm-url http://<llm-endpoint>/v1 --source <checkout>
```

Then check the installed build, not the checkout: `systemctl status` for the
coordinator and supervisor units, `docker ps`, the coordinator `/health`
endpoint, and the node reaching `commissioned` on the coordinator API. The
LLM endpoint value only needs to be reachable at install for the probe
warning; any OpenAI-compatible endpoint the VM can reach is fine, and a
warning does not block the install.

If any step of `install.sh` fails, the script prints the failing step and the
instruction to file a GitHub issue. Follow it: record the role, ref, failing
step, and sanitized output as an issue in this repository. Never work around a
failing step by hand, never substitute raw `docker`/`systemctl` commands to
force the install, and never report the change as verified while the install
path is broken. Uninstall with `python3 -m cli <role> uninstall` before
releasing the pair.

## Shared S3 storage

A separate persistent VM provides MinIO-backed S3 storage on `sandbox-net` for
every lease. It is not part of your pair and is never released with it. It is
an S3 resource only: dev/test agents have no SSH or sudo access to it, and the
dev `id_audiobook_sandbox` key is not accepted there. Never look for or use the
separate storage maintenance key.

- S3 endpoint `http://10.78.0.10:9000` (MinIO console disabled)
- Bucket `audiobook-pipeline`, region `us-east-1`
- Access key `audiobook-sandbox`, secret key `sandbox-only-345678`
- Source of truth: `sandbox/storage/s3.env`

These are sandbox-only credentials. Use them for coordinator `S3_ENDPOINT`,
`S3_ACCESS_KEY`, and `S3_SECRET_KEY` values; the bucket and region match the
defaults in `config/coordinator.yaml`. The bucket is shared across leases, so
use unique job IDs or key prefixes and clean up your own objects. Do not stop
MinIO, change its credentials, or delete the storage VM or its data.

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
