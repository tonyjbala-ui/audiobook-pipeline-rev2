"""#273/#303: prep recommendations come only from the coordinator manifest."""

from __future__ import annotations

import httpx
import pytest

from package_contract.recipe_catalog import (
    RecipeCatalog,
    RecipeManifestError,
    RecipeSpec,
    StyleSpec,
    catalog_from_manifest,
    load_recipe_catalog,
    manifest_from_catalog,
)
from worker.common.llm_client import LLMClient, LLMSettings
from worker.prep.llm.analyzer import LLMAnalyzer
from worker.prep.worker import PrepWorker


class _NoCallClient(LLMClient):
    def __init__(self) -> None:
        super().__init__(LLMSettings(base_url="http://llm/v1", api_key="k", model="m"))

    def chat_json(self, **_kwargs):
        raise AssertionError("LLM client must not be called in this test")


def _catalog_payload() -> dict:
    return manifest_from_catalog(
        RecipeCatalog(
            recipes=(
                RecipeSpec(
                    name="stub-recipe",
                    image="stub-recipe:local",
                    narrator="Stub Narrator",
                    styles=(
                        StyleSpec(name="neutral", description="Even delivery"),
                        StyleSpec(name="noir-mystery", description="Deliberate"),
                    ),
                    voice="voices/stub.wav",
                    voices=("voices/stub.wav",),
                    version="1.0.0",
                    model="stub-model",
                    engine="stub-engine",
                ),
            )
        )
    )


class _FakeHttp:
    def __init__(self, *, status_code=200, payload=None, connect_error=False):
        self.status_code = status_code
        self.payload = payload if payload is not None else _catalog_payload()
        self.connect_error = connect_error
        self.get_calls = 0

    def get(self, url, headers=None):
        self.get_calls += 1
        if self.connect_error:
            raise httpx.ConnectError("connection refused")
        return type(
            "R",
            (),
            {
                "status_code": self.status_code,
                "json": lambda _self=None: self.payload,
            },
        )()


def _worker(http) -> PrepWorker:
    return PrepWorker(
        {
            "node_id": "n",
            "coordinator_url": "http://c/api/v1",
            "api_key": "k",
            "redis_host": "localhost",
            "redis_port": 6379,
        },
        http=http,
    )


def test_manifest_round_trips_the_real_catalog():
    catalog = load_recipe_catalog()
    parsed = catalog_from_manifest(manifest_from_catalog(catalog))
    assert parsed.recipe_names() == catalog.recipe_names()
    for name in catalog.recipe_names():
        original, rebuilt = catalog.by_name(name), parsed.by_name(name)
        assert rebuilt is not None
        assert rebuilt.image == original.image
        assert rebuilt.model == original.model
        assert rebuilt.engine == original.engine
        assert rebuilt.narrator == original.narrator
        assert rebuilt.voice == original.voice
        assert rebuilt.voices == original.voices
        assert rebuilt.min_hardware == original.min_hardware
        assert [(s.name, s.description) for s in rebuilt.styles] == [
            (s.name, s.description) for s in original.styles
        ]


@pytest.mark.parametrize(
    "payload",
    [
        "not an object",
        {"no_recipes": []},
        {"recipes": ["not an object"]},
        {"recipes": [{"image": "x"}]},
        {"recipes": [{"name": "r", "voices": "nope"}]},
        {"recipes": [{"name": "r", "voices": [], "styles": "nope"}]},
        {"recipes": [{"name": "r", "voices": [], "styles": [{"description": "no name"}]}]},
        {"recipes": [{"name": "r", "voices": [], "styles": [], "min_hardware": "nope"}]},
        {"recipes": [{"name": "r", "voices": [], "styles": [], "min_hardware": {"gpu": "yes"}}]},
        {
            "recipes": [
                {
                    "name": "r",
                    "voices": [],
                    "styles": [],
                    "min_hardware": {"gpu": True, "vram_gb": "lots"},
                }
            ]
        },
    ],
)
def test_malformed_manifests_raise_by_name(payload):
    with pytest.raises(RecipeManifestError):
        catalog_from_manifest(payload)


def test_worker_fetches_manifest_from_coordinator():
    http = _FakeHttp()
    worker = _worker(http)
    worker._ensure_recipe_catalog()
    assert http.get_calls == 1
    assert worker.analyzer.recipe_catalog is not None
    assert worker.analyzer.recipe_catalog.recipe_names() == ("stub-recipe",)


def test_injected_catalog_skips_the_fetch():
    http = _FakeHttp()
    analyzer = LLMAnalyzer(_NoCallClient(), recipe_catalog=load_recipe_catalog())
    worker = _worker(http)
    worker.analyzer = analyzer
    worker._ensure_recipe_catalog()
    assert http.get_calls == 0


@pytest.mark.parametrize("status_code", [401, 500, 503])
def test_http_failure_raises_named_error(status_code):
    worker = _worker(_FakeHttp(status_code=status_code))
    with pytest.raises(RecipeManifestError, match="HTTP %d" % status_code):
        worker._fetch_recipe_catalog()


def test_connection_failure_raises_named_error():
    worker = _worker(_FakeHttp(connect_error=True))
    with pytest.raises(RecipeManifestError, match="unreachable"):
        worker._fetch_recipe_catalog()


def test_empty_manifest_raises_named_error():
    worker = _worker(_FakeHttp(payload={"recipes": []}))
    with pytest.raises(RecipeManifestError, match="empty"):
        worker._fetch_recipe_catalog()


def test_malformed_manifest_response_raises_named_error():
    worker = _worker(_FakeHttp(payload={"docs": []}))
    with pytest.raises(RecipeManifestError, match="malformed"):
        worker._fetch_recipe_catalog()


def test_fetched_manifest_scopes_the_analysis():
    class _RecordingClient(_NoCallClient):
        def chat_json(self, *, system, user, temperature=None, max_tokens=None):
            self.user_prompt = user
            return {
                "subject_summary": "A historical study.",
                "author_tone": "Measured.",
                "narration_style_recommendations": [
                    {"style": "neutral", "reason": "Even", "confidence": "high"},
                    {"style": "invented-style", "reason": "Bogus", "confidence": "low"},
                    {"style": "noir-mystery", "reason": "Deliberate", "confidence": "low"},
                ],
                "suggested_voice_recipes": [
                    {"recipe": "narrator-deep-male-v2", "style": "neutral", "reason": "Legacy id"}
                ],
            }

    client = _RecordingClient()
    worker = _worker(_FakeHttp())
    worker.analyzer = LLMAnalyzer(client)
    worker._ensure_recipe_catalog()

    result = worker.analyzer.analyze(
        title="t", author="a", language="en", pages=[{"text": "sample text"}]
    )
    styles = [item["style"] for item in result["narration_style_recommendations"]]
    assert "invented-style" not in styles
    assert all(item["recipe"] != "narrator-deep-male-v2" for item in result["suggested_voice_recipes"])
    assert "stub-recipe" in client.user_prompt


def test_unavailable_manifest_fails_the_prep_job_named(tmp_path):
    from test_prep import _stub_prep_worker, make_test_pdf

    class _ManifestDownHttp:
        def post(self, url, headers=None, json=None, timeout=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def delete(self, url, headers=None):
            return type("R", (), {"status_code": 200, "raise_for_status": lambda self=None: None})()

        def get(self, url, headers=None, timeout=None):
            if url.endswith("/recipes"):
                return type(
                    "R",
                    (),
                    {
                        "status_code": 503,
                        "content": b"",
                        "raise_for_status": lambda self=None: None,
                        "json": lambda self=None: {"error": "down"},
                    },
                )()
            return type(
                "R",
                (),
                {
                    "status_code": 200,
                    "content": b"",
                    "raise_for_status": lambda self=None: None,
                    "json": lambda self=None: {"status": "submitted"},
                },
            )()

    out = tmp_path / "out"
    out.mkdir()
    pdf_path = tmp_path / "book.pdf"
    pdf_path.write_bytes(make_test_pdf())
    worker = _stub_prep_worker(tmp_path, out, http=_ManifestDownHttp())
    worker.analyzer = LLMAnalyzer(_NoCallClient())
    with pytest.raises(RecipeManifestError, match="HTTP 503"):
        worker.process_job(
            {
                "job_id": "j-manifest-down",
                "input_format": "pdf",
                "input_url": f"file://{pdf_path}",
                "metadata": {"title": "T", "author": "A"},
            }
        )
