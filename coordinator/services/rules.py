from __future__ import annotations

import hashlib
import hmac
import math
import re
from datetime import datetime, timedelta

from package_contract.recipe_catalog import MinHardware

NODE_ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
QUEUES = ("prep", "convert")
TYPE_QUEUE = {"prep": "prep", "tts": "convert"}
# Inverse of TYPE_QUEUE: which worker type a job's queue needs (#125).
WORKER_FOR_QUEUE = {queue: worker_type for worker_type, queue in TYPE_QUEUE.items()}


def hash_key(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def keys_equal(left: str, right: str) -> bool:
    return hmac.compare_digest(left, right)


def valid_node_id(node_id: str) -> bool:
    return bool(node_id) and len(node_id) <= 64 and NODE_ID_RE.match(node_id) is not None


def validate_queues(queues: list[str]) -> None:
    from coordinator.errors import ApiError

    if not queues:
        raise ApiError(400, "invalid_request", "queues must not be empty")
    unknown = [queue for queue in queues if queue not in QUEUES]
    if unknown:
        raise ApiError(400, "invalid_request", "unknown queue", {"queues": unknown})


def effective_queues(
    allowed: list[str],
    requested: list[str],
    hardware: dict | None,
    endpoint_models_available: bool = False,
) -> list[str]:
    """Intersect allowed/requested queues with node capability.

    Convert requires a GPU for local recipes, or a live coordinator-owned TTS
    endpoint for the GPU-less API recipes (#303). The node no longer carries
    endpoint config, so availability is global coordinator state.
    """
    allowed_set = set(allowed or [])
    requested_set = set(requested or [])
    chosen = [queue for queue in QUEUES if queue in allowed_set and queue in requested_set]
    gpu = None if not hardware else hardware.get("gpu")
    if not gpu and not endpoint_models_available:
        chosen = [queue for queue in chosen if queue != "convert"]
    return chosen


def _reported_number(value) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number) or number < 0:
        return None
    return number


def recipe_hardware_failure(
    hardware: dict | None,
    min_hardware: MinHardware | dict,
) -> tuple[str, list[str]] | None:
    """Return (error_code, reasons) when node hardware cannot run a recipe.

    Fail closed: a GPU recipe requires a reported GPU with a parseable VRAM
    figure at or above the recipe floor. RAM is enforced when the node
    reports it. A GPU-less recipe (``min_hardware.gpu: false``) remains
    claimable by a GPU-less node.
    """
    if isinstance(min_hardware, MinHardware):
        required = min_hardware
    else:
        required = MinHardware.from_dict(min_hardware)
    hw = hardware if isinstance(hardware, dict) else {}
    reasons: list[str] = []
    codes: list[str] = []

    if required.gpu:
        gpu = hw.get("gpu")
        if not isinstance(gpu, dict) or not gpu:
            reasons.append("gpu is required but not reported")
            codes.append("hardware_gpu_missing")
        else:
            raw_vram = gpu.get("vram_gb")
            if raw_vram is None:
                reasons.append("gpu.vram_gb is required but not reported")
                codes.append("hardware_gpu_vram_missing")
            else:
                vram = _reported_number(raw_vram)
                if vram is None:
                    reasons.append(f"gpu.vram_gb is not a valid number: {raw_vram!r}")
                    codes.append("hardware_gpu_vram_invalid")
                elif vram < required.vram_gb:
                    reasons.append(
                        f"gpu.vram_gb {vram:g} is below recipe minimum {required.vram_gb:g}"
                    )
                    codes.append("hardware_gpu_vram_insufficient")

    if required.ram_gb > 0 and hw.get("ram_gb") is not None:
        raw_ram = hw.get("ram_gb")
        ram = _reported_number(raw_ram)
        if ram is None:
            reasons.append(f"ram_gb is not a valid number: {raw_ram!r}")
            codes.append("hardware_ram_invalid")
        elif ram < required.ram_gb:
            reasons.append(
                f"ram_gb {ram:g} is below recipe minimum {required.ram_gb:g}"
            )
            codes.append("hardware_ram_insufficient")

    if not reasons:
        return None
    return codes[0], reasons


def stale(last_heartbeat: datetime | None, now: datetime, timeout_seconds: int) -> bool:
    if last_heartbeat is None:
        return True
    if last_heartbeat.tzinfo is None:
        last_heartbeat = last_heartbeat.replace(tzinfo=now.tzinfo)
    return now - last_heartbeat > timedelta(seconds=timeout_seconds)
