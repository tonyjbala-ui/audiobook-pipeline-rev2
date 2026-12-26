"""#213: the supported upload must be readable by prep workers (INPUT seam).

A plain user submission is ``PUT /api/v1/uploads`` then ``POST /jobs`` with
only the returned ``input_url``, ``type`` and ``input_format``. With S3
configured — the production-shaped topology, where the coordinator and the
prep worker are separate machines — the upload must land on the configured
bucket and the response must carry an ``s3://`` pointer the worker can fetch
with a coordinator-issued presigned GET (#124). A ``file://`` pointer names
the COORDINATOR's disk, which the worker host cannot read: that is the #213
defect (the UAT job failed at stage ``downloading``).

These tests use the deployment's live S3 store through the standard S3_* test
env vars (see tests/s3_test_env.py); they skip cleanly when no S3 test env is
configured and fail on a partial one. Every upload lands under its own
``submissions/{upload_id}/`` prefix and is deleted in fixture teardown.
"""

import os
import pathlib
import uuid
from io import BytesIO

import pytest

from coordinator.config import Settings
from coordinator.main import create_app
from coordinator.services import storage as storage_service
from fastapi.testclient import TestClient
from tests.s3_test_env import list_keys
from tests.db_url import require_test_database_url

OP = {"Authorization": "Bearer operator-secret"}
PAYLOAD = b"%PDF-1.4 test source for #213"


@pytest.fixture(scope="module")
def s3_client(live_s3_client):
    return live_s3_client


@pytest.fixture(scope="module")
def s3_app(live_s3_config, tmp_path_factory):
    """Coordinator app with S3 configured against the deployment's test store."""
    import psycopg

    dsn = require_test_database_url()
    try:
        with psycopg.connect(dsn, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
    except psycopg.Error:
        pytest.skip("DATABASE_URL is not reachable")

    storage_dir = str(tmp_path_factory.mktemp("uploads-213-storage"))
    old_root = os.environ.get("STORAGE_ROOT")
    os.environ["STORAGE_ROOT"] = storage_dir
    settings = Settings(
        coordinator_id="coord-213",
        operator_api_keys=["operator-secret"],
        postgres_dsn=dsn,
        redis_host=os.environ.get("REDIS_HOST", "127.0.0.1"),
        redis_port=6379,
        redis_password=os.environ.get("REDIS_PASSWORD", "audiobook-test"),
        redis_db=0,
        **live_s3_config.settings_kwargs(),
        heartbeat_timeout_seconds=120,
        probe_timeout_seconds=90,
    )
    application = create_app(settings)
    application.state.test_storage_dir = str(storage_dir)
    try:
        with TestClient(application) as client:
            yield client
    finally:
        if old_root is None:
            os.environ.pop("STORAGE_ROOT", None)
        else:
            os.environ["STORAGE_ROOT"] = old_root


@pytest.fixture
def clean_uploads(s3_app):
    pool = s3_app.app.state.pool
    with pool.connection() as conn:
        conn.execute("TRUNCATE jobs, uploads CASCADE")
        conn.commit()
    yield


def _bucket(client) -> str:
    return client.app.state.settings.s3_bucket


def test_upload_with_s3_configured_returns_s3_pointer(s3_app, s3_client, clean_uploads, s3_cleanup):
    """The #213 defect: the response must not name the coordinator's disk.

    A ``file://`` input_url is unreadable by a prep worker on another host
    (the UAT failure). With S3 configured the upload goes to the bucket and
    the pointer is ``s3://``.
    """
    bucket = _bucket(s3_app)
    response = s3_app.put(
        "/api/v1/uploads",
        headers=OP,
        files={"file": ("book.pdf", BytesIO(PAYLOAD), "application/pdf")},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    input_url = body["input_url"]
    s3_cleanup.track_uri(input_url)
    assert not input_url.startswith("file://"), (
        "#213: a file:// input_url names the coordinator's disk; the prep "
        "worker on another host cannot read it"
    )
    assert input_url.startswith(f"s3://{bucket}/submissions/")
    assert input_url.endswith("/book.pdf")

    # The object is on the configured bucket, byte-identical.
    key = input_url[len(f"s3://{bucket}/"):]
    stored = s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()
    assert stored == PAYLOAD

    # Attribution row still recorded.
    pool = s3_app.app.state.pool
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT owner, filename, size_bytes FROM uploads WHERE id = %s",
            (body["id"],),
        ).fetchone()
    assert row["owner"] == "operator"
    assert row["filename"] == "book.pdf"
    assert row["size_bytes"] == len(PAYLOAD)


def test_upload_with_s3_configured_leaves_no_local_copy(s3_app, s3_client, clean_uploads, s3_cleanup):
    """S3 is primary: the coordinator does not also stage a host-local copy."""
    response = s3_app.put(
        "/api/v1/uploads",
        headers=OP,
        files={"file": ("book.pdf", BytesIO(PAYLOAD), "application/pdf")},
    )
    assert response.status_code == 200, response.text
    s3_cleanup.track_uri(response.json()["input_url"])
    local_uploads = pathlib.Path(s3_app.app.state.test_storage_dir) / "uploads"
    assert not local_uploads.exists() or not list(local_uploads.glob("*/*"))


def test_upload_with_s3_configured_enforces_size_cap(s3_app, s3_client, clean_uploads, monkeypatch):
    """The streamed cap holds on the S3 path too (no oversized object)."""
    monkeypatch.setattr(s3_app.app.state.settings, "max_upload_bytes", 8)
    filename = f"oversize-{uuid.uuid4()}.pdf"
    response = s3_app.put(
        "/api/v1/uploads",
        headers=OP,
        files={"file": (filename, BytesIO(PAYLOAD), "application/pdf")},
    )
    assert response.status_code == 413, response.text
    assert response.json()["error"]["code"] == "upload_too_large"
    keys = list_keys(s3_client, _bucket(s3_app), "submissions/")
    assert all(not key.endswith(f"/{filename}") for key in keys)


def test_upload_with_s3_configured_rejects_disallowed_format(s3_app, s3_client, clean_uploads):
    filename = f"notes-{uuid.uuid4()}.txt"
    response = s3_app.put(
        "/api/v1/uploads",
        headers=OP,
        files={"file": (filename, BytesIO(PAYLOAD), "text/plain")},
    )
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "invalid_format"
    # The rejected upload must not leave an object behind.
    keys = list_keys(s3_client, _bucket(s3_app), "submissions/")
    assert all(not key.endswith(f"/{filename}") for key in keys)


def test_submitted_upload_is_readable_via_presigned_get(s3_app, s3_client, clean_uploads, s3_cleanup):
    """The claim-time read path: the coordinator presigns the uploaded key.

    The prep worker asks the coordinator for a presigned GET on the job's
    input key; ``submitted_input_scope`` must allow it, and the URL must
    serve the uploaded bytes. This is the read half of the #213 fix — the
    worker never holds S3 credentials and never touches the coordinator's
    disk.
    """
    bucket = _bucket(s3_app)
    response = s3_app.put(
        "/api/v1/uploads",
        headers=OP,
        files={"file": ("book.pdf", BytesIO(PAYLOAD), "application/pdf")},
    )
    assert response.status_code == 200, response.text
    input_url = response.json()["input_url"]
    s3_cleanup.track_uri(input_url)
    key = input_url[len(f"s3://{bucket}/"):]

    import httpx

    job_id = str(uuid.uuid4())
    settings = s3_app.app.state.settings
    with httpx.Client(timeout=30) as http:
        # Operator presign (recovery path) — same containment rules as a
        # node's claim-bound presign.
        result = storage_service.presign_objects(
            settings, job_id, "prep", [{"key": key, "method": "get"}], input_url=input_url
        )
        url = result["urls"][0]["url"]
        got = http.get(url)
        assert got.status_code == 200, got.text
        assert got.content == PAYLOAD


def test_unrelated_s3_key_is_not_presignable(s3_app, clean_uploads):
    """Containment holds: a key outside the job's prefixes and the submitted
    input is refused even when S3 is configured."""
    from coordinator.errors import ApiError

    job_id = str(uuid.uuid4())
    settings = s3_app.app.state.settings
    bucket = settings.s3_bucket
    input_url = f"s3://{bucket}/submissions/{uuid.uuid4()}/book.pdf"
    with pytest.raises(ApiError) as exc:
        storage_service.presign_objects(
            settings, job_id, "prep", [{"key": "packages/other-job/manifest.json", "method": "get"}],
            input_url=input_url,
        )
    assert exc.value.status == 403
    assert "outside this job's assigned prefixes" in str(exc.value)
