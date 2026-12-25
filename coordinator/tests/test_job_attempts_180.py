"""#180: append-only job_attempts, per-attempt stage timings, and attempt API.

Real Postgres + FastAPI coordinator coverage (no mocks): attempts survive
retries and claim cleanup, carry worker identity and timing fields, and are
queryable through GET /jobs/{job_id}/attempts.
"""

from uuid import uuid4

import pytest

from coordinator.db.postgres import apply_schema
from coordinator.services.jobs import clear_claim_artifacts
from test_job_claims import (
    OP,
    _claim,
    _invite,
    _node_headers,
    _register_node,
    _register_worker,
    _setup_claimed_convert,
    _setup_claimed_prep,
    _start_job,
    _submit_job,
    _valid_package_url,
)

pytestmark = pytest.mark.usefixtures("clean_db", "seed_llm_endpoint")


def _start_convert(app, s, token=None):
    return app.post(
        f"/api/v1/jobs/{s['job_id']}/start",
        headers=_node_headers(s["key"]),
        json={
            "worker_id": s["worker"]["worker_id"],
            "stage": "convert",
            "claim_token": token or s["token"],
        },
    )


def test_retried_job_keeps_both_attempts_with_workers_and_timings(app, sql, tmp_path, monkeypatch):
    invited = _invite(app, "attempt-node", queues=("prep",))
    key = invited["node_api_key"]
    _register_node(app, "attempt-node", key, queues=("prep",))
    worker_a = _register_worker(app, "attempt-node", key, "prep")
    worker_b = _register_worker(app, "attempt-node", key, "prep")
    job_id = _submit_job(app, "prep")

    # Attempt 1: worker A claims, starts, reports parse/analyze timings, fails.
    claim1 = _claim(app, key, job_id, worker_a["worker_id"])
    assert claim1.status_code == 200, claim1.text
    assert claim1.json()["attempt"] == 1
    s1 = {"job_id": job_id, "key": key, "worker": worker_a, "token": claim1.json()["claim_token"]}
    assert _start_job(app, s1, token=s1["token"]).status_code == 200
    progress1 = app.post(
        f"/api/v1/jobs/{job_id}/progress",
        headers=_node_headers(key),
        json={"stage": "parsing", "percent": 5, "parse_ms": 111, "claim_token": s1["token"]},
    )
    assert progress1.status_code == 200, progress1.text
    progress2 = app.post(
        f"/api/v1/jobs/{job_id}/progress",
        headers=_node_headers(key),
        json={"stage": "analysis", "percent": 80, "analyze_ms": 222, "claim_token": s1["token"]},
    )
    assert progress2.status_code == 200, progress2.text
    fail = app.post(
        f"/api/v1/jobs/{job_id}/fail",
        headers=_node_headers(key),
        json={
            "error": "parse exploded",
            "parse_ms": 120,
            "analyze_ms": 230,
            "claim_token": s1["token"],
        },
    )
    assert fail.status_code == 200, fail.text

    # Attempt 2: worker B claims the requeued job and completes it.
    claim2 = _claim(app, key, job_id, worker_b["worker_id"])
    assert claim2.status_code == 200, claim2.text
    assert claim2.json()["attempt"] == 2
    s2 = {"job_id": job_id, "key": key, "worker": worker_b, "token": claim2.json()["claim_token"]}
    assert _start_job(app, s2, token=s2["token"]).status_code == 200
    progress3 = app.post(
        f"/api/v1/jobs/{job_id}/progress",
        headers=_node_headers(key),
        json={"stage": "parsing", "percent": 5, "parse_ms": 333, "claim_token": s2["token"]},
    )
    assert progress3.status_code == 200, progress3.text
    package_url = _valid_package_url(tmp_path, job_id, monkeypatch)
    complete = app.post(
        f"/api/v1/jobs/{job_id}/complete",
        headers=_node_headers(key),
        json={
            "package_url": package_url,
            "analyze_ms": 444,
            "claim_token": s2["token"],
        },
    )
    assert complete.status_code == 200, complete.text

    body = app.get(f"/api/v1/jobs/{job_id}/attempts", headers=OP).json()
    assert body["job_id"] == job_id
    assert body["total"] == 2
    attempts = body["attempts"]
    assert [a["attempt"] for a in attempts] == [1, 2]

    first = attempts[0]
    assert first["node_id"] == "attempt-node"
    assert first["worker_id"] == worker_a["worker_id"]
    assert first["worker_type"] == "prep"
    assert first["outcome"] == "failed"
    assert first["claimed_at"] is not None
    assert first["ended_at"] is not None
    assert first["parse_ms"] == 120
    assert first["analyze_ms"] == 230
    assert first["convert_ms"] is None

    second = attempts[1]
    assert second["node_id"] == "attempt-node"
    assert second["worker_id"] == worker_b["worker_id"]
    assert second["worker_type"] == "prep"
    assert second["outcome"] == "completed"
    assert second["claimed_at"] is not None
    assert second["ended_at"] is not None
    assert second["parse_ms"] == 333
    assert second["analyze_ms"] == 444

    rows = sql("SELECT * FROM job_attempts WHERE job_id = %s ORDER BY attempt", (job_id,))
    assert len(rows) == 2


def test_completed_job_retains_attempts_after_claim_cleanup(app, sql, tmp_path, monkeypatch):
    s = _setup_claimed_prep(app, node_id="retain-node")
    job_id = s["job_id"]
    assert _start_job(app, s, token=s["token"]).status_code == 200
    package_url = _valid_package_url(tmp_path, job_id, monkeypatch)
    complete = app.post(
        f"/api/v1/jobs/{job_id}/complete",
        headers=_node_headers(s["key"]),
        json={"package_url": package_url, "parse_ms": 10, "analyze_ms": 20, "claim_token": s["token"]},
    )
    assert complete.status_code == 200, complete.text
    assert len(sql("SELECT 1 FROM job_attempts WHERE job_id = %s", (job_id,))) == 1

    # Clear the mutable in-flight claim state exactly as rotation/finish does.
    with app.app.state.pool.connection() as conn:
        clear_claim_artifacts(conn, app.app.state.redis, job_id)
        conn.commit()

    assert sql("SELECT 1 FROM job_claims WHERE job_id = %s", (job_id,)) == []
    rows = sql(
        "SELECT attempt, outcome, ended_at, parse_ms, analyze_ms FROM job_attempts WHERE job_id = %s",
        (job_id,),
    )
    assert len(rows) == 1
    assert rows[0]["outcome"] == "completed"
    assert rows[0]["ended_at"] is not None
    assert rows[0]["parse_ms"] == 10
    assert rows[0]["analyze_ms"] == 20


def test_convert_attempt_records_convert_ms(app, sql, tmp_path):
    s = _setup_claimed_convert(app, sql, tmp_path, node_id="attempt-convert-node")
    started = _start_convert(app, s)
    assert started.status_code == 200, started.text
    complete = app.post(
        f"/api/v1/jobs/{s['job_id']}/complete",
        headers=_node_headers(s["key"]),
        json={
            "output_url": f"file:///var/lib/audiobook/audio/{s['job_id']}/",
            "convert_ms": 789,
            "claim_token": s["token"],
        },
    )
    assert complete.status_code == 200, complete.text
    body = app.get(f"/api/v1/jobs/{s['job_id']}/attempts", headers=OP).json()
    assert body["total"] == 1
    attempt = body["attempts"][0]
    assert attempt["worker_type"] == "tts"
    assert attempt["outcome"] == "completed"
    assert attempt["convert_ms"] == 789
    assert attempt["parse_ms"] is None
    assert attempt["analyze_ms"] is None


def test_attempts_endpoint_requires_jobs_read_and_404s_unknown_job(app):
    s = _setup_claimed_prep(app, node_id="attempt-auth-node")
    node_read = app.get(
        f"/api/v1/jobs/{s['job_id']}/attempts", headers=_node_headers(s["key"])
    )
    assert node_read.status_code == 401, node_read.text

    unknown = app.get(f"/api/v1/jobs/{uuid4()}/attempts", headers=OP)
    assert unknown.status_code == 404, unknown.text
    assert unknown.json()["error"]["code"] == "job_not_found"


def test_schema_apply_recreates_attempt_table_on_existing_db(app, sql):
    with app.app.state.pool.connection() as conn:
        conn.execute("DROP TABLE IF EXISTS job_attempts")
        apply_schema(conn)
        apply_schema(conn)
        conn.commit()
    versions = sql("SELECT version FROM schema_version WHERE version = 3")
    assert versions, "schema_version must record the job_attempts migration"
    table = sql("SELECT to_regclass('public.job_attempts') AS name")
    assert table[0]["name"] == "job_attempts"
