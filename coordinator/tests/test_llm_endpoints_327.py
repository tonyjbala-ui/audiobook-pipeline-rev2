"""#327: coordinator-authoritative LLM endpoints, redaction, and claim handoff."""

from __future__ import annotations

import json
import uuid

import httpx
import pytest

from coordinator.services.jobs import PREP_QUEUE
from coordinator.services.llm_endpoints import LLMEndpointRegistry

pytestmark = pytest.mark.usefixtures("clean_db")

OP = {"Authorization": "Bearer operator-secret"}
HOURS = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}


@pytest.fixture(autouse=True)
def _restore_llm_registry(app):
    original = app.app.state.llm_endpoints
    yield
    app.app.state.llm_endpoints = original


def _fake_llm(state: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        state.setdefault("calls", []).append(str(request.url))
        if request.headers.get("authorization"):
            state["auth"] = request.headers["authorization"]
        if not state.get("up", True):
            return httpx.Response(503, json={"error": "down"})
        if request.url.path.endswith("/v1/models"):
            models = [state.get("model", "local-model"), "local-model", "model-b"]
            ids = list(dict.fromkeys(models))
            return httpx.Response(200, json={"data": [{"id": m} for m in ids]})
        return httpx.Response(404, json={"error": "not found"})

    return handler


def _wire_llm(app, state: dict | None = None):
    state = state if state is not None else {}
    registry = LLMEndpointRegistry(
        http=httpx.Client(transport=httpx.MockTransport(_fake_llm(state))),
        pool=app.app.state.pool,
    )
    app.app.state.llm_endpoints = registry
    return registry, state


def _register(app, endpoint_id="llm-a", **overrides):
    body = {
        "endpoint_id": endpoint_id,
        "base_url": f"http://{endpoint_id}.test/v1",
        "api_key": "secret-key",
        "model": "local-model",
        "reasoning_effort": "low",
        "timeout_seconds": 45,
        "slots": 3,
        "retry_budget_seconds": 90,
    }
    body.update(overrides)
    response = app.post("/api/v1/llm-endpoints", headers=OP, json=body)
    assert response.status_code == 201, response.text
    return response.json()


def _invite(app, node_id, queues=("prep",)):
    response = app.post(
        "/api/v1/nodes",
        headers=OP,
        json={
            "node_id": node_id,
            "display_name": node_id,
            "allowed_queues": list(queues),
            "working_hours": HOURS,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["node_api_key"]


def _register_node(app, node_id, key, queues=("prep",)):
    response = app.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "queues": list(queues),
            "hardware": {"cpu": 4, "ram_gb": 16, "gpu": None},
            "working_hours": HOURS,
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


def _register_worker(app, node_id, key, worker_id=None):
    worker_id = worker_id or str(uuid.uuid4())
    response = app.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "worker_id": worker_id,
            "node_id": node_id,
            "type": "prep",
            "queues": ["prep"],
        },
    )
    assert response.status_code == 201, response.text
    return worker_id


def _submit(app, **extra):
    body = {
        "type": "prep",
        "input_format": "pdf",
        "input_url": "s3://bucket/input.pdf",
        "metadata": {"title": "T", "author": "A"},
    }
    body.update(extra)
    return app.post("/api/v1/jobs", headers=OP, json=body)


def _claim(app, key, job_id, worker_id):
    return app.post(
        f"/api/v1/jobs/{job_id}/claim",
        headers={"Authorization": f"Bearer {key}"},
        json={"worker_id": worker_id},
    )


def test_llm_endpoint_crud_redaction_and_probe(app):
    _registry, state = _wire_llm(app, {"model": "local-model"})

    created = _register(app)
    assert created["endpoint_id"] == "llm-a"
    assert created["available"] is True
    assert created["status"] == "available"
    assert created["model"] == "local-model"
    assert created["reasoning_effort"] == "low"
    assert created["timeout_seconds"] == 45
    assert created["slots"] == 3
    assert created["retry_budget_seconds"] == 90
    assert created["is_default"] is True
    assert created["has_api_key"] is True
    assert "api_key" not in created
    assert "secret-key" not in json.dumps(created)
    assert state["auth"] == "Bearer secret-key"

    listed = app.get("/api/v1/llm-endpoints", headers=OP)
    assert listed.status_code == 200
    assert listed.json()["total"] == 1
    assert "api_key" not in listed.json()["endpoints"][0]
    assert "secret-key" not in listed.text

    fetched = app.get("/api/v1/llm-endpoints/llm-a", headers=OP)
    assert fetched.status_code == 200
    assert "api_key" not in fetched.json()

    updated = app.patch(
        "/api/v1/llm-endpoints/llm-a",
        headers=OP,
        json={"reasoning_effort": "high", "slots": 7, "timeout_seconds": 60},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["reasoning_effort"] == "high"
    assert updated.json()["slots"] == 7
    assert updated.json()["timeout_seconds"] == 60
    assert "secret-key" not in updated.text

    # Connection change probes the new endpoint; second endpoint can become default.
    second = _register(
        app,
        "llm-b",
        base_url="http://llm-b.test/v1",
        api_key="second-secret",
        is_default=True,
    )
    assert second["is_default"] is True
    assert app.get("/api/v1/llm-endpoints/llm-a", headers=OP).json()["is_default"] is False

    # Refresh marks an endpoint unavailable and back to available.
    state["up"] = False
    refreshed = app.post("/api/v1/llm-endpoints/llm-b/refresh", headers=OP)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["available"] is False
    assert refreshed.json()["status"] == "unavailable"
    state["up"] = True
    refreshed = app.post("/api/v1/llm-endpoints/llm-b/refresh", headers=OP)
    assert refreshed.status_code == 200
    assert refreshed.json()["available"] is True

    removed = app.delete("/api/v1/llm-endpoints/llm-a", headers=OP)
    assert removed.status_code == 200
    assert removed.json() == {"endpoint_id": "llm-a", "removed": True}
    assert app.delete("/api/v1/llm-endpoints/llm-a", headers=OP).status_code == 404


def test_llm_endpoint_routes_require_operator_auth(app, monkeypatch):
    _wire_llm(app)
    assert app.get("/api/v1/llm-endpoints").status_code == 401
    assert app.post(
        "/api/v1/llm-endpoints",
        json={"base_url": "http://llm.test/v1"},
    ).status_code == 401

    node_key = _invite(app, "llm-node")
    node_headers = {"Authorization": f"Bearer {node_key}"}
    assert app.get("/api/v1/llm-endpoints", headers=node_headers).status_code == 401
    assert app.post(
        "/api/v1/llm-endpoints",
        headers=node_headers,
        json={"base_url": "http://llm.test/v1"},
    ).status_code == 401

    from coordinator.services.rules import hash_key

    monkeypatch.setattr(
        app.app.state, "agent_hashes", [hash_key("agent-secret")], raising=False
    )
    agent_headers = {"Authorization": "Bearer agent-secret"}
    assert app.get("/api/v1/llm-endpoints", headers=agent_headers).status_code == 401
    assert app.patch(
        "/api/v1/llm-endpoints/llm-a", headers=agent_headers, json={"slots": 1}
    ).status_code == 401
    assert app.post("/api/v1/llm-endpoints/llm-a/refresh", headers=agent_headers).status_code == 401
    assert app.delete("/api/v1/llm-endpoints/llm-a", headers=agent_headers).status_code == 401


def test_llm_endpoint_persists_across_registry_restart(app):
    registry, _state = _wire_llm(app)
    _register(app, "persisted", api_key="persisted-secret", reasoning_effort="minimal")

    reloaded = LLMEndpointRegistry(pool=app.app.state.pool)
    try:
        public = reloaded.get_public("persisted")
        assert public["available"] is True
        assert public["reasoning_effort"] == "minimal"
        assert public["has_api_key"] is True
        assert "api_key" not in public
        snapshot = reloaded.snapshot("persisted")
        assert snapshot["api_key"] == "persisted-secret"
        assert reloaded.resolve(None)["endpoint_id"] == "persisted"
    finally:
        reloaded.close()


def test_submit_fails_fast_without_usable_llm_endpoint(app):
    _wire_llm(app)
    response = _submit(app)
    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "llm_endpoint_unavailable"
    assert "LLM endpoint" in response.json()["error"]["message"]
    assert app.app.state.redis.llen(PREP_QUEUE) == 0

    unknown = _register(app, "llm-a")
    assert unknown["is_default"] is True
    bad = _submit(app, llm_endpoint="does-not-exist")
    assert bad.status_code == 400
    assert bad.json()["error"]["code"] == "llm_endpoint_unavailable"
    assert app.app.state.redis.llen(PREP_QUEUE) == 0


def test_submit_unavailable_default_fails_fast(app):
    registry, state = _wire_llm(app)
    _register(app)
    state["up"] = False
    refreshed = app.post("/api/v1/llm-endpoints/llm-a/refresh", headers=OP)
    assert refreshed.status_code == 200 and refreshed.json()["available"] is False
    response = _submit(app)
    assert response.status_code == 400
    assert response.json()["error"]["code"] == "llm_endpoint_unavailable"
    assert app.app.state.redis.llen(PREP_QUEUE) == 0


def test_claim_handoff_redaction_and_swap_takes_effect_next_claim(app, caplog):
    _wire_llm(app)
    _register(app, "llm-a", api_key="first-secret")
    key = _invite(app, "claim-llm-node")
    _register_node(app, "claim-llm-node", key)
    worker_id = _register_worker(app, "claim-llm-node", key)

    submitted = _submit(app)
    assert submitted.status_code == 201, submitted.text
    job_id = submitted.json()["job_id"]

    queued = json.loads(app.app.state.redis.lindex(PREP_QUEUE, 0))
    assert "first-secret" not in json.dumps(queued)

    public = app.get(f"/api/v1/jobs/{job_id}", headers=OP)
    assert public.status_code == 200
    assert public.json()["llm_endpoint"]["endpoint_id"] == "llm-a"
    assert public.json()["llm_endpoint"]["has_api_key"] is True
    assert "api_key" not in public.json()["llm_endpoint"]
    assert "first-secret" not in public.text

    listed = app.get("/api/v1/jobs", headers=OP)
    assert listed.status_code == 200
    assert "first-secret" not in listed.text
    assert "api_key" not in listed.json()["jobs"][0]["llm_endpoint"]

    # Register a new default before claiming: the queued job follows the
    # coordinator's active endpoint on its next claim.
    _register(
        app,
        "llm-b",
        api_key="second-secret",
        model="model-b",
        reasoning_effort="medium",
        is_default=True,
    )
    claim = _claim(app, key, job_id, worker_id)
    assert claim.status_code == 200, claim.text
    handed = claim.json()["job"]["llm_endpoint"]
    assert handed == {
        "endpoint_id": "llm-b",
        "base_url": "http://llm-b.test/v1",
        "api_key": "second-secret",
        "model": "model-b",
        "reasoning_effort": "medium",
        "timeout_seconds": 45,
        "slots": 3,
        "retry_budget_seconds": 90,
    }
    # The stored public view is updated too, still redacted.
    after = app.get(f"/api/v1/jobs/{job_id}", headers=OP)
    assert after.json()["llm_endpoint"]["endpoint_id"] == "llm-b"
    assert "second-secret" not in after.text
    # Secrets never appeared in coordinator logs.
    assert "first-secret" not in caplog.text
    assert "second-secret" not in caplog.text


def test_per_job_llm_endpoint_override(app):
    _wire_llm(app)
    _register(app, "llm-a", api_key="a-secret")
    _register(app, "llm-b", api_key="b-secret", is_default=False)
    key = _invite(app, "override-node")
    _register_node(app, "override-node", key)
    worker_id = _register_worker(app, "override-node", key)

    submitted = _submit(app, llm_endpoint="llm-b")
    assert submitted.status_code == 201, submitted.text
    job_id = submitted.json()["job_id"]
    public = app.get(f"/api/v1/jobs/{job_id}", headers=OP)
    assert public.json()["llm_endpoint"]["endpoint_id"] == "llm-b"
    assert "b-secret" not in public.text

    claim = _claim(app, key, job_id, worker_id)
    assert claim.status_code == 200, claim.text
    assert claim.json()["job"]["llm_endpoint"]["endpoint_id"] == "llm-b"
    assert claim.json()["job"]["llm_endpoint"]["api_key"] == "b-secret"


def test_metadata_llm_endpoint_override_also_resolves(app):
    _wire_llm(app)
    _register(app, "llm-a", api_key="a-secret")
    _register(app, "llm-b", api_key="b-secret")
    submitted = _submit(app, metadata={"title": "T", "llm_endpoint": "llm-b"})
    assert submitted.status_code == 201, submitted.text
    public = app.get(f"/api/v1/jobs/{submitted.json()['job_id']}", headers=OP)
    assert public.json()["llm_endpoint"]["endpoint_id"] == "llm-b"
