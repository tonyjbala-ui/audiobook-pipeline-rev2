"""Systemd unit/task definitions and the host file staging for both roles.

These functions write to the host prefix, which is why they are separated
from the pure config helpers in :mod:`cli._flows.config`.
"""
from __future__ import annotations

import yaml

from cli._flows.base import (
    RECORD_HARDWARE,
    SUPERVISOR_IMAGE,
    _copy_tree,
    _repo_root,
    _write_node_build_files,
)
from cli._flows.config import (
    apply_endpoints_to_config_yaml,
    apply_working_hours_to_config_yaml,
    working_hours_from_state,
)


def _install_coordinator_files(host, prefix: str, state: dict) -> None:
    root = _repo_root()
    compose = (root / "deploy" / "docker-compose.dev.yml").read_text()
    compose = compose.replace("context: ..", "context: .").replace(
        "dockerfile: deploy/coordinator.Dockerfile",
        "dockerfile: coordinator.Dockerfile",
    )
    bind = state.get("redis_bind") or "127.0.0.1"
    compose = compose.replace('      - "127.0.0.1:6379:6379"', f'      - "{bind}:6379:6379"')
    # #293: the API port follows the host nodes use to reach the coordinator
    # (the api_url host), mirroring the Redis bind treatment. Loopback
    # advertise keeps the dev stand loopback-only; a private-IP api_url opens
    # the API on that address only.
    api_host = (state.get("api_url") or "").split("//", 1)[-1].split("/", 1)[0]
    api_host = api_host.rsplit(":", 1)[0] if ":" in api_host else api_host
    if api_host:
        compose = compose.replace('      - "127.0.0.1:8000:8000"', f'      - "{api_host}:8000:8000"')
    host.write(prefix + "/docker-compose.dev.yml", compose)
    host.write(prefix + "/coordinator.Dockerfile", (root / "deploy" / "coordinator.Dockerfile").read_text())
    _copy_tree(host, root / "coordinator", prefix + "/coordinator")
    # #126: coordinator.Dockerfile COPYs package_contract into the image
    # (the admission gate imports it); PYTHONPATH is /opt/audiobook.
    _copy_tree(host, root / "package_contract", prefix + "/package_contract")
    # #146: coordinator.Dockerfile COPYs schemas (jobs.py loads
    # /opt/audiobook/schemas/job.json at import time). Without this copy the
    # installed-prefix image build fails on COPY schemas: not found.
    _copy_tree(host, root / "schemas", prefix + "/schemas")
    # #303: coordinator.Dockerfile COPYs recipe/ so the coordinator can load
    # and serve the recipe/voice manifest at /api/v1/recipes.
    _copy_tree(host, root / "recipe", prefix + "/recipe")
    host.write(prefix + "/config/coordinator.yaml", (root / "config" / "coordinator.yaml").read_text())


def _install_supervisor_files(host, prefix: str, state: dict | None = None) -> None:
    root = _repo_root()
    _write_node_build_files(host, root, prefix)
    host.write(prefix + "/record-hardware.sh", RECORD_HARDWARE)
    _copy_tree(host, root / "supervisor", prefix + "/supervisor")
    _copy_tree(host, root / "worker", prefix + "/worker")
    # #126: worker images COPY package_contract (the prep worker imports it).
    _copy_tree(host, root / "package_contract", prefix + "/package_contract")
    coordinator_url = (state or {}).get("coordinator_url") or ""
    redis_cfg = (state or {}).get("redis") or {}
    if isinstance(redis_cfg, str):
        redis_cfg = {"host": redis_cfg}
    redis_host = str(redis_cfg.get("host") or "") if isinstance(redis_cfg, dict) else ""
    supervisor_yaml = (root / "config" / "supervisor.yaml").read_text()
    prep_yaml = (root / "config" / "worker-prep.yaml").read_text()
    tts_yaml = (root / "config" / "worker-tts.yaml").read_text()
    supervisor_yaml = apply_endpoints_to_config_yaml(supervisor_yaml, coordinator_url, redis_host)
    prep_yaml = apply_endpoints_to_config_yaml(prep_yaml, coordinator_url, redis_host)
    tts_yaml = apply_endpoints_to_config_yaml(tts_yaml, coordinator_url, redis_host)
    # #319: state's working_hours must reach the rendered file — the repo
    # template ships enabled: true (22:00-08:00 America/New_York) while
    # install state says disabled. State queues are enforced by the
    # coordinator's allowed_queues/effective_queues, and node.mode is not a
    # state-file field; coordinator_ca_file reaches the supervisor via
    # node.env (COORDINATOR_CA_FILE) and redis.port via REDIS_PORT env
    # expansion in config/supervisor.yaml.
    # #327: LLM endpoints are coordinator-owned and delivered on job claim;
    # neither supervisor.yaml nor node.env carries LLM credentials.
    host.write(
        prefix + "/config/supervisor.yaml",
        apply_working_hours_to_config_yaml(supervisor_yaml, state),
    )
    # Worker YAML copies carry no `llm:` block.
    host.write(prefix + "/config/worker-prep.yaml", prep_yaml)
    host.write(prefix + "/config/worker-tts.yaml", tts_yaml)
    _copy_tree(host, root / "recipe", prefix + "/recipe")


def _supervisor_hours_stale(host, prefix: str, state: dict | None) -> bool:
    """True when the installed supervisor.yaml disagrees with state's window (#319).

    node.env already carries HOURS_*, but env alone cannot see an install
    rendered before #319 — or one hand-edited back to the template window —
    so install/apply compare the rendered block itself instead of trusting
    the env diff. State wins: it is the source of truth for working hours.
    """
    text = host.read(prefix + "/config/supervisor.yaml")
    if not isinstance(text, str):
        return True
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return True
    current = data.get("working_hours") if isinstance(data, dict) else None
    return current != working_hours_from_state(state)


def _coordinator_unit(prefix: str, docker_desktop_wsl2: bool = False) -> str:
    # [Unit]/[Install] match the unit style actually installed on the drill
    # host (192.168.1.201, hand-written 2026-12-03): the generator must emit
    # an enableable unit, because RealHost.install_unit ends with
    # `systemctl enable --now` — which fails outright without [Install] —
    # and reboot tolerance (#146) needs WantedBy=multi-user.target. The
    # docker ordering is what makes a cold boot deterministic on native
    # Linux: Requires=docker.service guarantees the daemon starts before this
    # oneshot compose start (it has no restart), and the restart:
    # unless-stopped policies in the compose file keep the stack alive
    # afterwards. Docker Desktop on WSL2 has no docker.service unit, so there
    # the ordering weakens to Wants= and the unit still starts (#349).
    if docker_desktop_wsl2:
        docker_deps = "After=docker.service network-online.target\nWants=docker.service network-online.target\n"
    else:
        docker_deps = "After=docker.service network-online.target\nRequires=docker.service\nWants=network-online.target\n"
    return (
        "[Unit]\n"
        "Description=Audiobook Pipeline Coordinator (rev2)\n"
        + docker_deps
        + "\n"
        "[Service]\n"
        "Type=oneshot\n"
        "RemainAfterExit=yes\n"
        f"ExecStart=docker compose -f {prefix}/docker-compose.dev.yml up -d --build\n"
        f"ExecStop=docker compose -f {prefix}/docker-compose.dev.yml down\n"
        "EnvironmentFile=/etc/audiobook/coordinator.env\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )


def _node_task() -> str:
    return (
        "docker run --name audiobook-supervisor --rm "
        "-v //./pipe/docker_engine://./pipe/docker_engine "
        "--env-file C:\\ProgramData\\audiobook\\node.env "
        "-e HARDWARE_FILE=C:\\ProgramData\\audiobook\\hardware.json "
        f"{SUPERVISOR_IMAGE}"
    )


def _node_unit(prefix: str, docker_desktop_wsl2: bool = False) -> str:
    # Same [Unit]/[Install] shape as the coordinator unit (#146): an
    # enableable unit that only starts once the docker daemon is up, so the
    # ExecStartPre build chain below runs deterministically on a cold boot.
    # Docker Desktop on WSL2 has no docker.service unit to Require, so it
    # uses Wants= instead (#349).
    if docker_desktop_wsl2:
        docker_deps = "After=docker.service network-online.target\nWants=docker.service network-online.target\n"
    else:
        docker_deps = "After=docker.service network-online.target\nRequires=docker.service\nWants=network-online.target\n"
    return (
        "[Unit]\n"
        "Description=Audiobook Pipeline Node Supervisor (rev2)\n"
        + docker_deps
        + "\n"
        "[Service]\n"
        # ExecStartPre rebuilds every image; the TTS build alone installs
        # torch + CUDA wheels and runs minutes past systemd's 90s default,
        # which kills the start job mid-build (#3). Give real builds room;
        # cached restarts still return in seconds.
        "TimeoutStartSec=1800\n"
        f"ExecStartPre=/bin/sh {prefix}/record-hardware.sh\n"
        f"ExecStartPre=docker build -t {SUPERVISOR_IMAGE} -f {prefix}/supervisor.Dockerfile {prefix}\n"
        f"ExecStartPre=/bin/sh {prefix}/build-images.sh\n"
        "ExecStartPre=docker rm -f audiobook-supervisor\n"
        "ExecStart=docker run --name audiobook-supervisor --rm --network host "
        "-v /var/run/docker.sock:/var/run/docker.sock "
        "-v /var/lib/audiobook:/var/lib/audiobook "
        "--env-file /etc/audiobook/node.env "
        "-e HARDWARE_FILE=/etc/audiobook/hardware.json "
        "-v /etc/audiobook/hardware.json:/etc/audiobook/hardware.json:ro "
        f"{SUPERVISOR_IMAGE}\n"
        "EnvironmentFile=/etc/audiobook/node.env\n"
        # #192: an unexpected supervisor exit (coordinator outage past the
        # retry window, crash, OOM kill) must not leave the node failed until
        # a human notices. Restart=always with a 10s pause keeps the node
        # coming back; the in-process retries handle the normal transient case.
        "Restart=always\n"
        "RestartSec=10\n"
        "\n"
        "[Install]\n"
        "WantedBy=multi-user.target\n"
    )
