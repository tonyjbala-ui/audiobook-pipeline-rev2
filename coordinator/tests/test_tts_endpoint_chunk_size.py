"""#363: optional per-endpoint chunk_size override is stored and claimed."""

from __future__ import annotations

import httpx

from coordinator.services.tts_endpoints import TTSEndpointRegistry


def _client():
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/models":
            return httpx.Response(200, json={"data": [{"id": "fish_audio"}]})
        if request.url.path == "/v1/audio/voices":
            return httpx.Response(200, json={"voices": [{"id": "alloy"}]})
        return httpx.Response(404, json={"error": "not found"})

    return httpx.Client(transport=httpx.MockTransport(handler))


def test_endpoint_chunk_size_is_public_and_in_claim_snapshot():
    registry = TTSEndpointRegistry(http=_client())
    try:
        public = registry.announce({
            "endpoint_id": "fish",
            "base_url": "http://tts.test/v1",
            "model": "fish_audio",
            "chunk_size": 500,
        })
        assert public["chunk_size"] == 500
        snapshot = registry.endpoint_for_model("fish_audio").snapshot()
        assert snapshot["chunk_size"] == 500
    finally:
        registry.close()


def test_endpoint_without_chunk_size_omits_snapshot_override():
    registry = TTSEndpointRegistry(http=_client())
    try:
        public = registry.announce({
            "endpoint_id": "fish",
            "base_url": "http://tts.test/v1",
            "model": "fish_audio",
        })
        assert public["chunk_size"] is None
        snapshot = registry.endpoint_for_model("fish_audio").snapshot()
        assert "chunk_size" not in snapshot
    finally:
        registry.close()
