# CLI — audiobookctl

Repo-owned automation for installing, applying, updating, and uninstalling the Coordinator and Worker installations, environment operations (`env plan`, `env deploy`, `env status`, `env smoke`), and sandbox VM lifecycle operations (`vm checkout`, `vm renew`, `vm release`, `vm reconcile`).

## Start here

- [`../deploy/README.md`](../deploy/README.md) — operator how-to for builds and installation.
- [`../deploy/environments/README.md`](../deploy/environments/README.md) — environment manifests and cards.
- [`../sandbox/README.md`](../sandbox/README.md) — sandbox VM runbook, golden image, and lifecycle commands.
- `main.py` — command entry points. `environments.py` — manifest loading and validation. `vm/` — sandbox VM client, lease state, cloud-init rendering, and lifecycle. `_flows/` — install, update, uninstall, and environment flows.

Deploy and redeploy go through these commands; do not replace them with hand-written install or sync steps.

## Verify

Run `python3 -m pytest cli/tests/`. For deploy-flow changes, also run `env plan`, `env deploy` to the dev/test environment, and `env smoke` against the installed revision. For VM lifecycle changes, run `cli/tests/test_vm.py` and a live checkout/SSH/release smoke against the sandbox project.
