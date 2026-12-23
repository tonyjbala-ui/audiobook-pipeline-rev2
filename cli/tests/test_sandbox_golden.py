"""Golden-image config must give default Docker builds IPv6 internet (#300)."""

from __future__ import annotations

import json
from pathlib import Path

import yaml

TEMPLATE = Path(__file__).resolve().parents[2] / "sandbox" / "golden" / "cloud-init.yaml.tmpl"


def _rendered() -> tuple[dict, str]:
    text = TEMPLATE.read_text().replace("__SANDBOX_SSH_PUBLIC_KEY__", "ssh-ed25519 AAAA test")
    return yaml.safe_load(text), text


def test_docker_daemon_json_enables_ipv6_bridge():
    data, _ = _rendered()
    entry = next(e for e in data["write_files"] if e["path"] == "/etc/docker/daemon.json")
    config = json.loads(entry["content"])
    assert config["ipv6"] is True
    assert config["ip6tables"] is True
    assert config["experimental"] is True
    assert config["fixed-cidr-v6"].endswith("/64")


def test_docker_starts_after_daemon_json_is_written():
    data, text = _rendered()
    assert "systemctl enable --now docker" in text
    assert data["runcmd"]
    assert "ssh_pwauth: false" in text
