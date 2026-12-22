"""Configuration for the repository-owned sandbox VM lifecycle."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_INCUS_URL = "https://100.64.0.9:8443"
DEFAULT_PROJECT = "sandbox"
DEFAULT_PROFILE = "sandbox"
DEFAULT_IMAGE = "audiobook-sandbox-base"
DEFAULT_SSH_USER = "agent"
DEFAULT_TTL_MINUTES = 120
MAX_TTL_MINUTES = 1440


@dataclass(frozen=True)
class VmConfig:
    project: str = DEFAULT_PROJECT
    profile: str = DEFAULT_PROFILE
    image: str = DEFAULT_IMAGE
    ssh_user: str = DEFAULT_SSH_USER
    ssh_key_path: Path = Path("~/.ssh/id_audiobook_sandbox")
    state_path: Path = Path("~/.local/state/audiobook-sandbox/leases.json")
    incus_url: str = DEFAULT_INCUS_URL
    incus_cert: Path = Path("~/.config/opencode/incus/vm-manager.crt")
    incus_key: Path = Path("~/.config/opencode/incus/vm-manager.key")
    default_ttl_minutes: int = DEFAULT_TTL_MINUTES
    max_ttl_minutes: int = MAX_TTL_MINUTES
    ready_timeout_seconds: float = 180.0
    poll_interval_seconds: float = 3.0
    operation_timeout_seconds: float = 300.0

    @classmethod
    def from_env(cls) -> "VmConfig":
        home = Path.home()
        state_default = home / ".local" / "state" / "audiobook-sandbox" / "leases.json"
        xdg_state = os.environ.get("XDG_STATE_HOME")
        if xdg_state:
            state_default = Path(xdg_state) / "audiobook-sandbox" / "leases.json"

        def env_path(name: str, default: Path) -> Path:
            value = os.environ.get(name)
            return Path(value).expanduser() if value else default

        def env_float(name: str, default: float) -> float:
            value = os.environ.get(name)
            if not value:
                return default
            try:
                return float(value)
            except ValueError as exc:
                raise ValueError(f"{name} must be a number: {value!r}") from exc

        return cls(
            project=os.environ.get("AUDIOBOOK_VM_INCUS_PROJECT", DEFAULT_PROJECT),
            profile=os.environ.get("AUDIOBOOK_VM_INCUS_PROFILE", DEFAULT_PROFILE),
            image=os.environ.get("AUDIOBOOK_VM_IMAGE", DEFAULT_IMAGE),
            ssh_user=os.environ.get("AUDIOBOOK_VM_SSH_USER", DEFAULT_SSH_USER),
            ssh_key_path=env_path(
                "AUDIOBOOK_VM_SSH_KEY", home / ".ssh" / "id_audiobook_sandbox"
            ),
            state_path=env_path("AUDIOBOOK_VM_STATE", state_default),
            incus_url=os.environ.get("AUDIOBOOK_VM_INCUS_URL", DEFAULT_INCUS_URL),
            incus_cert=env_path(
                "AUDIOBOOK_VM_INCUS_CERT",
                home / ".config" / "opencode" / "incus" / "vm-manager.crt",
            ),
            incus_key=env_path(
                "AUDIOBOOK_VM_INCUS_KEY",
                home / ".config" / "opencode" / "incus" / "vm-manager.key",
            ),
            ready_timeout_seconds=env_float("AUDIOBOOK_VM_READY_TIMEOUT", 180.0),
            poll_interval_seconds=env_float("AUDIOBOOK_VM_POLL_INTERVAL", 3.0),
            operation_timeout_seconds=env_float("AUDIOBOOK_VM_OP_TIMEOUT", 300.0),
        )
