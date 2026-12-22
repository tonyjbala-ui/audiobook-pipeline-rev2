"""Minimal Incus REST client using the restricted VM-Manager client cert.

Uses only the standard library so the sandbox CLI does not add runtime
dependencies beyond the existing CLI requirements.
"""
from __future__ import annotations

import json
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from cli.vm.errors import VmError


class IncusError(VmError):
    """An Incus API call failed."""


class IncusNotFound(IncusError):
    """The requested Incus resource does not exist."""


class IncusClient:
    def __init__(
        self,
        url: str,
        cert_path: str | Path,
        key_path: str | Path,
        project: str,
        *,
        profile: str = "sandbox",
        image: str = "audiobook-sandbox-base",
        operation_timeout: float = 300.0,
        poll_interval: float = 1.0,
        request_timeout: float = 30.0,
    ) -> None:
        self.base_url = url.rstrip("/")
        self.project = project
        self.profile = profile
        self.image = image
        self.operation_timeout = operation_timeout
        self.poll_interval = poll_interval
        self.request_timeout = request_timeout
        self._context = ssl.create_default_context()
        self._context.check_hostname = False
        self._context.verify_mode = ssl.CERT_NONE
        cert = Path(cert_path).expanduser()
        key = Path(key_path).expanduser()
        for label, path in (("certificate", cert), ("private key", key)):
            if not path.is_file():
                raise IncusError(f"Incus client {label} not found: {path}")
        try:
            self._context.load_cert_chain(certfile=str(cert), keyfile=str(key))
        except (OSError, ssl.SSLError) as exc:
            raise IncusError(f"cannot load Incus client certificate: {exc}") from exc

    def _query(self, extra: dict | None = None) -> str:
        params = {"project": self.project}
        if extra:
            params.update(extra)
        return urllib.parse.urlencode(params)

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json", "Accept": "application/json"},
        )
        try:
            with urllib.request.urlopen(
                request, context=self._context, timeout=self.request_timeout
            ) as response:
                raw = response.read().decode() or "{}"
                payload = json.loads(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode(errors="replace")
            message = raw.strip()
            try:
                parsed = json.loads(raw) if raw else {}
                message = parsed.get("error") or parsed.get("message") or message
            except (ValueError, AttributeError):
                pass
            if exc.code == 404:
                raise IncusNotFound(f"{method} {path}: {message}") from exc
            raise IncusError(f"{method} {path}: HTTP {exc.code}: {message}") from exc
        except urllib.error.URLError as exc:
            raise IncusError(f"{method} {path}: {exc.reason}") from exc
        except (TimeoutError, OSError) as exc:
            raise IncusError(f"{method} {path}: {exc}") from exc
        if not isinstance(payload, dict):
            raise IncusError(f"{method} {path}: unexpected response")
        error = payload.get("error")
        if error or payload.get("error_code"):
            raise IncusError(f"{method} {path}: {error or 'unknown Incus error'}")
        return payload

    def _wait_operation(self, operation_url: str, timeout: float | None = None) -> dict:
        deadline = time.monotonic() + (
            self.operation_timeout if timeout is None else timeout
        )
        while True:
            payload = self._request("GET", operation_url)
            metadata = payload.get("metadata") or {}
            status_code = metadata.get("status_code")
            if status_code == 200:
                return metadata
            if status_code is not None and status_code >= 400:
                raise IncusError(
                    metadata.get("err")
                    or f"Incus operation failed (status {status_code})"
                )
            if time.monotonic() >= deadline:
                raise IncusError(f"timed out waiting for Incus operation {operation_url}")
            time.sleep(self.poll_interval)

    def _async(self, method: str, path: str, body: dict | None = None) -> dict:
        payload = self._request(method, path, body)
        operation = payload.get("operation")
        if payload.get("type") == "async" and operation:
            self._wait_operation(operation)
        return payload

    def _instance_path(self, name: str, suffix: str = "") -> str:
        quoted = urllib.parse.quote(name, safe="")
        return f"/1.0/instances/{quoted}{suffix}?{self._query()}"

    def create_instance(self, name: str, config: dict[str, str]) -> None:
        body: dict[str, Any] = {
            "name": name,
            "type": "virtual-machine",
            "profiles": [self.profile],
            "source": {"type": "image", "alias": self.image},
            "config": config,
        }
        self._async("POST", f"/1.0/instances?{self._query()}", body)

    def start_instance(self, name: str) -> None:
        self._async(
            "PUT",
            self._instance_path(name, "/state"),
            {"action": "start", "timeout": -1},
        )

    def instance_state(self, name: str) -> dict | None:
        try:
            payload = self._request("GET", self._instance_path(name, "/state"))
        except IncusNotFound:
            return None
        return payload.get("metadata")

    def get_instance(self, name: str) -> dict | None:
        try:
            payload = self._request("GET", self._instance_path(name))
        except IncusNotFound:
            return None
        return payload.get("metadata")

    def list_instances(self) -> list[dict]:
        path = f"/1.0/instances?{self._query({'recursion': '1'})}"
        payload = self._request("GET", path)
        items = payload.get("metadata") or []
        if not isinstance(items, list):
            raise IncusError("GET /1.0/instances: unexpected metadata")
        instances: list[dict] = []
        for item in items:
            if isinstance(item, dict):
                instances.append(item)
            elif isinstance(item, str):
                name = item.rstrip("/").rsplit("/", 1)[-1]
                detail = self.get_instance(urllib.parse.unquote(name))
                if detail:
                    instances.append(detail)
        return instances

    def stop_instance(self, name: str, *, timeout: int = 60, force: bool = True) -> None:
        state = self.instance_state(name)
        if not state:
            return
        if state.get("status_code") != 103 and state.get("status") != "Running":
            return
        try:
            self._async(
                "PUT",
                self._instance_path(name, "/state"),
                {"action": "stop", "timeout": timeout, "force": force},
            )
        except IncusError as exc:
            if "already stopped" not in str(exc).lower():
                raise

    def delete_instance(self, name: str) -> bool:
        if self.instance_state(name) is None:
            return False
        self.stop_instance(name)
        try:
            self._async("DELETE", self._instance_path(name))
        except IncusNotFound:
            return False
        return True
