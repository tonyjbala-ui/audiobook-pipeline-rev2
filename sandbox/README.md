# Sandbox dev/test VMs

Repo-owned configuration and runbook for the Incus sandbox used by OpenCode
agents to test `audiobook-pipeline-rev2` changes on isolated coordinator and
worker VM pairs.

## Layout

- [`incus/project-sandbox.yaml`](incus/project-sandbox.yaml) — restricted Incus
  project limits and features.
- [`incus/network-sandbox-net.yaml`](incus/network-sandbox-net.yaml) — bridge
  network used by sandbox VMs.
- [`incus/profile-sandbox.yaml`](incus/profile-sandbox.yaml) — the `sandbox`
  profile: 3 CPUs, 2 GiB RAM, 20 GiB root disk, cloud-init disk, `sandbox-net`
  NIC, DHCP4 on `enp5s0`.
- [`golden/cloud-init.yaml.tmpl`](golden/cloud-init.yaml.tmpl) — generic base
  image build cloud-init. Render the `__SANDBOX_SSH_PUBLIC_KEY__` placeholder
  before use.
- [`golden/storage-cloud-init.yaml.tmpl`](golden/storage-cloud-init.yaml.tmpl)
  — dedicated S3 storage image build cloud-init, rendered from
  [`storage/s3.env`](storage/s3.env) on top of `audiobook-sandbox-base`.
- [`incus/profile-sandbox-storage.yaml`](incus/profile-sandbox-storage.yaml) —
  the `sandbox-storage` profile: 1 CPU, 2 GiB RAM, 20 GiB root disk, static
  `10.78.0.10/24` on `sandbox-net`.
- [`storage/s3.env`](storage/s3.env) — well-known sandbox-only S3 endpoint,
  bucket, region, and credentials for the storage API.
- Agent entry point: [`.opencode/agents/vm-manager.md`](../.opencode/agents/vm-manager.md).
- Dev-agent skill: [`.opencode/skills/audiobook-sandbox/SKILL.md`](../.opencode/skills/audiobook-sandbox/SKILL.md).
- Architecture and decisions: [ADR-006](../docs/decisions/006-sandbox-vm-provisioning.md),
  [ADR-007](../docs/decisions/007-sandbox-s3-storage-vm.md), and
  [sandbox VMs explanation](../docs/explanation/sandbox-vms.md).

## Host and trust boundary

| Fact | Value |
| --- | --- |
| Incus host SSH alias | `5060` (`ubuDual5060`) |
| Host tailnet address | `100.64.0.9` |
| Incus API | `https://100.64.0.9:8443` |
| Project | `sandbox` (restricted) |
| Profile | `sandbox` (lease pairs); `sandbox-storage` (S3 VM) |
| Network | `sandbox-net` (`10.78.0.1/24`, NAT, DHCP `.20`-`.254`) |
| Base golden image alias | `audiobook-sandbox-base` |
| Base golden image fingerprint | `4e14b814b08927795bbaf732c3755e792789b3195b0eeb96c2c0d00946edf389` (`audiobook-sandbox-golden-v1`) |
| Storage golden image alias | `audiobook-sandbox-storage` |
| Storage golden image fingerprint | `7e6f41fb555da3b4d59c06d224165c312b3b5ac1f9b5ff9809dedc77888862ce` (`audiobook-sandbox-storage-golden-v2`) |
| Storage VM | `sandbox-storage` (`10.78.0.10`, persistent, 20 GiB root disk) |
| Storage S3 API | `http://10.78.0.10:9000` (MinIO console disabled) |
| S3 bucket / region | `audiobook-pipeline` / `us-east-1` |
| Storage maintenance SSH | user `maint`, key `~/.ssh/id_audiobook_storage_maint` on the OpenCode host; public key fingerprint `SHA256:y9PE+xbOLV7AESWrABOvIeRghAXtqNUEFNQuq+EpuWw` |
| Raw base alias | `debian-bookworm-cloud-base` (`6484379cabe18713e2a4cedeaf573d7e2fafab074b22251528b66e490c8a9f9d`) |
| VM-Manager cert | client cert `vm-manager`, fingerprint `6fb836e8e106`, restricted to project `sandbox`, expiry 2027-12-21 |
| VM-Manager cert files on OpenCode host | `~/.config/opencode/incus/vm-manager.crt`, `~/.config/opencode/incus/vm-manager.key` |
| Sandbox SSH key on OpenCode host | `~/.ssh/id_audiobook_sandbox` (private, mode 0600); public key fingerprint `SHA256:srpeyMP0oO3tkoaPqHB/QoQ1RN1gX950T+2DtlTKvEY` |

Only the VM-Manager agent holds Incus control-plane access. Private keys and
certificate private material never go in this repo or an environment card.
Dev agents request VMs from VM-Manager and never SSH into `5060` or call Incus.

Project limits on `sandbox`: 19 CPUs, 14 GiB RAM, 7 virtual machines. Each
lease VM uses 3 CPUs, 2 GiB RAM, and a 20 GiB root disk; the storage VM uses
1 CPU, 2 GiB RAM, and a 20 GiB root disk. With storage running, the project
fits three concurrent pairs (6×3 + 1 = 19 CPUs, 7×2 = 14 GiB RAM) at full
saturation, unless limits are raised. The CPU quota is a cap on exposed CPUs,
not a reservation of physical host cores.

## Golden image

`audiobook-sandbox-base` is built from the Debian bookworm cloud image plus
`golden/cloud-init.yaml.tmpl`. What is baked in:

- `openssh-server`, pubkey authentication only, password and root login
  disabled, `AllowUsers agent`.
- User `agent` with passwordless sudo, `/bin/bash`, and membership in
  `docker`; SSH authorized key is the long-term OpenCode sandbox public key.
- Python 3.11 with `pip`, `venv`, dev headers, and `build-essential`.
- Docker Engine 29.10.2 and Compose v5.8.1. `/etc/docker/daemon.json` enables IPv6 on the default bridge (`fixed-cidr-v6: fd00:dead:beef::/64`, `ip6tables: true`) so `RUN pip install` inside `docker build` reaches PyPI over the sandbox network's IPv6 route (#300).
- `git`, `curl`, `wget`, `rsync`, `jq`, `unzip`, `make`, `ca-certificates`,
  `gnupg`, `lsb-release`, `tesseract-ocr`, `ffmpeg`, `postgresql-client`,
  `redis-tools`, `iproute2`, `netcat-openbsd`.
- 1 GiB `/swapfile`, active and persisted in `/etc/fstab`.
- First-boot identity is fresh: `cloud-init clean --logs --seed`, truncated
  `/etc/machine-id`, removed `/var/lib/dbus/machine-id` and
  `/etc/ssh/ssh_host_*`, apt lists cleaned, logs and shell history removed.

Repository code and secrets are not baked into the image. Per-lease cloud-init
is for hostname, lease metadata, and future role configuration.

### Rebuild the golden image

Run these on `5060` as the operator. Render the template on the OpenCode host
with the public key that should be accepted by the image, then copy it to
`5060`:

```bash
python3 - <<'PY'
from pathlib import Path
pub = Path.home().joinpath(".ssh/id_audiobook_sandbox.pub").read_text().strip()
tmpl = Path("sandbox/golden/cloud-init.yaml.tmpl").read_text()
Path("/tmp/sandbox-golden-user-data.yaml").write_text(
    tmpl.replace("__SANDBOX_SSH_PUBLIC_KEY__", pub)
)
PY
ssh 5060 'cat > /tmp/sandbox-golden-user-data.yaml' < /tmp/sandbox-golden-user-data.yaml
```

On `5060`:

```bash
sudo incus --project sandbox init audiobook-sandbox-base sandbox-golden-build-1 --profile sandbox
sudo sh -c 'incus --project sandbox config set sandbox-golden-build-1 cloud-init.user-data "$(cat /tmp/sandbox-golden-user-data.yaml)"'
sudo incus --project sandbox start sandbox-golden-build-1
```

Wait for IPv4 and SSH. Log in as `agent` with `~/.ssh/id_audiobook_sandbox`,
confirm `cloud-init status --wait` reports `done`, and check Python, Docker,
Compose, swap, and `sshd -T`. Then sanitize and power off:

```bash
sudo cloud-init clean --logs --seed
sudo truncate -s 0 /etc/machine-id
sudo rm -f /var/lib/dbus/machine-id /etc/ssh/ssh_host_*
rm -f ~/.bash_history
sudo apt-get clean
sudo rm -rf /var/lib/apt/lists/* /var/log/journal/* /run/log/journal/*
sudo swapoff /swapfile || true
sync
sudo poweroff
```

Publish a versioned alias, move `audiobook-sandbox-base` to the new
fingerprint, and remove the build instance:

```bash
sudo incus publish --project sandbox sandbox-golden-build-1 --alias audiobook-sandbox-golden-v1
sudo incus --project sandbox image alias list
sudo incus --project sandbox image alias create audiobook-sandbox-base <fingerprint>
sudo incus --project sandbox delete sandbox-golden-build-1
```

Do not delete the old image until a fresh VM boots and passes the smoke checks.

### Golden image smoke check

Boot a throwaway VM from `audiobook-sandbox-base` with profile `sandbox`:
it must get an IPv4 on `enp5s0` (`10.78.0.x`), accept SSH as `agent` with the
long-term key, and show:

- `python3 --version`, `python3 -m venv --help`
- `docker --version`, `docker compose version`
- `swapon --show` and `cat /proc/swaps` with `/swapfile`
- `sudo sshd -T` with `permitrootlogin no`, `passwordauthentication no`,
  `pubkeyauthentication yes`, `allowusers agent`
- fresh machine-id and SSH host keys after first boot
- `df -h /` shows a 20 GiB root filesystem
- `docker network inspect bridge --format '{{json .IPAM.Config}}'` shows an IPv6 subnet, and `docker run --rm python:3.11-slim python -c "import urllib.request; print(urllib.request.urlopen('https://pypi.org/simple/fastapi/', timeout=10).status)"` prints `200` (`#300`: the default bridge must reach PyPI, or `install.sh` image builds fail)
- a default `docker build` whose `RUN pip install --no-cache-dir --retries 0 --timeout 5 fastapi` step exits 0, with no `--network host` flag

From the OpenCode host, direct SSH to the VM address must work without a
`ProxyCommand` through `5060`. Delete the test VM when done.

## Dedicated S3 storage VM

Sandbox VM pairs share a persistent S3-compatible store on its own VM. The
store is not part of `audiobook-sandbox-base` and is not created, renewed, or
deleted by lease operations. It exposes the S3 API only; the MinIO browser
console is disabled.

The storage VM has **no dev/test access**: the `agent` user and the
`id_audiobook_sandbox` key are not present or accepted, and agents have no SSH
or sudo access to it. Maintenance access uses user `maint` with the separate
`~/.ssh/id_audiobook_storage_maint` key on the OpenCode host. That key is for
maintenance operations only and is never handed to issue agents or baked into
the generic base image. Share the S3 endpoint and bucket credentials below as
the only dev/test interface.

| Value | Sandbox value |
| --- | --- |
| S3 endpoint | `http://10.78.0.10:9000` |
| Bucket | `audiobook-pipeline` |
| Region | `us-east-1` |
| Access key | `audiobook-sandbox` |
| Secret key | `sandbox-only-345678` |

[`storage/s3.env`](storage/s3.env) is the source of truth for these values.
They are sandbox-only credentials for disposable test VMs and are never used
in production. Shared bucket state persists across leases; use unique job IDs
or prefixes and clean up your own objects.

Coordinator S3 integration tests and worker common live S3 tests read
connection data dynamically from the standard env vars (`S3_ENDPOINT`,
`S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, optional `S3_REGION`); any
deployment feeds its own test store through those same names. In a lease VM,
source `sandbox/storage/s3.env` from the checkout server-side
(`set -a; . sandbox/storage/s3.env; set +a`) before running `coordinator/tests`
or `worker/common/tests`; no local MinIO binary is required. See
[`.opencode/skills/audiobook-issue/SKILL.md`](../.opencode/skills/audiobook-issue/SKILL.md).

### Storage golden image

`audiobook-sandbox-storage` is built on top of `audiobook-sandbox-base` with
[`golden/storage-cloud-init.yaml.tmpl`](golden/storage-cloud-init.yaml.tmpl).
Because MinIO no longer serves prebuilt binaries from `dl.min.io`, the recipe
compiles pinned `RELEASE.2025-10-15T17-29-55Z` source with a pinned Go
toolchain, installs pinned `mc`, creates the `minio` user and systemd unit,
pre-creates `audiobook-pipeline`, removes the base image's `agent` user and
sandbox key, creates only the `maint` maintenance user with the maintenance
public key, and removes the toolchain and build caches before publish.

Render the template on the OpenCode host from `storage/s3.env` and the
maintenance public key, then copy it to `5060`:

```bash
python3 - <<'PY'
from pathlib import Path
env = {}
for line in Path("sandbox/storage/s3.env").read_text().splitlines():
    line = line.strip()
    if not line or line.startswith("#"):
        continue
    key, value = line.split("=", 1)
    env[key] = value
tmpl = Path("sandbox/golden/storage-cloud-init.yaml.tmpl").read_text()
for key, value in env.items():
    tmpl = tmpl.replace(f"__{key}__", value)
maint_pub = Path.home().joinpath(".ssh/id_audiobook_storage_maint.pub").read_text().strip().splitlines()[0]
tmpl = tmpl.replace("__STORAGE_MAINT_SSH_PUBLIC_KEY__", maint_pub)
Path("/tmp/sandbox-storage-user-data.yaml").write_text(tmpl)
PY
ssh 5060 'cat > /tmp/sandbox-storage-user-data.yaml' < /tmp/sandbox-storage-user-data.yaml
```

On `5060`, create the build VM from the generic base image with a 20 GiB root
disk so the Go build has room, then start it:

```bash
sudo incus --project sandbox init audiobook-sandbox-base sandbox-storage-build-1 \
  --profile sandbox -d root,size=20GiB
sudo sh -c 'incus --project sandbox config set sandbox-storage-build-1 cloud-init.user-data "$(cat /tmp/sandbox-storage-user-data.yaml)"'
sudo incus --project sandbox start sandbox-storage-build-1
```

Wait for `/var/lib/audiobook/storage-build-ready` and `cloud-init status
--long` to report `done` (the MinIO compile takes several minutes). Verify as
maintenance user `maint` over SSH before sanitizing:

```bash
ssh -i ~/.ssh/id_audiobook_storage_maint maint@<build-ip>
minio --version
mc --version
systemctl is-active minio
curl -fsS http://127.0.0.1:9000/minio/health/live
sudo sshd -T | grep -E 'allowusers|permitrootlogin|passwordauthentication|pubkeyauthentication'
set -a; . /etc/audiobook/sandbox-s3.env; set +a
mkdir -p /tmp/mc-check
HOME=/tmp/mc-check mc alias set sandbox http://127.0.0.1:9000 "$S3_ACCESS_KEY" "$S3_SECRET_KEY"
HOME=/tmp/mc-check mc ls sandbox/$S3_BUCKET
HOME=/tmp/mc-check mc cp /etc/hostname sandbox/$S3_BUCKET/packages/storage-build-probe.txt
HOME=/tmp/mc-check mc cat sandbox/$S3_BUCKET/packages/storage-build-probe.txt
HOME=/tmp/mc-check mc rm sandbox/$S3_BUCKET/packages/storage-build-probe.txt
```

Also confirm `id agent` fails and that login as `agent` with
`~/.ssh/id_audiobook_sandbox` is rejected. Then sanitize, stop MinIO cleanly,
and power off:

```bash
sudo systemctl stop minio.service
sudo cloud-init clean --logs --seed
sudo truncate -s 0 /etc/machine-id
sudo rm -f /var/lib/dbus/machine-id /etc/ssh/ssh_host_*
rm -f ~/.bash_history
rm -rf /tmp/mc-check
sudo rm -rf /root/.cache
sudo rm -f /var/lib/audiobook/storage-build-ready
sudo rm -rf /var/log/cloud-init* /var/log/journal/* /run/log/journal/*
sudo apt-get clean
sudo swapoff /swapfile || true
sync
sudo poweroff
```

Publish a versioned alias, move `audiobook-sandbox-storage` to the new
fingerprint, and remove the build instance:

```bash
sudo incus --project sandbox publish sandbox-storage-build-1 --alias audiobook-sandbox-storage-golden-v2
sudo incus --project sandbox image alias list
sudo incus --project sandbox image alias delete audiobook-sandbox-storage || true
sudo incus --project sandbox image alias create audiobook-sandbox-storage <fingerprint>
sudo incus --project sandbox delete sandbox-storage-build-1
```

The maintenance key lives only on the OpenCode host at
`~/.ssh/id_audiobook_storage_maint` (generate a replacement with
`ssh-keygen -t ed25519 -C audiobook-storage-maintenance -f ~/.ssh/id_audiobook_storage_maint`
if absent). Its public half is rendered into the storage image; it is never
given to issue agents or added to `audiobook-sandbox-base`.

Do not delete the old storage image until a storage VM booted from the new
image passes the smoke check. Rebuilding or recreating the VM discards its
data.

### Create the storage VM

Copy [`incus/profile-sandbox-storage.yaml`](incus/profile-sandbox-storage.yaml)
to `/tmp/profile-sandbox-storage.yaml` on `5060`, then apply the network DHCP
range and storage profile and create the persistent VM:

```bash
sudo incus network set sandbox-net ipv4.dhcp.ranges 10.78.0.20-10.78.0.254
sudo incus --project sandbox profile create sandbox-storage < /tmp/profile-sandbox-storage.yaml
sudo incus --project sandbox init audiobook-sandbox-storage sandbox-storage --profile sandbox-storage
sudo sh -c 'incus --project sandbox config set sandbox-storage cloud-init.user-data "#cloud-config
hostname: sandbox-storage
preserve_hostname: false
users: []
ssh_pwauth: false
disable_root: true"'
sudo incus --project sandbox config set sandbox-storage user.audiobook.resource s3
sudo incus --project sandbox start sandbox-storage
```

The storage VM has no `user.audiobook.lease_id` label and its name does not
match `lease-<id>-coordinator|worker`, so lease reconcile ignores it.

### Storage smoke check

From the OpenCode host, verify maintenance SSH and the S3-only surface:

```bash
ssh -i ~/.ssh/id_audiobook_storage_maint maint@10.78.0.10 \
  'hostname; ip -4 -o addr show enp5s0; df -h /; systemctl is-active minio; sudo sshd -T | grep -E "allowusers|permitrootlogin|passwordauthentication|pubkeyauthentication"'
curl -fsS http://10.78.0.10:9000/minio/health/live
# Dev/test key and user must be rejected:
! ssh -i ~/.ssh/id_audiobook_sandbox -o BatchMode=yes -o IdentitiesOnly=yes agent@10.78.0.10 true
! ssh -i ~/.ssh/id_audiobook_sandbox -o BatchMode=yes -o IdentitiesOnly=yes maint@10.78.0.10 true
```

The root filesystem is 20 GiB, MinIO is active and enabled, the maintenance
user is `maint` with `AllowUsers maint`, the root login and password auth are
disabled, port 9001 is closed, and the `audiobook-pipeline` bucket accepts an
authenticated put/get/list round trip. Check out a fresh lease and confirm
`10.78.0.10:9000` is reachable from both VMs, the dev key cannot SSH to
`10.78.0.10`, and `python3 -m cli vm reconcile` leaves `sandbox-storage` in
place.

## Networking

VMs receive `10.78.0.x` on `sandbox-net`. DHCP uses `10.78.0.20-10.78.0.254`
so static infrastructure addresses such as the storage VM's `10.78.0.10` stay
clear of leases. All coding agents run on the tailnet
and reach VMs over the tailnet through `5060`, which advertises
`10.78.0.0/24` as a Tailscale subnet router. No per-VM Tailscale is used and no
Tailscale auth keys are injected through cloud-init.

```bash
sudo tailscale set --advertise-routes=10.78.0.0/24
```

The advertised route must be approved in the tailnet admin console (or by an
auto-approvers ACL) before tailnet peers can use it. `5060` already has
`net.ipv4.ip_forward = 1` and forwards `10.78.0.0/24` traffic. After approval,
agents SSH directly to the VM address over the tailnet; never use a
`ProxyCommand` through `5060`.

As of 2026-12-22, direct SSH from the OpenCode agent container to a fresh VM's
`10.78.0.x` address also succeeded with `~/.ssh/id_audiobook_sandbox` and no
proxy hop. The tailnet subnet-route path from a remote peer still needs route
approval and an end-to-end test.

## Lifecycle commands

Repo-owned automation lives in `cli/vm/` and runs as:

```bash
python3 -m cli --json vm checkout --issue <ref> [--ttl-minutes N] [--session <id>]
python3 -m cli --json vm renew --lease-id <id> [--minutes N] [--issue <ref>]
python3 -m cli --json vm release --lease-id <id> [--issue <ref>]
python3 -m cli --json vm reconcile
```

`--json` is a global flag and goes before `vm`. Without it the commands print
human-readable lines.

- `checkout`: allocates a lease ID and TTL (default 120 minutes, max 1440),
  creates one coordinator and one worker VM from `audiobook-sandbox-base` with
  instance labels `user.audiobook.*` and per-lease cloud-init (hostname,
  `/etc/audiobook/lease.json`), waits until both are SSH-ready, and returns
  lease ID, addresses, user `agent`, key path, and expiry. A failed checkout
  deletes any partial VMs before returning an error.
- `renew`: adds minutes (default 60) to an active lease's expiry without
  changing its VM assignment. It rejects expired, released, or other-issue
  leases.
- `release`: deletes and purges both VMs for a lease and marks it released.
  Releasing an already-released lease is a success; released VMs are never
  reused.
- `reconcile`: expires active leases past TTL, deletes their VMs, purges
  orphan instances labelled `user.audiobook.lease_id` (or named
  `lease-<id>-coordinator|worker`) that are not active, prunes released/expired
  tombstones after 7 days, and reports counts. The persistent
  `sandbox-storage` VM carries no lease label and is never purged.

Lease state is stored in `~/.local/state/audiobook-sandbox/leases.json` (mode
0600, locked around each operation). Overrides:

- `AUDIOBOOK_VM_STATE` — lease state file path
- `AUDIOBOOK_VM_INCUS_URL` — Incus API URL (default `https://100.64.0.9:8443`)
- `AUDIOBOOK_VM_INCUS_PROJECT`, `AUDIOBOOK_VM_INCUS_PROFILE`, `AUDIOBOOK_VM_IMAGE`
- `AUDIOBOOK_VM_INCUS_CERT`, `AUDIOBOOK_VM_INCUS_KEY`
- `AUDIOBOOK_VM_SSH_USER`, `AUDIOBOOK_VM_SSH_KEY`
- `AUDIOBOOK_VM_READY_TIMEOUT`, `AUDIOBOOK_VM_POLL_INTERVAL`, `AUDIOBOOK_VM_OP_TIMEOUT`

Only VM-Manager invokes these commands. Dev agents request them through the
peer subagent and never substitute raw `ssh`/`incus` host access or shared
credentials.

## Subnet migration runbook (operator, on the 5060 host)

One-time migration of the sandbox from `10.77.0.0/24` to `10.78.0.0/24`
(ADR-008). Run these steps when the repo change lands; no sandbox VMs should
hold active leases during the window.

```bash
# 1. No active leases: reconcile shows only sandbox-storage.
python3 -m cli vm reconcile

# 2. Re-point the bridge subnet (keeps the network object and NAT).
sudo incus network set sandbox-net ipv4.address 10.78.0.1/24
sudo incus network set sandbox-net ipv4.dhcp.ranges 10.78.0.20-10.78.0.254

# 3. Recreate the storage VM from its profile (the profile in this repo now
#    carries 10.78.0.10; apply it first):
sudo incus --project sandbox profile edit sandbox-storage < sandbox/incus/profile-sandbox-storage.yaml
sudo incus --project sandbox delete sandbox-storage
sudo incus --project sandbox init audiobook-sandbox-storage sandbox-storage --profile sandbox-storage
#    wait for cloud-init, then:
curl -fsS http://10.78.0.10:9000/minio/health/live

# 4. Swap the tailnet route: stop advertising 10.77.0.0/24, advertise the new
#    prefix, and approve 10.78.0.0/24 in the Tailscale admin console.
sudo tailscale set --advertise-routes=10.78.0.0/24

# 5. Smoke from the OpenCode host: ssh agent@<fresh-lease-vm> works and
#    http://10.78.0.10:9000/minio/health/live answers.
```

After step 4 the `10.77.0.0/24` prefix belongs to the Hermes beelink
environment alone; no 5060 route should advertise it again.
