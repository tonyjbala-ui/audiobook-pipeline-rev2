"""Worker loop for the prep worker. Claims jobs from Redis, processes them, reports to coordinator."""

from __future__ import annotations

import io
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from xml.etree import ElementTree as ET

import httpx
import redis

from package_contract import (
    RecipeManifestError,
    build_manifest,
    catalog_from_manifest,
    validate_package_files,
)
from worker.common.debug import JobDebugRecorder
from worker.common.errors import NonRetryableError, failure_details
from worker.common.llm_client import llm_settings_from_job, llm_settings_from_mapping
from worker.common.settings import flatten_worker_settings, job_output_prefix
from worker.common.storage import (
    _s3_key,
    download_bytes,
    presign_job_objects,
    put_presigned,
    upload_package_dir,
)
from worker.prep.cover import get_cover
from worker.prep.docx_parser import classify_docx_item, parse_docx
from worker.prep.epub_builder import build_epub
from worker.prep.epub_parser import classify_epub_item, parse_epub
from worker.prep.llm.analyzer import Analyzer, analyzer_from_settings
from worker.prep.metadata_enrich import enrich_metadata
from worker.prep.narrator_script import build_narrator_script, validate_script
from worker.prep.page_ledger import build_page_ledger, validate_page_ledger
from worker.prep.pdf_parser import classify_page, detect_chapters, parse_pdf
from worker.prep.pronunciation_lexicon import generate_pronunciation_lexicon
from worker.prep.textutils import has_spaced_letter_debris

logger = logging.getLogger("worker.prep")

UNKNOWN_TITLE = "Unknown Title"
UNKNOWN_AUTHOR = "Unknown Author"


def prep_checkpoint_dir(settings: dict, job_id: str) -> str:
    """Local OCR checkpoint directory for a prep job (#196/#315)."""
    output_prefix = settings.get("output_prefix") or ""
    if output_prefix.startswith("file://"):
        output_prefix = output_prefix[7:]
    checkpoint_root = output_prefix
    if checkpoint_root.startswith("s3://"):
        _, _, key = checkpoint_root[len("s3://"):].partition("/")
        storage_root = str(settings.get("storage_root") or "/var/lib/audiobook").rstrip("/")
        checkpoint_root = f"{storage_root}/{key}" if key else storage_root
    if not checkpoint_root:
        storage_root = str(settings.get("storage_root") or "/var/lib/audiobook").rstrip("/")
        checkpoint_root = f"{storage_root}/packages/{job_id}"
    return f"{checkpoint_root.rstrip('/')}/checkpoint"


def require_known_metadata(title: str, author: str) -> None:
    """Fail loudly rather than publish placeholder title/author metadata (#218)."""
    missing = []
    if not title or not title.strip() or title.strip() == UNKNOWN_TITLE:
        missing.append(UNKNOWN_TITLE)
    if not author or not author.strip() or author.strip() == UNKNOWN_AUTHOR:
        missing.append(UNKNOWN_AUTHOR)
    if missing:
        raise NonRetryableError(
            "Title/author extraction failed: " + ", ".join(missing)
            + "; refusing to ship placeholder metadata",
            error_code="missing_metadata",
        )


def compute_validation_flags(
    ledger_errors: list,
    script_errors: list,
    epub_errors: list,
    abbyy_used: bool,
    ocr_used: bool,
) -> dict:
    """Validation records derived from the checks actually run (#218)."""
    return {
        "page_parity": not ledger_errors,
        "epub_valid": not epub_errors,
        "script_valid": not script_errors,
        "abbyy_used": bool(abbyy_used),
        "ocr_used": bool(ocr_used),
        "validated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def validate_epub_bytes(data: bytes) -> list[str]:
    """Structural EPUB check on the exact bytes about to be published (#218)."""
    errors: list[str] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            names = zf.namelist()
            if not names or names[0] != "mimetype":
                errors.append("EPUB mimetype is not the first entry")
            elif zf.read("mimetype") != b"application/epub+zip":
                errors.append("EPUB mimetype is not application/epub+zip")
            if "META-INF/container.xml" not in names:
                errors.append("EPUB has no META-INF/container.xml")
            opf_names = [n for n in names if n.endswith(".opf")]
            if not opf_names:
                errors.append("EPUB has no OPF package document")
            for name in names:
                if name.endswith((".xml", ".opf", ".xhtml", ".ncx")):
                    try:
                        ET.fromstring(zf.read(name))
                    except ET.ParseError as exc:
                        errors.append(f"EPUB {name} is not valid XML: {exc}")
            if opf_names:
                root = ET.fromstring(zf.read(opf_names[0]))
                dc = "{http://purl.org/dc/elements/1.1/}"
                for tag, placeholder in (("title", UNKNOWN_TITLE), ("creator", UNKNOWN_AUTHOR)):
                    element = root.find(f".//{dc}{tag}")
                    value = (element.text or "").strip() if element is not None else ""
                    if not value or value == placeholder:
                        errors.append(f"EPUB metadata has no real {tag}")
                ident_el = root.find(f".//{dc}identifier")
                identifier = (ident_el.text or "").strip() if ident_el is not None else ""
                if not identifier.startswith("urn:uuid:"):
                    errors.append("EPUB dc:identifier is not a urn:uuid identifier")
                else:
                    try:
                        uuid.UUID(identifier[len("urn:uuid:"):])
                    except ValueError:
                        errors.append(f"EPUB dc:identifier is not a valid UUID: {identifier!r}")
                for page_name in (n for n in names if n.endswith((".xhtml", ".html", ".htm"))):
                    page_root = ET.fromstring(zf.read(page_name))
                    if has_spaced_letter_debris(" ".join(page_root.itertext())):
                        errors.append(f"EPUB {page_name} contains spaced-letter OCR debris")
                for ncx_name in (n for n in names if n.endswith(".ncx")):
                    ncx = ET.fromstring(zf.read(ncx_name))
                    for meta in ncx.iter():
                        if (meta.tag.endswith("meta") and meta.get("name") == "dtb:uid"
                                and (meta.get("content") or "").strip() != identifier):
                            errors.append(
                                f"EPUB {ncx_name} dtb:uid does not match dc:identifier"
                            )
    except Exception as exc:
        errors.append(f"EPUB is not a readable zip: {exc}")
    return errors


_ROMAN_LOWER = r"(?=[ivxlc])c{0,3}(?:xc|xl|l?x{0,3})(?:ix|iv|v?i{0,3})"
_RESIDUAL_FOOTER_RE = re.compile(
    # '^ viii', or a mangled footer numeral followed by a capital scanner
    # letter and a spaced '?' ('viii J ?', joined as 'previii J ?').
    # Case-sensitive: book footers are lower-case roman numerals.
    # A numeral glued to a preceding word ('previii J?') must be 2+ letters,
    # so word endings ('will I ?', 'tell A ?') are not mistaken for footers.
    r"(?:(?<![A-Za-z0-9])\^\s*(?:" + _ROMAN_LOWER + r")\b"
    r"|(?<![A-Za-z])(?=[ivxlc]{2})(?:" + _ROMAN_LOWER + r")\s+[A-Z]\s*\?"
    r"|(?<=[a-z])(?=[ivxlc]{2})(?:" + _ROMAN_LOWER + r")\s+[A-Z]\s*\?)"
)


def residual_footer_debris(pages: list[dict]) -> list[str]:
    """Shipped page text that still carries a mangled roman footer (#226)."""
    found = []
    for page in pages:
        for m in _RESIDUAL_FOOTER_RE.finditer(page.get("text") or ""):
            found.append(f"page {page['page']} still contains footer debris {m.group(0)!r}")
    return found


def author_intent_truth(
    pdf_bytes: bytes,
    is_pdf: bool,
    pages: list[dict],
    raw_pages: list[dict],
    declared_sites: list[dict],
    cleanup_records: list[dict],
    language: str,
    metadata: dict,
    excluded_pages: set[int] | None = None,
) -> tuple[dict, dict, list[dict], list[dict], list[str]]:
    """Declared inventory, raster adjudication and reverted repairs (#334-#340).

    Detection runs over the distinct declared vocabulary, so a secondary
    language is found without scanning the book twice (#338). Adjudication
    takes two independent raster readings of every declared site and kept
    repair, then reverts the repairs the print contradicts (#335). Callers run
    this before the ledger, narrator script and EPUB so every artifact sees
    the same adjudicated text.
    """
    from worker.prep import dicts
    from worker.prep.adjudication import adjudicate, apply_verdicts
    from worker.prep.inventory import declared_inventory, inventory_sites
    from worker.prep.ocr import normalize_tesseract_language

    excluded = set(excluded_pages or ())
    inventory_pages = [p for p in pages if int(p.get("page", 0)) not in excluded]
    cleanup_records = [
        r for r in cleanup_records if int(r.get("page", 0)) not in excluded
    ]
    vocabulary = sorted({str(s.get("word") or "").lower() for s in declared_sites} - {""})
    languages = dicts.detect_languages(vocabulary, default=language, metadata=metadata)
    word_conf = {p["page"]: p.get("word_conf") or [] for p in raw_pages}
    inventory = declared_inventory(inventory_pages, languages, word_conf=word_conf)

    proposals = []
    for record in cleanup_records:
        for entry in record.get("kept") or []:
            if isinstance(entry, dict) and entry.get("after"):
                proposals.append({
                    "page": int(record.get("page", 0)),
                    "before": str(entry.get("before") or ""),
                    "after": str(entry.get("after") or ""),
                    "class": entry.get("class"),
                })

    sites = list(inventory_sites(inventory))
    for proposal in proposals:
        for token in dict.fromkeys(re.findall(r"[^\W_]+", proposal["after"].lower())):
            sites.append({
                "page": proposal["page"],
                "word": token,
                "proposal": proposal["after"],
            })

    spec_parts = []
    for code in languages:
        normalized = normalize_tesseract_language(code)
        spec_parts.extend("eng" if part.startswith("eng") else part for part in normalized.split("+"))
    ocr_language = "+".join(dict.fromkeys(spec_parts)) or "eng"

    if is_pdf and pdf_bytes:
        adjudication = adjudicate(pdf_bytes, sites, dpi=200, language=ocr_language)
    else:
        # Born-digital source: there is no page raster to adjudicate against.
        # Declare that explicitly instead of letting the gate infer it from an
        # empty verdict list (#357).
        adjudication = {
            "version": "0.1",
            "verdicts": [],
            "unreadable": 0,
            "applicable": False,
        }

    out_pages, reverted = apply_verdicts(pages, adjudication["verdicts"], proposals)
    if reverted:
        by_page = {int(r.get("page", 0)): r for r in cleanup_records}
        for proposal in reverted:
            record = by_page.get(proposal["page"])
            if record is None:
                record = {
                    "page": proposal["page"],
                    "kept": [],
                    "reverted": [],
                    "verify": True,
                }
                cleanup_records.append(record)
                by_page[proposal["page"]] = record
            kept = record.get("kept") or []
            for i, entry in enumerate(kept):
                if (
                    isinstance(entry, dict)
                    and str(entry.get("before") or "") == str(proposal.get("before") or "")
                    and str(entry.get("after") or "") == str(proposal.get("after") or "")
                ):
                    kept.pop(i)
                    break
            # The undo is logged in the orientation the quality gate checks:
            # before is the shipped repair, after is the original word.
            record.setdefault("reverted", []).append({
                "class": "adjudication_reverted",
                "before": proposal["after"],
                "after": proposal["before"],
            })
        logger.info("Raster adjudication reverted %d wrong-content repair(s)", len(reverted))
    # The inventory is the shipped text's declared-word list; drop sites whose
    # repair was reverted back to the author's/OCR original.
    final_words = {}
    for page in out_pages:
        pno = int(page.get("page", 0))
        if pno in excluded:
            continue
        final_words[pno] = {token for token, _ in dicts.site_tokens(str(page.get("text") or ""))}
    inventory["sites"] = [
        site for site in inventory.get("sites") or []
        if str(site.get("word", "")).lower() in final_words.get(int(site.get("page", 0)), set())
    ]
    return inventory, adjudication, out_pages, cleanup_records, languages


def page_source_label(page: dict) -> str:
    """The page's text origin: Tesseract OCR, embedded scan OCR, or born-digital."""
    if page.get("ocr_quality"):
        return "ocr"
    if page.get("embedded_ocr"):
        return "embedded-ocr"
    return "text-layer"


def page_decision_records(pages: list[dict]) -> list[dict]:
    """Per-page audit of the cleanup decisions that actually happened (#226).

    Neutral about the unrepaired-fragment policy: this records work done, not
    what should happen to a fragment that a future rule might reject. Existing
    LLM verify-and-revert records (kept/reverted/failure_reason) are merged in
    instead of being replaced by an empty decision record (#328).
    """
    records = []
    for page in pages:
        decisions = []
        for action, where, detail in (page.get("norm_notes") or []):
            decisions.append({"action": action, "where": where, "detail": detail})
        for action, where, detail in (page.get("heading_notes") or []):
            decisions.append({"action": action, "where": where, "detail": detail})
        for action, where, detail in (page.get("cross_page_notes") or []):
            decisions.append({"action": action, "where": where, "detail": detail})
        audit = page.get("word_site_audit")
        if audit:
            repair_note = ""
            after = audit.get("declared_after_repair")
            if after is not None and after != audit["declared"]:
                repair_note = f" (reduced to {after} after repair)"
            decisions.append({
                "action": "word-site-check",
                "where": f"pdf p.{page['page']}",
                "detail": (
                    f"dictionary word-site check ran on the shipped {audit['source']} text: "
                    f"{audit['declared']} non-dictionary word site(s) declared{repair_note}"
                ),
                "declared_words": audit["words"],
            })
            decisions.append({
                "action": "llm-repair-called" if audit["llm_repair"].startswith("called") else "llm-repair-skipped",
                "where": f"pdf p.{page['page']}",
                "detail": audit["llm_repair"],
            })
        if not decisions:
            decisions.append({
                "action": "normalized",
                "where": f"pdf p.{page['page']}",
                "detail": "no layout defects detected on the shipped text",
            })
        if decisions:
            cleanup = page.get("cleanup") or {}
            record = {
                "page": page["page"],
                "source": page_source_label(page),
                "decisions": decisions,
                "kept": list(cleanup.get("kept", [])),
                "reverted": list(cleanup.get("reverted", [])),
                "verify": cleanup.get("verify", True),
            }
            if cleanup.get("structural_revert"):
                record["structural_revert"] = True
            if cleanup.get("failure_reason"):
                record["failure_reason"] = cleanup["failure_reason"]
            records.append(record)
    return records


class JobCancelled(Exception):
    """Raised when a job is cancelled while being processed."""
    def __init__(self, job_id: str):
        self.job_id = job_id
        super().__init__(f"Job {job_id} was cancelled")


class PrepWorker:
    foreign_pin_backoff = 0.5
    _foreign_pin_logged_job_id: str | None = None

    def __init__(
        self,
        settings: dict,
        http: httpx.Client | None = None,
        redis_client: redis.Redis | None = None,
        analyzer: Analyzer | None = None,
    ):
        self.settings = settings
        self.http = http or httpx.Client(timeout=30)
        self.redis = redis_client or redis.Redis(
            host=settings["redis_host"],
            port=settings["redis_port"],
            password=settings.get("redis_password") or None,
            db=settings.get("redis_db", 0),
        )
        self.worker_id = str(uuid.uuid4())
        self.node_id = settings["node_id"]
        self.coordinator_url = settings["coordinator_url"].rstrip("/")
        self.api_key = settings["api_key"]
        # The LLM analyzer gets its OWN httpx client so analysis and OCR-cleanup
        # calls honor the configured LLM timeout (settings.llm.timeout_seconds,
        # default 120s), not the 30s coordinator-API timeout self.http carries.
        # Sharing self.http here cut Fable off at exactly 30s mid-generation
        # (#126 D8 UAT smoke); LLMClient builds a client honoring the setting
        # when no client is passed.
        self._analyzer_override = analyzer
        self.analyzer = analyzer if analyzer is not None else analyzer_from_settings(settings)
        self._default_analyzer = self.analyzer
        self._heartbeat_thread: threading.Thread | None = None
        self._heartbeat_stop = threading.Event()
        self._heartbeat_interval = int(settings.get("heartbeat_interval_seconds", 30))
        self._raw_queue_payloads: dict[str, str] = {}
        self._foreign_pin_logged_job_id: str | None = None
        # #125 P5: the coordinator-issued claim token for the job currently
        # being processed; /start and /progress carry it.
        self._active_claim_token: str | None = None
        # #180: per-attempt stage timings (integer milliseconds) reported to
        # the coordinator and included in completion/failure logs.
        self._active_attempt: int | None = None
        self._attempt_timings: dict[str, int] = {}
        self._stage_started: dict[str, float] = {}
        self._last_reported_stage: str | None = None
        self._debug_recorder: JobDebugRecorder | None = None

    def _configure_analyzer(self, job: dict) -> None:
        """Build this job's analyzer from the coordinator-supplied LLM config (#327).

        A constructor-injected analyzer or one a caller assigned after init is
        preserved as a test seam; the worker-owned analyzer is rebuilt per job.
        """
        if not hasattr(self, "_default_analyzer"):
            self._default_analyzer = self.analyzer
        if self.analyzer is not self._default_analyzer:
            return
        if self._analyzer_override is not None:
            return
        llm = llm_settings_from_job(job, self.settings)
        self.analyzer = analyzer_from_settings(self.settings, llm=llm)
        self._default_analyzer = self.analyzer

    def _frontmatter_llm_fallback(self, llm_client):
        """Ask-callback for the pre-TOC frontmatter fallback (#316), or
        None when no LLM is configured — the fallback then fails open to
        the guarded skip. Errors and timeouts surface as exceptions the
        fallback catches (fail-open), never as job failures."""
        if llm_client is None:
            return None

        def ask(system: str, user: str):
            return llm_client.chat_json(system=system, user=user)

        return ask

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _begin_stage(self, stage: str) -> None:
        self._stage_started[stage] = time.monotonic()

    def _end_stage(self, stage: str) -> int | None:
        started = self._stage_started.pop(stage, None)
        if started is None:
            return None
        elapsed_ms = max(0, int(round((time.monotonic() - started) * 1000)))
        self._attempt_timings[stage] = elapsed_ms
        return elapsed_ms

    def _finish_open_stages(self) -> None:
        for stage in list(self._stage_started):
            self._end_stage(stage)

    def _worker_identity_fields(self) -> str:
        return (
            f"node_id={self.node_id} worker_id={self.worker_id} "
            f"worker_type=prep attempt={self._active_attempt}"
        )

    def _fetch_recipe_catalog(self):
        """Fetch the coordinator-served voice manifest (#273/#303).

        The coordinator is the source of truth for which recipes/voices are
        possible right now. Unreachable, malformed, or empty manifests fail
        closed with a named error rather than falling back to a local catalog
        or invented ids.
        """
        url = f"{self.coordinator_url}/recipes"
        try:
            response = self.http.get(url, headers=self._headers())
        except httpx.HTTPError as exc:
            raise RecipeManifestError(
                f"voice manifest unreachable at {url}: {exc}"
            ) from exc
        if response.status_code != 200:
            raise RecipeManifestError(
                f"voice manifest fetch at {url} returned HTTP {response.status_code}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise RecipeManifestError(
                f"voice manifest from {url} is not JSON: {exc}"
            ) from exc
        try:
            catalog = catalog_from_manifest(payload)
        except RecipeManifestError as exc:
            raise RecipeManifestError(
                f"voice manifest from {url} is malformed: {exc}"
            ) from exc
        if not catalog:
            raise RecipeManifestError(
                f"voice manifest at {url} is empty: the coordinator serves no "
                "enabled recipes"
            )
        return catalog

    def _ensure_recipe_catalog(self) -> None:
        """Arm the analyzer with the current coordinator-served manifest."""
        if not hasattr(self.analyzer, "recipe_catalog"):
            return
        if getattr(self.analyzer, "recipe_catalog", None) is not None:
            return
        if getattr(self.analyzer, "recipe_dir", None) is not None:
            return
        self.analyzer.recipe_catalog = self._fetch_recipe_catalog()

    def _presign(self, job: dict, objects: list[dict]) -> dict[str, str]:
        """Runtime-only per-object URLs from the claim-bound coordinator endpoint."""
        return presign_job_objects(
            self.coordinator_url,
            self.api_key,
            str(job["job_id"]),
            objects,
            job.get("_claim_token") or self._active_claim_token,
            self.http,
        )

    def _s3_get_map(self, job: dict, uris: list[str]) -> dict[str, str]:
        urls = self._presign(job, [{"key": _s3_key(uri), "method": "get"} for uri in uris])
        return {uri: urls[_s3_key(uri)] for uri in uris}

    def _upload_package_s3(
        self, job: dict, output_prefix: str, files: dict[str, bytes | str]
    ) -> str:
        """Upload the prep bundle with presigned PUTs; report its s3:// prefix."""
        bucket, _, prefix = output_prefix[len("s3://"):].partition("/")
        prefix = prefix.rstrip("/")
        uris = {f"s3://{bucket}/{prefix}/{name}": data for name, data in files.items()}
        urls = self._presign(job, [{"key": _s3_key(uri), "method": "put"} for uri in uris])
        for uri, data in uris.items():
            content = data.encode() if isinstance(data, str) else data
            put_presigned(urls[_s3_key(uri)], content, self.http)
        return f"s3://{bucket}/{prefix}/"

    def _start_job_heartbeat(self, job_id: str) -> None:
        """Start a background thread that updates the worker heartbeat in
        Redis and renews the coordinator claim lease (#125 item 6)."""
        self._heartbeat_stop.clear()

        def _beat():
            while not self._heartbeat_stop.is_set():
                try:
                    self.redis.set(
                        f"worker:heartbeat:{self.worker_id}",
                        json.dumps({"job_id": job_id, "ts": time.time()}),
                        ex=self._heartbeat_interval * 4,
                    )
                except Exception as e:
                    logger.warning("Heartbeat update failed: %s", e)
                #125 item 6: also renew the coordinator claim lease while
                # the job runs — heartbeat_worker extends the unexpired
                # job_claims lease, so a job outlasting claim_lease_seconds
                # is not reclaimed and /complete is not stale_claim.
                try:
                    self.heartbeat(job_id)
                except Exception as e:
                    logger.warning("Coordinator heartbeat failed: %s", e)
                self._heartbeat_stop.wait(self._heartbeat_interval)

        self._heartbeat_thread = threading.Thread(target=_beat, daemon=True)
        self._heartbeat_thread.start()

    def _stop_job_heartbeat(self) -> None:
        """Stop the background heartbeat thread."""
        self._heartbeat_stop.set()
        if self._heartbeat_thread:
            self._heartbeat_thread.join(timeout=5)
            self._heartbeat_thread = None
        self.redis.delete(f"worker:heartbeat:{self.worker_id}")

    def check_cancelled(self, job_id: str) -> None:
        """Check if a job has been cancelled. Raises JobCancelled if so."""
        if self.redis.exists(f"job:cancel:{job_id}"):
            self.redis.delete(f"job:cancel:{job_id}")
            raise JobCancelled(job_id)

    def _ocr_progress(self, job_id: str, page: int, total: int) -> None:
        """OCR progress callback: report every 10 pages, check cancel every 5."""
        if page % 5 == 0:
            self.check_cancelled(job_id)
        if page % 10 == 0:
            self.report_progress(
                job_id,
                {
                    "stage": "ocr",
                    "current_page": page,
                    "total_pages": total,
                    "percent": 5 + int((page / total) * 40),
                },
            )

    def register(self) -> None:
        response = self.http.post(
            f"{self.coordinator_url}/workers/register",
            headers=self._headers(),
            json={
                "worker_id": self.worker_id,
                "node_id": self.node_id,
                "type": "prep",
                "queues": ["prep"],
                "capabilities": {
                    "llm_slots": llm_settings_from_mapping(self.settings).slots,
                },
            },
        )
        response.raise_for_status()

    def heartbeat(self, current_job: str | None = None) -> None:
        response = self.http.post(
            f"{self.coordinator_url}/workers/{self.worker_id}/heartbeat",
            headers=self._headers(),
            json={"status": "idle", "current_job": current_job},
        )
        response.raise_for_status()

    def mark_in_progress(self, job_id: str) -> None:
        logger.info(
            "Job %s stage transition: stage=prep %s",
            job_id,
            self._worker_identity_fields(),
        )
        response = self.http.post(
            f"{self.coordinator_url}/jobs/{job_id}/start",
            headers=self._headers(),
            json={
                "worker_id": self.worker_id,
                "stage": "prep",
                "claim_token": self._active_claim_token,
            },
        )
        response.raise_for_status()

    def report_progress(self, job_id: str, progress: dict) -> None:
        stage = progress.get("stage")
        if stage and stage != self._last_reported_stage:
            logger.info(
                "Job %s stage transition: stage=%s %s",
                job_id,
                stage,
                self._worker_identity_fields(),
            )
            self._last_reported_stage = stage
        try:
            response = self.http.post(
                f"{self.coordinator_url}/jobs/{job_id}/progress",
                headers=self._headers(),
                # #125 P5: carry the coordinator-issued claim token.
                # #180: include any stage timings recorded so far.
                json={
                    **progress,
                    **self._attempt_timings,
                    "claim_token": self._active_claim_token,
                },
            )
            response.raise_for_status()
        except Exception as e:
            logger.warning("Failed to report progress for %s: %s", job_id, e)

    def claim_job(self, timeout: int = 30) -> dict | None:
        result = self.redis.blmove(
            "prep:pending", "prep:processing",
            timeout=timeout,
            src="RIGHT", dest="LEFT"
        )
        if result is None:
            return None
        job = json.loads(result)
        job_id = job.get("job_id")
        # #107: a pinned job rides the normal queue.
        # If it targets another worker, put the exact popped message back and let that worker take
        # it; the coordinator still enforces the pin on the claim call.
        target = job.get("target_worker")
        if target and str(target) != str(self.worker_id):
            if str(job_id) != self._foreign_pin_logged_job_id:
                logger.info("Skipping job %s pinned to worker %s", job_id, target)
                self._foreign_pin_logged_job_id = str(job_id)
            else:
                logger.debug("Still skipping job %s pinned to worker %s", job_id, target)
            self.redis.lpush("prep:pending", result)
            self.redis.lrem("prep:processing", 1, result)
            time.sleep(self.foreign_pin_backoff)
            return None
        self._raw_queue_payloads[str(job_id)] = result
        # #125 P5 (COS ruling 2026-12-05): claim with the coordinator. It
        # issues the token and returns the authoritative job row (#125 item
        # 5 — no broad node read needed). The Redis job:claims hset stays:
        # the reaper's liveness contract reads it.
        response = self.http.post(
            f"{self.coordinator_url}/jobs/{job_id}/claim",
            headers=self._headers(),
            json={"worker_id": self.worker_id},
        )
        if response.status_code == 409:
            # Refused (terminal job, lease held elsewhere, ...): ack the
            # popped copy so the run loop does not spin on it.
            logger.warning("Claim refused for job %s: %s", job_id, response.text)
            self.ack_job(job)
            return None
        response.raise_for_status()
        claimed = response.json()
        job.update(claimed.get("job") or {})
        claim_token = claimed["claim_token"]
        job["_claim_token"] = claim_token
        job["_attempt"] = claimed.get("attempt")
        self.redis.hset("job:claims", job_id, f"{time.time()}:{claim_token}")
        logger.info(
            "Job %s claimed: attempt=%s node_id=%s worker_id=%s worker_type=prep",
            job_id,
            claimed.get("attempt"),
            self.node_id,
            self.worker_id,
        )
        return job

    def ack_job(self, job: dict) -> None:
        """Remove job from processing queue after successful completion."""
        job_id = job.get("job_id")
        raw = self._raw_queue_payloads.pop(str(job_id))
        self.redis.lrem("prep:processing", 1, raw)
        self.redis.hdel("job:claims", job_id)

    def nack_job(self, job: dict, error: str) -> None:
        """Remove job from processing queue after failure."""
        job_id = job.get("job_id")
        raw = self._raw_queue_payloads.pop(str(job_id))
        self.redis.lrem("prep:processing", 1, raw)
        self.redis.hdel("job:claims", job_id)

    def process_job(self, job: dict) -> dict:
        job_id = job["job_id"]
        input_format = job.get("input_format")
        input_url = job["input_url"]

        # #180: reset per-attempt timing state for this job.
        self._active_attempt = job.get("_attempt")
        self._attempt_timings = {}
        self._stage_started = {}
        self._last_reported_stage = None
        logger.info(
            "Processing job %s (%s) %s",
            job_id,
            input_format,
            self._worker_identity_fields(),
        )
        self._start_job_heartbeat(job_id)
        # #125 P5: /start and /progress carry the coordinator-issued claim
        # token obtained in claim_job.
        self._active_claim_token = job.get("_claim_token")
        self._configure_analyzer(job)
        recorder = JobDebugRecorder(
            job,
            self.settings,
            "prep",
            presign=self._presign,
            put=lambda url, data: put_presigned(url, data, self.http),
        )
        self._debug_recorder = recorder
        recorder.start()
        recorder.record_event("job_started")
        try:
            try:
                result = self._process_job_inner(job, job_id, input_format, input_url)
            except JobCancelled as exc:
                recorder.add_tree(prep_checkpoint_dir(self.settings, job_id), "checkpoint")
                recorder.finalize("cancelled", str(exc))
                raise
            except Exception as exc:
                recorder.add_tree(prep_checkpoint_dir(self.settings, job_id), "checkpoint")
                recorder.finalize("failed", str(exc))
                raise
            recorder.finalize("completed")
            return result
        finally:
            self._finish_open_stages()
            self._stop_job_heartbeat()
            self._active_claim_token = None
            self._debug_recorder = None

    def _process_job_inner(
        self, job: dict, job_id: str, input_format: str | None, input_url: str
    ) -> dict:
        fmt = (input_format or "").strip().lower()
        if fmt not in ("pdf", "epub", "docx"):
            raise NonRetryableError(
                f"Unsupported input_format: {input_format!r} (expected 'pdf', 'epub', or 'docx')",
                error_code="unsupported_input_format",
            )
        self.check_cancelled(job_id)
        self.mark_in_progress(job_id)
        self.report_progress(job_id, {"stage": "downloading", "percent": 0})

        logger.info("Downloading input: %s", input_url)
        presigned = self._s3_get_map(job, [input_url]) if input_url.startswith("s3://") else None
        data = download_bytes(input_url, http_client=self.http, presigned=presigned)
        logger.info("Downloaded %d bytes", len(data))
        if self._debug_recorder is not None:
            self._debug_recorder.add_bytes(f"working/source.{fmt}", data)
        self.check_cancelled(job_id)
        self.report_progress(job_id, {"stage": "parsing", "percent": 5})
        # #180: parse stage = source parsing + classification/normalization.
        self._begin_stage("parse_ms")

        cleanup_records: list[dict] = []
        declared_sites: list[dict] = []
        ocr_quality_pages: list[dict] = []
        fragment_repair_records: list[dict] = []
        joined_repair_records: list[dict] = []
        engine_flagged_sites: list[dict] = []
        abbyy_summaries: list[dict] = []
        checkpoint_dir: str | None = None
        # #316: diagnostics of the pre-TOC frontmatter fallback (PDF only;
        # born-digital sources keep their reliable deterministic text).
        fm_fallback: dict = {}
        # Package-contract declaration flags (#126): what the prep actually did.
        # Both stay False for born-digital sources — that is the honest record,
        # not a gap.
        abbyy_used = False
        ocr_used = False
        if fmt == "pdf":
            logger.info("Parsing PDF...")
            # Get LLM client for OCR cleanup if available
            llm_client = None
            if hasattr(self.analyzer, "client"):
                llm_client = self.analyzer.client
            # Get OCR settings from config
            from worker.prep.ocr_cleanup import OcrQualitySettings, default_ocr_language

            ocr_settings = OcrQualitySettings.from_config(self.settings)
            # Checkpoint dir for resumable OCR (#196): resume state lives
            # beside the package under the job's own prefix — never inside
            # the package payload — and is removed once the package is
            # published. An s3:// output prefix is not a filesystem path, so
            # the checkpoints stay in the job's local prefix dir on this node.
            output_prefix = self.settings.get("output_prefix") or ""
            if output_prefix.startswith("file://"):
                output_prefix = output_prefix[7:]
            checkpoint_dir = prep_checkpoint_dir(self.settings, job_id)
            # Page range (optional, 1-based inclusive). A malformed range
            # is a deterministic job error (#317): retrying cannot fix it.
            page_range = job.get("page_range") or job.get("metadata", {}).get("page_range")
            start_page = end_page = None
            if page_range:
                bounds = list(page_range) if isinstance(page_range, (list, tuple)) else []
                if (
                    len(bounds) != 2
                    or not all(isinstance(p, int) and not isinstance(p, bool) for p in bounds)
                    or bounds[0] < 1
                    or bounds[1] < bounds[0]
                ):
                    raise NonRetryableError(
                        f"Invalid page_range: {page_range!r} (expected [start, end] with 1 <= start <= end)",
                        error_code="invalid_page_range",
                    )
                start_page, end_page = bounds
            from worker.prep.ocr import normalize_tesseract_language

            declared_ocr_languages = (job.get("metadata") or {}).get("languages")
            if isinstance(declared_ocr_languages, str):
                declared_ocr_languages = [p for p in declared_ocr_languages.split(",") if p.strip()]
            ocr_language = None
            if isinstance(declared_ocr_languages, (list, tuple)) and declared_ocr_languages:
                ocr_language = "+".join(
                    dict.fromkeys(
                        normalize_tesseract_language(item)
                        for item in declared_ocr_languages
                        if str(item).strip()
                    )
                )
            doc = parse_pdf(
                data,
                ocr_dpi=int((self.settings.get("ocr") or {}).get("dpi") or 300),
                progress_callback=lambda page, total: self._ocr_progress(job_id, page, total),
                llm_client=llm_client,
                language=job.get("metadata", {}).get("language") or default_ocr_language(self.settings),
                ocr_settings=ocr_settings,
                checkpoint_dir=checkpoint_dir,
                start_page=start_page,
                end_page=end_page,
                ocr_language=ocr_language,
            )
            logger.info("Parsed %d pages", doc["total_pages"])
            ocr_used = (doc.get("ocr_count") or 0) > 0
            self.check_cancelled(job_id)
            # Cleanup verify records flow into the package logs (#65).
            cleanup_records = [p["cleanup"] for p in doc["pages"] if p.get("cleanup")]

            # ABBYY XML ingestion (#81 phase 1): the archive derivative is the
            # upstream source of the hidden text layer and carries the
            # recognizing engine's per-word confidence and flags. It
            # annotates the declaration — a deterministic signal, never a
            # repair source.
            abbyy_pages = None
            archive_identifier = (job.get("metadata") or {}).get("archive_identifier")
            if archive_identifier:
                try:
                    import hashlib

                    from worker.prep import abbyy_xml

                    # The package dir: settings may or may not carry an
                    # explicit output_prefix on this node — the fallback
                    # mirrors the package writer's own derivation so the
                    # XML cache always lands beside the artifacts.
                    ingest_dir = (
                        output_prefix.rstrip("/")
                        if output_prefix
                        else f"{str(self.settings.get('storage_root') or '/var/lib/audiobook').rstrip('/')}/packages/{job_id}"
                    )
                    xml_path = f"{ingest_dir}/abbyy.xml"
                    abbyy_xml.fetch_abbyy_xml(
                        archive_identifier,
                        xml_path,
                        http=self.http,
                        pdf_sha1=hashlib.sha1(data).hexdigest(),
                    )
                    abbyy_pages = abbyy_xml.parse_abbyy_words(xml_path)
                    logger.info(
                        "ABBYY XML ingested: item %s, %d pages",
                        archive_identifier,
                        len(abbyy_pages),
                    )
                except Exception as e:
                    # Containment (#79 lesson): ingestion failure must never
                    # fail the job — the run proceeds unannotated.
                    logger.warning("ABBYY XML ingestion skipped: %s", e)
            # #126: the package declares that ABBYY annotations were used only
            # when the fetch+parse actually yielded page data.
            abbyy_used = abbyy_pages is not None
            # Extract metadata early (needed for normalization header detection)
            metadata = doc["metadata"]
            # Metadata extraction from the scanned title page (#85): embedded
            # metadata carries title/author only when the source file has
            # it; scanned ABBYY books ship None. Recover them from the raw
            # page text and ABBYY bounding-box typography.
            from worker.prep.metadata_extract import extract_title_author

            extracted = extract_title_author(doc["pages"], abbyy_pages)
            if extracted["title"] and not (metadata.get("title") or "").strip():
                metadata["title"] = extracted["title"]
            if extracted["author"] and not (metadata.get("author") or "").strip():
                metadata["author"] = extracted["author"]
            title_hint = metadata.get("title") or job.get("metadata", {}).get("title") or ""
            author_hint = metadata.get("author") or job.get("metadata", {}).get("author") or ""
            # Classify and detect structure on the RAW page text: the
            # detectors read line structure (a standalone 'INTRODUCTION'
            # heading, stacked title-page words, contents entry lines).
            # normalize_pages joins lines into paragraphs, which would
            # destroy those signals before detection ever runs.
            self.report_progress(job_id, {"stage": "classifying", "percent": 42})
            for page in doc["pages"]:
                action, reason = classify_page(page)
                page["action"] = action
                page["reason"] = reason
            raw_pages = doc["pages"]
            # Detect the heading blocks on RAW line structure, then remove
            # them before normalization so no part of a multi-line heading
            # survives into the EPUB body or script (#218 reopened).
            from worker.prep.frontmatter import classify_frontmatter, classify_frontmatter_fallback
            from worker.prep.cleanup import strip_heading_lines

            fm_sections = classify_frontmatter(raw_pages)
            chapters = detect_chapters(
                raw_pages,
                fm_sections,
                outline=doc.get("outline"),
                llm_client=llm_client,
            )
            raw_pages, heading_notes = strip_heading_lines(raw_pages, chapters)
            if heading_notes:
                logger.info("Chapter heading blocks removed from source: %d", len(heading_notes))

            # #316: pages the deterministic frontmatter rules missed, before
            # normalization so an LLM clean reading flows through the same
            # text pipeline. One optional LLM attempt (fail-open) on short
            # pre-TOC leaves, then a guarded skip — no orphaned kept page
            # reaches LLM analysis and EPUB generation.
            fm_fallback = classify_frontmatter_fallback(
                raw_pages,
                fm_sections,
                chapters,
                llm_fallback=self._frontmatter_llm_fallback(llm_client),
                year=metadata.get("year") or job.get("metadata", {}).get("year"),
            )
            if fm_fallback["skipped_unclassified"]:
                logger.warning(
                    "Job %s frontmatter fallback: skipped unclassified pre-TOC page(s) %s "
                    "(deterministic rules and LLM fallback both missed; package proceeds)",
                    job_id,
                    fm_fallback["skipped_unclassified"],
                )
            if fm_fallback["llm_reclassified"]:
                logger.info(
                    "Job %s frontmatter fallback: LLM classified pre-TOC page(s) %s",
                    job_id,
                    fm_fallback["llm_reclassified"],
                )

            self.report_progress(job_id, {"stage": "normalizing", "percent": 45})
            # Normalize text: strip headers/footers, repair hyphenations, reconstruct paragraphs
            from worker.prep.cleanup import normalize_pages
            from worker.prep.normalization_settings import NormalizationSettings

            # Load normalization settings from config, with per-job overrides
            norm_settings = NormalizationSettings.from_config(self.settings)
            job_norm_overrides = job.get("metadata", {}).get("normalization")
            if job_norm_overrides:
                norm_settings = norm_settings.merge_job_overrides(job_norm_overrides)
                logger.info("Using per-job normalization overrides: %s", job_norm_overrides)

            doc["pages"], norm_notes = normalize_pages(
                raw_pages, title=title_hint, author=author_hint, settings=norm_settings
            )
            if norm_notes:
                logger.info("Normalization: %d changes (%d headers, %d page numbers, %d hyphens)",
                            len(norm_notes),
                            sum(1 for n in norm_notes if n[0] == "header-removed"),
                            sum(1 for n in norm_notes if n[0] == "page-number-removed"),
                            sum(1 for n in norm_notes if n[0] in ("hyphen-joined", "hyphen-unresolved")))
            # After footer/heading removal, join a page-final hyphen fragment
            # to the next page's lowercase continuation only when the joined
            # word is in the dictionary; log either decision (#226).
            from worker.prep.cleanup import join_cross_page_hyphens

            doc["pages"], hyphen_notes = join_cross_page_hyphens(
                doc["pages"], job.get("metadata", {}).get("language") or "eng"
            )
            if hyphen_notes:
                logger.info("Cross-page hyphen decisions: %d", len(hyphen_notes))
            # Word-level declaration on the SHIPPED text (#68) and the
            # fragment-completion records (#70) flow into the package logs
            # from here — post-normalize, so hyphen fragments are already
            # joined and the declared count reflects what narration reads.
            from worker.prep.ocr_cleanup import declare_page_words

            job_language = job.get("metadata", {}).get("language") or "eng"
            raw_by_page = {rp["page"]: rp for rp in raw_pages}
            declared_by_page: dict = {}
            for p in doc["pages"]:
                declared_by_page[p["page"]] = declare_page_words(p["page"], p.get("text", ""), job_language)

            # #328: scanned/OCR-eligible pages whose shipped text still carries
            # word-site flags (or a failed quality gate) get LLM repair with
            # verify-and-revert here if parse_pdf did not already handle the
            # page. Born-digital text-layer pages are never eligible.
            if (llm_client is not None and ocr_settings.llm_cleanup_enabled
                    and not ocr_settings.site_batched):
                from worker.prep import ocr_cleanup

                for p in doc["pages"]:
                    if p.get("cleanup"):
                        continue
                    raw = raw_by_page.get(p["page"], {})
                    eligible = bool(
                        p.get("ocr_quality")
                        or raw.get("ocr_quality")
                        or p.get("embedded_ocr")
                        or raw.get("embedded_ocr")
                        or p.get("source") == "embedded-ocr"
                    )
                    if not eligible:
                        continue
                    sites = declared_by_page.get(p["page"], [])
                    raw_quality = raw.get("ocr_quality") or raw.get("embedded_ocr_quality")
                    if not sites:
                        if not raw_quality or raw_quality.get("passed", True):
                            continue
                    page_text = p.get("text", "")
                    if not page_text.strip():
                        continue
                    if raw_quality is None:
                        quality = ocr_cleanup.judge_ocr_quality(
                            {"text": page_text, "confidence": 100.0, "page": p["page"]},
                            ocr_settings,
                        )
                    else:
                        quality = dict(raw_quality)
                    reasons = list(quality.get("reasons") or [])
                    if sites:
                        reasons.append(
                            f"word_site_flags ({len(sites)} non-dictionary word site(s) declared)"
                        )
                    prompt_quality = dict(
                        quality,
                        reasons=reasons,
                        confidence=quality.get("confidence", 100.0),
                        dict_share=quality.get("dict_share", 0.0),
                    )
                    if sites:
                        p["embedded_ocr_declared_before"] = [s_["word"] for s_ in sites]
                    flagged = {s_["word"] for s_ in sites}
                    try:
                        final_text, record = ocr_cleanup.repair_page_with_llm(
                            llm_client,
                            p["page"],
                            page_text,
                            prompt_quality,
                            ocr_settings,
                            flagged_words=flagged,
                        )
                    except Exception as e:  # noqa: BLE001 - containment; original ships declared
                        logger.warning("Page %s OCR word-site LLM repair failed: %s", p["page"], e)
                        record = {
                            "page": p["page"],
                            "kept": [],
                            "reverted": [],
                            "structural_revert": False,
                            "failure_reason": f"llm_error: {e}; original preserved",
                        }
                        final_text = page_text
                    p["cleanup"] = record
                    if record.get("failure_reason"):
                        logger.warning(
                            "Page %s OCR word-site cleanup failed validation: %s",
                            p["page"],
                            record["failure_reason"],
                        )
                    if final_text != page_text:
                        p["text"] = final_text
                        p["paragraphs"] = [
                            ln for ln in final_text.split("\n") if ln.strip()
                        ]
                        declared_by_page[p["page"]] = declare_page_words(
                            p["page"], p["text"], job_language
                        )
                        logger.info(
                            "Page %s OCR word-site LLM cleanup verified: %d kept, %d reverted",
                            p["page"],
                            len(record.get("kept", [])),
                            len(record.get("reverted", [])),
                        )

            # #339: one batched chat_json call over deterministically
            # enumerated damage sites. The three per-page inference loops
            # above stand down when site_batched is on.
            if ocr_settings.site_batched:
                from worker.prep import dicts as prep_dicts
                from worker.prep import site_cleanup

                site_vocabulary = {
                    s["word"] for sites in declared_by_page.values() for s in sites
                }
                site_languages = prep_dicts.detect_languages(
                    sorted(site_vocabulary),
                    default=job_language,
                    metadata=job.get("metadata", {}),
                )
                doc["pages"], site_result = site_cleanup.run_site_cleanup(
                    llm_client, doc["pages"], ocr_settings, languages=site_languages
                )
                for p in doc["pages"]:
                    declared_by_page[p["page"]] = declare_page_words(
                        p["page"], p.get("text", ""), job_language
                    )
                site_stats = site_result["stats"]
                logger.info(
                    "Site-batched cleanup: sites=%d inference_sites=%d routed=%d "
                    "calls=%d prompt_chars=%d kept=%d reverted=%d failure=%s",
                    site_stats["sites"],
                    site_stats["inference_sites"],
                    site_stats["routed"],
                    site_stats["calls"],
                    site_stats["prompt_chars"],
                    site_stats.get("kept", 0),
                    site_stats.get("reverted", 0),
                    site_stats["failure_reason"],
                )

            declared_sites = [s for sites in declared_by_page.values() for s in sites]
            # Per-page audit of the word-site check and of the LLM repair
            # decision (#226): every page records that the dictionary check
            # ran, what it declared, and whether the LLM repair path was
            # called or why it was skipped.
            for p in doc["pages"]:
                raw = raw_by_page.get(p["page"], {})
                sites = declared_by_page.get(p["page"], [])
                quality = raw.get("ocr_quality")
                embedded_ocr = bool(raw.get("embedded_ocr") or p.get("embedded_ocr"))
                cleanup = p.get("cleanup") or raw.get("cleanup")
                source_label = page_source_label(p if p.get("ocr_quality") or p.get("embedded_ocr") else raw)
                if not quality and not embedded_ocr:
                    reason = (
                        "skipped: page had a text layer, so the OCR-gated LLM repair did not run; "
                        "deterministic checks (footer/heading stripping, dictionary word-site check) "
                        "ran on the text layer"
                    )
                elif cleanup:
                    if cleanup.get("failure_reason"):
                        reason = (
                            "called: OCR cleanup ran on the scanned/OCR page but failed "
                            f"validation ({cleanup['failure_reason']}); original text preserved"
                        )
                    else:
                        reason = (
                            "called: OCR page failed the quality gate or had flagged word sites "
                            "and LLM cleanup was attempted"
                        )
                elif embedded_ocr:
                    if llm_client is None:
                        reason = (
                            "skipped: scanned embedded-OCR page had flagged word sites but no "
                            "LLM client is configured"
                        )
                    elif not ocr_settings.llm_cleanup_enabled:
                        reason = (
                            "skipped: scanned embedded-OCR page had flagged word sites and LLM "
                            "cleanup is disabled"
                        )
                    else:
                        reason = (
                            "skipped: scanned embedded-OCR page had no quality-gate or "
                            "word-site-check flags"
                        )
                elif quality.get("passed"):
                    reason = "skipped: OCR page passed the quality gate"
                elif llm_client is None:
                    reason = "skipped: OCR page failed the quality gate but no LLM client is configured"
                else:
                    reason = "skipped: OCR page failed the quality gate and LLM cleanup is disabled"
                before_words = raw.get("embedded_ocr_declared_before") or p.get(
                    "embedded_ocr_declared_before"
                )
                if before_words is None:
                    before_declared = len(sites)
                    before_list = [s_["word"] for s_ in sites][:20]
                else:
                    before_declared = len(before_words)
                    before_list = list(before_words)[:20]
                p["word_site_audit"] = {
                    "source": source_label,
                    "declared": before_declared,
                    "words": before_list,
                    "declared_after_repair": len(sites),
                    "words_after_repair": [s_["word"] for s_ in sites][:20],
                    "llm_repair": reason,
                }
            if abbyy_pages:
                from worker.prep import abbyy_xml

                abbyy_xml.annotate_declared_sites(declared_sites, abbyy_pages)
                engine_flagged_sites = [s for s in declared_sites if s.get("engine_flagged")]
                abbyy_summaries = abbyy_xml.page_summaries(
                    abbyy_pages, [p["page"] for p in doc["pages"]]
                )
            fragment_repair_records = [r for p in raw_pages for r in (p.get("fragment_repairs") or [])]
            joined_repair_records = [r for p in raw_pages for r in (p.get("joined_repairs") or [])]
            ocr_quality_pages = [
                {
                    "page": p["page"],
                    "confidence": (p.get("ocr_quality") or {}).get("confidence"),
                    "dict_share": (p.get("ocr_quality") or {}).get("dict_share"),
                    "reasons": (p.get("ocr_quality") or {}).get("reasons", []),
                    "passed": (p.get("ocr_quality") or {}).get("passed"),
                    "cleaned": bool(p.get("cleanup")),
                    "fragment_repairs": len(p.get("fragment_repairs") or []),
                    "joined_repairs": len(p.get("joined_repairs") or []),
                    "declared_words": len(declared_by_page.get(p["page"], [])),
                }
                for p in raw_pages
                if p.get("ocr_quality")
            ]
        elif fmt == "epub":
            logger.info("Parsing EPUB...")
            doc = parse_epub(data)
            logger.info("Parsed %d items", doc["total_pages"])
            self.report_progress(job_id, {"stage": "classifying", "percent": 45})
            for page in doc["pages"]:
                action, reason = classify_epub_item(page)
                page["action"] = action
                page["reason"] = reason
            raw_pages = doc["pages"]
            from worker.prep.frontmatter import classify_frontmatter
            from worker.prep.cleanup import strip_heading_lines

            fm_sections = classify_frontmatter(raw_pages)
            chapters = detect_chapters(raw_pages, fm_sections)
            raw_pages, heading_notes = strip_heading_lines(raw_pages, chapters)
            from worker.prep.cleanup import join_cross_page_hyphens

            raw_pages, hyphen_notes = join_cross_page_hyphens(
                raw_pages, job.get("metadata", {}).get("language") or "eng"
            )
        elif fmt == "docx":
            logger.info("Parsing DOCX...")
            doc = parse_docx(data)
            logger.info("Parsed %d sections", doc["total_pages"])
            self.report_progress(job_id, {"stage": "classifying", "percent": 45})
            for page in doc["pages"]:
                action, reason = classify_docx_item(page)
                page["action"] = action
                page["reason"] = reason
            raw_pages = doc["pages"]
            from worker.prep.cleanup import strip_heading_lines
            from worker.prep.frontmatter import classify_frontmatter

            fm_sections = classify_frontmatter(raw_pages)
            chapters = detect_chapters(raw_pages, fm_sections)
            cleaned_pages, heading_notes = strip_heading_lines(raw_pages, chapters)
            from worker.prep.cleanup import join_cross_page_hyphens

            cleaned_pages, hyphen_notes = join_cross_page_hyphens(
                cleaned_pages, job.get("metadata", {}).get("language") or "eng"
            )
            doc["pages"] = cleaned_pages
        else:
            raise NonRetryableError(
                f"Unsupported input_format: {input_format!r} (expected 'pdf', 'epub', or 'docx')",
                error_code="unsupported_input_format",
            )
        self._end_stage("parse_ms")

        self.check_cancelled(job_id)
        # classify_frontmatter + detect_chapters ran on raw line structure in
        # each format branch; the heading blocks are already stripped from
        # raw_pages before normalization (issue #218 reopened).
        # Per-page decisions replace the empty cleanup log (#226).
        cleanup_records = page_decision_records(doc["pages"])
        # Author-intent truth pass (#334, #336, #338, #335): detect secondary
        # languages, persist the full declared inventory, adjudicate against
        # the page image and revert wrong-content repairs. This runs before
        # the ledger, script, EPUB and fidelity report so every artifact is
        # built from the same adjudicated text.
        (
            inventory,
            adjudication,
            doc["pages"],
            cleanup_records,
            book_languages,
        ) = author_intent_truth(
            data,
            fmt == "pdf",
            doc["pages"],
            raw_pages,
            declared_sites,
            cleanup_records,
            job.get("metadata", {}).get("language") or "eng",
            job.get("metadata", {}),
            excluded_pages={
                page for page, section in (fm_sections or {}).items()
                if section == "frontmatter-toc"
            },
        )
        logger.info(
            "Author-intent truth: languages=%s declared_sites=%d verdicts=%d unreadable=%d",
            book_languages,
            len(inventory["sites"]),
            len(adjudication["verdicts"]),
            adjudication["unreadable"],
        )
        recorded = {q["page"] for q in ocr_quality_pages}
        for page in doc["pages"]:
            if page["page"] not in recorded:
                ocr_quality_pages.append({
                    "page": page["page"],
                    "source": page_source_label(page),
                    "ocr_quality": page.get("ocr_quality"),
                    "embedded_ocr_quality": page.get("embedded_ocr_quality"),
                    "cleanup": bool(page.get("cleanup")),
                })
        logger.info("Per-page cleanup decisions recorded: %d", len(cleanup_records))
        logger.info("Detected %d chapters", len(chapters))
        self.report_progress(job_id, {"stage": "chapters", "percent": 50, "total_chapters": len(chapters)})
        metadata = doc["metadata"]
        title = metadata.get("title") or job.get("metadata", {}).get("title") or "Unknown Title"
        author = metadata.get("author") or job.get("metadata", {}).get("author") or "Unknown Author"
        language = job.get("metadata", {}).get("language") or metadata.get("language") or "en"

        logger.info("Enriching metadata...")
        self.report_progress(job_id, {"stage": "metadata", "percent": 55})
        metadata = enrich_metadata(
            {
                "title": title,
                "author": author,
                "subject": metadata.get("subject") or "",
                "language": language,
            },
            doc["pages"],
            http=self.http,
        )
        title = metadata.get("title") or title
        author = metadata.get("author") or author
        require_known_metadata(title, author)

        logger.info("Getting cover...")
        self.report_progress(job_id, {"stage": "cover", "percent": 60})
        cover_bytes, cover_source = get_cover(data, fmt, title, author, http=self.http)

        logger.info("Building page ledger...")
        self.report_progress(job_id, {"stage": "ledger", "percent": 65})
        # The ledger is built from raw pages: frontmatter classification reads
        # line structure (title-page words, contents entries), and the
        # normalized pages only carry paragraphs. fm_sections was computed
        # once above and is reused (issue #42).
        ledger = build_page_ledger(fmt, input_url, raw_pages, chapters, fm_sections)
        ledger_errors = validate_page_ledger(ledger, doc["total_pages"])
        if ledger_errors:
            raise NonRetryableError(
                f"Page ledger validation failed: {ledger_errors}",
                error_code="ledger_invalid",
            )
        # Guardrail B (#316): ship the fallback decisions with the package.
        if fm_fallback.get("skipped_unclassified") or fm_fallback.get("llm_reclassified"):
            ledger["frontmatter_fallback"] = fm_fallback

        logger.info("Building narrator script...")
        self.report_progress(job_id, {"stage": "script", "percent": 70})
        script = build_narrator_script(
            job_id, fmt, input_url, title, author, language, doc["pages"], chapters,
            fm_sections=fm_sections,
        )
        script_errors = validate_script(script, ledger)
        if script_errors:
            raise NonRetryableError(
                f"Script validation failed: {script_errors}",
                error_code="script_invalid",
            )
        self.report_progress(job_id, {"stage": "script", "percent": 85, "total_segments": script["metadata"]["total_segments"]})

        logger.info("Analyzing book...")
        self.report_progress(job_id, {"stage": "analysis", "percent": 80})
        # #180: analyze stage = LLM analysis + optional chapter analysis.
        self._begin_stage("analyze_ms")
        # #303: recommendations must come only from the coordinator-served
        # manifest; a broken/unavailable manifest fails the job by name.
        self._ensure_recipe_catalog()
        llm_analysis = self.analyzer.analyze(
            title=title,
            author=author,
            language=language,
            pages=doc["pages"],
        )
        # Per-chapter summaries + tone notes: optional enrichment (#15).
        # A failed or missing analyzer must never fail the job.
        chapter_analysis: list[dict] = []
        if hasattr(self.analyzer, "analyze_chapters"):
            try:
                chapter_analysis = self.analyzer.analyze_chapters(
                    title=title,
                    author=author,
                    language=language,
                    pages=doc["pages"],
                    chapters=chapters,
                )
                logger.info("Chapter analysis: %d summaries", len(chapter_analysis))
            except Exception as e:
                logger.warning("Chapter analysis failed: %s", e)
        llm_analysis["chapters"] = chapter_analysis
        # #352 generation half: system-generated pronunciation lexicon from the
        # already-computed declared inventory (candidates only, book context,
        # same per-job LLM client/endpoint as the other prep LLM stages).
        # Best-effort: unavailable endpoint / bad reply / invalid entries are
        # reported in the artifact, never a job failure.
        pronunciation_lexicon = generate_pronunciation_lexicon(
            inventory=inventory,
            title=title,
            author=author,
            language=language,
            context={
                "subject_summary": llm_analysis.get("subject_summary") or "",
                "author_tone": llm_analysis.get("author_tone") or "",
            },
            llm_client=getattr(self.analyzer, "client", None),
        )
        logger.info(
            "Pronunciation lexicon generation: candidates=%d entries=%d report=%d llm_calls=%d",
            pronunciation_lexicon.get("generator", {}).get("candidate_count", 0),
            len(pronunciation_lexicon.get("entries") or []),
            len(pronunciation_lexicon.get("report") or []),
            pronunciation_lexicon.get("generator", {}).get("llm_calls", 0),
        )
        self._end_stage("analyze_ms")

        logger.info("Building EPUB...")
        self.check_cancelled(job_id)
        self.report_progress(job_id, {"stage": "epub", "percent": 90})
        # #226 acceptance 2: a mangled roman footer left inside shipped text
        # ('pre- ^ viii J ?') fails prep instead of shipping corrupted text.
        footer_debris = residual_footer_debris(doc["pages"])
        if footer_debris:
            raise NonRetryableError(
                "prep text quality failed: " + "; ".join(footer_debris),
                error_code="text_quality_failed",
            )

        epub_data = build_epub(
            title, author, language, doc["pages"], chapters, cover=cover_bytes,
            fm_sections=fm_sections,
        )
        epub_errors = validate_epub_bytes(epub_data)
        if epub_errors:
            # #218: an invalid EPUB (bad identifier, dtb:uid mismatch, residual
            # spaced-letter debris) fails prep; nothing is published.
            raise NonRetryableError(
                "EPUB validation failed: " + "; ".join(epub_errors),
                error_code="epub_invalid",
            )

        # Publication bar (#340): the quality gate consumes the declared
        # inventory and the raster verdicts. A dirty book fails here, before
        # any artifact is uploaded and before /complete is called.
        from worker.prep import quality_gate

        quality_limits = (self.settings.get("validation") or {}).get("quality_bar") or {}
        quality = quality_gate.evaluate(
            epub_data, inventory, adjudication, cleanup_records, limits=quality_limits
        )
        logger.info("%s", quality_gate.describe(quality))
        if not quality["passed"]:
            raise NonRetryableError(
                "prep quality bar failed: " + "; ".join(quality["errors"]),
                error_code="quality_bar_failed",
            )

        # Cleanup fidelity report (#65): K/U/R per book — the customer-facing
        # quality statement. Zero unattributed changes is the mechanism
        # invariant: verify-and-revert accepts only defect-attributed repairs,
        # and low-confidence sites are counted and declared, never silently
        # accepted.
        kept_changes = [c for r in cleanup_records for c in r.get("kept", [])]
        reverted_changes = [c for r in cleanup_records for c in r.get("reverted", [])]
        fidelity = {
            "pages_total": doc["total_pages"],
            "pages_ocr": sum(1 for p in doc["pages"] if p.get("ocr_quality")),
            "pages_flagged": sum(
                1 for p in doc["pages"] if p.get("ocr_quality") and not p["ocr_quality"]["passed"]
            ),
            "pages_cleaned": len(cleanup_records),
            "pages_decision_recorded": len(cleanup_records),
            "decisions_total": sum(len(r.get("decisions", [])) for r in cleanup_records),
            "pages_unverified": sum(1 for r in cleanup_records if r.get("verify") is False),
            "changes_kept": len(kept_changes),
            "changes_kept_by_class": _count_by(kept_changes, "class"),
            "changes_reverted": len(reverted_changes),
            "structural_reverts": sum(1 for r in cleanup_records if r.get("structural_revert")),
            "low_conf_word_sites": sum(p.get("low_conf_words", 0) for p in doc["pages"]),
            # Declared unknowns (#68): non-dictionary words in the shipped
            # text — damage the signals cannot see AND the author's own
            # rare words, both counted, never silently shipped.
            "declared_word_sites": len(inventory["sites"]),
            "declared_words_sample": inventory["sites"][:20],
            "declared_languages": book_languages,
            "adjudicated_sites": quality["adjudicated"],
            "verdicts_unknown": quality["verdicts_unknown"],
            # Fragment completions (#70): deterministic tail-extension
            # repairs — unique dictionary completion, book-witnessed.
            "fragment_completions_applied": len(fragment_repair_records),
            "fragment_completions": fragment_repair_records[:50],
            # Joined words (#72): deterministic missing-space repairs —
            # unique full decomposition into book-witnessed dictionary words.
            "joined_words_applied": len(joined_repair_records),
            "joined_words": joined_repair_records[:50],
            "unattributed_changes": quality["unattributed_changes"],
            # Engine-flagged unknowns (#81 phase 1): declared words the
            # archive's recognizing engine itself read uncertainly (low
            # confidence or flagged suspicious) — the damage side of the
            # class split. The rest of the declared inventory is
            # engine-confident: names, coinages, foreign words.
            "engine_flagged_sites": len(engine_flagged_sites),
            "engine_flagged_sample": engine_flagged_sites[:20],
        }
        logger.info(
            "Cleanup fidelity: kept=%d reverted=%d structural_reverts=%d low_conf_sites=%d "
            "declared_words=%d fragment_completions=%d joined_words=%d engine_flagged=%d unattributed=%d",
            fidelity["changes_kept"],
            fidelity["changes_reverted"],
            fidelity["structural_reverts"],
            fidelity["low_conf_word_sites"],
            fidelity["declared_word_sites"],
            fidelity["fragment_completions_applied"],
            fidelity["joined_words_applied"],
            fidelity["engine_flagged_sites"],
            fidelity["unattributed_changes"],
        )

        package = {
            "epub": epub_data,
            "script": script,
            "page_ledger": ledger,
            "metadata": metadata,
            "cover": cover_bytes,
            "llm_analysis": llm_analysis,
            "cleanup_log": cleanup_records,
            "fidelity": fidelity,
            "ocr_quality_pages": ocr_quality_pages,
            "abbyy_quality": abbyy_summaries,
            "declared_inventory": inventory,
            "adjudication": adjudication,
            "pronunciation_lexicon": pronunciation_lexicon,
        }

        # #124: the coordinator chose the backend for this job; the queue
        # message carries that choice as an s3:// or file:// prefix. Re-deriving
        # a local path here is what kept every package on the worker's disk
        # while the coordinator recorded nothing in the bucket.
        output_prefix = job_output_prefix(self.settings, job)
        package_files = {
            "book.epub": package["epub"],
            "script.json": json.dumps(package["script"]),
            "page-ledger.json": json.dumps(package["page_ledger"]),
            "metadata.json": json.dumps(package["metadata"]),
            "llm-analysis.json": json.dumps(package["llm_analysis"]),
            "cleanup-log.json": json.dumps(package["cleanup_log"]),
            "fidelity-report.json": json.dumps(package["fidelity"]),
            "declared-inventory.json": json.dumps(package["declared_inventory"]),
            "adjudication.json": json.dumps(package["adjudication"]),
            "generated-lexicon.json": json.dumps(package["pronunciation_lexicon"]),
            "ocr-quality.json": json.dumps(package["ocr_quality_pages"]),
            "cover.jpg": package["cover"],
        }
        if package["abbyy_quality"] or abbyy_used:
            # A declared ABBYY run must ship its artifact: the contract requires
            # abbyy-quality.json whenever validation.abbyy_used is true (#126).
            package_files["abbyy-quality.json"] = json.dumps(package["abbyy_quality"])
        # #126 D1: manifest.json is the package-contract manifest — artifact map,
        # checksums and validation records derived from the files actually written.
        manifest = build_manifest(
            job_id,
            package_files,
            source={"format": fmt, "url": input_url, "page_count": doc["total_pages"]},
            book={"title": title, "author": author, "language": language},
            cover={"source": cover_source},
            statistics={
                "total_pages": doc["total_pages"],
                "kept_pages": ledger["summary"]["kept"],
                "skipped_pages": ledger["summary"]["skipped"],
                "total_segments": script["metadata"]["total_segments"],
                "total_chapters": script["metadata"]["total_chapters"],
                "word_count": script["metadata"]["estimated_word_count"],
                "frontmatter_fallback": fm_fallback,
                "cleanup_fidelity": {
                    "changes_kept": fidelity["changes_kept"],
                    "changes_reverted": fidelity["changes_reverted"],
                    "low_conf_word_sites": fidelity["low_conf_word_sites"],
                    "declared_word_sites": fidelity["declared_word_sites"],
                    "fragment_completions_applied": fidelity["fragment_completions_applied"],
                    "joined_words_applied": fidelity["joined_words_applied"],
                    "engine_flagged_sites": fidelity["engine_flagged_sites"],
                    "unattributed_changes": fidelity["unattributed_changes"],
                    "declared_languages": fidelity["declared_languages"],
                    "adjudicated_sites": fidelity["adjudicated_sites"],
                    "verdicts_unknown": fidelity["verdicts_unknown"],
                },
            },
            validation=compute_validation_flags(
                ledger_errors, script_errors, epub_errors, abbyy_used, ocr_used
            ),
        )
        package_files["manifest.json"] = json.dumps(manifest)
        # Prep-side contract gate (#218): the same validator the convert
        # admission gate uses runs here on the exact artifacts about to be
        # published. A violation fails the job; nothing is uploaded and
        # /complete is never called.
        violations = validate_package_files(package_files)
        if violations:
            detail = "; ".join(f"{v.code}: {v.message}" for v in violations)
            raise NonRetryableError(
                f"package validation failed: {detail}",
                error_code="package_invalid",
            )
        package["manifest"] = manifest
        if output_prefix.startswith("s3://"):
            package_url = self._upload_package_s3(job, output_prefix, package_files)
        else:
            package_url = upload_package_dir(output_prefix, package_files)

        complete_response = self.http.post(
            f"{self.coordinator_url}/jobs/{job_id}/complete",
            headers=self._headers(),
            json={
                "package_url": package_url,
                "total_pages": doc["total_pages"],
                "kept_pages": ledger["summary"]["kept"],
                "skipped_pages": ledger["summary"]["skipped"],
                **self._attempt_timings,
                "claim_token": job.get("_claim_token"),
            },
        )
        complete_status = getattr(complete_response, "status_code", 200)
        if complete_status >= 400:
            logger.warning(
                "Job %s completion rejected: HTTP %s %s",
                job_id,
                complete_status,
                self._worker_identity_fields(),
            )
        else:
            logger.info(
                "Job %s completed: %s timings=%s",
                job_id,
                self._worker_identity_fields(),
                dict(self._attempt_timings),
            )
        # #196: OCR page checkpoints are resume state, not payload — the
        # package is published, so drop them. A failed attempt keeps them
        # for the retry. #315: a debug job copies them under its debug prefix
        # before cleanup.
        if checkpoint_dir:
            if self._debug_recorder is not None:
                self._debug_recorder.add_tree(checkpoint_dir, "checkpoint")
            shutil.rmtree(checkpoint_dir, ignore_errors=True)

        return package

    def run(self, max_jobs: int | None = None) -> None:
        self.register()
        jobs_processed = 0
        while max_jobs is None or jobs_processed < max_jobs:
            try:
                job = self.claim_job(timeout=10)
            except Exception:
                time.sleep(5)
                continue
            if job is None:
                self.heartbeat()
                continue
            jobs_processed += 1
            try:
                job_id = job["job_id"]
                # #125 item 5: no broad node job read. The claim response
                # (claim_job) carries the authoritative job row, and a job
                # that is no longer claimable never reaches here: claim_job
                # acks the popped copy and returns None on a 409.
                self.heartbeat(job_id)
                self.process_job(job)
                self.ack_job(job)
            except JobCancelled as exc:
                logger.info(
                    "Job %s cancelled, stopping node_id=%s worker_id=%s worker_type=prep attempt=%s",
                    exc.job_id,
                    self.node_id,
                    self.worker_id,
                    job.get("_attempt"),
                )
                self.nack_job(job, "cancelled")
            except Exception as exc:
                logger.error(
                    "Job %s failed: node_id=%s worker_id=%s worker_type=prep attempt=%s error=%s timings=%s",
                    job.get("job_id"),
                    self.node_id,
                    self.worker_id,
                    job.get("_attempt"),
                    exc,
                    self._attempt_timings,
                )
                try:
                    self.http.post(
                        f"{self.coordinator_url}/jobs/{job['job_id']}/fail",
                        headers=self._headers(),
                        json={
                            **failure_details(exc),
                            **self._attempt_timings,
                            "claim_token": job.get("_claim_token"),
                        },
                    )
                except Exception:
                    pass
                self.nack_job(job, str(exc))
        self.http.delete(f"{self.coordinator_url}/workers/{self.worker_id}", headers=self._headers())


def _count_by(items: list[dict], key: str) -> dict:
    counts: dict[str, int] = {}
    for item in items:
        name = str(item.get(key))
        counts[name] = counts.get(name, 0) + 1
    return counts


def _expand_env(value):
    import re

    pattern = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(:-([^}]*))?\}")

    def repl(match):
        var = match.group(1)
        default = match.group(3)
        return os.environ.get(var, default if default is not None else "")

    if isinstance(value, str):
        return pattern.sub(repl, value)
    if isinstance(value, list):
        return [_expand_env(item) for item in value]
    if isinstance(value, dict):
        return {key: _expand_env(item) for key, item in value.items()}
    return value


def main() -> None:
    import yaml

    path = os.environ.get("PREP_WORKER_CONFIG", "config/worker-prep.yaml")
    with open(path) as f:
        raw = _expand_env(yaml.safe_load(f))
    settings = flatten_worker_settings(raw)

    # Setup logging
    log_level = settings.get("log_level", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stdout,
    )

    logger.info("Starting prep worker (config=%s)", path)
    logger.info("Node ID: %s", settings.get("node_id"))
    logger.info("Coordinator: %s", settings.get("coordinator_url"))

    worker = PrepWorker(settings)
    worker.run()


if __name__ == "__main__":
    main()
