"""#99: additive bootstrap of the two preseeded API principals.

``operator`` (operator role, full power including admin:all) and ``agent``
(jobs/artifacts only) are seeded from config at startup. Everything is
``ON CONFLICT DO NOTHING`` / ``WHERE NOT EXISTS``: removing a key from YAML does
NOT revoke the matching DB token — revocation is an explicit API action, not a
config edit.
"""

from uuid import NAMESPACE_DNS, uuid4, uuid5

from psycopg import Connection

from coordinator.config import Settings
from coordinator.services.rules import hash_key

_NS = "audiobook-pipeline-rev2"


def _principal_id(name: str):
    return uuid5(NAMESPACE_DNS, f"{_NS}:{name}")


def _seed(conn: Connection, name: str, role: str, keys: list[str]) -> None:
    principal_id = _principal_id(name)
    conn.execute(
        """
        INSERT INTO principals (principal_id, kind, display_name, status)
        VALUES (%s, 'service', %s, 'active')
        ON CONFLICT (principal_id) DO NOTHING
        """,
        (principal_id, name),
    )
    conn.execute(
        """
        INSERT INTO bindings (binding_id, principal_id, role, scope_kind)
        SELECT %s, %s, %s, 'instance'
        WHERE NOT EXISTS (
            SELECT 1 FROM bindings
            WHERE principal_id = %s AND role = %s AND revoked_at IS NULL
        )
        """,
        (uuid4(), principal_id, role, principal_id, role),
    )
    for key in keys:
        if key:
            conn.execute(
                """
                INSERT INTO tokens (token_id, principal_id, label, key_hash)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (key_hash) DO NOTHING
                """,
                (uuid4(), principal_id, f"{name} bootstrap", hash_key(key)),
            )


def seed_principals(conn: Connection, settings: Settings) -> None:
    _seed(conn, "operator", "operator", settings.operator_api_keys)
    _seed(conn, "agent", "agent", settings.agent_api_keys)
