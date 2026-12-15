"""#99: seeded principals resolve with correct scopes; status/revocation gates
are enforced."""

import uuid

import pytest

from coordinator.services.rules import hash_key

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
AGENT = {"Authorization": "Bearer agent-secret"}
SUBMIT = {"type": "prep", "input_format": "pdf", "input_url": "file:///input/x.pdf"}


def _issue_agent_token(sql, key):
    pid = sql("SELECT principal_id FROM principals WHERE display_name = 'agent'")[0]["principal_id"]
    sql(
        "INSERT INTO tokens (token_id, principal_id, label, key_hash) VALUES (%s, %s, %s, %s)",
        (uuid.uuid4(), pid, "test", hash_key(key)),
    )
    return {"Authorization": f"Bearer {key}"}


def test_operator_has_admin_all(app):
    assert app.get("/api/v1/nodes", headers=OP).status_code == 200


def test_agent_lacks_admin_all(app):
    assert app.get("/api/v1/nodes", headers=AGENT).status_code == 403


def test_disabled_principal_is_401(app, sql):
    key = f"agent-disabled-{uuid.uuid4().hex}"
    headers = _issue_agent_token(sql, key)
    sql("UPDATE principals SET status = 'disabled' WHERE display_name = 'agent'")
    try:
        assert app.post("/api/v1/jobs", headers=headers, json=SUBMIT).status_code == 401
    finally:
        sql("UPDATE principals SET status = 'active' WHERE display_name = 'agent'")


def test_revoked_token_is_401(app, sql):
    key = f"agent-revoked-{uuid.uuid4().hex}"
    headers = _issue_agent_token(sql, key)
    sql("UPDATE tokens SET revoked_at = now() WHERE key_hash = %s", (hash_key(key),))
    assert app.post("/api/v1/jobs", headers=headers, json=SUBMIT).status_code == 401
