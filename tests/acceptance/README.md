# Raster-adjudicated prep acceptance harness (#334)

Checks the shipped EPUB against the printed page, not a proxy such as a green
test suite. Renders declared sites from the source PDF with two independent
Tesseract readings, writes a verdict per site, and passes the package through
the publication gate.

## Baseline

Job `f0357547-da43-4d34-97e1-7c63caf40825` (150 declared word sites, 33 kept
repairs) is the known-good baseline. Its package directory holds `book.epub`,
`fidelity-report.json`, `cleanup-log.json` and, once issues #336/#335 land,
`declared-inventory.json` and `adjudication.json`. The gate must pass on that
package, and `--plant-failure` must turn it red.

## Exact container command

From the checked-out revision inside the leased worker VM, with the package
directory and source PDF staged under `acceptance-data/`:

```bash
docker build -t audiobook-worker-prep:local -f deploy/worker-prep.Dockerfile .
docker run --rm -v "$PWD:/opt/audiobook" -v "$PWD/acceptance-data:/acceptance" \
  -w /opt/audiobook -e PYTHONPATH=/opt/audiobook \
  audiobook-worker-prep:local \
  python3 -m tests.acceptance.epub_truth \
    --package /acceptance/f0357547-da43-4d34-97e1-7c63caf40825 \
    --pdf /acceptance/unfinished-victory.pdf \
    --job-id f0357547-da43-4d34-97e1-7c63caf40825 \
    --out /opt/audiobook/verdict.json
```

Prove the gate goes red on the same package:

```bash
docker run --rm -v "$PWD:/opt/audiobook" -v "$PWD/acceptance-data:/acceptance" \
  -w /opt/audiobook -e PYTHONPATH=/opt/audiobook \
  audiobook-worker-prep:local \
  python3 -m tests.acceptance.epub_truth \
    --package /acceptance/f0357547-da43-4d34-97e1-7c63caf40825 \
    --pdf /acceptance/unfinished-victory.pdf \
    --job-id f0357547-da43-4d34-97e1-7c63caf40825 \
    --out /opt/audiobook/planted-verdict.json \
    --plant-failure
```

The first command exits 0; the planted-failure command exits 1 (or 2 if the
gate stayed green, which is a harness failure). `--plant-failure` replaces up
to four verdicts with an agreed-but-wrong reading.

## Output

Each step prints its own exit status (`[step] <name>: exit N`). The last lines
report `sites-read: N / sites-expected: M`, the gate's exit status and
one-line summary, and `book: PASS|FAIL`.

`--out` is a JSON document with `version`, `job_id`, `passed`, `gate_passed`,
`steps`, `sites_expected`, `sites_read`, `coverage_ok`, `verdicts`,
`unreadable`, `gate`, `plant_failure` and `describe`. A site covered only by a
stored `adjudication.json` verdict counts as read; a fresh render that cannot
read a site leaves the stored verdict in place.
