"""Error types for sandbox VM lifecycle operations."""
from __future__ import annotations

from cli._flows.base import EXIT_FAILED, EXIT_PRECONDITION


class VmError(RuntimeError):
    """A sandbox VM lifecycle operation failed."""

    def __init__(self, message: str, code: int = EXIT_FAILED) -> None:
        super().__init__(message)
        self.code = code


class VmPrecondition(VmError):
    """The request was invalid or cannot be performed in the current state."""

    def __init__(self, message: str) -> None:
        super().__init__(message, EXIT_PRECONDITION)
