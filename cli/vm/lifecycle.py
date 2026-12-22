"""Lifecycle operations for sandbox coordinator-worker VM pairs."""
from __future__ import annotations

import re
import secrets
import subprocess
import time
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from cli._flows.base import EXIT_FAILED, EXIT_OK
from cli.vm.client import IncusClient
from cli.vm.config import VmConfig
from cli.vm.errors import VmError, VmPrecondition
from cli.vm.leases import (
    InstanceRef,
    LeaseRecord,
    LeaseStore,
    format_utc,
    render_lease_user_data,
)

ROLES = ("coordinator", "worker")
_LEASE_RE = re.compile(r"^[0-9a-f]{8}$")
_INSTANCE_NAME_RE = re.compile(r"^lease-([0-9a-f]{8})-(coordinator|worker)$")
DEFAULT_RENEW_MINUTES = 60
MAX_ISSUE_LENGTH = 200
MAX_SESSION_LENGTH = 200
TOMBSTONE_RETENTION = timedelta(days=7)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass
class VmRuntime:
    config: VmConfig
    client: Any
    store: LeaseStore
    probe: Callable[[str], bool]
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], datetime] = utc_now
    monotonic: Callable[[], float] = time.monotonic


def make_ssh_probe(config: VmConfig) -> Callable[[str], bool]:
    def probe(address: str) -> bool:
        try:
            result = subprocess.run(
                [
                    "ssh",
                    "-i",
                    str(config.ssh_key_path),
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "IdentitiesOnly=yes",
                    "-o",
                    "StrictHostKeyChecking=no",
                    "-o",
                    "UserKnownHostsFile=/dev/null",
                    "-o",
                    "ConnectTimeout=5",
                    "-o",
                    "LogLevel=ERROR",
                    f"{config.ssh_user}@{address}",
                    "test -f /etc/audiobook/lease.json",
                ],
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    return probe


def default_runtime() -> VmRuntime:
    try:
        config = VmConfig.from_env()
    except ValueError as exc:
        raise VmError(str(exc)) from exc
    client = IncusClient(
        config.incus_url,
        config.incus_cert,
        config.incus_key,
        config.project,
        profile=config.profile,
        image=config.image,
        operation_timeout=config.operation_timeout_seconds,
    )
    return VmRuntime(
        config=config,
        client=client,
        store=LeaseStore(config.state_path),
        probe=make_ssh_probe(config),
    )


def _validate_issue(issue: Any) -> str:
    if not isinstance(issue, str) or not issue.strip():
        raise VmPrecondition("issue is required")
    value = issue.strip()
    if "\n" in value or "\r" in value or len(value) > MAX_ISSUE_LENGTH:
        raise VmPrecondition(
            f"issue must be a single line of at most {MAX_ISSUE_LENGTH} characters"
        )
    return value


def _validate_session(session: Any) -> str:
    value = (session or "").strip() if isinstance(session, str) else ""
    if "\n" in value or "\r" in value or len(value) > MAX_SESSION_LENGTH:
        raise VmPrecondition(
            f"session must be a single line of at most {MAX_SESSION_LENGTH} characters"
        )
    return value


def _validate_lease_id(lease_id: Any) -> str:
    if not isinstance(lease_id, str) or not _LEASE_RE.fullmatch(lease_id):
        raise VmPrecondition(f"invalid lease id: {lease_id!r}")
    return lease_id


def _validate_minutes(minutes: Any, config: VmConfig, default: int) -> int:
    value = default if minutes is None else minutes
    if isinstance(value, bool) or not isinstance(value, int):
        raise VmPrecondition("ttl minutes must be an integer")
    if value < 1 or value > config.max_ttl_minutes:
        raise VmPrecondition(
            f"ttl minutes must be between 1 and {config.max_ttl_minutes}"
        )
    return value


def _read_ssh_public_key(config: VmConfig) -> str:
    if not config.ssh_key_path.is_file():
        raise VmPrecondition(f"sandbox SSH private key not found: {config.ssh_key_path}")
    public_path = Path(str(config.ssh_key_path) + ".pub")
    try:
        lines = public_path.read_text().strip().splitlines()
    except OSError as exc:
        raise VmPrecondition(
            f"sandbox SSH public key not found: {public_path}"
        ) from exc
    if not lines or not lines[0].strip():
        raise VmPrecondition(f"sandbox SSH public key is empty: {public_path}")
    return lines[0].strip()


def _extract_ipv4(state: dict | None) -> str | None:
    if not state:
        return None
    network = state.get("network") or {}
    ordered = []
    for preferred in ("enp5s0", "eth0"):
        if preferred in network:
            ordered.append((preferred, network[preferred]))
    for iface, data in network.items():
        if iface in {"enp5s0", "eth0", "lo"}:
            continue
        if iface.startswith(("docker", "br-", "veth", "tailscale")):
            continue
        ordered.append((iface, data))
    for _iface, data in ordered:
        for address in (data or {}).get("addresses") or []:
            family = address.get("family")
            value = address.get("address")
            if family != "inet" or not value:
                continue
            if value.startswith(("127.", "169.254.")):
                continue
            return str(value)
    return None


def _wait_instance_ready(runtime: VmRuntime, name: str) -> str:
    deadline = runtime.monotonic() + runtime.config.ready_timeout_seconds
    last_address = None
    while True:
        state = runtime.client.instance_state(name)
        address = _extract_ipv4(state)
        if address:
            last_address = address
            if runtime.probe(address):
                return address
        if runtime.monotonic() >= deadline:
            raise VmError(
                f"VM {name} did not become SSH-ready within "
                f"{runtime.config.ready_timeout_seconds:g}s "
                f"(last address: {last_address or 'none'})"
            )
        runtime.sleep(runtime.config.poll_interval_seconds)


def _new_lease_id(leases: dict[str, LeaseRecord]) -> str:
    while True:
        lease_id = secrets.token_hex(4)
        if lease_id not in leases:
            return lease_id


def lease_payload(record: LeaseRecord) -> dict:
    return {
        "lease_id": record.lease_id,
        "issue": record.issue,
        "session": record.session,
        "status": record.status,
        "created_at": format_utc(record.created_at),
        "expires_at": format_utc(record.expires_at),
        "ttl_minutes": record.ttl_minutes,
        "ssh_user": record.ssh_user,
        "key_path": record.key_path,
        "instances": {
            role: {"name": ref.name, "address": ref.address}
            for role, ref in record.instances.items()
        },
    }


def _check_issue_scope(record: LeaseRecord, issue: str | None) -> None:
    if issue is None:
        return
    expected = _validate_issue(issue)
    if record.issue != expected:
        raise VmPrecondition(
            f"lease {record.lease_id} belongs to issue {record.issue!r}, not {expected!r}"
        )


def checkout_lease(
    runtime: VmRuntime,
    issue: str,
    ttl_minutes: int | None = None,
    session: str = "",
    messages: list[str] | None = None,
) -> dict:
    messages = messages if messages is not None else []
    issue = _validate_issue(issue)
    session = _validate_session(session)
    ttl = _validate_minutes(ttl_minutes, runtime.config, runtime.config.default_ttl_minutes)
    public_key = _read_ssh_public_key(runtime.config)

    with runtime.store.lock():
        leases = runtime.store.load()
        lease_id = _new_lease_id(leases)
        now = runtime.now()
        expires_at = now + timedelta(minutes=ttl)
        names = {role: f"lease-{lease_id}-{role}" for role in ROLES}

        configs: dict[str, dict[str, str]] = {}
        for role in ROLES:
            peer = "worker" if role == "coordinator" else "coordinator"
            user_data = render_lease_user_data(
                lease_id=lease_id,
                issue=issue,
                session=session,
                role=role,
                instance_name=names[role],
                peer_instance=names[peer],
                expires_at=expires_at,
                image=runtime.config.image,
                ssh_public_key=public_key,
            )
            configs[role] = {
                "cloud-init.user-data": user_data,
                "user.audiobook.lease_id": lease_id,
                "user.audiobook.role": role,
                "user.audiobook.issue": issue,
                "user.audiobook.session": session,
                "user.audiobook.expires_at": format_utc(expires_at),
            }

        try:
            for role in ROLES:
                runtime.client.create_instance(names[role], configs[role])
            for role in ROLES:
                runtime.client.start_instance(names[role])
            addresses = {
                role: _wait_instance_ready(runtime, names[role]) for role in ROLES
            }
            record = LeaseRecord(
                lease_id=lease_id,
                issue=issue,
                session=session,
                status="active",
                created_at=now,
                expires_at=expires_at,
                ttl_minutes=ttl,
                ssh_user=runtime.config.ssh_user,
                key_path=str(runtime.config.ssh_key_path),
                instances={
                    role: InstanceRef(
                        name=names[role], address=addresses[role]
                    )
                    for role in ROLES
                },
            )
            leases[lease_id] = record
            runtime.store.save(leases)
        except Exception as exc:
            cleanup_errors = []
            for role in reversed(ROLES):
                try:
                    runtime.client.delete_instance(names[role])
                except Exception as cleanup_exc:  # noqa: BLE001 - best-effort cleanup
                    cleanup_errors.append(f"{names[role]}: {cleanup_exc}")
            message = str(exc)
            if cleanup_errors:
                message += "; cleanup failed: " + "; ".join(cleanup_errors)
            code = exc.code if isinstance(exc, VmError) else EXIT_FAILED
            raise VmError(message, code) from exc

    messages.append(f"lease {lease_id} checked out for {issue} until {format_utc(expires_at)}")
    for role in ROLES:
        ref = record.instances[role]
        messages.append(f"{role}: {ref.name} {ref.address}")
    messages.append(
        f"ssh: ssh -i {runtime.config.ssh_key_path} {runtime.config.ssh_user}@{record.instances['coordinator'].address}"
    )
    return {"code": EXIT_OK, "lease": lease_payload(record)}


def renew_lease(
    runtime: VmRuntime,
    lease_id: str,
    minutes: int | None = None,
    issue: str | None = None,
    messages: list[str] | None = None,
) -> dict:
    messages = messages if messages is not None else []
    lease_id = _validate_lease_id(lease_id)
    extension = _validate_minutes(minutes, runtime.config, DEFAULT_RENEW_MINUTES)
    with runtime.store.lock():
        leases = runtime.store.load()
        record = leases.get(lease_id)
        if record is None:
            raise VmPrecondition(f"unknown lease: {lease_id}")
        _check_issue_scope(record, issue)
        if record.status != "active":
            raise VmPrecondition(f"lease {lease_id} is {record.status}, not active")
        now = runtime.now()
        if record.expires_at <= now:
            raise VmPrecondition(
                f"lease {lease_id} expired at {format_utc(record.expires_at)}; release or reconcile it"
            )
        renewed = replace(
            record, expires_at=record.expires_at + timedelta(minutes=extension)
        )
        leases[lease_id] = renewed
        runtime.store.save(leases)
    messages.append(
        f"lease {lease_id} renewed for {extension} minutes; expires {format_utc(renewed.expires_at)}"
    )
    return {"code": EXIT_OK, "lease": lease_payload(renewed)}


def release_lease(
    runtime: VmRuntime,
    lease_id: str,
    issue: str | None = None,
    messages: list[str] | None = None,
) -> dict:
    messages = messages if messages is not None else []
    lease_id = _validate_lease_id(lease_id)
    with runtime.store.lock():
        leases = runtime.store.load()
        record = leases.get(lease_id)
        if record is None:
            raise VmPrecondition(f"unknown lease: {lease_id}")
        _check_issue_scope(record, issue)
        if record.status == "released":
            messages.append(f"lease {lease_id} already released")
            return {"code": EXIT_OK, "lease": lease_payload(record)}
        for role in ROLES:
            ref = record.instances.get(role)
            if ref:
                runtime.client.delete_instance(ref.name)
        released = replace(
            record, status="released", closed_at=runtime.now()
        )
        leases[lease_id] = released
        runtime.store.save(leases)
    messages.append(f"lease {lease_id} released; VMs deleted and not reused")
    return {"code": EXIT_OK, "lease": lease_payload(released)}


def _instance_lease_id(instance: dict) -> str | None:
    config = instance.get("config") or {}
    lease_id = config.get("user.audiobook.lease_id")
    if isinstance(lease_id, str) and _LEASE_RE.fullmatch(lease_id):
        return lease_id
    name = instance.get("name")
    if isinstance(name, str):
        match = _INSTANCE_NAME_RE.fullmatch(name)
        if match:
            return match.group(1)
    return None


def reconcile_leases(
    runtime: VmRuntime,
    messages: list[str] | None = None,
) -> dict:
    messages = messages if messages is not None else []
    with runtime.store.lock():
        leases = runtime.store.load()
        now = runtime.now()
        expired_leases: list[str] = []
        purged: list[str] = []

        for lease_id in sorted(leases):
            record = leases[lease_id]
            if record.status != "active" or record.expires_at > now:
                continue
            for role in ROLES:
                ref = record.instances.get(role)
                if ref and runtime.client.delete_instance(ref.name):
                    purged.append(ref.name)
            leases[lease_id] = replace(
                record, status="expired", closed_at=now
            )
            expired_leases.append(lease_id)

        active_ids = {
            lease_id
            for lease_id, record in leases.items()
            if record.status == "active"
        }
        for instance in runtime.client.list_instances():
            name = instance.get("name")
            if not isinstance(name, str) or not name:
                continue
            lease_id = _instance_lease_id(instance)
            if lease_id is None or lease_id in active_ids:
                continue
            if runtime.client.delete_instance(name):
                purged.append(name)

        cutoff = now - TOMBSTONE_RETENTION
        pruned = []
        for lease_id in list(leases):
            record = leases[lease_id]
            if (
                record.status != "active"
                and record.closed_at is not None
                and record.closed_at <= cutoff
            ):
                del leases[lease_id]
                pruned.append(lease_id)

        runtime.store.save(leases)
        active_count = len(active_ids)

    messages.append(
        f"reconcile: expired {len(expired_leases)} lease(s), "
        f"purged {len(purged)} instance(s), {active_count} active lease(s)"
    )
    return {
        "code": EXIT_OK,
        "reconcile": {
            "expired_leases": sorted(expired_leases),
            "purged_instances": sorted(purged),
            "pruned_leases": sorted(pruned),
            "active_leases": active_count,
        },
    }
