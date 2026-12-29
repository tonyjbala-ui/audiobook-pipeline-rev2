# Coordinator setup — S3 storage artifacts

Installer-facing step-by-step for the storage dependency (#177 requirement
8). This doc lists the five S3 artifacts an installer must supply, who
supplies each, and which file each goes into. For the architecture and
provisioning contract behind these values — the S3 seam, the prefix layout,
the presigned URL flow — see
[`docs/explanation/storage.md`](../docs/explanation/storage.md). This doc
points there instead of restating it.

Grounded in code at commit `f7d45be`. Where the tooling cannot yet place a
value automatically, that gap is stated — do not assume the CLI fills it in.

## The rule

S3 is the primary storage path and an **external, provisioned dependency** —
the same way the LLM endpoint is. The installing human supplies the existing
bucket's connection details during setup. The product must not stand up the
backend. Local disk is a fallback only if that human explicitly agrees; S3
stays primary. There is no silent default that means "local".

## The five S3 artifacts

An installer must supply all five. Each is supplied by **the installing
human, out of band** (created or chosen before install, like the LLM
endpoint) — the pipeline never generates them.

| # | Artifact | Who supplies | Written to | Env var the code reads |
| --- | --- | --- | --- | --- |
| 1 | Endpoint URL | Installing human, out of band | `coordinator.env` (coordinator host) | `S3_ENDPOINT` |
| 2 | Bucket name | Installing human, out of band | `coordinator.env` (coordinator host) | `S3_BUCKET` |
| 3 | Access key | Installing human, out of band | `coordinator.env` (coordinator host) | `S3_ACCESS_KEY` |
| 4 | Secret key | Installing human, out of band | `coordinator.env` (coordinator host) | `S3_SECRET_KEY` |
| 5 | Region | Installing human, out of band | installed `config/coordinator.yaml` `s3.region` literal — edit the YAML; no env var | — |

### Where each value goes

**Coordinator host — `/etc/audiobook/coordinator.env`.** The coordinator
reads its storage settings from `config/coordinator.yaml`, which expands
`${VAR}` from the environment
(`coordinator/config.py:14-16, 104-108`). The `s3:` block is
`config/coordinator.yaml:23-28`:

```yaml
s3:
  endpoint: "${S3_ENDPOINT}"
  bucket: "${S3_BUCKET}"
  access_key: "${S3_ACCESS_KEY}"
  secret_key: "${S3_SECRET_KEY}"
  region: "us-east-1"
```

So on the coordinator host, the installer writes `S3_ENDPOINT`,
`S3_BUCKET`, `S3_ACCESS_KEY`, and `S3_SECRET_KEY` into
`/etc/audiobook/coordinator.env` (mode `0600`). They come from the state
fields `s3_endpoint`, `s3_bucket`, `s3_access_key`, and `s3_secret_key`
(`install.sh`: `--s3-endpoint`, `--s3-bucket`, `--s3-access-key`,
`--s3-secret-key`). Set endpoint and bucket together or leave both empty:
an endpoint XOR bucket pair fails at install with a clear message (#356).
S3-disabled installs record none of these values, and a rerun with empty
state fields preserves a hand-edited `S3_BUCKET` and keys in
`coordinator.env`.

**One remaining hard gap the installer must know about:**

1. **Region is not env-expandable here.** `region` is the literal
   `"us-east-1"` (`config/coordinator.yaml:28`). To run against a different
   region, edit the `s3:` block in the installed `config/coordinator.yaml`
   directly — the env file cannot change it. This is a known defect; see
   [`storage.md`, defect (b)](../docs/explanation/storage.md#defect-b-region-literal-in-configcoordinatoryaml).

**Worker nodes — no S3 configuration.** Workers receive their storage
instruction per job from the coordinator: the queue message carries the
coordinator-built `output_prefix` (`coordinator/services/jobs.py:366`) and
every object transfer uses a claim-bound presigned URL minted by the
coordinator (`worker/common/storage.py:36-39`, `worker/common/storage.py:71`).
Both workers take the queue message's prefix first
(`worker/prep/worker.py:802`, `worker/tts/worker.py:478-479`). Nothing
S3-shaped is written to `/etc/audiobook/node.env`, and any legacy `S3_*`
lines already there can be deleted.

## The three prefixes

The pipeline scopes every job's objects under three prefix trees in the one
bucket (`coordinator/services/storage.py:29-39`):

```
s3://<bucket>/
├── submissions/{job_id}/   # prep uploads
├── packages/{job_id}/      # the book package (prep output, convert input)
└── audio/{job_id}/         # the rendered audiobook (convert output)
```

The installer does **not** create these directories — object storage has no
directories; the prefixes are key prefixes the pipeline writes under. The
coordinator enforces that a job may only read/write inside its own job-scoped
prefixes (`coordinator/services/storage.py:81-82`,
`coordinator/services/jobs.py:76-79`). Provision one empty bucket; the
pipeline populates the three prefix trees itself as jobs run.

## Provisioning steps (installer)

1. Choose or create an S3-compatible bucket on an endpoint you control
   (AWS S3, MinIO, R2, B2 — see the provisioning runbook
   [`docs/how-to/s3-provisioning.md`](../docs/how-to/s3-provisioning.md)).
   Record its **endpoint URL**, **bucket name**, and **region**.
2. Create a least-privilege access key scoped to that bucket and the three
   prefix trees (policy in the runbook). Record the **access key** and
   **secret key**.
3. On the coordinator host, append to `/etc/audiobook/coordinator.env`
   (mode `0600`):

   ```
   S3_ENDPOINT=<endpoint URL>
   S3_BUCKET=<bucket name>
   S3_ACCESS_KEY=***
   S3_SECRET_KEY=***
   ```

4. If the region is not `us-east-1`, edit the installed
   `config/coordinator.yaml` `s3:` block to set it (it is a literal, not an
   env var — see the gap above).
5. Restart the coordinator so it picks up the new env. Supervisors and
   worker nodes are not touched — new jobs carry the new resource to
   workers automatically.
6. Verify before running a job — see the validation checklist in
   [`docs/how-to/s3-provisioning.md`](../docs/how-to/s3-provisioning.md).

## Reconfiguring storage later

Storage reconfiguration is an operation between the operator and the
coordinator only. Worker nodes are never touched.

1. Stop submitting new jobs and let in-flight jobs drain first. Presign
   and input-scope validation enforce the coordinator's currently
   configured bucket, so a job issued against the old bucket cannot
   finish against the new declaration.
2. Edit `/etc/audiobook/coordinator.env` on the coordinator host, including
   `S3_BUCKET` when the bucket changes. If the region changes, also edit the
   installed `config/coordinator.yaml` `s3:` block — it is a literal (see
   the gap above).
3. Restart the coordinator only. New queue messages and presigned URLs
   carry the new resource to workers automatically; supervisors keep
   running untouched.
4. Rerun the validation checklist in
   [`docs/how-to/s3-provisioning.md`](../docs/how-to/s3-provisioning.md).

## Shipping note

#177 requirement 8 asks that `setup.md` "exists in the coordinator's shipped
files". At this commit the coordinator install copies the compose project,
Dockerfile, `coordinator/`, `package_contract/`, and
`config/coordinator.yaml` — but no `setup.md`
(`cli/_flows/units.py:23-38`). Wiring this doc into the shipped coordinator
files is a code change and is out of scope for this docs-only PR; it is
recorded as a follow-up in the PR body.