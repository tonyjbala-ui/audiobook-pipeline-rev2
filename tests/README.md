# Cross-area tests

End-to-end and cross-component checks that do not belong to a single component's test suite:

- `test_e2e.py` — Coordinator, Redis, and workers through the node claim flow; submits a prep job and asserts `prep_complete` with a valid page ledger. Requires `DATABASE_URL` to be set explicitly to an isolated test Postgres database (DB-backed tests skip when unset and never default to port 5432) and reachable Redis.
- `test_package_contract.py` — the book-package contract in [`../package_contract/`](../package_contract/README.md).
- `test_mastering_chain_acx.py` — every recipe's mastering chain declares loudness inside the ACX window.

Component suites live with their code (`coordinator/tests/`, `worker/*/tests/`, `recipe/*/tests/`, `cli/tests/`, `supervisor/tests/`).

## Live S3 tests

The coordinator's S3 integration tests (`coordinator/tests/test_storage_presign.py`, `test_uploads_s3_213.py`, `test_storage_sigv4.py`) and the worker common storage tests (`worker/common/tests/test_storage_backend.py`) read connection data through the shared `tests/s3_test_env.py` helper from the deployment env vars `S3_ENDPOINT`, `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, and optional `S3_REGION` (default `us-east-1`). They require no local `minio` binary; each deployment supplies its own values through those names. Inside a sandbox VM, source the sandbox config server-side (`set -a; . sandbox/storage/s3.env; set +a`) before running the coordinator or worker/common suite. With those vars unset the live tests skip with a clear message; a partial configuration fails. Tests use unique job/upload/run prefixes and delete their objects in teardown.
