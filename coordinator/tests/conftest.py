import os

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.rows import dict_row

from coordinator.config import Settings
from coordinator.main import create_app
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
def app(settings):
    application = create_app(settings)
    with TestClient(application) as client:
        yield client


@pytest.fixture
def clean_db(app):
    pool = app.app.state.pool
    redis_client = app.app.state.redis
    with pool.connection() as conn:
        conn.execute("TRUNCATE jobs, nodes, workers, probes CASCADE")
        conn.commit()
    redis_client.flushdb()
    endpoints = getattr(app.app.state, "tts_endpoints", None)
    if endpoints is not None:
        endpoints.clear()
    yield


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
