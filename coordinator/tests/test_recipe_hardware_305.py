"""#305: convert claims are gated on node GPU/VRAM/RAM fit against recipe min_hardware."""

from __future__ import annotations

import uuid

import httpx
import pytest

from coordinator.services.tts_endpoints import TTSEndpointRegistry
from test_admission import insert_prep_job, write_package

pytestmark = pytest.mark.usefixtures("clean_db", "seed_llm_endpoint")

OP = {"Authorization": "Bearer operator-secret"}
HOURS = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}


def _fake_tts(state: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        if not state.get("up", True):
            return httpx.Response(503, json={"error": "down"})
        if request.url.path == "/v1/models":
            return httpx.Response(
                200, json={"data": [{"id": state.get("model", "fish_audio")}]}
            )
        if request.url.path == "/v1/audio/voices":
            return httpx.Response(200, json={"voices": [{"id": "alloy"}, "nova"]})
        return httpx.Response(404, json={"error": "not found"})

    return handler


def _wire_endpoint(app):
    registry = TTSEndpointRegistry(
        http=httpx.Client(transport=httpx.MockTransport(_fake_tts({"model": "fish_audio"})))
    )
    app.app.state.tts_endpoints = registry
    announced = app.post(
        "/api/v1/tts-endpoints",
        headers=OP,
        json={"endpoint_id": "fish", "base_url": "http://tts.test/v1", "model": "fish_audio"},
    )
    assert announced.status_code == 201, announced.text


def _invite(client, node_id, queues=("convert",)):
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


def _register_node(client, node_id, key, hardware):
    response = client.post(
        f"/api/v1/nodes/{node_id}/register",
        headers={"Authorization": f"Bearer {key}"},
        json={"queues": ["convert"], "hardware": hardware, "working_hours": HOURS},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _register_tts_worker(client, node_id, key):
    worker_id = str(uuid.uuid4())
    response = client.post(
        "/api/v1/workers/register",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "worker_id": worker_id,
            "node_id": node_id,
            "type": "tts",
            "queues": ["convert"],
        },
    )
    assert response.status_code == 201, response.text
    return worker_id


def _convert_job(app, sql, tmp_path, recipe, voice=None):
    prep_id = str(uuid.uuid4())
    pkg = write_package(tmp_path / f"pkg-{uuid.uuid4()}")
    insert_prep_job(sql, prep_id, f"file://{pkg}/")
    selection = {"name": recipe}
    if voice:
        selection["voice"] = voice
    submitted = app.post(
        "/api/v1/jobs",
        headers=OP,
        json={
            "type": "convert",
            "prep_job_id": prep_id,
            "metadata": {"voice_recipe": selection, "performance_style": "neutral"},
        },
    )
    assert submitted.status_code == 201, submitted.text
    return submitted.json()["job_id"]


def _claim(client, key, job_id, worker_id):
    return client.post(
        f"/api/v1/jobs/{job_id}/claim",
        headers={"Authorization": f"Bearer {key}"},
        json={"worker_id": worker_id},
    )


def test_low_vram_node_refused_and_fitting_node_claims(app, sql, tmp_path):
    low_key = _invite(app, "low-vram-node")
    _register_node(
        app,
        "low-vram-node",
        low_key,
        {"cpu": 4, "ram_gb": 16, "gpu": {"model": "GTX 1050", "vram_gb": 4}},
    )
    low_worker = _register_tts_worker(app, "low-vram-node", low_key)
    job_id = _convert_job(app, sql, tmp_path, "michael-cosyvoice")

    refused = _claim(app, low_key, job_id, low_worker)

    assert refused.status_code == 409, refused.text
    error = refused.json()["error"]
    assert error["code"] == "hardware_gpu_vram_insufficient"
    assert "vram" in error["code"]
    assert "gpu.vram_gb" in error["message"]
    assert "8" in error["message"]
    # Refusal did not consume the job or leave a claim lease behind.
    row = sql("SELECT status FROM jobs WHERE job_id = %s", (job_id,))[0]
    assert row["status"] == "submitted"
    assert sql("SELECT * FROM job_claims WHERE job_id = %s", (job_id,)) == []

    fit_key = _invite(app, "fit-vram-node")
    _register_node(
        app,
        "fit-vram-node",
        fit_key,
        {"cpu": 4, "ram_gb": 16, "gpu": {"model": "RTX 3060", "vram_gb": 8}},
    )
    fit_worker = _register_tts_worker(app, "fit-vram-node", fit_key)

    claimed = _claim(app, fit_key, job_id, fit_worker)

    assert claimed.status_code == 200, claimed.text
    body = claimed.json()
    assert body["job"]["resolved_recipe"]["name"] == "michael-cosyvoice"
    assert body["job"]["resolved_recipe"]["min_hardware"]["vram_gb"] == 8
    assert body["claim_token"]


def test_gpu_less_node_cannot_claim_gpu_recipe_but_can_claim_openai_tts(
    app, sql, tmp_path
):
    _wire_endpoint(app)
    key = _invite(app, "api-only-node")
    registered = _register_node(
        app, "api-only-node", key, {"cpu": 4, "ram_gb": 16, "gpu": None}
    )
    assert registered["effective_queues"] == ["convert"]
    worker_id = _register_tts_worker(app, "api-only-node", key)

    gpu_job_id = _convert_job(app, sql, tmp_path, "michael-cosyvoice")
    refused = _claim(app, key, gpu_job_id, worker_id)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "hardware_gpu_missing"
    assert "gpu" in refused.json()["error"]["code"]

    api_job_id = _convert_job(
        app, sql, tmp_path, "openai-tts", voice="alloy"
    )
    claimed = _claim(app, key, api_job_id, worker_id)
    assert claimed.status_code == 200, claimed.text
    resolved = claimed.json()["job"]["resolved_recipe"]
    assert resolved["name"] == "openai-tts"
    assert resolved["engine"] == "api"


def test_missing_or_unparseable_gpu_vram_fails_closed(app, sql, tmp_path):
    _wire_endpoint(app)
    job_id = _convert_job(app, sql, tmp_path, "michael-cosyvoice")
    hardware_cases = [
        ("no-gpu-node", {"cpu": 4, "ram_gb": 16}),
        ("null-gpu-node", {"cpu": 4, "ram_gb": 16, "gpu": None}),
        ("missing-vram-node", {"cpu": 4, "ram_gb": 16, "gpu": {"model": "RTX 3060"}}),
        (
            "null-vram-node",
            {"cpu": 4, "ram_gb": 16, "gpu": {"model": "RTX 3060", "vram_gb": None}},
        ),
        (
            "garbage-vram-node",
            {"cpu": 4, "ram_gb": 16, "gpu": {"model": "RTX 3060", "vram_gb": "lots"}},
        ),
    ]
    for node_id, hardware in hardware_cases:
        key = _invite(app, node_id)
        _register_node(app, node_id, key, hardware)
        worker_id = _register_tts_worker(app, node_id, key)

        refused = _claim(app, key, job_id, worker_id)

        assert refused.status_code == 409, (node_id, refused.text)
        code = refused.json()["error"]["code"]
        assert code.startswith("hardware_gpu"), (node_id, code)
        assert sql("SELECT * FROM job_claims WHERE job_id = %s", (job_id,)) == []

    row = sql("SELECT status FROM jobs WHERE job_id = %s", (job_id,))[0]
    assert row["status"] == "submitted"


def test_ram_below_recipe_minimum_refused_when_reported(app, sql, tmp_path):
    _wire_endpoint(app)
    job_id = _convert_job(app, sql, tmp_path, "michael-cosyvoice")

    small_key = _invite(app, "small-ram-node")
    _register_node(
        app,
        "small-ram-node",
        small_key,
        {"cpu": 4, "ram_gb": 8, "gpu": {"model": "RTX 3060", "vram_gb": 24}},
    )
    small_worker = _register_tts_worker(app, "small-ram-node", small_key)
    refused = _claim(app, small_key, job_id, small_worker)
    assert refused.status_code == 409, refused.text
    assert refused.json()["error"]["code"] == "hardware_ram_insufficient"
    assert "ram_gb" in refused.json()["error"]["message"]

    # RAM omitted from the report is not enforced ("where reported").
    unreported_key = _invite(app, "no-ram-node")
    _register_node(
        app,
        "no-ram-node",
        unreported_key,
        {"cpu": 4, "gpu": {"model": "RTX 3060", "vram_gb": 24}},
    )
    unreported_worker = _register_tts_worker(app, "no-ram-node", unreported_key)
    claimed = _claim(app, unreported_key, job_id, unreported_worker)
    assert claimed.status_code == 200, claimed.text
