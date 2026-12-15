"""#99: token attenuation is intersection-only — it can shrink a role's scopes,
never expand them."""

import uuid

import pytest

from coordinator.services.rules import hash_key

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
SUBMIT = {"type": "prep", "input_format": "pdf", "input_url": "file:///input/x.pdf"}


def _issue_token(sql, principal_name, key, attenuation):
    pid = sql(
        "SELECT principal_id FROM principals WHERE display_name = %s", (principal_name,)
    )[0]["principal_id"]
    sql(
        "INSERT INTO tokens (token_id, principal_id, label, key_hash, attenuation) VALUES (%s, %s, %s, %s, %s)",
        (uuid.uuid4(), pid, "attenuation-test", hash_key(key), attenuation),
    )
    return {"Authorization": f"Bearer {key}"}


def test_attenuation_intersects_scopes(app, sql):
    # The operator role carries admin:all; attenuation to {jobs:write} shrinks it.
    headers = _issue_token(sql, "operator", f"op-attenuated-{uuid.uuid4().hex}", ["jobs:write"])
    response = app.post("/api/v1/jobs", headers=headers, json=SUBMIT)
    assert response.status_code == 201, response.text
    assert app.get("/api/v1/nodes", headers=headers).status_code == 403


def test_attenuation_cannot_escalate(app, sql):
    # The agent role lacks admin:all; asking for it intersects to nothing.
    headers = _issue_token(sql, "agent", f"agent-escalate-{uuid.uuid4().hex}", ["admin:all"])
    assert app.get("/api/v1/nodes", headers=headers).status_code == 403


def test_read_all_scope_grants_cross_owner_reads(app, sql):
    # An operator token attenuated to read scopes (no admin:all, no jobs:write)
    # can still read other principals' jobs and artifacts.
    op_job = app.post("/api/v1/jobs", headers=OP, json=SUBMIT)
    assert op_job.status_code == 201
    job_id = op_job.json()["job_id"]
    headers = _issue_token(
        sql,
        "operator",
        f"op-readall-{uuid.uuid4().hex}",
        ["jobs:read", "jobs:read:all", "artifacts:read", "artifacts:read:all"],
    )
    assert app.get(f"/api/v1/jobs/{job_id}", headers=headers).status_code == 200
    listed = app.get("/api/v1/jobs", headers=headers)
    assert listed.status_code == 200
    assert job_id in {job["job_id"] for job in listed.json()["jobs"]}
