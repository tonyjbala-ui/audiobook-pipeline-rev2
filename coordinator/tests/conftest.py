import os

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from coordinator.config import Settings
from coordinator.main import create_app
from tests.s3_test_env import (
    S3Cleanup,
    build_s3_client,
    require_s3_test_config,
)
from tests.db_url import require_test_database_url


def _postgres_up(dsn: str) -> bool:
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return True
    except psycopg.Error:
        return False


@pytest.fixture(scope="session")
def settings():
    dsn = require_test_database_url()
    if not _postgres_up(dsn):
        pytest.skip("DATABASE_URL is not reachable")
    return Settings(
        coordinator_id="coord-test",
        operator_api_keys=["operator-secret"],
        postgres_dsn=dsn,
        redis_host=os.environ.get("REDIS_HOST", "127.0.0.1"),
        redis_port=6379,
        redis_password=os.environ.get("REDIS_PASSWORD", "audiobook-test"),
        redis_db=0,
        s3_endpoint="",
        heartbeat_timeout_seconds=120,
        probe_timeout_seconds=90,
    )


@pytest.fixture(scope="session")
def live_s3_config():
    """Deployment-supplied live S3 connection data from the S3_* env vars.

    Skips when no S3 test env is configured and fails on a partial one; see
    tests/s3_test_env.py.
    """
    return require_s3_test_config()


@pytest.fixture(scope="session")
def live_s3_client(live_s3_config):
    return build_s3_client(live_s3_config)


@pytest.fixture
def s3_cleanup(live_s3_config, live_s3_client):
    """Track objects written by a test; delete them in teardown."""
    tracker = S3Cleanup(live_s3_client, live_s3_config.bucket)
    yield tracker
    tracker.cleanup()


@pytest.fixture(scope="session")
def app(settings):
    application = create_app(settings)
    with TestClient(application) as client:
        yield client


@pytest.fixture
def clean_db(app):
    pool = app.app.state.pool
    redis_client = app.app.state.redis
    with pool.connection() as conn:
        conn.execute("TRUNCATE jobs, nodes, workers, probes, llm_endpoints CASCADE")
        conn.commit()
    redis_client.flushdb()
    endpoints = getattr(app.app.state, "tts_endpoints", None)
    if endpoints is not None:
        endpoints.clear()
    llm_endpoints = getattr(app.app.state, "llm_endpoints", None)
    if llm_endpoints is not None:
        llm_endpoints.clear()
    yield


def insert_llm_endpoint(
    app,
    *,
    endpoint_id: str = "local-llm",
    base_url: str = "http://llm.local/v1",
    api_key: str = "llm-secret",
    model: str = "local-model",
    reasoning_effort: str = "low",
    timeout_seconds: int = 120,
    slots: int = 4,
    retry_budget_seconds: int = 600,
    is_default: bool = True,
    available: bool = True,
):
    """Insert a usable coordinator LLM endpoint directly for tests."""
    status = "available" if available else "unavailable"
    with app.app.state.pool.connection() as conn:
        conn.execute(
            """
            INSERT INTO llm_endpoints (
                endpoint_id, base_url, api_key, model, reasoning_effort,
                timeout_seconds, slots, retry_budget_seconds, is_default,
                available, status, last_error, last_checked_at, extra
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '', now(), '{}'::jsonb)
            ON CONFLICT (endpoint_id) DO UPDATE SET
                base_url = EXCLUDED.base_url,
                api_key = EXCLUDED.api_key,
                model = EXCLUDED.model,
                reasoning_effort = EXCLUDED.reasoning_effort,
                timeout_seconds = EXCLUDED.timeout_seconds,
                slots = EXCLUDED.slots,
                retry_budget_seconds = EXCLUDED.retry_budget_seconds,
                is_default = EXCLUDED.is_default,
                available = EXCLUDED.available,
                status = EXCLUDED.status,
                last_error = EXCLUDED.last_error,
                last_checked_at = EXCLUDED.last_checked_at
            """,
            (
                endpoint_id,
                base_url,
                api_key,
                model,
                reasoning_effort,
                timeout_seconds,
                slots,
                retry_budget_seconds,
                is_default,
                available,
                status,
            ),
        )
        conn.commit()
    registry = getattr(app.app.state, "llm_endpoints", None)
    if registry is not None:
        registry.reload()
    return endpoint_id


@pytest.fixture
def seed_llm_endpoint(clean_db, app):
    """Default usable LLM endpoint for pre-#327 job-flow tests."""
    insert_llm_endpoint(app)
    return "local-llm"


@pytest.fixture
def sql(app):
    pool = app.app.state.pool

    def run(query, args=()):
        with pool.connection() as conn:
            conn.row_factory = dict_row
            cur = conn.execute(query, args)
            rows = cur.fetchall() if cur.description else None
            conn.commit()
            return rows

    return run
