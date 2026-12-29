"""OpenAI-compatible TTS API client — the ONE definition of the API call.

The coordinator resolves the endpoint at claim time; the TTS worker configures
this recipe container with TTS_API_* env vars: base_url, api_key, model,
voice (optional; endpoint default when unset), response_format (default "wav"),
timeout_seconds (default 120). Base URL and model are required. No secrets in logs.

Retry/backoff (#363): HTTP 429 and 5xx responses are retried with bounded
exponential backoff (default 4 retries, 1s base, 30s cap). A valid Retry-After
header (delta-seconds or HTTP-date) is honored exactly. Non-transient 4xx
responses are never retried. Exhaustion raises a RuntimeError with HTTP status,
attempt count, and last Retry-After/backoff context. Retry knobs are configurable
through TTS_API_MAX_RETRIES / TTS_API_RETRY_BASE_SECONDS /
TTS_API_RETRY_MAX_SECONDS env vars or recipe.yaml tts.retry defaults.
"""

from __future__ import annotations

import email.utils
import math
import os
import time
from dataclasses import dataclass
from datetime import timezone
from typing import Any, Callable


DEFAULT_MAX_RETRIES = 4
DEFAULT_RETRY_BASE_SECONDS = 1.0
DEFAULT_RETRY_MAX_SECONDS = 30.0


def _env_int(env: dict, name: str, default: int, minimum: int = 0) -> int:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return max(minimum, int(str(raw).strip()))
    except (TypeError, ValueError):
        return default


def _env_float(env: dict, name: str, default: float, minimum: float = 0.0) -> float:
    raw = env.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(str(raw).strip())
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return max(minimum, value)


def _recipe_int(tts: dict, key: str, default: int, minimum: int = 0) -> int:
    retry = tts.get("retry") if isinstance(tts, dict) else None
    if not isinstance(retry, dict):
        return default
    raw = retry.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return max(minimum, int(raw))
    except (TypeError, ValueError):
        return default


def _recipe_float(tts: dict, key: str, default: float, minimum: float = 0.0) -> float:
    retry = tts.get("retry") if isinstance(tts, dict) else None
    if not isinstance(retry, dict):
        return default
    raw = retry.get(key)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return max(minimum, value)


@dataclass(frozen=True)
class TTSSettings:
    base_url: str
    api_key: str
    model: str
    voice: str
    response_format: str = "wav"
    timeout_seconds: int = 120
    max_retries: int = DEFAULT_MAX_RETRIES
    retry_base_seconds: float = DEFAULT_RETRY_BASE_SECONDS
    retry_max_seconds: float = DEFAULT_RETRY_MAX_SECONDS

    @classmethod
    def from_env(
        cls,
        environ: dict | None = None,
        recipe_tts: dict | None = None,
    ) -> "TTSSettings":
        env = environ if environ is not None else os.environ
        tts = recipe_tts if isinstance(recipe_tts, dict) else {}
        try:
            timeout = int(str(env.get("TTS_API_TIMEOUT_SECONDS", "120")).strip() or "120")
        except (TypeError, ValueError):
            timeout = 120
        max_retries = _env_int(
            env,
            "TTS_API_MAX_RETRIES",
            _recipe_int(tts, "max_retries", DEFAULT_MAX_RETRIES),
            minimum=0,
        )
        retry_base = _env_float(
            env,
            "TTS_API_RETRY_BASE_SECONDS",
            _recipe_float(tts, "base_delay_seconds", DEFAULT_RETRY_BASE_SECONDS),
        )
        retry_max = _env_float(
            env,
            "TTS_API_RETRY_MAX_SECONDS",
            _recipe_float(tts, "max_delay_seconds", DEFAULT_RETRY_MAX_SECONDS),
        )
        return cls(
            base_url=str(env.get("TTS_API_BASE_URL", "")).strip(),
            api_key=str(env.get("TTS_API_KEY", "")).strip(),
            model=str(env.get("TTS_API_MODEL", "")).strip(),
            voice=str(env.get("TTS_API_VOICE", "")).strip(),
            response_format=str(env.get("TTS_API_RESPONSE_FORMAT", "wav")).strip() or "wav",
            timeout_seconds=max(1, timeout),
            max_retries=max_retries,
            retry_base_seconds=retry_base,
            retry_max_seconds=retry_max,
        )

    def speech_url(self) -> str:
        """Append /v1/audio/speech to the base, tolerating a base that already ends /v1."""
        base = self.base_url.rstrip("/")
        if not base.endswith("/v1"):
            base += "/v1"
        return base + "/audio/speech"

    def missing(self) -> list[str]:
        missing = []
        if not self.base_url:
            missing.append("TTS_API_BASE_URL")
        if not self.model:
            missing.append("TTS_API_MODEL")
        # Voice is optional: an endpoint may serve its own default voice
        # (e.g. a cloning engine with no cached voice references). Only
        # add a `voice` field to the request when one was configured.
        return missing


def _response_header(response: Any, name: str) -> str | None:
    headers = getattr(response, "headers", None)
    if not headers:
        return None
    try:
        value = headers.get(name)
    except Exception:  # noqa: BLE001 - minimal fake headers
        value = None
    if value is not None:
        return str(value)
    items = getattr(headers, "items", None)
    if callable(items):
        target = name.lower()
        try:
            for key, candidate in items():
                if str(key).lower() == target:
                    return str(candidate)
        except Exception:  # noqa: BLE001 - minimal fake headers
            return None
    return None


def parse_retry_after(value: Any, now: Callable[[], float]) -> float | None:
    """Parse a Retry-After value as delta-seconds or an HTTP-date."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except (TypeError, ValueError):
        try:
            parsed = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, OverflowError):
            return None
        if parsed is None:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        seconds = parsed.timestamp() - now()
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _response_detail(response: Any) -> str:
    try:
        text = getattr(response, "text", "") or ""
        return str(text).strip()[:300]
    except Exception:  # noqa: BLE001 - response body is best effort
        return ""


class SpeechClient:
    """Injectable HTTP transport: exposes post(url, headers=..., json=..., timeout=...) -> response."""

    def __init__(
        self,
        settings: TTSSettings,
        http: Any = None,
        sleep: Callable[[float], None] | None = None,
        now: Callable[[], float] | None = None,
    ):
        self.settings = settings
        self._sleep = sleep or time.sleep
        self._now = now or time.time
        if http is not None:
            self.http = http
            return
        import httpx

        self.http = httpx.Client(timeout=settings.timeout_seconds)

    def speech(self, text: str) -> bytes:
        s = self.settings
        missing = s.missing()
        if missing:
            raise RuntimeError(f"missing required TTS API config: {', '.join(missing)}")
        if not str(text).strip():
            raise ValueError("empty text")
        headers = {"Content-Type": "application/json"}
        if s.api_key:
            headers["Authorization"] = f"Bearer {s.api_key}"
        body = {"model": s.model, "input": text, "response_format": s.response_format}
        if s.voice:
            body["voice"] = s.voice

        attempts = 0
        last_retry_after: float | None = None
        last_backoff: float | None = None
        while True:
            attempts += 1
            resp = self.http.post(
                s.speech_url(), headers=headers, json=body, timeout=s.timeout_seconds
            )
            status = int(getattr(resp, "status_code", 200) or 200)
            if status < 400:
                content = resp.content
                if not content:
                    raise RuntimeError("TTS API returned empty audio")
                return content

            detail = _response_detail(resp)
            error_name = "HTTP error"
            try:
                resp.raise_for_status()
            except Exception as exc:  # noqa: BLE001 - captured for context
                error_name = type(exc).__name__
            suffix = f": {detail}" if detail else f": {error_name}"
            retryable = status == 429 or 500 <= status <= 599
            retries_used = attempts - 1
            if not retryable or retries_used >= s.max_retries:
                context = (
                    f"TTS API request failed (HTTP {status}) after {attempts} attempt(s) "
                    f"[max_retries={s.max_retries}; "
                    f"last_retry_after={last_retry_after if last_retry_after is not None else 'none'}; "
                    f"last_backoff={last_backoff if last_backoff is not None else 'none'}"
                    f"{'; non-retryable' if not retryable else ''}]"
                )
                raise RuntimeError(context + suffix)

            retry_after = parse_retry_after(
                _response_header(resp, "Retry-After"), self._now
            )
            if retry_after is not None:
                delay = retry_after
                last_retry_after = retry_after
            else:
                delay = min(
                    s.retry_max_seconds,
                    s.retry_base_seconds * (2 ** retries_used),
                )
            last_backoff = delay
            self._sleep(delay)
