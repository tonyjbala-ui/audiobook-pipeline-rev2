# ADR-008: Sandbox Network Moves to 10.78.0.0/24

## Status

Accepted (operator direction, 2026-12-23)

## Context

ADR-006 placed the dev/test sandbox on `sandbox-net` (`10.77.0.0/24`), and
ADR-007 put the persistent S3 storage VM at `10.77.0.10`. The Hermes-side VM
environment on `beelink-nas` (ADR-era docs under `.hermes/`) independently
uses `10.77.0.0/24` for its own stands. Two hypervisors on one prefix cannot
both be advertised into the tailnet: Tailscale subnet routes advertise
prefixes, not individual addresses, so "same subnet, distinct IPs" is not
routable cleanly and depends on an unenforced cross-host allocation
convention.

The operator chose separate subnets (2026-12-23): beelink keeps
`10.77.0.0/24`; the 5060 sandbox moves.

## Decision

- `sandbox-net` moves to `10.78.0.0/24` (gateway `10.78.0.1`, DHCP range
  `10.78.0.20`–`10.78.0.254`).
- `sandbox-storage` takes the static address `10.78.0.10`; the committed
  well-known S3 endpoint becomes `http://10.78.0.10:9000`
  (`sandbox/storage/s3.env`).
- The 5060 host advertises `10.78.0.0/24` as its tailnet subnet route. The
  old `10.77.0.0/24` route is removed from the 5060 host so the prefix
  belongs unambiguously to beelink.
- The tailnet route for `10.78.0.0/24` requires fresh approval in the
  Tailscale admin console before agents can reach the new network.
- This ADR supersedes the addressing facts in ADR-006 (§ network, tailnet
  route) and ADR-007 (§ storage VM address, S3 endpoint). Those ADRs remain
  unchanged as history; their addressing details are stale from this date.

## Consequences

- The committed sandbox-only S3 endpoint value changes; every consumer
  (`sandbox/README.md`, the `audiobook-sandbox` skill, `s3.env`) was updated
  in the same change. Golden images bake no addresses (MinIO binds
  `0.0.0.0`), so the storage VM is recreated from its existing image with
  the new profile, not rebuilt.
- Live migration steps (operator, on the 5060 host) are recorded in
  `sandbox/README.md` under "Subnet migration runbook".
- Beelink's `10.77.0.0/24` is no longer ambiguous: from any vantage point,
  a `10.77.0.x` address is a Hermes stand VM and a `10.78.0.x` address is a
  sandbox VM.
