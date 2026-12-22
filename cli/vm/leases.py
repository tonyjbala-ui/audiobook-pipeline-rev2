"""Lease records, persistent state, and per-lease cloud-init rendering."""
from __future__ import annotations

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from cli.vm.errors import VmError


def format_utc(value: datetime) -> str:
    value = value.astimezone(timezone.utc).replace(microsecond=0)
    return value.isoformat().replace("+00:00", "Z")


def parse_utc(value: str) -> datetime:
    if not isinstance(value, str) or not value:
        raise VmError(f"invalid lease timestamp: {value!r}")
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise VmError(f"invalid lease timestamp: {value!r}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


@dataclass(frozen=True)
class InstanceRef:
    name: str
    address: str

    def to_dict(self) -> dict[str, str]:
        return {"name": self.name, "address": self.address}

    @classmethod
    def from_dict(cls, raw: dict) -> "InstanceRef":
        if not isinstance(raw, dict):
            raise VmError("lease state is corrupt: instance must be an object")
        name = raw.get("name")
        address = raw.get("address")
        if not isinstance(name, str) or not name or not isinstance(address, str):
            raise VmError("lease state is corrupt: invalid instance record")
        return cls(name=name, address=address)


@dataclass(frozen=True)
class LeaseRecord:
    lease_id: str
    issue: str
    session: str
    status: str
    created_at: datetime
    expires_at: datetime
    ttl_minutes: int
    ssh_user: str
    key_path: str
    instances: dict[str, InstanceRef] = field(default_factory=dict)
    closed_at: datetime | None = None

    def to_dict(self) -> dict:
        return {
            "lease_id": self.lease_id,
            "issue": self.issue,
            "session": self.session,
            "status": self.status,
            "created_at": format_utc(self.created_at),
            "expires_at": format_utc(self.expires_at),
            "ttl_minutes": self.ttl_minutes,
            "ssh_user": self.ssh_user,
            "key_path": self.key_path,
            "instances": {
                role: instance.to_dict() for role, instance in self.instances.items()
            },
            "closed_at": format_utc(self.closed_at) if self.closed_at else None,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "LeaseRecord":
        if not isinstance(raw, dict):
            raise VmError("lease state is corrupt: lease must be an object")
        required = (
            "lease_id",
            "issue",
            "session",
            "status",
            "created_at",
            "expires_at",
            "ttl_minutes",
            "ssh_user",
            "key_path",
            "instances",
        )
        missing = [key for key in required if key not in raw]
        if missing:
            raise VmError(
                "lease state is corrupt: missing " + ", ".join(sorted(missing))
            )
        if raw["status"] not in {"active", "released", "expired"}:
            raise VmError(f"lease state is corrupt: bad status {raw['status']!r}")
        if not isinstance(raw["instances"], dict):
            raise VmError("lease state is corrupt: instances must be an object")
        instances = {
            str(role): InstanceRef.from_dict(value)
            for role, value in raw["instances"].items()
        }
        ttl = raw["ttl_minutes"]
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1:
            raise VmError("lease state is corrupt: invalid ttl_minutes")
        return cls(
            lease_id=str(raw["lease_id"]),
            issue=str(raw["issue"]),
            session=str(raw["session"]),
            status=str(raw["status"]),
            created_at=parse_utc(raw["created_at"]),
            expires_at=parse_utc(raw["expires_at"]),
            ttl_minutes=ttl,
            ssh_user=str(raw["ssh_user"]),
            key_path=str(raw["key_path"]),
            instances=instances,
            closed_at=parse_utc(raw["closed_at"]) if raw.get("closed_at") else None,
        )


class LeaseStore:
    """JSON lease store with an exclusive lock around read-modify-write."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path).expanduser()
        self.lock_path = self.path.with_name(self.path.name + ".lock")

    @contextmanager
    def lock(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with open(self.lock_path, "a+") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def load(self) -> dict[str, LeaseRecord]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            raise VmError(f"cannot read lease state {self.path}: {exc}") from exc
        if not isinstance(raw, dict) or raw.get("version") != 1:
            raise VmError(f"unsupported lease state format in {self.path}")
        leases_raw = raw.get("leases")
        if not isinstance(leases_raw, dict):
            raise VmError(f"lease state is corrupt: {self.path}")
        leases = {}
        for lease_id, record_raw in leases_raw.items():
            record = LeaseRecord.from_dict(record_raw)
            if record.lease_id != lease_id:
                raise VmError(
                    f"lease state is corrupt: key {lease_id!r} does not match lease_id {record.lease_id!r}"
                )
            leases[lease_id] = record
        return leases

    def save(self, leases: dict[str, LeaseRecord]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        payload = {
            "version": 1,
            "leases": {
                lease_id: record.to_dict() for lease_id, record in leases.items()
            },
        }
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent), prefix=".leases-", suffix=".tmp"
        )
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(tmp_name, self.path)
            os.chmod(self.path, 0o600)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise


def render_lease_user_data(
    *,
    lease_id: str,
    issue: str,
    session: str,
    role: str,
    instance_name: str,
    peer_instance: str,
    expires_at: datetime,
    image: str,
    ssh_public_key: str,
) -> str:
    """Render minimal per-lease cloud-init for a pair member.

    The golden image already contains the agent user and tooling; this only
    sets identity, lease metadata, and the accepted sandbox public key.
    """
    metadata = {
        "lease_id": lease_id,
        "issue": issue,
        "session": session,
        "role": role,
        "instance": instance_name,
        "peer": peer_instance,
        "expires_at": format_utc(expires_at),
        "image": image,
    }
    content = json.dumps(metadata, indent=2, sort_keys=True)
    indented = "\n".join("      " + line for line in content.splitlines())
    return (
        "#cloud-config\n"
        f"hostname: {instance_name}\n"
        "preserve_hostname: false\n"
        "users:\n"
        "  - name: agent\n"
        "    gecos: Sandbox Agent\n"
        "    groups: [sudo, docker]\n"
        "    sudo: \"ALL=(ALL) NOPASSWD:ALL\"\n"
        "    shell: /bin/bash\n"
        "    lock_passwd: true\n"
        "    ssh_authorized_keys:\n"
        f"      - {json.dumps(ssh_public_key)}\n"
        "ssh_pwauth: false\n"
        "disable_root: true\n"
        "write_files:\n"
        "  - path: /etc/audiobook/lease.json\n"
        "    owner: root:root\n"
        "    permissions: '0644'\n"
        "    content: |\n"
        f"{indented}\n"
    )
