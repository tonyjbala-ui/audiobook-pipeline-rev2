"""#99 identity core: seeded principals resolve through the DB with scopes.

The two preseeded principals (operator, agent) are seeded from config at app
startup; this module asserts their scope sets and the 401/403 auth split.
"""

from uuid import uuid4

import pytest

from coordinator.auth import (
    ADMIN_ALL,
    ARTIFACTS_READ,
    JOBS_READ,
    JOBS_WRITE,
    Principal,
    require_scope,
)
from coordinator.errors import ApiError

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
AGENT = {"Authorization": "Bearer agent-secret"}
SUBMIT = {"type": "prep", "input_format": "pdf", "input_url": "file:///input/x.pdf"}


def test_require_scope_missing_is_403():
    agent = Principal(
        name="agent",
        key_class="service",
        scopes=frozenset({JOBS_WRITE, JOBS_READ, ARTIFACTS_READ}),
    )
    assert require_scope(JOBS_WRITE)(agent) is agent
    with pytest.raises(ApiError) as exc:
        require_scope(ADMIN_ALL)(agent)
    assert exc.value.status == 403


def test_agent_key_submits_job_with_owner_agent(app, sql):
    response = app.post("/api/v1/jobs", headers=AGENT, json=SUBMIT)
    assert response.status_code == 201, response.text
    rows = sql("SELECT owner FROM jobs WHERE job_id = %s", (response.json()["job_id"],))
    assert rows[0]["owner"] == "agent"
    # The preshared agent key is authenticated but not an admin key.
    assert app.get("/api/v1/nodes", headers=AGENT).status_code == 403


def test_operator_key_keeps_owner_operator(app, sql):
    response = app.post("/api/v1/jobs", headers=OP, json=SUBMIT)
    assert response.status_code == 201, response.text
    rows = sql("SELECT owner FROM jobs WHERE job_id = %s", (response.json()["job_id"],))
    assert rows[0]["owner"] == "operator"


def test_unknown_key_still_rejected(app):
    response = app.post(
        "/api/v1/jobs", headers={"Authorization": "Bearer not-a-key"}, json=SUBMIT
    )
    assert response.status_code == 401


def test_agent_can_list_and_get_jobs(app):
    created = app.post("/api/v1/jobs", headers=AGENT, json=SUBMIT)
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]

    listed = app.get("/api/v1/jobs", headers=AGENT)
    assert listed.status_code == 200, listed.text
    assert job_id in {job["job_id"] for job in listed.json()["jobs"]}

    fetched = app.get(f"/api/v1/jobs/{job_id}", headers=AGENT)
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["job_id"] == job_id


def test_agent_can_list_and_download_artifacts(app, sql, tmp_path):
    package = tmp_path / "pkg"
    package.mkdir()
    (package / "book.epub").write_bytes(b"EPUBDATA")
    job_id = str(uuid4())
    owner_id = sql("SELECT principal_id FROM principals WHERE display_name = 'agent'")[0]["principal_id"]
    sql(
        """
        INSERT INTO jobs (
            job_id, type, status, owner, owner_id, input_format, input_url, package_url,
            metadata, prep, convert, progress, error, retry_count, created_at, updated_at
        ) VALUES (
            %s, 'prep', 'prep_complete', 'agent', %s, 'pdf', 'file:///input/x.pdf', %s,
            '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, '{}'::jsonb, NULL, 0, now(), now()
        )
        """,
        (job_id, owner_id, f"file://{package}/"),
    )

    listed = app.get(f"/api/v1/jobs/{job_id}/artifacts", headers=AGENT)
    assert listed.status_code == 200, listed.text
    assert "book.epub" in {item["filename"] for item in listed.json()["artifacts"]}

    downloaded = app.get(f"/api/v1/jobs/{job_id}/artifacts/book.epub", headers=AGENT)
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == b"EPUBDATA"


def test_agent_cannot_use_admin_routes(app):
    assert app.get("/api/v1/nodes", headers=AGENT).status_code == 403
    assert app.get("/api/v1/workers", headers=AGENT).status_code == 403

    created = app.post("/api/v1/jobs", headers=OP, json=SUBMIT)
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]
    assert app.post(f"/api/v1/jobs/{job_id}/cancel", headers=AGENT).status_code == 403
