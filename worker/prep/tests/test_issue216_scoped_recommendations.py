"""Recommendations are scoped to styles/recipes declared by available recipes (#216)."""

from __future__ import annotations

from pathlib import Path

import pytest

from worker.common.llm_client import LLMClient, LLMError, LLMSettings
from worker.prep.llm.analyzer import LLMAnalyzer, normalize_analysis
from worker.prep.llm.prompts import SYSTEM_PROMPT
from worker.prep.llm.recipe_catalog import RecipeCatalog, load_recipe_catalog


@pytest.fixture(autouse=True)
def _no_recipe_dir_override(monkeypatch):
    monkeypatch.delenv("PREP_RECIPE_DIR", raising=False)


def _raw(styles, recipes=()):
    return {
        "subject_summary": "A castle mystery.",
        "author_tone": "Dark and slow.",
        "narration_style_recommendations": [
            {"style": s, "reason": "fits", "confidence": "high"} for s in styles
        ],
        "suggested_voice_recipes": [
            {"recipe": r, "style": s, "reason": "fits"} for r, s in recipes
        ],
    }


class _Client(LLMClient):
    def __init__(self, payload):
        super().__init__(LLMSettings(base_url="http://llm/v1", api_key="k", model="m"))
        self.payload = payload
        self.systems: list[str] = []

    def chat_json(self, *, system, user, temperature=None, max_tokens=None):
        self.systems.append(system)
        return self.payload


def _analyze(payload, catalog=None):
    client = _Client(payload)
    analyzer = LLMAnalyzer(client, recipe_catalog=catalog)
    result = analyzer.analyze(
        title="T", author="A", language="en", pages=[{"text": "Chapter 1. Text."}]
    )
    return result, client


def test_out_of_set_style_and_recipe_never_reach_the_package():
    result, _ = _analyze(
        _raw(
            ["noir-mystery", "literary-fiction", "neutral", "warm"],
            [("narrator-deep-male-v2", "noir-mystery"), ("narrator-warm-female-v1", "neutral")],
        )
    )
    styles = [i["style"] for i in result["narration_style_recommendations"]]
    assert styles == ["noir-mystery", "neutral"]
    assert result["suggested_voice_recipes"] == []


def test_declared_recommendations_are_kept_and_recorded_as_declared():
    result, _ = _analyze(
        _raw(
            ["Noir Mystery", "neutral", "childrens_story"],
            [("michael-cosyvoice", "Noir-Mystery"), ("ggardner-indextts", "neutral")],
        )
    )
    assert [i["style"] for i in result["narration_style_recommendations"]] == [
        "noir-mystery",
        "neutral",
        "childrens-story",
    ]
    assert [(i["recipe"], i["style"]) for i in result["suggested_voice_recipes"]] == [
        ("michael-cosyvoice", "noir-mystery"),
        ("ggardner-indextts", "neutral"),
    ]


def test_all_out_of_set_styles_are_rejected():
    with pytest.raises(LLMError, match="no style declared"):
        _analyze(_raw(["literary-fiction", "warm", "dramatic"]))


def test_recipe_style_must_be_declared_by_that_recipe(tmp_path: Path):
    for name, styles in (("alpha", ["neutral", "noir-mystery"]), ("beta", ["neutral"])):
        d = tmp_path / name
        d.mkdir()
        body = f'name: "{name}"\nstyles:\n' + "".join(
            f'  - name: "{s}"\n' for s in styles
        )
        (d / "recipe.yaml").write_text(body)
    catalog = load_recipe_catalog(tmp_path)
    result = normalize_analysis(
        _raw(["neutral", "noir-mystery", "neutral"], [("beta", "noir-mystery"), ("beta", "neutral")]), catalog
    )
    assert [(i["recipe"], i["style"]) for i in result["suggested_voice_recipes"]] == [
        ("beta", "neutral")
    ]


def test_endpoint_declared_recipe_without_image_is_catalogued(tmp_path: Path):
    d = tmp_path / "remote-endpoint-voice"
    d.mkdir()
    (d / "recipe.yaml").write_text(
        'name: "remote-endpoint-voice"\n'
        "endpoint:\n  base_url: \"http://tts.example/v1\"\n"
        "styles:\n  - name: \"neutral\"\n  - name: \"noir-mystery\"\n"
    )
    catalog = load_recipe_catalog(tmp_path)
    spec = catalog.by_name("remote-endpoint-voice")
    assert spec is not None and spec.image == ""
    assert "remote-endpoint-voice" in catalog.format_for_prompt()
    result, _ = _analyze(
        _raw(["noir-mystery", "childrens-story", "neutral"], [("remote-endpoint-voice", "noir-mystery")]),
        catalog,
    )
    assert [i["style"] for i in result["narration_style_recommendations"]] == ["noir-mystery", "neutral"]
    assert result["suggested_voice_recipes"][0]["recipe"] == "remote-endpoint-voice"


def test_empty_catalog_leaves_analysis_unscoped(tmp_path: Path):
    catalog = load_recipe_catalog(tmp_path)
    assert not catalog
    result, _ = _analyze(_raw(["literary-fiction", "warm", "neutral"]), catalog)
    assert len(result["narration_style_recommendations"]) == 3


def test_normalize_without_catalog_is_unchanged():
    result = normalize_analysis(_raw(["literary-fiction", "warm", "neutral"]))
    assert len(result["narration_style_recommendations"]) == 3
    assert isinstance(RecipeCatalog(recipes=()), RecipeCatalog)


def test_system_prompt_constrains_styles_to_declared_ones():
    assert "never invent styles or" in SYSTEM_PROMPT


def test_style_name_variants_with_apostrophes_and_spaces_match():
    result, _ = _analyze(_raw(["Children's Story", "noir - mystery", "neutral"]))
    assert [i["style"] for i in result["narration_style_recommendations"]] == [
        "childrens-story",
        "noir-mystery",
        "neutral",
    ]


def test_duplicate_recommendations_are_collapsed():
    result, _ = _analyze(_raw(["neutral", "Neutral", "noir-mystery"]))
    assert [i["style"] for i in result["narration_style_recommendations"]] == [
        "neutral",
        "noir-mystery",
    ]


def _write_recipe(root: Path, name: str, styles):
    d = root / name
    d.mkdir()
    body = f'name: "{name}"\n'
    if styles:
        body += "styles:\n" + "".join(f'  - name: "{s}"\n' for s in styles)
    (d / "recipe.yaml").write_text(body)


def test_catalog_without_declared_styles_does_not_fail_prep(tmp_path: Path):
    _write_recipe(tmp_path, "endpoint-voice", [])
    catalog = load_recipe_catalog(tmp_path)
    assert catalog and not catalog.all_style_names()
    result, _ = _analyze(
        _raw(["literary-fiction", "warm", "neutral"], [("endpoint-voice", "warm")]),
        catalog,
    )
    assert len(result["narration_style_recommendations"]) == 3
    assert result["suggested_voice_recipes"][0]["recipe"] == "endpoint-voice"


def test_single_declared_style_allows_one_recommendation(tmp_path: Path):
    _write_recipe(tmp_path, "solo", ["neutral"])
    catalog = load_recipe_catalog(tmp_path)
    result = normalize_analysis(_raw(["neutral"]), catalog)
    assert [i["style"] for i in result["narration_style_recommendations"]] == ["neutral"]
