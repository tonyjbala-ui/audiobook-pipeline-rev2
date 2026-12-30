"""State/env rendering, LLM resolution and precondition guards.

Pure configuration logic: no host mutation, no root-required paths. The
``probe_llm_endpoint`` seam stays on ``cli.flows`` (install calls it through
the facade) so tests can stub reachability without a network call.
"""
from __future__ import annotations

import yaml

from cli._flows.base import EXIT_OK, EXIT_PRECONDITION, _keep
from cli.policy import PolicyError, validate_api_url, validate_redis_advertise
from cli.realhost import SUPPORTED_DISTROS


def _docker_packages(host) -> list[str]:
    """Logical packages needed for the host's actual Docker state (#349).

    Docker Desktop on WSL2 owns Docker and Compose, so no apt packages are
    requested there. A native host with Docker ready skips docker-ce but still
    asks for the Compose plugin when it is missing: ``docker info`` succeeding
    says nothing about the plugin.
    """
    if getattr(host, "docker_desktop_wsl2", False):
        return []
    names = []
    if not host.docker_ready:
        names.append("docker-ce")
    if not host.docker_ready or not getattr(host, "compose_ready", True):
        names.append("docker-compose-plugin")
    return names


def coordinator_packages(state: dict, host) -> list[str]:
    return _docker_packages(host)


def node_packages(state: dict, host, windows: bool) -> tuple[int, list[str]]:
    queues = list(state.get("queues") or [])
    if windows:
        names = []
        if not host.docker_ready:
            names.append("Docker.DockerDesktop")
        return EXIT_OK, names
    names = _docker_packages(host)
    # Toolkit presence is checked directly, independent of docker_ready: a
    # native GPU node with Docker ready but no toolkit still needs the package.
    if "convert" in queues and host.nvidia_smi() and not getattr(host, "nvidia_toolkit_ready", False):
        names.append("nvidia-container-toolkit")
    return EXIT_OK, names


def s3_pair_error(endpoint: str, bucket: str) -> str | None:
    """Return a clear install-time error when S3 is half-configured (#356).

    S3 is either fully configured (endpoint and bucket both set) or disabled
    (both empty). An endpoint XOR bucket association must fail at install, not
    later as a runtime 503 storage_disabled.
    """
    if bool(endpoint) == bool(bucket):
        return None
    if endpoint:
        return (
            "S3 is half-configured: S3_ENDPOINT is set but S3_BUCKET is empty; "
            "set both or neither"
        )
    return (
        "S3 is half-configured: S3_BUCKET is set but S3_ENDPOINT is empty; "
        "set both or neither"
    )


def render_coordinator_env(state: dict, existing: dict) -> dict:
    return {
        "COORDINATOR_ID": _keep(existing, state.get("coordinator_id") or "", "COORDINATOR_ID"),
        "API_KEY_OPERATOR": _keep(existing, state.get("operator_api_key") or "", "API_KEY_OPERATOR"),
        # Optional preseeded agent key (#106). Preserve an operator-set value
        # across reinstalls; never generate one unless state sets it.
        "API_KEY_AGENT": state.get("agent_api_key") or existing.get("API_KEY_AGENT") or "",
        "POSTGRES_PASSWORD": _keep(existing, state.get("postgres_password") or "", "POSTGRES_PASSWORD"),
        "REDIS_PASSWORD": _keep(existing, state.get("redis_password") or "", "REDIS_PASSWORD"),
        "API_URL": state.get("api_url") or "http://127.0.0.1:8000/api/v1",
        "REDIS_BIND": state.get("redis_bind") or "127.0.0.1",
        "REDIS_ADVERTISE": state.get("redis_advertise") or state.get("redis_bind") or "127.0.0.1",
        "S3_ENDPOINT": state.get("s3_endpoint") or "",
        # Black-box external S3 (never deployed by the install): bucket and keys
        # come from the state file, matching config/coordinator.yaml's
        # ${S3_BUCKET} / ${S3_ACCESS_KEY} / ${S3_SECRET_KEY}. A rerun with empty
        # state fields preserves hand-edited env values; S3-disabled installs
        # record none of them (no phantom bucket or generated keys).
        "S3_BUCKET": state.get("s3_bucket") or existing.get("S3_BUCKET") or "",
        "S3_ACCESS_KEY": state.get("s3_access_key") or existing.get("S3_ACCESS_KEY") or "",
        "S3_SECRET_KEY": state.get("s3_secret_key") or existing.get("S3_SECRET_KEY") or "",
    }


def resolve_llm_config(state: dict | None = None, existing: dict | None = None) -> dict:
    """LLM interface settings for config/*.yaml.

    Source order: install state `llm:` block, then any existing YAML llm block.
    Deprecated for install: #327 makes the coordinator the authoritative owner
    of LLM endpoints. Kept as a helper for backwards-compatible callers.
    """
    state = state or {}
    existing = existing or {}
    from_state_raw = state.get("llm")
    from_state = from_state_raw if isinstance(from_state_raw, dict) else {}
    defaults = {
        "api_key": "",
        "model": "local-model",
        "timeout_seconds": 120,
        "slots": 4,
        # Wall clock for one chat call including retries on a busy endpoint.
        "retry_budget_seconds": 600,
    }
    out = dict(defaults)
    out.update({k: v for k, v in existing.items() if v is not None and v != ""})
    # Empty api_key from state is intentional; only skip missing keys.
    for key, value in from_state.items():
        if value is None:
            continue
        if key == "api_key" or value != "":
            out[key] = value
    # Flat state keys used by older callers.
    if state.get("llm_base_url"):
        out["base_url"] = state["llm_base_url"]
    if state.get("llm_api_key") is not None and "api_key" not in from_state:
        out["api_key"] = state["llm_api_key"]
    if state.get("llm_model"):
        out["model"] = state["llm_model"]
    if state.get("llm_timeout_seconds") is not None and "timeout_seconds" not in from_state:
        out["timeout_seconds"] = state["llm_timeout_seconds"]
    if state.get("llm_slots") is not None and "slots" not in from_state:
        out["slots"] = state["llm_slots"]
    if (
        state.get("llm_retry_budget_seconds") is not None
        and "retry_budget_seconds" not in from_state
    ):
        out["retry_budget_seconds"] = state["llm_retry_budget_seconds"]
    try:
        out["timeout_seconds"] = int(out.get("timeout_seconds") or 120)
    except (TypeError, ValueError):
        out["timeout_seconds"] = 120
    try:
        out["slots"] = int(out.get("slots") or 0)
    except (TypeError, ValueError):
        out["slots"] = 0
    try:
        out["retry_budget_seconds"] = int(out.get("retry_budget_seconds") or 600)
    except (TypeError, ValueError):
        out["retry_budget_seconds"] = 600
    out["base_url"] = str(out.get("base_url") or "").strip()
    if not out["base_url"]:
        raise PolicyError(
            "llm.base_url is not declared: declare the inference endpoint in the "
            "install state file (llm.base_url) or set llm.base_url in "
            "config/supervisor.yaml; no default is applied"
        )
    out["api_key"] = str(out.get("api_key") or "")
    out["model"] = str(out.get("model") or "").strip()
    return out


def _existing_llm_block(host, prefix: str) -> dict:
    """The llm block from an installed config/supervisor.yaml, if any.

    Re-running node install without an `llm:` block in state must keep the
    endpoint the operator declared by editing the installed YAML.
    """
    text = host.read(prefix + "/config/supervisor.yaml")
    if not isinstance(text, str):
        return {}
    try:
        data = yaml.safe_load(text) or {}
    except yaml.YAMLError:
        return {}
    llm = data.get("llm") if isinstance(data, dict) else None
    return llm if isinstance(llm, dict) else {}


def apply_llm_to_config_yaml(text: str, llm: dict) -> str:
    """Replace or insert the top-level `llm:` mapping in a config YAML document."""
    data = yaml.safe_load(text) or {}
    block = {
        "base_url": llm.get("base_url") or "",
        "api_key": llm.get("api_key") or "",
        "model": llm.get("model") or "",
        "timeout_seconds": int(llm.get("timeout_seconds") or 120),
        "slots": int(llm.get("slots") or 0),
        "retry_budget_seconds": int(llm.get("retry_budget_seconds") or 600),
    }
    data["llm"] = block
    return yaml.safe_dump(data, default_flow_style=False, sort_keys=False)


def apply_endpoints_to_config_yaml(text: str, coordinator_url: str, redis_host: str) -> str:
    """Rewrite coordinator.url and redis.host in a config YAML document.

    Used for standalone installs where the supervisor runs with --network host
    and must reach the coordinator/redis at 127.0.0.1 instead of Docker
    service names that don't resolve on the bridge network.
    """
    data = yaml.safe_load(text) or {}
    if coordinator_url:
        coord = data.get("coordinator") or {}
        coord["url"] = coordinator_url
        data["coordinator"] = coord
    if redis_host:
        redis = data.get("redis") or {}
        redis["host"] = redis_host
        data["redis"] = redis
    return yaml.safe_dump(data, default_flow_style=False, sort_keys=False)


#: The working-hours block for a state file that omits `working_hours` or
#: sets `enabled: false` (#319): a full day, never the repo template's
#: 22:00-08:00 America/New_York window.
WORKING_HOURS_OFF = {
    "enabled": False,
    "start": "00:00",
    "end": "23:59",
    "timezone": "UTC",
}


def working_hours_from_state(state: dict | None) -> dict:
    """The `working_hours` block a rendered supervisor.yaml must carry (#319).

    Install state is the source of truth: ``install.sh`` writes
    ``enabled: false`` with a full-day schedule, and a state file without the
    block means "no window" too. Only an explicit ``enabled: true``
    re-enables gating, keeping the schedule state declares.
    """
    raw = (state or {}).get("working_hours")
    hours = raw if isinstance(raw, dict) else {}
    return {
        "enabled": bool(hours.get("enabled", False)),
        "start": str(hours.get("start") or WORKING_HOURS_OFF["start"]),
        "end": str(hours.get("end") or WORKING_HOURS_OFF["end"]),
        "timezone": str(hours.get("timezone") or WORKING_HOURS_OFF["timezone"]),
    }


def apply_working_hours_to_config_yaml(text: str, state: dict | None) -> str:
    """Replace the top-level `working_hours:` mapping with install state (#319).

    The repo template ships ``enabled: true`` (22:00-08:00 America/New_York);
    copying it verbatim makes the supervisor refuse daytime jobs on a node
    whose install state says working hours are off.
    """
    data = yaml.safe_load(text) or {}
    data["working_hours"] = working_hours_from_state(state)
    return yaml.safe_dump(data, default_flow_style=False, sort_keys=False)


def render_node_env(state: dict, llm: dict | None = None) -> dict:
    """Render node.env. LLM config is coordinator-owned (#327), never node env.

    The ``llm`` argument is accepted for backwards-compatible callers and
    ignored: credentials and endpoints are not written into node.env.
    """
    hours = state.get("working_hours") or {}
    redis_cfg = state.get("redis") or {}
    gpu_images = bool(state.get("gpu_images"))
    return {
        "NODE_ID": state.get("node_id") or "local",
        "API_KEY": state.get("node_api_key") or "",
        "OPERATOR_API_KEY": state.get("operator_api_key") or "",
        "COORDINATOR_URL": state.get("coordinator_url") or "",
        "COORDINATOR_ID": state.get("coordinator_id") or "",
        "COORDINATOR_CA_FILE": state.get("coordinator_ca_file") or "",
        "REDIS_HOST": str(redis_cfg.get("host") or ""),
        "REDIS_PORT": str(redis_cfg.get("port") or 6379),
        "REDIS_PASSWORD": str(redis_cfg.get("password") or ""),
        "HOURS_ENABLED": str(bool(hours.get("enabled", False))).lower(),
        "HOURS_START": str(hours.get("start") or ""),
        "HOURS_END": str(hours.get("end") or ""),
        "HOURS_TIMEZONE": str(hours.get("timezone") or ""),
        "PROBE_IMAGE": state.get("probe_image") or "audiobook-probe:dev",
        # GPU recipe images are skipped by default; AUDIOBOOK_SKIP_GPU_IMAGES
        # reaches deploy/build-images.sh through this EnvironmentFile.
        "AUDIOBOOK_SKIP_GPU_IMAGES": "0" if gpu_images else "1",
    }


def _distro_unsupported(host, messages: list[str] | None = None) -> bool:
    """True when the host's distro is outside the support matrix (#127).

    Windows hosts are never distro-checked (the CLI has a separate Windows
    path). Linux hosts must be in SUPPORTED_DISTROS; anything else fails
    fast with the detected distro named in the error.
    """
    if host.os_name == "windows":
        return False
    if host.os_name == "linux" and host.distro in SUPPORTED_DISTROS:
        return False
    if messages is not None:
        messages.append(
            f"unsupported distro {host.distro!r}: supported linux distros are "
            + ", ".join(SUPPORTED_DISTROS)
        )
    return True


def _check_linux_coordinator(host, messages: list[str] | None = None) -> int | None:
    if host.os_name == "windows":
        return EXIT_PRECONDITION
    if _distro_unsupported(host, messages):
        return EXIT_PRECONDITION
    if not host.is_root():
        return EXIT_PRECONDITION
    return None


def _guard_urls(state: dict, api_url: str, redis_host: str) -> int | None:
    try:
        validate_api_url(api_url)
        validate_redis_advertise(redis_host, api_url)
    except PolicyError:
        return EXIT_PRECONDITION
    return None
