"""Coordinator-owned LLM endpoint registry (#327).

An operator registers OpenAI-compatible chat-completion endpoints on the
coordinator. The coordinator probes ``GET /v1/models`` to keep endpoint
availability current, persists the registry in PostgreSQL so it survives a
coordinator restart, and hands the full resolved endpoint (including the API
key) to an authenticated worker on job claim. Public reads are redacted.
"""

from __future__ import annotations

import logging
import re
import threading
from dataclasses import dataclass, field, replace
from uuid import uuid4

import httpx

from coordinator.clock import iso, utcnow
from coordinator.errors import ApiError

logger = logging.getLogger(__name__)

_ENDPOINT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class LLMEndpointProbeError(Exception):
    """The endpoint did not answer the model probe with usable data."""

    def __init__(self, message: str, *, code: str = "probe_failed"):
        super().__init__(message)
        self.code = code


@dataclass
class LLMEndpoint:
    endpoint_id: str
    base_url: str
    api_key: str = ""
    model: str = ""
    reasoning_effort: str = ""
    timeout_seconds: int = 120
    slots: int = 0
    retry_budget_seconds: int = 600
    is_default: bool = False
    available: bool = False
    status: str = "pending"
    last_error: str = ""
    last_checked_at: str | None = None
    extra: dict = field(default_factory=dict)

    def snapshot(self) -> dict:
        """Full record for the authenticated claim handoff (includes key)."""
        return {
            "endpoint_id": self.endpoint_id,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "timeout_seconds": self.timeout_seconds,
            "slots": self.slots,
            "retry_budget_seconds": self.retry_budget_seconds,
        }

    def public(self) -> dict:
        """Operator-facing metadata; never includes the endpoint key."""
        return {
            "endpoint_id": self.endpoint_id,
            "base_url": self.base_url,
            "model": self.model,
            "reasoning_effort": self.reasoning_effort,
            "timeout_seconds": self.timeout_seconds,
            "slots": self.slots,
            "retry_budget_seconds": self.retry_budget_seconds,
            "is_default": self.is_default,
            "default": self.is_default,
            "active": self.is_default,
            "available": self.available,
            "status": self.status,
            "last_error": self.last_error,
            "last_checked_at": self.last_checked_at,
            "has_api_key": bool(self.api_key),
        }


def public_llm_config(snapshot: dict | None) -> dict | None:
    """Redacted copy of a resolved endpoint config for public job reads."""
    if not isinstance(snapshot, dict):
        return None
    out = {
        key: value
        for key, value in snapshot.items()
        if key not in {"api_key", "has_api_key"}
    }
    out["has_api_key"] = bool(snapshot.get("api_key"))
    return out


def _v1_url(base_url: str, path: str = "/models") -> str:
    base = base_url.rstrip("/")
    if not base.endswith("/v1"):
        base += "/v1"
    return base + path


def _headers(api_key: str) -> dict[str, str]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _model_ids(payload) -> list[str]:
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        items = payload.get("data")
        if items is None:
            items = payload.get("models")
    else:
        items = None
    if not isinstance(items, list):
        return []
    ids: list[str] = []
    for item in items:
        if isinstance(item, str):
            value = item.strip()
        elif isinstance(item, dict):
            value = str(
                item.get("id") or item.get("name") or item.get("model") or ""
            ).strip()
        else:
            value = ""
        if value and value not in ids:
            ids.append(value)
    return ids


def _int_setting(body: dict, key: str, default: int, minimum: int) -> int:
    value = body.get(key, default)
    if value is None or value == "":
        value = default
    try:
        return max(minimum, int(value))
    except (TypeError, ValueError):
        return default


class LLMEndpointRegistry:
    """Coordinator-owned LLM endpoints, optionally persisted in PostgreSQL."""

    def __init__(self, http: httpx.Client | None = None, pool=None):
        self._http = http or httpx.Client(timeout=15)
        self._owns_http = http is None
        self._pool = pool
        self._endpoints: dict[str, LLMEndpoint] = {}
        self._lock = threading.RLock()
        if pool is not None:
            self.reload()

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def clear(self) -> None:
        """Drop in-memory state (tests/cleanup); persistence is untouched."""
        with self._lock:
            self._endpoints.clear()

    # --- persistence -----------------------------------------------------

    def _row_to_endpoint(self, row: dict) -> LLMEndpoint:
        return LLMEndpoint(
            endpoint_id=row["endpoint_id"],
            base_url=row["base_url"],
            api_key=row.get("api_key") or "",
            model=row.get("model") or "",
            reasoning_effort=row.get("reasoning_effort") or "",
            timeout_seconds=int(row.get("timeout_seconds") or 120),
            slots=int(row.get("slots") or 0),
            retry_budget_seconds=int(row.get("retry_budget_seconds") or 600),
            is_default=bool(row.get("is_default")),
            available=bool(row.get("available")),
            status=row.get("status") or "pending",
            last_error=row.get("last_error") or "",
            last_checked_at=iso(row.get("last_checked_at")),
        )

    def reload(self) -> None:
        """Reload the in-memory registry from PostgreSQL."""
        if self._pool is None:
            return
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT * FROM llm_endpoints ORDER BY endpoint_id"
            ).fetchall()
            conn.commit()
        endpoints = {row["endpoint_id"]: self._row_to_endpoint(row) for row in rows}
        with self._lock:
            self._endpoints = endpoints

    def _persist(self, endpoint: LLMEndpoint) -> None:
        if self._pool is None:
            return
        from psycopg.types.json import Json

        with self._pool.connection() as conn:
            conn.execute(
                """
                INSERT INTO llm_endpoints (
                    endpoint_id, base_url, api_key, model, reasoning_effort,
                    timeout_seconds, slots, retry_budget_seconds, is_default,
                    available, status, last_error, last_checked_at, extra,
                    created_at, updated_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (endpoint_id) DO UPDATE SET
                    base_url = EXCLUDED.base_url,
                    api_key = EXCLUDED.api_key,
                    model = EXCLUDED.model,
                    reasoning_effort = EXCLUDED.reasoning_effort,
                    timeout_seconds = EXCLUDED.timeout_seconds,
                    slots = EXCLUDED.slots,
                    retry_budget_seconds = EXCLUDED.retry_budget_seconds,
                    is_default = EXCLUDED.is_default,
                    available = EXCLUDED.available,
                    status = EXCLUDED.status,
                    last_error = EXCLUDED.last_error,
                    last_checked_at = EXCLUDED.last_checked_at,
                    extra = EXCLUDED.extra,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    endpoint.endpoint_id,
                    endpoint.base_url,
                    endpoint.api_key,
                    endpoint.model,
                    endpoint.reasoning_effort,
                    endpoint.timeout_seconds,
                    endpoint.slots,
                    endpoint.retry_budget_seconds,
                    endpoint.is_default,
                    endpoint.available,
                    endpoint.status,
                    endpoint.last_error,
                    endpoint.last_checked_at,
                    Json(endpoint.extra or {}),
                    iso(utcnow()),
                    iso(utcnow()),
                ),
            )
            conn.commit()

    def _delete(self, endpoint_id: str) -> None:
        if self._pool is None:
            return
        with self._pool.connection() as conn:
            conn.execute("DELETE FROM llm_endpoints WHERE endpoint_id = %s", (endpoint_id,))
            conn.commit()

    def _save_locked(self, endpoint: LLMEndpoint, previous_id: str | None = None) -> None:
        if previous_id and previous_id != endpoint.endpoint_id:
            self._delete(previous_id)
        self._persist(endpoint)

    # --- probing ----------------------------------------------------------

    def _probe(
        self,
        *,
        base_url: str,
        api_key: str,
        declared_model: str,
        timeout_seconds: int,
    ) -> str:
        try:
            response = self._http.get(
                _v1_url(base_url),
                headers=_headers(api_key),
                timeout=timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise LLMEndpointProbeError(
                f"model probe failed: {exc}", code="unreachable"
            ) from exc
        if response.status_code != 200:
            raise LLMEndpointProbeError(
                f"/v1/models returned HTTP {response.status_code}",
                code="models_http_error",
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise LLMEndpointProbeError(
                "/v1/models returned invalid JSON", code="malformed_models"
            ) from exc
        model_ids = _model_ids(payload)
        if declared_model:
            if not model_ids:
                raise LLMEndpointProbeError(
                    "endpoint advertises no models",
                    code="model_missing",
                )
            if declared_model not in model_ids:
                raise LLMEndpointProbeError(
                    f"model '{declared_model}' is not advertised by /v1/models",
                    code="model_missing",
                )
            return declared_model
        # Model is optional: an unset model stays unset and the worker omits
        # `model` from the chat completion payload.
        return ""

    def _probe_error(self, exc: LLMEndpointProbeError) -> ApiError:
        return ApiError(
            502,
            "endpoint_probe_failed",
            str(exc),
            {"reason": exc.code},
        )

    # --- CRUD -------------------------------------------------------------

    def announce(self, body: dict) -> dict:
        endpoint_id = str(body.get("endpoint_id") or "").strip() or uuid4().hex
        if not _ENDPOINT_ID_RE.fullmatch(endpoint_id):
            raise ApiError(400, "invalid_request", "endpoint_id must be a short slug")
        base_url = str(body.get("base_url") or "").strip()
        if not base_url:
            raise ApiError(400, "invalid_request", "base_url is required")
        api_key = str(body.get("api_key") or "")
        declared_model = str(body.get("model") or "").strip()
        reasoning_effort = str(body.get("reasoning_effort") or "").strip()
        timeout_seconds = _int_setting(body, "timeout_seconds", 120, 1)
        slots = _int_setting(body, "slots", 0, 0)
        retry_budget_seconds = _int_setting(body, "retry_budget_seconds", 600, 0)

        with self._lock:
            if endpoint_id in self._endpoints:
                raise ApiError(
                    409,
                    "endpoint_exists",
                    f"LLM endpoint '{endpoint_id}' already exists",
                )
            existing_count = len(self._endpoints)

        try:
            model = self._probe(
                base_url=base_url,
                api_key=api_key,
                declared_model=declared_model,
                timeout_seconds=timeout_seconds,
            )
        except LLMEndpointProbeError as exc:
            raise self._probe_error(exc) from exc

        requested_default = body.get("is_default")
        if requested_default is None:
            requested_default = body.get("default")
        if requested_default is None:
            requested_default = body.get("active")
        is_default = bool(requested_default) if requested_default is not None else existing_count == 0

        endpoint = LLMEndpoint(
            endpoint_id=endpoint_id,
            base_url=base_url,
            api_key=api_key,
            model=model,
            reasoning_effort=reasoning_effort,
            timeout_seconds=timeout_seconds,
            slots=slots,
            retry_budget_seconds=retry_budget_seconds,
            is_default=is_default,
            available=True,
            status="available",
            last_checked_at=iso(utcnow()),
        )
        with self._lock:
            if is_default:
                for key, other in list(self._endpoints.items()):
                    if other.is_default:
                        updated = replace(other, is_default=False)
                        self._endpoints[key] = updated
                        self._persist(updated)
            self._endpoints[endpoint_id] = endpoint
            self._persist(endpoint)
        logger.info(
            "Announced LLM endpoint %s: base_url=%s model=%s default=%s",
            endpoint_id,
            base_url,
            model or "(unset)",
            is_default,
        )
        return endpoint.public()

    def update(self, endpoint_id: str, body: dict) -> dict:
        with self._lock:
            current = self._endpoints.get(endpoint_id)
        if current is None:
            raise ApiError(404, "endpoint_not_found", f"LLM endpoint '{endpoint_id}' not found")

        def pick(key: str, current_value):
            if key not in body or body.get(key) is None:
                return current_value
            return body.get(key)

        base_url = str(pick("base_url", current.base_url) or "").strip()
        if not base_url:
            raise ApiError(400, "invalid_request", "base_url is required")
        api_key = str(pick("api_key", current.api_key) or "")
        model_setting = pick("model", current.model)
        declared_model = "" if model_setting is None else str(model_setting).strip()
        reasoning_effort = str(pick("reasoning_effort", current.reasoning_effort) or "").strip()
        timeout_seconds = _int_setting(
            {"timeout_seconds": pick("timeout_seconds", current.timeout_seconds)},
            "timeout_seconds",
            current.timeout_seconds,
            1,
        )
        slots = _int_setting(
            {"slots": pick("slots", current.slots)}, "slots", current.slots, 0
        )
        retry_budget_seconds = _int_setting(
            {"retry_budget_seconds": pick("retry_budget_seconds", current.retry_budget_seconds)},
            "retry_budget_seconds",
            current.retry_budget_seconds,
            0,
        )
        default_setting = body.get("is_default")
        if default_setting is None:
            default_setting = body.get("default")
        if default_setting is None:
            default_setting = body.get("active")
        is_default = current.is_default if default_setting is None else bool(default_setting)

        connection_changed = (
            base_url != current.base_url
            or api_key != current.api_key
            or declared_model != current.model
        )
        updates: dict = {
            "base_url": base_url,
            "api_key": api_key,
            "reasoning_effort": reasoning_effort,
            "timeout_seconds": timeout_seconds,
            "slots": slots,
            "retry_budget_seconds": retry_budget_seconds,
            "is_default": is_default,
        }
        if connection_changed:
            try:
                model = self._probe(
                    base_url=base_url,
                    api_key=api_key,
                    declared_model=declared_model,
                    timeout_seconds=timeout_seconds,
                )
            except LLMEndpointProbeError as exc:
                raise self._probe_error(exc) from exc
            updates.update(
                {
                    "model": model,
                    "available": True,
                    "status": "available",
                    "last_error": "",
                    "last_checked_at": iso(utcnow()),
                }
            )
        updated = replace(current, **updates)
        with self._lock:
            if is_default:
                for key, other in list(self._endpoints.items()):
                    if key != endpoint_id and other.is_default:
                        other_updated = replace(other, is_default=False)
                        self._endpoints[key] = other_updated
                        self._persist(other_updated)
            self._endpoints[endpoint_id] = updated
            self._persist(updated)
        logger.info(
            "Updated LLM endpoint %s: base_url=%s model=%s default=%s",
            endpoint_id,
            updated.base_url,
            updated.model or "(unset)",
            updated.is_default,
        )
        return updated.public()

    def refresh(self, endpoint_id: str) -> dict:
        with self._lock:
            current = self._endpoints.get(endpoint_id)
        if current is None:
            raise ApiError(404, "endpoint_not_found", f"LLM endpoint '{endpoint_id}' not found")
        try:
            model = self._probe(
                base_url=current.base_url,
                api_key=current.api_key,
                declared_model=current.model,
                timeout_seconds=current.timeout_seconds,
            )
        except LLMEndpointProbeError as exc:
            updated = replace(
                current,
                available=False,
                status="model_unavailable" if exc.code == "model_missing" else "unavailable",
                last_error=str(exc),
                last_checked_at=iso(utcnow()),
            )
            with self._lock:
                self._endpoints[endpoint_id] = updated
                self._persist(updated)
            logger.warning(
                "LLM endpoint %s became unavailable (%s): %s",
                endpoint_id,
                updated.status,
                exc,
            )
            return updated.public()
        # A declared model stays bound; an unbound endpoint may auto-select
        # when it advertises exactly one model.
        new_model = current.model or model
        updated = replace(
            current,
            model=new_model,
            available=True,
            status="available",
            last_error="",
            last_checked_at=iso(utcnow()),
        )
        with self._lock:
            self._endpoints[endpoint_id] = updated
            self._persist(updated)
        return updated.public()

    def refresh_all(self) -> list[dict]:
        with self._lock:
            ids = sorted(self._endpoints)
        results = []
        for endpoint_id in ids:
            try:
                results.append(self.refresh(endpoint_id))
            except ApiError:
                continue
        return results

    def remove(self, endpoint_id: str) -> dict:
        with self._lock:
            endpoint = self._endpoints.pop(endpoint_id, None)
        if endpoint is None:
            raise ApiError(404, "endpoint_not_found", f"LLM endpoint '{endpoint_id}' not found")
        self._delete(endpoint_id)
        if endpoint.is_default:
            with self._lock:
                remaining = sorted(self._endpoints)
                if remaining:
                    promoted = replace(self._endpoints[remaining[0]], is_default=True)
                    self._endpoints[remaining[0]] = promoted
                    self._persist(promoted)
        return {"endpoint_id": endpoint_id, "removed": True}

    # --- reads / resolution ----------------------------------------------

    def list_public(self) -> dict:
        with self._lock:
            endpoints = [
                self._endpoints[key].public() for key in sorted(self._endpoints)
            ]
        return {"endpoints": endpoints, "total": len(endpoints)}

    def get_public(self, endpoint_id: str) -> dict:
        with self._lock:
            endpoint = self._endpoints.get(endpoint_id)
        if endpoint is None:
            raise ApiError(404, "endpoint_not_found", f"LLM endpoint '{endpoint_id}' not found")
        return endpoint.public()

    def snapshot(self, endpoint_id: str) -> dict | None:
        with self._lock:
            endpoint = self._endpoints.get(endpoint_id)
            return endpoint.snapshot() if endpoint is not None else None

    def resolve(self, requested_endpoint_id: str | None = None) -> dict:
        """Return the full config for the requested or active/default endpoint."""
        with self._lock:
            if requested_endpoint_id:
                endpoint = self._endpoints.get(str(requested_endpoint_id))
                if endpoint is None:
                    raise ApiError(
                        400,
                        "llm_endpoint_unavailable",
                        f"LLM endpoint '{requested_endpoint_id}' is not registered",
                        {"endpoint_id": str(requested_endpoint_id)},
                    )
                if not endpoint.available:
                    raise ApiError(
                        400,
                        "llm_endpoint_unavailable",
                        f"LLM endpoint '{requested_endpoint_id}' is unavailable",
                        {"endpoint_id": str(requested_endpoint_id), "status": endpoint.status},
                    )
                return endpoint.snapshot()
            endpoints = [self._endpoints[key] for key in sorted(self._endpoints)]
            endpoint = next((item for item in endpoints if item.is_default), None)
            if endpoint is None:
                available = [item for item in endpoints if item.available]
                endpoint = available[0] if available else None
            if endpoint is None or not endpoint.available:
                raise ApiError(
                    400,
                    "llm_endpoint_unavailable",
                    "no usable LLM endpoint is configured; "
                    "register one via POST /api/v1/llm-endpoints",
                )
            return endpoint.snapshot()

    def resolve_or_none(self, requested_endpoint_id: str | None = None) -> dict | None:
        try:
            return self.resolve(requested_endpoint_id)
        except ApiError:
            return None
