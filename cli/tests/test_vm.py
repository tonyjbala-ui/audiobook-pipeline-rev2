from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import cli.main as cli_main
from cli._flows.base import EXIT_FAILED, EXIT_OK, EXIT_PRECONDITION
from cli.vm import VmRuntime
from cli.vm.client import IncusError
from cli.vm.config import VmConfig
from cli.vm.errors import VmError, VmPrecondition
from cli.vm.leases import LeaseStore
from cli.vm.lifecycle import (
    checkout_lease,
    reconcile_leases,
    release_lease,
    renew_lease,
)

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs) -> None:
        self.now = self.now + timedelta(**kwargs)


class FakeIncus:
    def __init__(self, *, fail_start_role: str | None = None) -> None:
        self.instances: dict[str, dict] = {}
        self.calls: list[tuple] = []
        self.next_ip = 10
        self.fail_start_role = fail_start_role

    def create_instance(self, name: str, config: dict) -> None:
        self.calls.append(("create", name, dict(config)))
        if name in self.instances:
            raise IncusError(f"instance already exists: {name}")
        self.instances[name] = {
            "name": name,
            "config": dict(config),
            "status": "Stopped",
            "address": None,
        }

    def start_instance(self, name: str) -> None:
        self.calls.append(("start", name))
        instance = self.instances.get(name)
        if instance is None:
            raise IncusError(f"unknown instance: {name}")
        if self.fail_start_role and name.endswith("-" + self.fail_start_role):
            raise IncusError(f"failed to start {name}")
        self.next_ip += 1
        instance["status"] = "Running"
        instance["address"] = f"10.78.0.{self.next_ip}"

    def instance_state(self, name: str):
        instance = self.instances.get(name)
        if instance is None:
            return None
        if instance["status"] != "Running":
            return {"status": instance["status"], "status_code": 102, "network": {}}
        return {
            "status": "Running",
            "status_code": 103,
            "network": {
                "docker0": {
                    "addresses": [{"family": "inet", "address": "172.17.0.1"}]
                },
                "enp5s0": {
                    "addresses": [
                        {"family": "inet", "address": instance["address"]}
                    ]
                },
                "lo": {
                    "addresses": [{"family": "inet", "address": "127.0.0.1"}]
                },
            },
        }

    def delete_instance(self, name: str) -> bool:
        self.calls.append(("delete", name))
        return self.instances.pop(name, None) is not None

    def list_instances(self) -> list[dict]:
        return [
            {"name": name, "config": dict(instance["config"]), "status": instance["status"]}
            for name, instance in self.instances.items()
        ]


def _runtime(
    tmp_path: Path,
    *,
    client: FakeIncus | None = None,
    clock: Clock | None = None,
    probe=None,
    ready_timeout: float = 30.0,
) -> VmRuntime:
    key_path = tmp_path / "id_audiobook_sandbox"
    key_path.write_text("dummy-private-key\n")
    Path(str(key_path) + ".pub").write_text(
        "ssh-ed25519 AAAATESTKEY opencode-sandbox\n"
    )
    config = VmConfig(
        ssh_key_path=key_path,
        state_path=tmp_path / "state" / "leases.json",
        ready_timeout_seconds=ready_timeout,
        poll_interval_seconds=0.001,
    )
    return VmRuntime(
        config=config,
        client=client or FakeIncus(),
        store=LeaseStore(config.state_path),
        probe=probe if probe is not None else (lambda address: True),
        sleep=lambda _seconds: None,
        now=clock or Clock(NOW),
    )


def test_checkout_creates_pair_with_labels_and_cloud_init(tmp_path):
    runtime = _runtime(tmp_path)
    messages = []
    payload = checkout_lease(
        runtime, "#123", ttl_minutes=90, session="session-1", messages=messages
    )

    assert payload["code"] == EXIT_OK
    lease = payload["lease"]
    assert lease["issue"] == "#123"
    assert lease["session"] == "session-1"
    assert lease["status"] == "active"
    assert lease["expires_at"] == "2026-12-22T13:30:00Z"
    assert lease["ssh_user"] == "agent"
    assert lease["key_path"] == str(runtime.config.ssh_key_path)
    lease_id = lease["lease_id"]
    assert len(lease_id) == 8
    assert lease["instances"]["coordinator"]["name"] == f"lease-{lease_id}-coordinator"
    assert lease["instances"]["worker"]["name"] == f"lease-{lease_id}-worker"
    assert lease["instances"]["coordinator"]["address"] == "10.78.0.11"
    assert lease["instances"]["worker"]["address"] == "10.78.0.12"
    assert set(runtime.client.instances) == {
        f"lease-{lease_id}-coordinator",
        f"lease-{lease_id}-worker",
    }

    coordinator = runtime.client.instances[f"lease-{lease_id}-coordinator"]
    assert coordinator["config"]["user.audiobook.lease_id"] == lease_id
    assert coordinator["config"]["user.audiobook.role"] == "coordinator"
    assert coordinator["config"]["user.audiobook.issue"] == "#123"
    assert coordinator["config"]["user.audiobook.expires_at"] == "2026-12-22T13:30:00Z"

    user_data = yaml.safe_load(coordinator["config"]["cloud-init.user-data"])
    assert user_data["hostname"] == f"lease-{lease_id}-coordinator"
    assert user_data["preserve_hostname"] is False
    assert user_data["users"][0]["name"] == "agent"
    assert (
        user_data["users"][0]["ssh_authorized_keys"][0]
        == "ssh-ed25519 AAAATESTKEY opencode-sandbox"
    )
    lease_file = user_data["write_files"][0]
    assert lease_file["path"] == "/etc/audiobook/lease.json"
    metadata = json.loads(lease_file["content"])
    assert metadata["lease_id"] == lease_id
    assert metadata["role"] == "coordinator"
    assert metadata["peer"] == f"lease-{lease_id}-worker"
    assert metadata["issue"] == "#123"
    assert metadata["expires_at"] == "2026-12-22T13:30:00Z"

    stored = runtime.store.load()
    assert stored[lease_id].status == "active"
    assert any("checked out" in line for line in messages)
    assert any("coordinator:" in line for line in messages)


def test_checkout_cleans_up_when_start_fails(tmp_path):
    client = FakeIncus(fail_start_role="worker")
    runtime = _runtime(tmp_path, client=client)

    with pytest.raises(VmError, match="failed to start") as exc_info:
        checkout_lease(runtime, "#9")

    assert exc_info.value.code == EXIT_FAILED
    assert client.instances == {}
    assert runtime.store.load() == {}
    assert any(call[0] == "delete" for call in client.calls)


def test_checkout_cleans_up_when_ssh_never_becomes_ready(tmp_path):
    client = FakeIncus()
    runtime = _runtime(
        tmp_path, client=client, probe=lambda address: False, ready_timeout=0
    )

    with pytest.raises(VmError, match="did not become SSH-ready"):
        checkout_lease(runtime, "#9")

    assert client.instances == {}
    assert runtime.store.load() == {}


def test_checkout_rejects_invalid_requests(tmp_path):
    runtime = _runtime(tmp_path)
    with pytest.raises(VmPrecondition, match="issue is required"):
        checkout_lease(runtime, "  ")
    with pytest.raises(VmPrecondition, match="between 1 and"):
        checkout_lease(runtime, "#1", ttl_minutes=0)
    with pytest.raises(VmPrecondition, match="single line"):
        checkout_lease(runtime, "#1\nhostname: evil")


def test_renew_extends_expiry_and_enforces_issue_scope(tmp_path):
    clock = Clock(NOW)
    runtime = _runtime(tmp_path, clock=clock)
    lease_id = checkout_lease(runtime, "#7", ttl_minutes=30)["lease"]["lease_id"]

    payload = renew_lease(runtime, lease_id, minutes=45, issue="#7")
    assert payload["code"] == EXIT_OK
    assert payload["lease"]["expires_at"] == "2026-12-22T13:15:00Z"

    with pytest.raises(VmPrecondition, match="belongs to issue"):
        renew_lease(runtime, lease_id, minutes=10, issue="#8")

    clock.advance(minutes=120)
    with pytest.raises(VmPrecondition, match="expired"):
        renew_lease(runtime, lease_id, minutes=10, issue="#7")


def test_release_deletes_pair_and_is_idempotent(tmp_path):
    runtime = _runtime(tmp_path)
    lease_id = checkout_lease(runtime, "#5")["lease"]["lease_id"]
    names = set(runtime.client.instances)
    assert len(names) == 2

    payload = release_lease(runtime, lease_id, issue="#5")
    assert payload["code"] == EXIT_OK
    assert payload["lease"]["status"] == "released"
    assert runtime.client.instances == {}
    assert runtime.store.load()[lease_id].status == "released"

    delete_calls = [call for call in runtime.client.calls if call[0] == "delete"]
    again = release_lease(runtime, lease_id, issue="#5")
    assert again["code"] == EXIT_OK
    assert again["lease"]["status"] == "released"
    assert len([call for call in runtime.client.calls if call[0] == "delete"]) == len(
        delete_calls
    )

    with pytest.raises(VmPrecondition, match="unknown lease"):
        release_lease(runtime, "deadbeef")
    with pytest.raises(VmPrecondition, match="invalid lease id"):
        release_lease(runtime, "not-a-lease")
    with pytest.raises(VmPrecondition, match="belongs to issue"):
        release_lease(runtime, lease_id, issue="#6")


def test_reconcile_expires_leases_and_purges_orphans(tmp_path):
    clock = Clock(NOW)
    runtime = _runtime(tmp_path, clock=clock)
    active = checkout_lease(runtime, "#1", ttl_minutes=120)["lease"]
    expiring = checkout_lease(runtime, "#2", ttl_minutes=1)["lease"]

    clock.advance(minutes=2)
    runtime.client.create_instance(
        "lease-1234abcd-coordinator",
        {
            "user.audiobook.lease_id": "1234abcd",
            "user.audiobook.role": "coordinator",
        },
    )
    runtime.client.create_instance("manual-vm", {})

    payload = reconcile_leases(runtime)
    report = payload["reconcile"]
    assert payload["code"] == EXIT_OK
    assert report["expired_leases"] == [expiring["lease_id"]]
    assert report["active_leases"] == 1
    assert "lease-1234abcd-coordinator" in report["purged_instances"]
    assert expiring["instances"]["coordinator"]["name"] in report["purged_instances"]
    assert expiring["instances"]["worker"]["name"] in report["purged_instances"]

    remaining = set(runtime.client.instances)
    assert active["instances"]["coordinator"]["name"] in remaining
    assert active["instances"]["worker"]["name"] in remaining
    assert "manual-vm" in remaining
    stored = runtime.store.load()
    assert stored[active["lease_id"]].status == "active"
    assert stored[expiring["lease_id"]].status == "expired"


def test_cli_vm_checkout_emits_json_payload(tmp_path, capsys):
    runtime = _runtime(tmp_path)
    code = cli_main.main(
        ["--json", "vm", "checkout", "--issue", "#42", "--ttl-minutes", "30"],
        host=object(),
        api=object(),
        transport=object(),
        vm_runtime=runtime,
    )
    assert code == EXIT_OK
    payload = json.loads(capsys.readouterr().out)
    assert payload["code"] == EXIT_OK
    assert payload["lease"]["issue"] == "#42"
    assert payload["lease"]["expires_at"] == "2026-12-22T12:30:00Z"

    code = cli_main.main(
        ["vm", "release", "--lease-id", "not-a-lease"],
        host=object(),
        api=object(),
        transport=object(),
        vm_runtime=runtime,
    )
    assert code == EXIT_PRECONDITION
