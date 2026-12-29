"""Live TTS endpoint collection owned by the coordinator (#303).

One endpoint is one TTS model. An operator announces an endpoint at runtime;
the coordinator interrogates the OpenAI-compatible endpoint
(``GET /v1/models`` and ``GET /v1/audio/voices?model=...``), records the
model and its supported voices, and keeps the entry current with a periodic
refresh. Recipes are enabled while their declared model is live here.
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


class EndpointProbeError(Exception):
    """Interrogating the endpoint did not yield a usable model/voice list."""

    def __init__(self, message: str, *, code: str = "probe_failed"):
        super().__init__(message)
        self.code = code


@dataclass
class TTSEndpoint:
    endpoint_id: str
    base_url: str
    api_key: str = ""
    model: str = ""
    declared_model: str | None = None
    voices: tuple[str, ...] = ()
    response_format: str = "wav"
    timeout_seconds: int = 120
    chunk_size: int | None = None
    available: bool = False
    status: str = "pending"
    last_error: str = ""
    last_checked_at: str | None = None
    extra: dict = field(default_factory=dict)

    def snapshot(self) -> dict:
        """Full record for the authenticated claim handoff (includes key)."""
        snapshot = {
            "endpoint_id": self.endpoint_id,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "model": self.model,
            "voices": list(self.voices),
            "response_format": self.response_format,
            "timeout_seconds": self.timeout_seconds,
        }
        if self.chunk_size is not None:
            snapshot["chunk_size"] = self.chunk_size
        return snapshot

    def public(self) -> dict:
        """Operator-facing metadata; never includes the endpoint key."""
        return {
            "endpoint_id": self.endpoint_id,
            "base_url": self.base_url,
            "model": self.model,
            "voices": list(self.voices),
            "response_format": self.response_format,
            "timeout_seconds": self.timeout_seconds,
            "chunk_size": self.chunk_size,
            "available": self.available,
            "status": self.status,
            "last_error": self.last_error,
            "last_checked_at": self.last_checked_at,
            "has_api_key": bool(self.api_key),
        }


def _v1_url(base_url: str, path: str) -> str:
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
        raise EndpointProbeError("models response has no model list", code="malformed_models")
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


def _voice_ids(payload) -> tuple[str, ...]:
    if isinstance(payload, list):
        items = payload
    elif isinstance(payload, dict):
        raw = payload.get("voices")
        if raw is None:
            raw = payload.get("data")
        items = raw
    else:
        items = None
    if not isinstance(items, list):
        raise EndpointProbeError("voices response has no voice list", code="malformed_voices")
    voices: list[str] = []
    for item in items:
        if isinstance(item, str):
            value = item.strip()
        elif isinstance(item, dict):
            value = str(
                item.get("id")
                or item.get("name")
                or item.get("voice")
                or item.get("voice_id")
                or ""
            ).strip()
        else:
            value = ""
        if value and value not in voices:
            voices.append(value)
    return tuple(voices)


class TTSEndpointRegistry:
    """In-memory live collection of TTS endpoints (one model per endpoint)."""

    def __init__(self, http: httpx.Client | None = None):
        self._http = http or httpx.Client(timeout=15)
        self._owns_http = http is None
        self._endpoints: dict[str, TTSEndpoint] = {}
        self._lock = threading.RLock()

    def close(self) -> None:
        if self._owns_http:
            self._http.close()

    def clear(self) -> None:
        with self._lock:
            self._endpoints.clear()

    def _probe(
        self,
        *,
        base_url: str,
        api_key: str,
        declared_model: str | None,
        timeout_seconds: int,
        current_model: str = "",
    ) -> tuple[str, tuple[str, ...]]:
        headers = _headers(api_key)
        try:
            response = self._http.get(
                _v1_url(base_url, "/models"),
                headers=headers,
                timeout=timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise EndpointProbeError(f"model introspection failed: {exc}", code="unreachable") from exc
        if response.status_code != 200:
            raise EndpointProbeError(
                f"/v1/models returned HTTP {response.status_code}",
                code="models_http_error",
            )
        try:
            models_payload = response.json()
        except ValueError as exc:
            raise EndpointProbeError("/v1/models returned invalid JSON", code="malformed_models") from exc
        model_ids = _model_ids(models_payload)

        if declared_model:
            if declared_model not in model_ids:
                raise EndpointProbeError(
                    f"model '{declared_model}' is not advertised by /v1/models",
                    code="model_missing",
                )
            model = declared_model
        elif current_model and current_model in model_ids:
            model = current_model
        elif len(model_ids) == 1:
            model = model_ids[0]
        elif not model_ids:
            raise EndpointProbeError("endpoint advertises no TTS models", code="no_models")
        else:
            raise EndpointProbeError(
                "endpoint advertises multiple models; announce it with an explicit model",
                code="ambiguous_model",
            )

        try:
            voices_response = self._http.get(
                _v1_url(base_url, "/audio/voices"),
                headers=headers,
                params={"model": model},
                timeout=timeout_seconds,
            )
        except httpx.HTTPError as exc:
            raise EndpointProbeError(f"voice introspection failed: {exc}", code="unreachable") from exc
        if voices_response.status_code != 200:
            raise EndpointProbeError(
                f"/v1/audio/voices returned HTTP {voices_response.status_code}",
                code="voices_http_error",
            )
        try:
            voices_payload = voices_response.json()
        except ValueError as exc:
            raise EndpointProbeError(
                "/v1/audio/voices returned invalid JSON",
                code="malformed_voices",
            ) from exc
        return model, _voice_ids(voices_payload)

    def announce(self, body: dict) -> dict:
        endpoint_id = str(body.get("endpoint_id") or "").strip() or uuid4().hex
        if not _ENDPOINT_ID_RE.fullmatch(endpoint_id):
            raise ApiError(400, "invalid_request", "endpoint_id must be a short slug")
        base_url = str(body.get("base_url") or "").strip()
        if not base_url:
            raise ApiError(400, "invalid_request", "base_url is required")
        declared_model = str(body.get("model") or "").strip() or None
        api_key = str(body.get("api_key") or "")
        response_format = str(body.get("response_format") or "wav").strip() or "wav"
        try:
            timeout_seconds = max(1, int(body.get("timeout_seconds") or 120))
        except (TypeError, ValueError):
            timeout_seconds = 120
        raw_chunk_size = body.get("chunk_size")
        chunk_size: int | None = None
        if raw_chunk_size is not None and str(raw_chunk_size).strip() != "":
            try:
                parsed_chunk_size = int(raw_chunk_size)
            except (TypeError, ValueError):
                parsed_chunk_size = 0
            if parsed_chunk_size >= 1:
                chunk_size = parsed_chunk_size

        try:
            model, voices = self._probe(
                base_url=base_url,
                api_key=api_key,
                declared_model=declared_model,
                timeout_seconds=timeout_seconds,
            )
        except EndpointProbeError as exc:
            raise ApiError(
                502,
                "endpoint_probe_failed",
                str(exc),
                {"reason": exc.code},
            ) from exc

        endpoint = TTSEndpoint(
            endpoint_id=endpoint_id,
            base_url=base_url,
            api_key=api_key,
            model=model,
            declared_model=declared_model,
            voices=voices,
            response_format=response_format,
            timeout_seconds=timeout_seconds,
            chunk_size=chunk_size,
            available=True,
            status="available",
            last_checked_at=iso(utcnow()),
        )
        with self._lock:
            self._endpoints[endpoint_id] = endpoint
        logger.info(
            "Announced TTS endpoint %s: model=%s voices=%d",
            endpoint_id,
            model,
            len(voices),
        )
        return endpoint.public()

    def refresh(self, endpoint_id: str) -> dict:
        with self._lock:
            current = self._endpoints.get(endpoint_id)
        if current is None:
            raise ApiError(404, "endpoint_not_found", f"TTS endpoint '{endpoint_id}' not found")
        try:
            model, voices = self._probe(
                base_url=current.base_url,
                api_key=current.api_key,
                declared_model=current.declared_model,
                timeout_seconds=current.timeout_seconds,
                current_model=current.model,
            )
        except EndpointProbeError as exc:
            updated = replace(
                current,
                available=False,
                status="model_unavailable" if exc.code == "model_missing" else "unavailable",
                last_error=str(exc),
                last_checked_at=iso(utcnow()),
            )
            with self._lock:
                self._endpoints[endpoint_id] = updated
            logger.warning(
                "TTS endpoint %s became unavailable (%s): %s",
                endpoint_id,
                updated.status,
                exc,
            )
            return updated.public()
        updated = replace(
            current,
            model=model,
            voices=voices,
            available=True,
            status="available",
            last_error="",
            last_checked_at=iso(utcnow()),
        )
        with self._lock:
            self._endpoints[endpoint_id] = updated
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
            raise ApiError(404, "endpoint_not_found", f"TTS endpoint '{endpoint_id}' not found")
        return {"endpoint_id": endpoint_id, "removed": True}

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
            raise ApiError(404, "endpoint_not_found", f"TTS endpoint '{endpoint_id}' not found")
        return endpoint.public()

    def snapshot(self, endpoint_id: str) -> dict | None:
        with self._lock:
            endpoint = self._endpoints.get(endpoint_id)
            return endpoint.snapshot() if endpoint is not None else None

    def available_models(self) -> set[str]:
        with self._lock:
            return {
                endpoint.model
                for endpoint in self._endpoints.values()
                if endpoint.available and endpoint.model
            }

    def has_available_models(self) -> bool:
        return bool(self.available_models())

    def endpoint_for_model(self, model_id: str) -> TTSEndpoint | None:
        if not model_id:
            return None
        with self._lock:
            candidates = [
                endpoint
                for key, endpoint in sorted(self._endpoints.items())
                if endpoint.available and endpoint.model == model_id
            ]
        return candidates[0] if candidates else None
