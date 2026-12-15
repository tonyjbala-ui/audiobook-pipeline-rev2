"""#99: append-only audit of API requests.

Runs on its own pool connection, discarding any inherited transaction so it
never commits the request's pending work; a rolled-back mutation does not erase
its own audit row, and auth denials (401/403) and server errors (5xx) are
recorded even though the request-scoped transaction never commits. Node
control-plane traffic (heartbeat, claim, register, presign) is skipped — it is
high-frequency and not attributed to a row in ``principals``.
"""

import logging
from uuid import UUID, uuid4

from starlette.middleware.base import BaseHTTPMiddleware

logger = logging.getLogger(__name__)

_MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})


class AuditMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        try:
            response = await call_next(request)
        except Exception:
            self._record(request, 500)
            raise
        self._record(request, response.status_code)
        return response

    def _record(self, request, status_code: int) -> None:
        if getattr(request.state, "skip_audit", False):
            return
        outcome = _outcome(status_code)
        principal = getattr(request.state, "principal", None)
        principal_id = None
        roles = None
        if principal is not None and principal.principal_id:
            try:
                principal_id = UUID(principal.principal_id)
            except (ValueError, TypeError):
                principal_id = None
            if principal.roles:
                roles = sorted(principal.roles)
        # Successful reads are noise; denials and errors always matter.
        if outcome == "allowed" and request.method not in _MUTATING:
            return
        # An unauthenticated 404 (scanner probe for a nonexistent route) is
        # noise: log a 404 only when authenticated or on a mutating request.
        if status_code == 404 and principal_id is None and request.method not in _MUTATING:
            return
        try:
            with request.app.state.pool.connection() as conn:
                # Discard any transaction inherited from a pooled connection —
                # the audit write must never commit the request's pending work.
                conn.rollback()
                conn.execute(
                    """
                    INSERT INTO audit_log (
                        principal_id, roles, action, outcome, status_code, request_id, source_ip
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        principal_id,
                        roles,
                        f"{request.method} {request.url.path}",
                        outcome,
                        status_code,
                        uuid4(),
                        request.client.host if request.client else None,
                    ),
                )
                conn.commit()
        except Exception as exc:  # noqa: BLE001 - audit is best-effort, never breaks the request
            logger.warning("audit write failed: %s", exc)


def _outcome(status_code: int) -> str:
    if status_code < 400:
        return "allowed"
    if status_code in (401, 403, 404):
        return "denied"
    return "error"
