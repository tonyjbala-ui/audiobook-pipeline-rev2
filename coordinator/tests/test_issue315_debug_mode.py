"""#315: per-job debug flag persistence and GET-visible debug prefix."""

from __future__ import annotations

import json
import uuid

import pytest

from coordinator.auth import Principal
from coordinator.config import Settings
from coordinator.services import jobs as job_service
from coordinator.services import storage as storage_service

pytestmark = pytest.mark.usefixtures("clean_db", "seed_llm_endpoint")

OP = {"Authorization": "Bearer operator-secret"}
OPERATOR = Principal(name="operator", key_class="operator")


def _s3_settings() -> Settings:
    return Settings(
        coordinator_id="coord-test",
        operator_api_keys=["operator-secret"],
        postgres_dsn="postgresql://unused",
        redis_host="127.0.0.1",
        redis_port=6379,
        redis_password="",
        redis_db=0,
        s3_endpoint="http://127.0.0.1:9000",
        s3_bucket="test-bucket",
        s3_access_key="test-access",
        s3_secret_key="test-secret",
    )


def _queued(redis_client, queue: str) -> list[dict]:
    return [json.loads(raw) for raw in redis_client.lrange(queue, 0, -1)]


def test_debug_defaults_false_and_omits_debug_prefix_from_get(app, sql):
    response = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "prep",
            "input_format": "pdf",
            "input_url": "s3://bucket/input.pdf",
            "metadata": {"title": "T", "author": "A"},
        },
    )
    assert response.status_code == 201, response.text
    job_id = response.json()["job_id"]

    rows = sql("SELECT debug, debug_prefix FROM jobs WHERE job_id = %s", (job_id,))
    assert rows[0]["debug"] is False
    assert rows[0]["debug_prefix"] is None

    message = _queued(app.app.state.redis, job_service.PREP_QUEUE)[-1]
    assert message["debug"] is False
    assert "debug_prefix" not in message

    public = app.get(f"/api/v1/jobs/{job_id}", headers=OP).json()
    assert public["debug"] is False
    assert public["debug_prefix"] is None
    assert public["debug_s3_prefix"] is None


def test_submit_prep_debug_true_persists_and_exposes_s3_prefix(app, sql):
    redis_client = app.app.state.redis
    settings = _s3_settings()
    with app.app.state.pool.connection() as conn:
        created = job_service.submit_job(
            conn,
            {
                "type": "prep",
                "input_format": "pdf",
                "input_url": "s3://bucket/input.pdf",
                "metadata": {"title": "T", "author": "A"},
                "debug": True,
            },
            settings,
            redis_client,
            OPERATOR,
        )
        conn.commit()
    job_id = created["job_id"]
    expected = f"s3://test-bucket/packages/{job_id}/debug/"
    assert storage_service.debug_prefix(settings, "prep", job_id) == expected

    rows = sql("SELECT debug, debug_prefix FROM jobs WHERE job_id = %s", (job_id,))
    assert rows[0]["debug"] is True
    assert rows[0]["debug_prefix"] == expected

    message = _queued(redis_client, job_service.PREP_QUEUE)[-1]
    assert message["debug"] is True
    assert message["debug_prefix"] == expected

    public = app.get(f"/api/v1/jobs/{job_id}", headers=OP).json()
    assert public["debug"] is True
    assert public["debug_prefix"] == expected
    assert public["debug_s3_prefix"] == expected


def test_submit_convert_debug_true_persists_and_exposes_s3_prefix(app, sql, tmp_path):
    from test_admission import insert_prep_job, write_package

    prep_id = str(uuid.uuid4())
    pkg = write_package(tmp_path / "package")
    insert_prep_job(sql, prep_id, f"file://{pkg}/")

    redis_client = app.app.state.redis
    settings = _s3_settings()
    with app.app.state.pool.connection() as conn:
        created = job_service.submit_job(
            conn,
            {
                "type": "convert",
                "prep_job_id": prep_id,
                "metadata": {"voice_recipe": {"name": "michael-cosyvoice"}},
                "debug": True,
            },
            settings,
            redis_client,
            OPERATOR,
        )
        conn.commit()
    job_id = created["job_id"]
    expected = f"s3://test-bucket/audio/{job_id}/debug/"

    rows = sql("SELECT debug, debug_prefix FROM jobs WHERE job_id = %s", (job_id,))
    assert rows[0]["debug"] is True
    assert rows[0]["debug_prefix"] == expected

    message = _queued(redis_client, job_service.CONVERT_QUEUE)[-1]
    assert message["debug"] is True
    assert message["debug_prefix"] == expected

    public = app.get(f"/api/v1/jobs/{job_id}", headers=OP).json()
    assert public["debug"] is True
    assert public["debug_prefix"] == expected


def test_submit_rejects_non_boolean_debug(app):
    response = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "prep",
            "input_format": "pdf",
            "input_url": "s3://bucket/input.pdf",
            "debug": "yes",
        },
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "invalid_request"


def test_debug_flag_survives_retry_message_rebuild(app, sql):
    from coordinator.services.reaper import _message_from_row

    job_id = str(uuid.uuid4())
    prefix = f"s3://test-bucket/packages/{job_id}/debug/"
    ts = sql("SELECT now() AS now")[0]["now"]
    row = {
        "job_id": job_id,
        "type": "prep",
        "status": "in_progress",
        "input_format": "pdf",
        "input_url": "s3://bucket/input.pdf",
        "package_url": None,
        "metadata": {},
        "prep": {},
        "convert": {},
        "created_at": ts,
        "debug": True,
        "debug_prefix": prefix,
    }
    message = _message_from_row(row, _s3_settings())
    assert message["debug"] is True
    assert message["debug_prefix"] == prefix
