"""Worker failure classification (#317).

A worker that hits a deterministic error (validation failure, unsupported
or corrupt input, missing required metadata, invalid voice recipe) cannot
succeed on retry, so it raises :class:`NonRetryableError` instead of a
plain ``ValueError``/``RuntimeError``. The run loops turn any exception
into a ``/fail`` payload via :func:`failure_details`: non-retryable
failures report ``retryable=False`` with a structured ``error_code``;
everything else (transient I/O, upstream HTTP 429/5xx surfaced as a
recipe exit, unexpected crashes) stays ``retryable=True``, which is also
what the coordinator assumes when the fields are omitted.
"""

from __future__ import annotations


class NonRetryableError(ValueError, RuntimeError):
    """Deterministic failure that retrying the same job cannot fix (#317).

    Subclasses both ``ValueError`` (the prep validators' historical
    contract) and ``RuntimeError`` (the TTS worker's) so existing
    ``except`` clauses and callers keep working unchanged.
    """

    retryable = False

    def __init__(self, message: str, error_code: str = "non_retryable"):
        super().__init__(message)
        self.error_code = error_code


def failure_details(exc: BaseException) -> dict:
    """The ``/fail`` payload fields describing one worker exception."""
    if isinstance(exc, NonRetryableError):
        return {"error": str(exc), "retryable": False, "error_code": exc.error_code}
    return {
        "error": str(exc),
        "retryable": True,
        "error_code": getattr(exc, "error_code", None),
    }
