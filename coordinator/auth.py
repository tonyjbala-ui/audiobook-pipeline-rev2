from dataclasses import dataclass, field

from fastapi import Depends, Request
from psycopg import Connection

from coordinator.clock import utcnow
from coordinator.errors import ApiError
from coordinator.services.rules import hash_key

# #99: a scope is the capability atom. Roles bundle scopes; a binding grants a
# role to a principal within a scope; tokens are the credentials a principal
# presents. The two preseeded principals (operator, agent) are seeded from
# config at startup and resolve through the same path as any minted principal.
JOBS_WRITE = "jobs:write"
JOBS_READ = "jobs:read"
ARTIFACTS_READ = "artifacts:read"
JOBS_READ_ALL = "jobs:read:all"
ARTIFACTS_READ_ALL = "artifacts:read:all"
ADMIN_ALL = "admin:all"
# #107: pinning and constraint bypass are operator-only. Agent keys never get
# this scope — a customer pin is a targeted-DoS primitive and a bypass burns
# GPU outside configured hours.
PIN_JOBS = "jobs:pin"
# Reserved for the surface-split slice (gated ops /health); no route uses it yet.
TELEMETRY_READ_INSTANCE = "telemetry:read:instance"

NODE_SCOPES = frozenset()


@dataclass
class Principal:
    name: str
    key_class: str
    principal_id: str | None = None
    node_id: str | None = None
    roles: frozenset[str] = field(default_factory=frozenset)
    scopes: frozenset[str] = field(default_factory=frozenset)


def get_conn(request: Request):
    with request.app.state.pool.connection() as conn:
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise


def _bearer(request: Request) -> str:
    header = request.headers.get("authorization") or ""
    scheme, _, token = header.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise ApiError(401, "unauthorized", "missing or invalid API key")
    return token.strip()


def get_principal(request: Request, conn: Connection = Depends(get_conn)) -> Principal:
    token = _bearer(request)
    digest = hash_key(token)
    row = conn.execute(
        """
        SELECT t.principal_id, p.kind, p.display_name, p.status,
               t.attenuation, t.expires_at, t.revoked_at,
               COALESCE(array_agg(DISTINCT r.scope) FILTER (
                   WHERE b.revoked_at IS NULL
                     AND (b.expires_at IS NULL OR b.expires_at > now())
               ), '{}') AS scopes,
               COALESCE(array_agg(DISTINCT b.role) FILTER (
                   WHERE b.revoked_at IS NULL
                     AND (b.expires_at IS NULL OR b.expires_at > now())
               ), '{}') AS roles
        FROM tokens t
        JOIN principals p ON p.principal_id = t.principal_id
        LEFT JOIN bindings b ON b.principal_id = p.principal_id
        LEFT JOIN role_scopes r ON r.role = b.role
        WHERE t.key_hash = %s
        GROUP BY t.principal_id, p.kind, p.display_name, p.status,
                 t.attenuation, t.expires_at, t.revoked_at
        """,
        (digest,),
    ).fetchone()
    if row is not None:
        if row["status"] != "active":
            raise ApiError(401, "unauthorized", "principal is disabled")
        if row["revoked_at"] is not None:
            raise ApiError(401, "unauthorized", "token revoked")
        if row["expires_at"] is not None and row["expires_at"] <= utcnow():
            raise ApiError(401, "unauthorized", "token expired")
        scopes = frozenset(row["scopes"] or ())
        if row["attenuation"]:
            # Attenuation is intersection-only: it can shrink the role's scopes,
            # never expand them, never resurrect a scope the role lost.
            scopes &= frozenset(row["attenuation"])
        principal = Principal(
            name=row["display_name"] or str(row["principal_id"]),
            key_class=row["kind"],
            principal_id=str(row["principal_id"]),
            roles=frozenset(row["roles"] or ()),
            scopes=scopes,
        )
        request.state.principal = principal
        return principal
    row = conn.execute(
        """
        SELECT node_id
        FROM nodes
        WHERE key_hash = %s
           OR (previous_key_hash = %s AND previous_key_expires_at > now())
        """,
        (digest, digest),
    ).fetchone()
    if row is None:
        raise ApiError(401, "unauthorized", "missing or invalid API key")
    principal = Principal(
        name=f"node:{row['node_id']}",
        key_class="node",
        node_id=row["node_id"],
        scopes=NODE_SCOPES,
    )
    request.state.principal = principal
    # #99: node control-plane traffic (heartbeat/claim/register/presign) is
    # high-frequency and unattributed; the audit middleware skips it.
    request.state.skip_audit = True
    return principal


def require_scope(scope: str):
    """FastAPI dependency: the resolved principal must carry ``scope``.

    A valid credential without the scope is 403, not 401 — the principal is
    authenticated, just not authorized.
    """

    def _require(principal: Principal = Depends(get_principal)) -> Principal:
        if scope not in principal.scopes:
            raise ApiError(403, "forbidden", f"missing scope: {scope}")
        return principal

    return _require


def require_operator(principal: Principal = Depends(get_principal)) -> Principal:
    if ADMIN_ALL not in principal.scopes:
        raise ApiError(403, "forbidden", "operator key required")
    return principal


def require_node_path(node_id: str, principal: Principal = Depends(get_principal)) -> Principal:
    if principal.key_class != "node":
        raise ApiError(401, "unauthorized", "node key required")
    if principal.node_id != node_id:
        raise ApiError(403, "forbidden", "node key does not match this node")
    return principal
