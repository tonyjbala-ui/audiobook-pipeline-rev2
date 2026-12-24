"""#315: per-job debug capture and S3 transport for workers.

A job submitted with ``debug: true`` asks the worker to persist a structured
JSONL job log plus the intermediate working files and checkpoints it produced,
on both success and failure, before its staging directories are cleaned up.
Everything lands under the job's deterministic debug prefix (``{output_prefix}
/debug/``) as visible from ``GET /api/v1/jobs/{job_id}``.

Debug capture is strictly per job: with ``debug`` false/absent this module
does nothing and workers keep their default cleanup behavior. Upload failures
are logged and swallowed so diagnostics can never mask the job's own outcome.
"""

from __future__ import annotations

import json
import logging
import pathlib
import re
from datetime import datetime, timezone

from worker.common.settings import job_output_prefix

logger = logging.getLogger(__name__)

_SAFE_NAME = re.compile(r"[^A-Za-z0-9._-]+")
_PRESIGN_BATCH = 50


def debug_enabled(job: dict) -> bool:
    return bool(job.get("debug"))


def job_debug_prefix(settings: dict, job: dict) -> str | None:
    """The deterministic debug prefix for a job, or None when debug is off.

    Prefers the coordinator-persisted ``debug_prefix`` (the GET-visible
    value), falling back to the same rule for older queue messages or direct
    unit-test jobs: ``{job_output_prefix}/debug/``.
    """
    if not debug_enabled(job):
        return None
    stored = str(job.get("debug_prefix") or "").strip()
    if stored:
        return stored.rstrip("/") + "/"
    base = job_output_prefix(settings, job).rstrip("/")
    return base + "/debug/"


def _safe_relative(relative: str) -> str | None:
    parts = [part for part in str(relative).replace("\\", "/").split("/") if part]
    if not parts:
        return None
    if any(part in (".", "..") for part in parts):
        return None
    return "/".join(_SAFE_NAME.sub("_", part) for part in parts)


class _JobLogHandler(logging.Handler):
    """Collect log records emitted while one debug job is being processed."""

    def __init__(self, job_id: str, attempt, worker_type: str):
        super().__init__(level=logging.DEBUG)
        self.job_id = str(job_id)
        self.attempt = attempt
        self.worker_type = worker_type
        self.records: list[dict] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = {
                "timestamp": datetime.fromtimestamp(
                    record.created, tz=timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
                "job_id": self.job_id,
                "worker_type": self.worker_type,
                "attempt": self.attempt,
            }
            if record.exc_info:
                entry["exception"] = self.formatException(record.exc_info)
            self.records.append(entry)
        except Exception:  # noqa: BLE001 - logging must never break a job
            pass


class JobDebugRecorder:
    """Buffer debug output for one job and upload it under its debug prefix."""

    def __init__(
        self,
        job: dict,
        settings: dict,
        worker_type: str,
        *,
        presign=None,
        put=None,
    ):
        self.job = job
        self.job_id = str(job.get("job_id"))
        self.settings = settings or {}
        self.worker_type = worker_type
        self._presign = presign
        self._put = put
        self.enabled = debug_enabled(job)
        self.prefix = job_debug_prefix(self.settings, job) if self.enabled else None
        self._files: dict[str, bytes] = {}
        self._handler: _JobLogHandler | None = None
        self._events: list[dict] = []
        self._finalized = False
        self._root_logger: logging.Logger | None = None
        self._previous_root_level: int | None = None

    def start(self) -> None:
        if not self.enabled or self._handler is not None:
            return
        self._handler = _JobLogHandler(
            self.job_id, self.job.get("_attempt"), self.worker_type
        )
        self._root_logger = logging.getLogger()
        self._previous_root_level = self._root_logger.level
        # Capture the normal INFO-level job log even when a host config left
        # the root logger higher; restored as soon as this one job finishes.
        if self._root_logger.getEffectiveLevel() > logging.INFO:
            self._root_logger.setLevel(logging.INFO)
        self._root_logger.addHandler(self._handler)

    def _detach_handler(self) -> None:
        if self._handler is not None:
            try:
                root = self._root_logger or logging.getLogger()
                root.removeHandler(self._handler)
                if (
                    self._previous_root_level is not None
                    and root is self._root_logger
                ):
                    root.setLevel(self._previous_root_level)
            except Exception:  # noqa: BLE001
                pass
            self._handler = None

    def record_event(self, event: str, **fields) -> None:
        if not self.enabled:
            return
        entry = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
            "level": "INFO",
            "logger": "worker.debug",
            "message": event,
            "event": event,
            "job_id": self.job_id,
            "worker_type": self.worker_type,
            "attempt": self.job.get("_attempt"),
        }
        entry.update(fields)
        self._events.append(entry)

    def add_bytes(self, relative: str, data: bytes) -> None:
        if not self.enabled:
            return
        rel = _safe_relative(relative)
        if rel is None:
            return
        if isinstance(data, str):
            data = data.encode()
        self._files[rel] = bytes(data)

    def add_tree(self, directory, arc_prefix: str) -> None:
        """Capture every file under ``directory`` under ``arc_prefix/``."""
        if not self.enabled or not directory:
            return
        root = pathlib.Path(directory)
        if not root.exists():
            return
        if root.is_file():
            self.add_bytes(f"{arc_prefix}/{root.name}", root.read_bytes())
            return
        if not root.is_dir():
            return
        for path in sorted(root.rglob("*")):
            if not path.is_file():
                continue
            try:
                relative = path.relative_to(root).as_posix()
                self.add_bytes(f"{arc_prefix}/{relative}", path.read_bytes())
            except OSError:
                continue

    def _log_bytes(self) -> bytes:
        records = []
        if self._handler is not None:
            records.extend(self._handler.records)
        records.extend(self._events)
        lines = [json.dumps(record, sort_keys=True) for record in records]
        return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")

    def _upload(self, files: dict[str, bytes]) -> None:
        if not self.prefix:
            return
        if self.prefix.startswith("s3://"):
            bucket, _, key_prefix = self.prefix[len("s3://"):].partition("/")
            if not bucket or not key_prefix.strip("/"):
                raise ValueError(f"invalid debug prefix: {self.prefix}")
            key_prefix = key_prefix.strip("/") + "/"
            uris = {
                f"s3://{bucket}/{key_prefix}{rel}": data
                for rel, data in sorted(files.items())
            }
            items = list(uris.items())
            for start in range(0, len(items), _PRESIGN_BATCH):
                batch = items[start:start + _PRESIGN_BATCH]
                objects = [
                    {"key": uri[len(f"s3://{bucket}/"):], "method": "put"}
                    for uri, _ in batch
                ]
                urls = self._presign(self.job, objects)
                for uri, data in batch:
                    key = uri[len(f"s3://{bucket}/"):]
                    self._put(urls[key], data)
        elif self.prefix.startswith("file://"):
            dest = pathlib.Path(self.prefix[len("file://"):])
            for rel, data in sorted(files.items()):
                target = dest / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
        else:
            raise ValueError(f"unsupported debug prefix: {self.prefix}")

    def finalize(self, outcome: str, error: str | None = None) -> None:
        """Write the structured log and upload debug files, best effort."""
        if not self.enabled or self._finalized:
            return
        self._finalized = True
        try:
            self.record_event("job_outcome", outcome=outcome, error=error)
            files = dict(self._files)
            files["job-log.jsonl"] = self._log_bytes()
            self._upload(files)
        except Exception as exc:  # noqa: BLE001 - diagnostics never fail the job
            logger.warning("Debug upload failed for job %s: %s", self.job_id, exc)
        finally:
            self._detach_handler()
