"""Raster-adjudicated prep acceptance harness (#334).

Run inside the leased VM pair's `audiobook-worker-prep:local` container:

    python3 -m tests.acceptance.epub_truth \
      --package <dir> --pdf <path> --out <verdict.json>

Reads fidelity-report.json, cleanup-log.json, declared-inventory.json and
adjudication.json when present; renders flagged sites with two independent
Tesseract readings; writes a verdict per site and a book-level pass/fail from
the publication gate. `--plant-failure` injects a wrong reading to prove the
gate goes red.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from worker.prep import adjudication, quality_gate


def _parser():
    parser = argparse.ArgumentParser(description="Raster-adjudicated EPUB acceptance harness")
    parser.add_argument("--package", required=True, help="directory holding the job's package artifacts")
    parser.add_argument("--pdf", required=True, help="source PDF path")
    parser.add_argument("--out", required=True, help="verdict JSON path")
    parser.add_argument("--job-id", default="", help="job id recorded in the verdict file")
    parser.add_argument("--dpi", type=int, default=200)
    parser.add_argument("--language", default="", help="Tesseract language spec; defaults to the package inventory languages")
    parser.add_argument("--page-offset", type=int, default=0)
    parser.add_argument("--max-minor-typos", type=int, default=3)
    parser.add_argument("--plant-failure", action="store_true", help="inject a wrong reading")
    return parser


def _load_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _key(verdict):
    return (int(verdict.get("page", 0)), str(verdict.get("word", "")).lower())


def _merge_verdicts(fresh, stored):
    """Fresh readings win; stored verdicts cover sites the render could not read."""
    merged = {_key(v): v for v in stored or []}
    for verdict in fresh or []:
        key = _key(verdict)
        old = merged.get(key)
        if old is None or verdict.get("verdict") != "unknown" or old.get("verdict") == "unknown":
            merged[key] = verdict
    return list(merged.values())


def _kept_words(cleanup_records):
    words = set()
    for record in cleanup_records or []:
        if not isinstance(record, dict):
            continue
        for entry in record.get("kept") or []:
            if isinstance(entry, dict):
                words.update(str(entry.get("after") or "").lower().split())
    return words


def _plant_wrong_readings(verdicts, kept_words, count=4):
    """Replace up to `count` verdicts with an agreed-but-wrong reading."""
    candidates = sorted(
        verdicts,
        key=lambda v: (0 if str(v.get("word", "")).lower() in kept_words else 1, _key(v)),
    )
    planted = {_key(v) for v in candidates[:count]}
    out = []
    for verdict in verdicts:
        if _key(verdict) not in planted:
            out.append(verdict)
            continue
        replacement = dict(verdict)
        wrong = "PLANTED-WRONG-%s" % str(verdict.get("word", ""))
        replacement["readings"] = [wrong, wrong]
        replacement["verdict"] = "contradicted"
        replacement["reason"] = "planted wrong reading (--plant-failure)"
        out.append(replacement)
    return out


def main(argv=None) -> int:
    args = _parser().parse_args(argv)
    package = Path(args.package)
    steps = []

    def step(name, fn):
        try:
            value = fn()
        except Exception as exc:
            steps.append({"step": name, "exit": 1, "error": str(exc)})
            print("[step] %s: exit 1 (%s)" % (name, exc))
            return None
        steps.append({"step": name, "exit": 0})
        print("[step] %s: exit 0" % name)
        return value

    def optional(name):
        path = package / name
        if not path.exists():
            steps.append({"step": "load %s" % name, "exit": 0, "absent": True})
            print("[step] load %s: exit 0 (absent, optional)" % name)
            return None
        return step("load %s" % name, lambda: _load_json(path))

    fidelity = step("load fidelity-report.json", lambda: _load_json(package / "fidelity-report.json")) or {}
    cleanup_records = step("load cleanup-log.json", lambda: _load_json(package / "cleanup-log.json")) or []
    inventory = optional("declared-inventory.json")
    stored = optional("adjudication.json")
    epub_bytes = step("load book.epub", lambda: (package / "book.epub").read_bytes())
    pdf_bytes = step("load source PDF", lambda: Path(args.pdf).read_bytes())

    inventory_sites = list((inventory or {}).get("sites") or [])
    sites_expected = len(inventory_sites) or int(fidelity.get("declared_word_sites") or 0)
    # Include the kept repair targets as proposal sites, mirroring the
    # pipeline's author_intent_truth adjudication. Without them a fresh
    # reading cannot confirm a correct repair (e.g. Maggersfontein -> Magersfontein).
    sites = [dict(site) for site in inventory_sites]
    for record in cleanup_records:
        page = int((record or {}).get("page", 0))
        for entry in (record or {}).get("kept") or []:
            if not isinstance(entry, dict):
                continue
            after = str(entry.get("after") or "").strip()
            if not after:
                continue
            import re as _re
            for token in dict.fromkeys(_re.findall(r"[^\W_]+", after.lower())):
                sites.append({"page": page, "word": token, "proposal": after})

    language = args.language
    if not language:
        from worker.prep.ocr import normalize_tesseract_language
        parts = []
        for code in (inventory or {}).get("languages") or []:
            for part in normalize_tesseract_language(code).split("+"):
                if part and part not in parts:
                    parts.append(part)
        language = "+".join(parts) or "eng"

    def render():
        if pdf_bytes is None or not sites:
            return {"version": "0.1", "verdicts": [], "unreadable": 0}
        return adjudication.adjudicate(
            pdf_bytes,
            sites,
            dpi=args.dpi,
            language=language,
            page_offset=args.page_offset,
        )

    fresh = step("render flagged sites", render)
    verdicts = _merge_verdicts(
        (fresh or {}).get("verdicts") or [], (stored or {}).get("verdicts") or []
    )
    if args.plant_failure:
        verdicts = step(
            "plant wrong reading",
            lambda: _plant_wrong_readings(verdicts, _kept_words(cleanup_records)),
        ) or verdicts

    adjudication_doc = {
        "version": "0.1",
        "verdicts": verdicts,
        "unreadable": (fresh or {}).get("unreadable", (stored or {}).get("unreadable", 0)),
    }
    sites_read = len(verdicts)
    limits = {"max_minor_typos": args.max_minor_typos}
    gate = step(
        "evaluate quality gate",
        lambda: quality_gate.evaluate(
            epub_bytes or b"", inventory or {}, adjudication_doc, cleanup_records or [], limits
        ),
    ) or {"passed": False, "errors": ["gate did not run"], "garbage": [], "typos": 0}

    coverage_ok = sites_read >= sites_expected
    gate_passed = bool(gate.get("passed"))
    passed = gate_passed and coverage_ok
    summary = quality_gate.describe(gate)
    doc = {
        "version": "0.1",
        "job_id": args.job_id or package.name,
        "passed": passed,
        "gate_passed": gate_passed,
        "describe": summary,
        "steps": steps,
        "sites_expected": sites_expected,
        "sites_read": sites_read,
        "coverage_ok": coverage_ok,
        "verdicts": verdicts,
        "unreadable": adjudication_doc["unreadable"],
        "gate": gate,
        "plant_failure": bool(args.plant_failure),
    }
    step("write verdict file", lambda: Path(args.out).write_text(json.dumps(doc, indent=2) + "\n", encoding="utf-8"))

    print("sites-read: %d / sites-expected: %d" % (sites_read, sites_expected))
    print("[gate] exit %d: %s" % (0 if gate_passed else 1, summary))
    if not coverage_ok:
        print("coverage incomplete: %d of %d sites read" % (sites_read, sites_expected))
    print("book: %s" % ("PASS" if passed else "FAIL"))
    if args.plant_failure and passed:
        print("ERROR: planted failure did not turn the gate red")
        return 2
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
