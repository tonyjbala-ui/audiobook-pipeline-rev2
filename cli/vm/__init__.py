"""Repository-owned sandbox VM lifecycle commands."""
from __future__ import annotations

from cli._flows.base import EXIT_FAILED
from cli.vm.errors import VmError
from cli.vm.lifecycle import (
    VmRuntime,
    checkout_lease,
    default_runtime,
    reconcile_leases,
    release_lease,
    renew_lease,
)


def run_vm_command(action: str, args, messages: list[str], runtime: VmRuntime | None = None) -> dict:
    try:
        active = runtime if runtime is not None else default_runtime()
        if action == "checkout":
            return checkout_lease(
                active,
                args.issue,
                ttl_minutes=args.ttl_minutes,
                session=args.session,
                messages=messages,
            )
        if action == "renew":
            return renew_lease(
                active,
                args.lease_id,
                minutes=args.minutes,
                issue=args.issue,
                messages=messages,
            )
        if action == "release":
            return release_lease(
                active,
                args.lease_id,
                issue=args.issue,
                messages=messages,
            )
        if action == "reconcile":
            return reconcile_leases(active, messages=messages)
        messages.append(f"unsupported vm action: {action}")
        return {"code": EXIT_FAILED}
    except VmError as exc:
        messages.append(str(exc))
        return {"code": exc.code}


__all__ = [
    "VmRuntime",
    "checkout_lease",
    "default_runtime",
    "reconcile_leases",
    "release_lease",
    "renew_lease",
    "run_vm_command",
]
