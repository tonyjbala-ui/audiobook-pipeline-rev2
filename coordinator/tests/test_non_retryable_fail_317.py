"""#317: worker-declared non-retryable failures fail terminally on attempt 1.

Covers both paths through POST /jobs/{id}/fail: ``retryable=False`` goes
straight to failed/convert_failed and FAILED_QUEUE with no requeue, while
``retryable=True`` and an omitted ``retryable`` keep the existing
``max_retries`` requeue behavior. The classification is also recorded on
the job_attempts row (#180 history).
"""

import json

import pytest

from coordinator.services.jobs import CONVERT_QUEUE, FAILED_QUEUE, PREP_QUEUE
from test_job_claims import (
    OP,
    _node_headers,
    _setup_claimed_convert,
    _setup_claimed_prep,
    _start_job,
)

pytestmark = pytest.mark.usefixtures("clean_db", "seed_llm_endpoint")


def _queue(redis_client, name):
    return [json.loads(raw) for raw in redis_client.lrange(name, 0, -1)]


def _own(queue, job_id):
    return [m for m in queue if m["job_id"] == job_id]


def _fail(app, s, job_id, **extra):
    body = {"error": "deterministic boom", "claim_token": s["token"]}
    body.update(extra)
    return app.post(
        f"/api/v1/jobs/{job_id}/fail",
        headers=_node_headers(s["key"]),
        json=body,
    )


def test_prep_non_retryable_fails_terminally_on_first_attempt(app, sql):
    s = _setup_claimed_prep(app, node_id="nr317-prep-node")
    job_id = s["job_id"]
    assert _start_job(app, s, token=s["token"]).status_code == 200
    redis_client = app.app.state.redis
    redis_client.lpop(PREP_QUEUE)  # the claimed copy, as a worker blmove leaves it

    response = _fail(app, s, job_id, retryable=False, error_code="package_invalid")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "failed"
    assert response.json()["retry_count"] == 1
    assert response.json()["retryable"] is False
    assert response.json()["error_code"] == "package_invalid"

    row = sql("SELECT status, retry_count FROM jobs WHERE job_id = %s", (job_id,))[0]
    assert (row["status"], row["retry_count"]) == ("failed", 1)
    assert _own(_queue(redis_client, PREP_QUEUE), job_id) == []
    failed = _own(_queue(redis_client, FAILED_QUEUE), job_id)
    assert len(failed) == 1
    assert failed[0]["retryable"] is False
    assert failed[0]["error_code"] == "package_invalid"

    attempts = app.get(f"/api/v1/jobs/{job_id}/attempts", headers=OP).json()["attempts"]
    assert len(attempts) == 1
    assert attempts[0]["outcome"] == "failed"
    assert attempts[0]["retryable"] is False
    assert attempts[0]["error_code"] == "package_invalid"


def test_convert_non_retryable_fails_terminally_on_first_attempt(app, sql, tmp_path):
    s = _setup_claimed_convert(app, sql, tmp_path, node_id="nr317-convert-node")
    job_id = s["job_id"]
    started = app.post(
        f"/api/v1/jobs/{job_id}/start",
        headers=_node_headers(s["key"]),
        json={
            "worker_id": s["worker"]["worker_id"],
            "stage": "convert",
            "claim_token": s["token"],
        },
    )
    assert started.status_code == 200, started.text
    redis_client = app.app.state.redis
    redis_client.lpop(CONVERT_QUEUE)

    response = _fail(app, s, job_id, retryable=False, error_code="invalid_voice_recipe")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "convert_failed"
    assert response.json()["retry_count"] == 1
    assert response.json()["retryable"] is False

    row = sql("SELECT status, retry_count FROM jobs WHERE job_id = %s", (job_id,))[0]
    assert (row["status"], row["retry_count"]) == ("convert_failed", 1)
    assert _own(_queue(redis_client, CONVERT_QUEUE), job_id) == []
    failed = _own(_queue(redis_client, FAILED_QUEUE), job_id)
    assert len(failed) == 1
    assert failed[0]["error_code"] == "invalid_voice_recipe"

    attempts = app.get(f"/api/v1/jobs/{job_id}/attempts", headers=OP).json()["attempts"]
    assert attempts[0]["retryable"] is False
    assert attempts[0]["error_code"] == "invalid_voice_recipe"


@pytest.mark.parametrize(
    "extra,node_suffix",
    [({"retryable": True}, "true"), ({}, "omitted")],
    ids=["explicit-true", "omitted"],
)
def test_retryable_or_omitted_preserves_requeue_behavior(app, sql, extra, node_suffix):
    s = _setup_claimed_prep(app, node_id=f"nr317-retry-{node_suffix}")
    job_id = s["job_id"]
    assert _start_job(app, s, token=s["token"]).status_code == 200
    redis_client = app.app.state.redis
    redis_client.lpop(PREP_QUEUE)

    response = _fail(app, s, job_id, **extra)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "submitted"
    assert response.json()["retry_count"] == 1
    assert response.json()["retryable"] is True

    assert len(_own(_queue(redis_client, PREP_QUEUE), job_id)) == 1
    assert _own(_queue(redis_client, FAILED_QUEUE), job_id) == []

    attempts = app.get(f"/api/v1/jobs/{job_id}/attempts", headers=OP).json()["attempts"]
    assert attempts[0]["retryable"] is True
    assert attempts[0]["error_code"] is None
