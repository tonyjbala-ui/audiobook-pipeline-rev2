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
  profile: 1 CPU, 2 GiB RAM, 8 GiB root disk, cloud-init disk, `sandbox-net`
  NIC, DHCP4 on `enp5s0`.
- [`golden/cloud-init.yaml.tmpl`](golden/cloud-init.yaml.tmpl) — golden image
  build cloud-init. Render the `__SANDBOX_SSH_PUBLIC_KEY__` placeholder before
  use.
- Agent entry point: [`.opencode/agents/vm-manager.md`](../.opencode/agents/vm-manager.md).
- Dev-agent skill: [`.opencode/skills/audiobook-sandbox/SKILL.md`](../.opencode/skills/audiobook-sandbox/SKILL.md).
- Architecture and decisions: [ADR-006](../docs/decisions/006-sandbox-vm-provisioning.md)
  and [sandbox VMs explanation](../docs/explanation/sandbox-vms.md).

## Host and trust boundary

| Fact | Value |
| --- | --- |
| Incus host SSH alias | `5060` (`ubuDual5060`) |
| Host tailnet address | `100.64.0.9` |
| Incus API | `https://100.64.0.9:8443` |
| Project | `sandbox` (restricted) |
| Profile | `sandbox` |
| Network | `sandbox-net` (`10.77.0.1/24`, NAT) |
| Golden image alias | `audiobook-sandbox-base` |
| Golden image fingerprint | `4e14b814b08927795bbaf732c3755e792789b3195b0eeb96c2c0d00946edf389` (`audiobook-sandbox-golden-v1`) |
| Raw base alias | `debian-bookworm-cloud-base` (`6484379cabe18713e2a4cedeaf573d7e2fafab074b22251528b66e490c8a9f9d`) |
| VM-Manager cert | client cert `vm-manager`, fingerprint `6fb836e8e106`, restricted to project `sandbox`, expiry 2027-12-21 |
| VM-Manager cert files on OpenCode host | `~/.config/opencode/incus/vm-manager.crt`, `~/.config/opencode/incus/vm-manager.key` |
| Sandbox SSH key on OpenCode host | `~/.ssh/id_audiobook_sandbox` (private, mode 0600); public key fingerprint `SHA256:srpeyMP0oO3tkoaPqHB/QoQ1RN1gX950T+2DtlTKvEY` |

Only the VM-Manager agent holds Incus control-plane access. Private keys and
certificate private material never go in this repo or an environment card.
Dev agents request VMs from VM-Manager and never SSH into `5060` or call Incus.

Project limits on `sandbox`: 6 CPUs, 12 GiB RAM, 6 virtual machines. Each VM
uses 1 CPU, 2 GiB RAM, and an 8 GiB root disk, so the project fits at most six
VMs (three pairs).

## Golden image

`audiobook-sandbox-base` is built from the Debian bookworm cloud image plus
`golden/cloud-init.yaml.tmpl`. What is baked in:

- `openssh-server`, pubkey authentication only, password and root login
  disabled, `AllowUsers agent`.
- User `agent` with passwordless sudo, `/bin/bash`, and membership in
  `docker`; SSH authorized key is the long-term OpenCode sandbox public key.
- Python 3.11 with `pip`, `venv`, dev headers, and `build-essential`.
- Docker Engine 29.10.2 and Compose v5.8.1.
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
it must get an IPv4 on `enp5s0` (`10.77.0.x`), accept SSH as `agent` with the
long-term key, and show:

- `python3 --version`, `python3 -m venv --help`
- `docker --version`, `docker compose version`
- `swapon --show` and `cat /proc/swaps` with `/swapfile`
- `sudo sshd -T` with `permitrootlogin no`, `passwordauthentication no`,
  `pubkeyauthentication yes`, `allowusers agent`
- fresh machine-id and SSH host keys after first boot

From the OpenCode host, direct SSH to the VM address must work without a
`ProxyCommand` through `5060`. Delete the test VM when done.

## Networking

VMs receive `10.77.0.x` on `sandbox-net`. All coding agents run on the tailnet
and reach VMs over the tailnet through `5060`, which advertises
`10.77.0.0/24` as a Tailscale subnet router. No per-VM Tailscale is used and no
Tailscale auth keys are injected through cloud-init.

```bash
sudo tailscale set --advertise-routes=10.77.0.0/24
```

The advertised route must be approved in the tailnet admin console (or by an
auto-approvers ACL) before tailnet peers can use it. `5060` already has
`net.ipv4.ip_forward = 1` and forwards `10.77.0.0/24` traffic. After approval,
agents SSH directly to the VM address over the tailnet; never use a
`ProxyCommand` through `5060`.

As of 2026-12-22, direct SSH from the OpenCode agent container to a fresh VM's
`10.77.0.x` address also succeeded with `~/.ssh/id_audiobook_sandbox` and no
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
  tombstones after 7 days, and reports counts.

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
