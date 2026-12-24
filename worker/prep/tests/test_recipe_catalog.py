"""Tests for recipe catalog aggregation and recommendation prompt plumbing (#217)."""

from __future__ import annotations

import shutil
from pathlib import Path

import yaml

from worker.common.llm_client import LLMClient, LLMSettings
from worker.prep.llm.analyzer import LLMAnalyzer
from worker.prep.llm.prompts import build_user_prompt
from package_contract.recipe_catalog import (
    DEFAULT_RECIPE_DIR,
    RECIPE_DIR_ENV,
    load_recipe_catalog,
)

LEGACY_HARDCODED_RECIPES = (
    "narrator-deep-male-v2",
    "narrator-warm-female-v1",
    "narrator-neutral-v1",
)


class _RecordingClient(LLMClient):
    def __init__(self) -> None:
        super().__init__(LLMSettings(base_url="http://llm/v1", api_key="k", model="m"))
        self.prompts: list[str] = []

    def chat_json(self, *, system, user, temperature=None, max_tokens=None):
        self.prompts.append(user)
        return {
            "subject_summary": "A historical study.",
            "author_tone": "Measured and analytical.",
            "narration_style_recommendations": [
                {"style": "neutral", "reason": "Even tone", "confidence": "high"},
                {"style": "noir-mystery", "reason": "Deliberate", "confidence": "low"},
                {"style": "childrens-story", "reason": "Contrast", "confidence": "low"},
            ],
            "suggested_voice_recipes": [],
        }


def test_catalog_aggregates_both_shipped_recipes(monkeypatch):
    monkeypatch.delenv(RECIPE_DIR_ENV, raising=False)
    catalog = load_recipe_catalog()

    assert catalog.recipe_names() == ("ggardner-indextts", "michael-cosyvoice", "openai-tts")

    openai = catalog.by_name("openai-tts")
    assert openai is not None
    assert openai.image == "audiobook-recipe-openai-tts:local"
    assert openai.model == "fish_audio"
    assert openai.model_source == "endpoint"
    openai_styles = {s.name: s.description for s in openai.styles}
    assert set(openai_styles) == {"neutral"}
    assert "Steady, warm" in openai_styles["neutral"]

    cosy = catalog.by_name("michael-cosyvoice")
    assert cosy is not None
    assert cosy.image == "audiobook-recipe-michael-cosyvoice:local"
    assert cosy.narrator == "Grover Gardner"
    assert cosy.voice == "voices/ggardner.wav"
    assert cosy.voices == ("voices/ggardner.wav", "voices/Michael.wav")
    cosy_styles = {s.name: s.description for s in cosy.styles}
    assert set(cosy_styles) == {"neutral", "childrens-story", "noir-mystery"}
    assert "Even delivery" in cosy_styles["neutral"]
    assert "Bright, energetic" in cosy_styles["childrens-story"]
    assert "Slow, gravelly" in cosy_styles["noir-mystery"]

    indextts = catalog.by_name("ggardner-indextts")
    assert indextts is not None
    assert indextts.image == "audiobook-recipe-ggardner-indextts:local"
    assert indextts.narrator == "Michael (IndexTTS-2.5)"
    assert indextts.voice == "voices/hamilton.wav"
    assert indextts.voices == ("voices/hamilton.wav",)
    index_styles = {s.name: s.description for s in indextts.styles}
    assert set(index_styles) == {"neutral", "noir-mystery", "childrens-story"}
    assert "Steady, warm" in index_styles["neutral"]
    assert "deliberate pacing" in index_styles["noir-mystery"]
    assert "quickened pace" in index_styles["childrens-story"]


def test_catalog_parses_recipe_min_hardware():
    catalog = load_recipe_catalog()

    cosy = catalog.by_name("michael-cosyvoice")
    assert cosy is not None
    assert cosy.min_hardware.gpu is True
    assert cosy.min_hardware.vram_gb == 8
    assert cosy.min_hardware.ram_gb == 16
    assert cosy.min_hardware.disk_gb == 25

    indextts = catalog.by_name("ggardner-indextts")
    assert indextts is not None
    assert indextts.min_hardware.gpu is True
    assert indextts.min_hardware.vram_gb == 10
    assert indextts.min_hardware.ram_gb == 16
    assert indextts.min_hardware.disk_gb == 20

    openai = catalog.by_name("openai-tts")
    assert openai is not None
    assert openai.min_hardware.gpu is False
    assert openai.min_hardware.vram_gb == 0
    assert openai.min_hardware.ram_gb == 4
    assert openai.min_hardware.disk_gb == 10


def test_manifest_serializes_recipe_min_hardware():
    from package_contract.recipe_catalog import manifest_from_catalog

    payload = manifest_from_catalog(load_recipe_catalog())
    by_name = {recipe["name"]: recipe for recipe in payload["recipes"]}
    assert by_name["michael-cosyvoice"]["min_hardware"] == {
        "gpu": True,
        "vram_gb": 8,
        "ram_gb": 16,
        "disk_gb": 25,
    }
    assert by_name["openai-tts"]["min_hardware"] == {
        "gpu": False,
        "vram_gb": 0,
        "ram_gb": 4,
        "disk_gb": 10,
    }


def test_prompt_uses_declared_catalog_and_drops_hardcoded_ids(monkeypatch):
    monkeypatch.delenv(RECIPE_DIR_ENV, raising=False)
    prompt = build_user_prompt(
        title="The Prince",
        author="Niccolo Machiavelli",
        language="en",
        sample_text="All states and dominions that have held sway over men.",
    )

    for legacy_id in LEGACY_HARDCODED_RECIPES:
        assert legacy_id not in prompt

    assert "michael-cosyvoice" in prompt
    assert "audiobook-recipe-michael-cosyvoice:local" in prompt
    assert "Grover Gardner" in prompt
    assert "voices/ggardner.wav" in prompt
    assert "voices/Michael.wav" in prompt
    assert "Even delivery, neutral tone, conversational register" in prompt

    assert "ggardner-indextts" in prompt
    assert "audiobook-recipe-ggardner-indextts:local" in prompt
    assert "Michael (IndexTTS-2.5)" in prompt
    assert "voices/hamilton.wav" in prompt
    assert "Steady, warm, engaged narration" in prompt


def test_editing_temp_recipe_yaml_changes_prompt_without_prep_code_edit(
    tmp_path: Path, monkeypatch
):
    recipe_dir = tmp_path / "recipes"
    target_dir = recipe_dir / "michael-cosyvoice"
    target_dir.mkdir(parents=True)
    manifest_path = target_dir / "recipe.yaml"
    shutil.copy2(DEFAULT_RECIPE_DIR / "michael-cosyvoice" / "recipe.yaml", manifest_path)

    monkeypatch.setenv(RECIPE_DIR_ENV, str(recipe_dir))
    client = _RecordingClient()
    analyzer = LLMAnalyzer(client)

    analyzer.analyze(
        title="Book",
        author="Author",
        language="en",
        pages=[{"text": "Opening chapter text."}],
    )
    before_prompt = client.prompts[-1]
    assert "dramatic-history" not in before_prompt
    assert "voices/custom-reader.wav" not in before_prompt
    assert "Custom Reader" not in before_prompt

    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    manifest["styles"].append(
        {
            "name": "dramatic-history",
            "description": "Measured documentary cadence with weight on dates",
            "prompt": "styles/dramatic-history.j2",
        }
    )
    manifest["tts"]["voice"] = "voices/custom-reader.wav"
    manifest["tts"]["voices"]["voices/custom-reader.wav"] = "Custom Reader"
    manifest_path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    analyzer.analyze(
        title="Book",
        author="Author",
        language="en",
        pages=[{"text": "Opening chapter text."}],
    )
    after_prompt = client.prompts[-1]
    assert "dramatic-history" in after_prompt
    assert "Measured documentary cadence with weight on dates" in after_prompt
    assert "voices/custom-reader.wav (active)" in after_prompt
    assert "Custom Reader" in after_prompt


def test_missing_recipe_dir_handled_honestly_without_hardcoded_fallback(
    tmp_path: Path, monkeypatch
):
    missing_dir = tmp_path / "no-such-recipes"
    monkeypatch.setenv(RECIPE_DIR_ENV, str(missing_dir))

    catalog = load_recipe_catalog()
    assert not catalog
    assert len(catalog) == 0

    prompt = build_user_prompt(
        title="Book",
        author="Author",
        language="en",
        sample_text="Chapter 1 text.",
    )
    assert "no recipe declarations are available" in prompt
    for legacy_id in LEGACY_HARDCODED_RECIPES:
        assert legacy_id not in prompt

    client = _RecordingClient()
    analyzer = LLMAnalyzer(client)
    analyzer.analyze(
        title="Book",
        author="Author",
        language="en",
        pages=[{"text": "Chapter 1 text."}],
    )
    assert "no recipe declarations are available" in client.prompts[-1]
    for legacy_id in LEGACY_HARDCODED_RECIPES:
        assert legacy_id not in client.prompts[-1]


def test_empty_recipe_dir_handled_honestly(tmp_path: Path, monkeypatch):
    empty_dir = tmp_path / "empty-recipes"
    empty_dir.mkdir()
    monkeypatch.setenv(RECIPE_DIR_ENV, str(empty_dir))

    catalog = load_recipe_catalog()
    assert not catalog
    prompt = build_user_prompt(
        title="Book", author="Author", language="en", sample_text="Chapter 1 text."
    )
    assert "no recipe declarations are available" in prompt
    for legacy_id in LEGACY_HARDCODED_RECIPES:
        assert legacy_id not in prompt
