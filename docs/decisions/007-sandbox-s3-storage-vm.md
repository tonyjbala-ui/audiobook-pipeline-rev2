# ADR-007: Dedicated Sandbox S3 Storage VM

## Status

Accepted

## Context

Sandbox coordinator-worker VM pairs need shared S3-compatible storage for
multi-host tests and live S3 round trips. The generic `audiobook-sandbox-base`
image must stay a bare agent substrate so product dependencies come from
setup/provisioning (#286), and a loopback MinIO binary inside one VM cannot be
reached by its peer.

MinIO no longer serves prebuilt server binaries from `dl.min.io` (the release
paths return HTTP 410), so a reproducible image has to build pinned MinIO
source with a pinned Go toolchain and keep the build toolchain out of the
published image.

## Decision

### Separate golden image and VM

- A persistent VM named `sandbox-storage` runs in project `sandbox` with profile
  `sandbox-storage`: 1 CPU, 2 GiB RAM, a 20 GiB root disk, and static address
  `10.77.0.10/24` on `sandbox-net`.
- Its golden image `audiobook-sandbox-storage` (versioned alias
  `audiobook-sandbox-storage-golden-v2`) is derived from
  `audiobook-sandbox-base` and baked with `sandbox/golden/storage-cloud-init.yaml.tmpl`.
- The image bakes MinIO server and `mc` from pinned, checksum-verified sources,
  a systemd unit with the browser console disabled, `/etc/default/minio`,
  `/etc/audiobook/sandbox-s3.env`, the `audiobook-pipeline` bucket, and
  sandbox-only credentials.
- The image removes the base image's `agent` user and sandbox public key and
  creates only a `maint` maintenance user with a separate maintenance SSH key
  baked from the operator host. Password and root login are disabled and sshd
  allows only `maint`. `audiobook-sandbox-base` is not changed for this role.
- The service exposes only the S3 API on port 9000. Dev/test agents get the S3
  endpoint and bucket credentials; they have no SSH or sudo access to the
  storage VM. Maintenance access is for operators only.

### Well-known resource

- `sandbox/storage/s3.env` is the source of truth for the endpoint
  (`http://10.77.0.10:9000`), bucket `audiobook-pipeline`, region `us-east-1`,
  and sandbox-only credentials.
- The sandbox bridge DHCP range is `10.77.0.20-10.77.0.254`, keeping
  infrastructure addresses such as `10.77.0.10` clear of leases.
- Sandbox VMs share the bucket. Leases must use unique job IDs or prefixes
  and clean up their own objects; the storage VM is not reset per lease.

### Lifecycle boundary

- `sandbox-storage` is not a lease: it has no `user.audiobook.lease_id` label
  and does not match `lease-<id>-coordinator|worker`, so `vm checkout`,
  `release`, and `reconcile` never create or delete it.
- Rebuilding or recreating the storage VM discards its data. Credential or
  version rotation is an image rebuild and a new instance.

## Alternatives Considered

### Bake MinIO into `audiobook-sandbox-base`

Rejected. It couples the generic dev VM to an infrastructure role and masks
the bare-OS production setup boundary.

### Start MinIO per lease

Rejected. It duplicates startup and image maintenance in every test and still
gives each coordinator-worker pair a private store instead of a shared
resource.

### Rely on loopback MinIO binaries in tests

Rejected. A loopback store cannot serve both VMs in a pair, and prebuilt
binaries are no longer reliably downloadable.

### Share the dev/test sandbox SSH key with the storage VM

Rejected. The storage VM is an S3 resource, not a dev/test host. Keeping its
maintenance SSH key separate ensures issue agents cannot log in or get sudo on
the storage VM even though they can read the base sandbox key or docs.

## Consequences

### Positive

- Every sandbox VM gets a stable, reachable S3 endpoint with a pre-created
  bucket and documented credentials.
- Dev/test agents have no shell, SSH, or sudo path into the storage VM; it
  behaves like an external S3 provider with a maintenance channel.
- The storage appliance is reproducible from repository-owned config; the
  base image stays generic.

### Negative

- One persistent VM consumes 1 CPU, 2 GiB RAM, and one of the six project VM
  slots; the project fits two concurrent pairs plus storage unless limits are
  raised.
- The image build takes several minutes because MinIO is compiled in the build
  VM.
- The shared bucket persists across leases, so tests must isolate keys.

## Implementation Notes

- Operator runbook: [`sandbox/README.md`](../../sandbox/README.md).
- Well-known values: [`sandbox/storage/s3.env`](../../sandbox/storage/s3.env).
- Build recipe: [`sandbox/golden/storage-cloud-init.yaml.tmpl`](../../sandbox/golden/storage-cloud-init.yaml.tmpl).
- Profile: [`sandbox/incus/profile-sandbox-storage.yaml`](../../sandbox/incus/profile-sandbox-storage.yaml).
