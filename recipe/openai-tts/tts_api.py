"""OpenAI-compatible TTS API client — the ONE definition of the API call.

The coordinator resolves the endpoint at claim time; the TTS worker configures
this recipe container with TTS_API_* env vars: base_url, api_key, model,
voice (optional; endpoint default when unset), response_format (default "wav"),
timeout_seconds (default 120). Base URL and model are required. No secrets in logs.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class TTSSettings:
    base_url: str
    api_key: str
    model: str
    voice: str
    response_format: str = "wav"
    timeout_seconds: int = 120

    @classmethod
    def from_env(cls, environ: dict | None = None) -> "TTSSettings":
        env = environ if environ is not None else os.environ
        try:
            timeout = int(str(env.get("TTS_API_TIMEOUT_SECONDS", "120")).strip() or "120")
        except (TypeError, ValueError):
            timeout = 120
        return cls(
            base_url=str(env.get("TTS_API_BASE_URL", "")).strip(),
            api_key=str(env.get("TTS_API_KEY", "")).strip(),
            model=str(env.get("TTS_API_MODEL", "")).strip(),
            voice=str(env.get("TTS_API_VOICE", "")).strip(),
            response_format=str(env.get("TTS_API_RESPONSE_FORMAT", "wav")).strip() or "wav",
            timeout_seconds=max(1, timeout),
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


class SpeechClient:
    """Injectable HTTP transport: exposes post(url, headers=..., json=..., timeout=...) -> response."""

    def __init__(self, settings: TTSSettings, http: Any = None):
        self.settings = settings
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
        resp = self.http.post(s.speech_url(), headers=headers, json=body, timeout=s.timeout_seconds)
        try:
            resp.raise_for_status()
        except Exception as exc:
            detail = ""
            try:
                text = getattr(resp, "text", "") or ""
                detail = text.strip()[:300]
            except Exception:
                detail = ""
            suffix = f": {detail}" if detail else f": {type(exc).__name__}"
            raise RuntimeError(
                f"TTS API request failed (HTTP {resp.status_code}){suffix}"
            ) from exc
        content = resp.content
        if not content:
            raise RuntimeError("TTS API returned empty audio")
        return content
