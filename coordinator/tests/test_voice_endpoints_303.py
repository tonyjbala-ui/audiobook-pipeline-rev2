"""#303: coordinator owns TTS endpoints, manifest gating, and claim handoff."""

from __future__ import annotations

import json
import uuid
from pathlib import Path

import httpx
import pytest

from coordinator.services.tts_endpoints import TTSEndpointRegistry
from test_admission import insert_prep_job, write_package

pytestmark = pytest.mark.usefixtures("clean_db", "seed_llm_endpoint")

OP = {"Authorization": "Bearer operator-secret"}
HOURS = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}


def _wire(app, handler):
    registry = TTSEndpointRegistry(
        http=httpx.Client(transport=httpx.MockTransport(handler))
    )
    app.app.state.tts_endpoints = registry
    return registry


def _fake_tts(state: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        state.setdefault("calls", []).append(str(request.url))
        if not state.get("up", True):
            return httpx.Response(503, json={"error": "down"})
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": state.get("model", "fish_audio")}]})
        if request.url.path == "/v1/audio/voices":
            model = request.url.params.get("model")
            state["voices_model"] = model
            return httpx.Response(200, json={"voices": [{"id": "alloy"}, "nova"]})
        return httpx.Response(404, json={"error": "not found"})

    return handler


def _invite(client, node_id, queues=("prep", "convert")):
    response = client.post(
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


def _register_node(client, node_id, key, queues=("prep", "convert"), gpu=None):
    return client.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "queues": list(queues),
            "hardware": {"cpu": 4, "ram_gb": 16, "gpu": gpu},
            "working_hours": HOURS,
        },
    )


def _register_worker(client, node_id, key, worker_id, worker_type="tts"):
    response = client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "worker_id": worker_id,
            "node_id": node_id,
            "type": worker_type,
            "queues": ["prep"] if worker_type == "prep" else ["convert"],
        },
    )
    assert response.status_code == 201, response.text


def _prep_job(tmp_path, sql):
    pkg = write_package(tmp_path / "pkg")
    prep_id = str(uuid.uuid4())
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    return prep_id


def test_announced_endpoint_is_interrogated_and_enables_its_recipe(app):
    state = {"model": "fish_audio"}
    _wire(app, _fake_tts(state))

    response = app.post(
        "/api/v1/tts-endpoints",
        headers=OP,
        json={
            "endpoint_id": "fish",
            "base_url": "http://tts.test:8080/v1",
            "api_key": "endpoint-secret",
            "response_format": "wav",
            "timeout_seconds": 45,
        },
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["endpoint_id"] == "fish"
    assert body["model"] == "fish_audio"
    assert body["voices"] == ["alloy", "nova"]
    assert body["available"] is True
    assert body["has_api_key"] is True
    assert "api_key" not in body
    assert state["voices_model"] == "fish_audio"
    assert any(url.endswith("/v1/models") for url in state["calls"])
    assert any(
        "/v1/audio/voices" in url and "model=fish_audio" in url
        for url in state["calls"]
    )

    manifest = app.get("/api/v1/recipes", headers=OP)
    assert manifest.status_code == 200, manifest.text
    by_name = {r["name"]: r for r in manifest.json()["recipes"]}
    assert "openai-tts" in by_name
    assert by_name["openai-tts"]["model"] == "fish_audio"
    assert by_name["openai-tts"]["voices"] == ["alloy", "nova"]
    assert "michael-cosyvoice" in by_name

    listed = app.get("/api/v1/tts-endpoints", headers=OP)
    assert listed.status_code == 200
    assert listed.json()["endpoints"][0]["endpoint_id"] == "fish"
    assert "api_key" not in listed.json()["endpoints"][0]


def test_unavailable_model_removes_its_recipes_from_served_manifest(app):
    state = {"model": "fish_audio"}
    _wire(app, _fake_tts(state))
    announced = app.post(
        "/api/v1/tts-endpoints",
        headers=OP,
        json={"endpoint_id": "fish", "base_url": "http://tts.test/v1", "model": "fish_audio"},
    )
    assert announced.status_code == 201, announced.text
    assert "openai-tts" in {
        r["name"] for r in app.get("/api/v1/recipes", headers=OP).json()["recipes"]
    }

    state["up"] = False
    refreshed = app.post("/api/v1/tts-endpoints/fish/refresh", headers=OP)
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["available"] is False
    names = {
        r["name"] for r in app.get("/api/v1/recipes", headers=OP).json()["recipes"]
    }
    assert "openai-tts" not in names
    assert "michael-cosyvoice" in names


def test_model_missing_from_endpoint_removes_recipe_after_refresh(app):
    state = {"model": "fish_audio"}
    _wire(app, _fake_tts(state))
    app.post(
        "/api/v1/tts-endpoints",
        headers=OP,
        json={"endpoint_id": "fish", "base_url": "http://tts.test/v1", "model": "fish_audio"},
    )
    state["model"] = "some_other_model"
    refreshed = app.post("/api/v1/tts-endpoints/fish/refresh", headers=OP)
    assert refreshed.status_code == 200
    assert refreshed.json()["available"] is False
    assert refreshed.json()["status"] == "model_unavailable"
    names = {
        r["name"] for r in app.get("/api/v1/recipes", headers=OP).json()["recipes"]
    }
    assert "openai-tts" not in names


def test_manifest_and_endpoint_auth(app, monkeypatch):
    from coordinator.services.rules import hash_key

    _wire(app, _fake_tts({}))
    assert app.get("/api/v1/recipes").status_code == 401
    assert app.post("/api/v1/tts-endpoints", json={"base_url": "http://t/v1"}).status_code == 401
    key = _invite(app, "manifest-node", queues=("prep",))
    node_headers = {"Authorization": f"Bearer {key}"}
    assert app.get("/api/v1/recipes", headers=node_headers).status_code == 200
    assert app.post(
        "/api/v1/tts-endpoints",
        headers=node_headers,
        json={"base_url": "http://t/v1"},
    ).status_code == 401
    monkeypatch.setattr(
        app.app.state, "agent_hashes", [hash_key("agent-secret")], raising=False
    )
    assert app.get(
        "/api/v1/recipes", headers={"Authorization": "Bearer agent-secret"}
    ).status_code == 200


def test_claim_response_carries_resolved_recipe_and_endpoint_details(app, sql, tmp_path):
    state = {"model": "fish_audio"}
    _wire(app, _fake_tts(state))
    app.post(
        "/api/v1/tts-endpoints",
        headers=OP,
        json={
            "endpoint_id": "fish",
            "base_url": "http://tts.test/v1",
            "api_key": "endpoint-secret",
            "model": "fish_audio",
            "timeout_seconds": 45,
        },
    )
    # GPU-less node is allowed to run convert while a live endpoint model exists.
    key = _invite(app, "api-node", queues=("convert",))
    registered = _register_node(app, "api-node", key, queues=("convert",), gpu=None)
    assert registered.status_code == 200, registered.text
    assert registered.json()["effective_queues"] == ["convert"]
    worker_id = str(uuid.uuid4())
    _register_worker(app, "api-node", key, worker_id)

    prep_id = _prep_job(tmp_path, sql)
    submitted = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "convert",
            "prep_job_id": prep_id,
            "metadata": {
                "voice_recipe": {"name": "openai-tts", "voice": "alloy"},
                "performance_style": "neutral",
            },
        },
    )
    assert submitted.status_code == 201, submitted.text
    job_id = submitted.json()["job_id"]

    # Queue message carries no endpoint secret.
    queued = json.loads(app.app.state.redis.lpop("convert:pending"))
    assert "endpoint-secret" not in json.dumps(queued)
    assert queued["voice_recipe"]["name"] == "openai-tts"

    # Operator job read shows the resolved recipe with endpoint key redacted.
    public = app.get(f"/api/v1/jobs/{job_id}", headers=OP)
    assert public.status_code == 200
    assert public.json()["resolved_recipe"]["name"] == "openai-tts"
    assert "api_key" not in public.json()["resolved_recipe"]["endpoint"]
    assert "endpoint-secret" not in public.text

    claim = app.post(
        f"/api/v1/jobs/{job_id}/claim",
        headers={"Authorization": f"Bearer {key}"},
        json={"worker_id": worker_id},
    )
    assert claim.status_code == 200, claim.text
    resolved = claim.json()["job"]["resolved_recipe"]
    assert resolved["name"] == "openai-tts"
    assert resolved["image"] == "audiobook-recipe-openai-tts:local"
    assert resolved["engine"] == "api"
    assert resolved["performance_style"] == "neutral"
    assert resolved["endpoint"] == {
        "endpoint_id": "fish",
        "base_url": "http://tts.test/v1",
        "api_key": "endpoint-secret",
        "model": "fish_audio",
        "voices": ["alloy", "nova"],
        "response_format": "wav",
        "timeout_seconds": 45,
        "voice": "alloy",
    }


def test_coordinator_image_copies_the_recipe_catalog():
    root = Path(__file__).resolve().parents[2]
    lines = (root / "deploy" / "coordinator.Dockerfile").read_text().splitlines()
    copies = [line.strip() for line in lines if line.strip().startswith("COPY ")]
    assert "COPY recipe /opt/audiobook/recipe" in copies


def test_convert_requires_enabled_recipe_and_declared_style_voice(app, sql, tmp_path):
    _wire(app, _fake_tts({"model": "fish_audio"}))
    prep_id = _prep_job(tmp_path, sql)

    missing = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={"type": "convert", "prep_job_id": prep_id, "metadata": {}},
    )
    assert missing.status_code == 400
    assert missing.json()["error"]["code"] == "invalid_request"

    unavailable = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "convert",
            "prep_job_id": prep_id,
            "metadata": {"voice_recipe": {"name": "openai-tts"}},
        },
    )
    assert unavailable.status_code == 400
    assert unavailable.json()["error"]["code"] == "recipe_unavailable"

    app.post(
        "/api/v1/tts-endpoints",
        headers=OP,
        json={"endpoint_id": "fish", "base_url": "http://tts.test/v1", "model": "fish_audio"},
    )
    bad_style = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "convert",
            "prep_job_id": prep_id,
            "metadata": {
                "voice_recipe": {"name": "openai-tts"},
                "performance_style": "noir-mystery",
            },
        },
    )
    assert bad_style.status_code == 400
    assert "performance style" in bad_style.json()["error"]["message"]

    bad_voice = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "convert",
            "prep_job_id": prep_id,
            "metadata": {"voice_recipe": {"name": "openai-tts", "voice": "invented"}},
        },
    )
    assert bad_voice.status_code == 400
    assert bad_voice.json()["error"]["code"] == "voice_unavailable"
    assert app.app.state.redis.llen("convert:pending") == 0
