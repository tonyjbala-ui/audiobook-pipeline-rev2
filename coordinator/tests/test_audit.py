"""#99: the audit middleware records allowed/denied/error on an independent
commit path and skips node control-plane traffic."""

from uuid import uuid4

import pytest

from coordinator.services import jobs as job_service

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
AGENT = {"Authorization": "Bearer agent-secret"}
SUBMIT = {"type": "prep", "input_format": "pdf", "input_url": "file:///input/x.pdf"}
HOURS = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}


def test_allowed_mutation_is_recorded(app, sql):
    response = app.post("/api/v1/jobs", headers=OP, json=SUBMIT)
    assert response.status_code == 201
    rows = sql("SELECT * FROM audit_log WHERE action = 'POST /api/v1/jobs'")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "allowed"
    assert rows[0]["status_code"] == 201


def test_denied_request_is_recorded(app, sql):
    response = app.get("/api/v1/nodes", headers=AGENT)
    assert response.status_code == 403
    rows = sql("SELECT * FROM audit_log WHERE action = 'GET /api/v1/nodes'")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "denied"
    assert rows[0]["status_code"] == 403


def test_error_request_is_recorded_despite_rollback(app, sql, monkeypatch):
    def boom(conn, *args, **kwargs):
        conn.execute(
            "INSERT INTO jobs (job_id, type, status, owner) VALUES (%s, 'prep', 'submitted', 'BOOM-MARKER')",
            (str(uuid4()),),
        )
        raise RuntimeError("boom")

    monkeypatch.setattr(job_service, "submit_job", boom)
    with pytest.raises(RuntimeError):
        app.post("/api/v1/jobs", headers=OP, json=SUBMIT)
    # The mutation rolled back with the request transaction...
    assert sql("SELECT count(*) AS n FROM jobs")[0]["n"] == 0
    # ...but the audit row persisted on its own autocommit connection.
    rows = sql("SELECT * FROM audit_log WHERE action = 'POST /api/v1/jobs'")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "error"
    assert rows[0]["status_code"] == 500


def test_node_control_plane_is_skipped(app, sql):
    invited = app.post(
        "/api/v1/nodes",
        headers=OP,
        json={
            "node_id": "audit-node",
            "display_name": "n",
            "allowed_queues": ["prep"],
            "working_hours": HOURS,
        },
    )
    assert invited.status_code == 201
    key = invited.json()["node_api_key"]
    registered = app.post(
        "/api/v1/nodes/audit-node/register",
        headers={"Authorization": f"Bearer {key}"},
        json={"queues": ["prep"], "hardware": {"cpu": 4}, "working_hours": HOURS},
    )
    assert registered.status_code == 200
    rows = sql("SELECT * FROM audit_log WHERE action = 'POST /api/v1/nodes/audit-node/register'")
    assert rows == []


def test_unauthenticated_404_is_not_recorded(app, sql):
    response = app.get("/api/v1/definitely-not-a-real-route")
    assert response.status_code == 404
    rows = sql("SELECT * FROM audit_log WHERE action = 'GET /api/v1/definitely-not-a-real-route'")
    assert rows == []
