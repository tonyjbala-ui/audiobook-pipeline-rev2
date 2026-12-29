"""Operator pronunciation lexicon (#352) — parser, validation, uptake, and
clean-script immutability.

Parser structure adapted with credit from tonyjbala-ui's prototype in fork
commit 27125e75eada9c74cca03d18bca14716a29f9d78; the text-substitution
mechanism is intentionally not used.
"""

from __future__ import annotations

import copy
import json
import pathlib

import pytest

from common.annotation import compose_tts_text
from common.lexicon import (
    Lexeme,
    LexiconError,
    PronunciationUptake,
    apply_pronunciation,
    build_pronunciation_component,
    load_book_lexicon,
    load_pronunciation_component,
    parse_json_lexicon,
    parse_pls_xml,
)

RECIPE_ROOT = pathlib.Path(__file__).resolve().parents[2]


def script_for(*texts: str) -> dict:
    return {
        "chapters": [
            {
                "chapter": 1,
                "title": "Chapter One",
                "section": "ch1",
                "segments": [
                    {"id": "seg-001", "text": "Intro header.", "content_type": "header"},
                    *[
                        {
                            "id": f"seg-{i + 2:03d}",
                            "text": text,
                            "content_type": "author",
                        }
                        for i, text in enumerate(texts)
                    ],
                ],
            }
        ]
    }


COSY_UPTAKE = PronunciationUptake(
    engine="cosyvoice3",
    phoneme_supported=True,
    phoneme_renderer="bracket_tokens",
    phoneme_alphabets=("cmu", "pinyin"),
    alias_respelling_supported=False,
    phoneme_declared=True,
    alias_respelling_declared=True,
)
INDEX_UPTAKE = PronunciationUptake(
    engine="indextts2.5",
    phoneme_supported=True,
    phoneme_renderer="angle_inline",
    phoneme_template="<{word}|{reading}>",
    phoneme_alphabets=("cmu", "pinyin", "kana"),
    alias_respelling_supported=False,
    phoneme_declared=True,
    alias_respelling_declared=True,
)
OPENAI_UPTAKE = PronunciationUptake(
    engine="openai-tts-api",
    phoneme_supported=False,
    alias_respelling_supported=True,
    phoneme_declared=True,
    alias_respelling_declared=True,
)


# --- parsing ---------------------------------------------------------------


def test_parse_pls_alias_and_phoneme():
    xml = """<?xml version="1.0" encoding="UTF-8"?>
    <lexicon version="1.0" xmlns="http://www.w3.org/2005/01/pronunciation-lexicon"
             alphabet="cmu" xml:lang="en-US">
      <lexeme>
        <grapheme>Sidhe</grapheme>
        <alias>Shee</alias>
      </lexeme>
      <lexeme>
        <grapheme>Inishark</grapheme>
        <phoneme alphabet="cmu">IH1 N IH0 SH AA0 RK</phoneme>
      </lexeme>
      <lexeme>
        <grapheme>Puca</grapheme>
        <phoneme ph="P UW1 K AH0"/>
      </lexeme>
    </lexicon>"""
    lexemes = parse_pls_xml(xml, source="lexicon.pls")
    assert [(lx.grapheme, lx.alias, lx.phoneme, lx.alphabet) for lx in lexemes] == [
        ("Sidhe", "Shee", None, ""),
        ("Inishark", None, "IH1 N IH0 SH AA0 RK", "cmu"),
        ("Puca", None, "P UW1 K AH0", "cmu"),
    ]


def test_parse_pls_multiple_graphemes_and_case_sensitive():
    xml = """<lexicon xmlns="http://www.w3.org/2005/01/pronunciation-lexicon" alphabet="cmu">
      <lexeme>
        <grapheme case_sensitive="true">Rath</grapheme>
        <grapheme>Ráth</grapheme>
        <phoneme>R AE1 TH</phoneme>
      </lexeme>
    </lexicon>"""
    lexemes = parse_pls_xml(xml)
    assert [lx.grapheme for lx in lexemes] == ["Rath", "Ráth"]
    assert all(lx.case_sensitive for lx in lexemes)


def test_parse_json_map_list_and_versioned_entries():
    mapped = parse_json_lexicon(
        {
            "Sidhe": "Shee",
            "Puca": {"alias": "Poo-ka"},
            "Inishark": {"phoneme": "IH1 N IH0 SH AA0 RK", "alphabet": "cmu"},
        },
        source="lexicon.json",
    )
    assert [(lx.grapheme, lx.alias, lx.phoneme, lx.alphabet) for lx in mapped] == [
        ("Sidhe", "Shee", None, ""),
        ("Puca", "Poo-ka", None, ""),
        ("Inishark", None, "IH1 N IH0 SH AA0 RK", "cmu"),
    ]

    listed = parse_json_lexicon(
        [{"grapheme": "Rath", "phoneme": "R AE1 TH", "alphabet": "cmu", "case_sensitive": True}]
    )
    assert listed[0].grapheme == "Rath" and listed[0].case_sensitive

    versioned = parse_json_lexicon(
        {
            "version": 1,
            "alphabet": "cmu",
            "entries": [{"grapheme": "Sidhe", "phoneme": "SH IY1"}],
        }
    )
    assert versioned == [Lexeme(grapheme="Sidhe", phoneme="SH IY1", alphabet="cmu", source="<json>")]


def test_load_book_lexicon_reads_both_package_files(tmp_path):
    (tmp_path / "lexicon.pls").write_text(
        '<lexicon xmlns="http://www.w3.org/2005/01/pronunciation-lexicon" alphabet="cmu">'
        "<lexeme><grapheme>Sidhe</grapheme><phoneme>SH IY1</phoneme></lexeme></lexicon>"
    )
    (tmp_path / "lexicon.json").write_text(json.dumps({"Puca": "Poo-ka"}))
    lexemes = load_book_lexicon(tmp_path)
    assert {lx.grapheme for lx in lexemes} == {"Sidhe", "Puca"}


def test_malformed_pls_and_json_fail_loud(tmp_path):
    (tmp_path / "lexicon.pls").write_text("<lexicon>")
    with pytest.raises(LexiconError) as exc:
        load_book_lexicon(tmp_path)
    assert exc.value.issues[0].code == "parse_error"


# --- uptake declarations ---------------------------------------------------


def test_each_recipe_declares_pronunciation_uptake():
    cosy = PronunciationUptake.from_capabilities(
        RECIPE_ROOT / "michael-cosyvoice" / "engine" / "capabilities.yaml"
    )
    index = PronunciationUptake.from_capabilities(
        RECIPE_ROOT / "ggardner-indextts" / "engine" / "capabilities.yaml"
    )
    openai = PronunciationUptake.from_capabilities(
        RECIPE_ROOT / "openai-tts" / "engine" / "capabilities.yaml"
    )
    assert (cosy.engine, cosy.phoneme_supported, cosy.phoneme_renderer) == (
        "cosyvoice3", True, "bracket_tokens",
    )
    assert cosy.alias_respelling_supported is False
    assert (index.engine, index.phoneme_supported, index.phoneme_renderer) == (
        "indextts2.5", True, "angle_inline",
    )
    assert index.phoneme_template == "<{word}|{reading}>"
    assert index.alias_respelling_supported is False
    # Plain-text-only engine: respelling is explicit, phonemes are explicitly absent.
    assert openai.phoneme_supported is False
    assert openai.alias_respelling_supported is True
    assert openai.phoneme_declared and openai.alias_respelling_declared


# --- validation: match / no-match / conflict / word validation -------------


def test_match_builds_annotated_component_and_leaves_clean_script_immutable():
    script = script_for("The Sidhe crossed the Inishark road. Sidhe again.")
    before = copy.deepcopy(script)
    component = build_pronunciation_component(
        [
            Lexeme(grapheme="Sidhe", phoneme="SH IY1", alphabet="cmu"),
            Lexeme(grapheme="Inishark", phoneme="IH1 N IH0 SH AA0 RK", alphabet="cmu"),
        ],
        script,
        COSY_UPTAKE,
    )
    assert script == before  # clean script is never edited
    assert component["applied"] == "phoneme"
    assert len(component["entries"]) == 2
    sidhe = component["entries"][0]
    assert sidhe["grapheme"] == "Sidhe"
    assert len(sidhe["occurrences"]) == 2
    assert all(o["segment_id"] == "seg-002" for o in sidhe["occurrences"])
    assert sidhe["occurrences"][0]["word_count"] == 1
    assert sidhe["reading_kind"] == "phoneme"

    rendered = apply_pronunciation(script["chapters"][0]["segments"][1]["text"], component, "seg-002")
    assert rendered == "The [SH][IY1] crossed the [IH1][N][IH0][SH][AA0][RK] road. [SH][IY1] again."
    assert script == before


def test_entry_matching_nothing_is_an_error():
    script = script_for("The Sidhe crossed the road.")
    with pytest.raises(LexiconError) as exc:
        build_pronunciation_component(
            [Lexeme(grapheme="Absent", phoneme="AE1 B S AH0 N T", alphabet="cmu")],
            script,
            COSY_UPTAKE,
        )
    assert [i.code for i in exc.value.issues] == ["no_match"]


def test_conflicting_entries_are_an_error():
    script = script_for("The Sidhe walked home.")
    with pytest.raises(LexiconError) as exc:
        build_pronunciation_component(
            [
                Lexeme(grapheme="Sidhe", phoneme="SH IY1", alphabet="cmu", source="a.pls"),
                Lexeme(grapheme="Sidhe", phoneme="S IH1 D", alphabet="cmu", source="b.json"),
            ],
            script,
            COSY_UPTAKE,
        )
    assert "conflict" in {i.code for i in exc.value.issues}


def test_entry_failing_word_validation_is_an_error():
    script = script_for("The Sidhe walked home.")
    with pytest.raises(LexiconError) as exc:
        build_pronunciation_component(
            [Lexeme(grapheme="Sidhe!", phoneme="SH IY1", alphabet="cmu")],
            script,
            COSY_UPTAKE,
        )
    assert "word_validation" in {i.code for i in exc.value.issues}


def test_engine_that_cannot_honor_entry_surfaces_error():
    script = script_for("The Sidhe walked home.")
    # Plain-text engine accepts alias but not phoneme.
    with pytest.raises(LexiconError) as exc:
        build_pronunciation_component(
            [Lexeme(grapheme="Sidhe", phoneme="SH IY1", alphabet="cmu")],
            script,
            OPENAI_UPTAKE,
        )
    assert "unsupported_reading" in {i.code for i in exc.value.issues}

    # Phoneme-capable engine rejects alias-only entries (no silent text edit).
    with pytest.raises(LexiconError) as exc:
        build_pronunciation_component(
            [Lexeme(grapheme="Sidhe", alias="Shee")],
            script,
            INDEX_UPTAKE,
        )
    assert "unsupported_reading" in {i.code for i in exc.value.issues}


def test_unsupported_phoneme_alphabet_surfaces_error():
    script = script_for("The Sidhe walked home.")
    with pytest.raises(LexiconError) as exc:
        build_pronunciation_component(
            [Lexeme(grapheme="Sidhe", phoneme="ʃiː", alphabet="ipa")],
            script,
            COSY_UPTAKE,
        )
    assert "unsupported_alphabet" in {i.code for i in exc.value.issues}


# --- engine renderers and performance-layer composition --------------------


def test_indextts_angle_inline_renderer():
    script = script_for("The Sidhe walked home.")
    component = build_pronunciation_component(
        [Lexeme(grapheme="Sidhe", phoneme="SH IY1", alphabet="cmu")],
        script,
        INDEX_UPTAKE,
    )
    assert apply_pronunciation("The Sidhe walked home.", component, "seg-002") == (
        "The <Sidhe|SH IY1> walked home."
    )


def test_openai_alias_respelling_is_performance_layer_only():
    script = script_for("The Sidhe walked home.")
    before = copy.deepcopy(script)
    component = build_pronunciation_component(
        [Lexeme(grapheme="Sidhe", alias="Shee")],
        script,
        OPENAI_UPTAKE,
    )
    assert script == before
    assert component["applied"] == "alias"
    assert apply_pronunciation("The Sidhe walked home.", component, "seg-002") == (
        "The Shee walked home."
    )
    assert script == before


def test_compose_tts_text_combines_pronunciation_and_declared_tag():
    script = script_for("He waited for Sidhe and went on.")
    component = build_pronunciation_component(
        [Lexeme(grapheme="Sidhe", alias="Shee")],
        script,
        OPENAI_UPTAKE,
    )
    clean = script["chapters"][0]["segments"][1]["text"]
    cues = {"tags": [{"tag": "[breath]", "after_word_index": 5}], "direction": None}
    out = compose_tts_text(clean, cues, pronunciation=component, segment_id="seg-002")
    assert "Shee" in out
    assert "[breath]" in out
    assert out.index("[breath]") > out.index("Shee")
    assert clean == "He waited for Sidhe and went on."  # input untouched


def test_load_pronunciation_component_from_book_package(tmp_path):
    script = script_for("The Sidhe walked home.")
    script_path = tmp_path / "script.json"
    script_path.write_text(json.dumps(script))
    (tmp_path / "lexicon.json").write_text(
        json.dumps({"Sidhe": {"phoneme": "SH IY1", "alphabet": "cmu"}})
    )
    component = load_pronunciation_component(
        tmp_path, script, RECIPE_ROOT / "michael-cosyvoice" / "engine" / "capabilities.yaml"
    )
    assert component["entries"][0]["grapheme"] == "Sidhe"


def test_pls_phoneme_entry_flows_through_index_and_cosyvoice_capabilities(tmp_path):
    script = script_for("The Sidhe walked home.")
    (tmp_path / "lexicon.pls").write_text(
        '<lexicon xmlns="http://www.w3.org/2005/01/pronunciation-lexicon" alphabet="cmu">'
        "<lexeme><grapheme>Sidhe</grapheme>"
        "<phoneme>SH IY1</phoneme></lexeme></lexicon>"
    )
    cosy = load_pronunciation_component(
        tmp_path, script, RECIPE_ROOT / "michael-cosyvoice" / "engine" / "capabilities.yaml"
    )
    index = load_pronunciation_component(
        tmp_path, script, RECIPE_ROOT / "ggardner-indextts" / "engine" / "capabilities.yaml"
    )
    clean = script["chapters"][0]["segments"][1]["text"]
    assert apply_pronunciation(clean, cosy, "seg-002") == "The [SH][IY1] walked home."
    assert apply_pronunciation(clean, index, "seg-002") == "The <Sidhe|SH IY1> walked home."


def test_pls_alias_entry_flows_through_openai_plain_text_capabilities(tmp_path):
    script = script_for("The Sidhe walked home.")
    (tmp_path / "lexicon.pls").write_text(
        '<lexicon xmlns="http://www.w3.org/2005/01/pronunciation-lexicon">'
        "<lexeme><grapheme>Sidhe</grapheme><alias>Shee</alias></lexeme></lexicon>"
    )
    openai = load_pronunciation_component(
        tmp_path, script, RECIPE_ROOT / "openai-tts" / "engine" / "capabilities.yaml"
    )
    assert openai["uptake"]["phoneme"]["supported"] is False
    assert openai["uptake"]["alias_respelling"]["supported"] is True
    assert apply_pronunciation(
        script["chapters"][0]["segments"][1]["text"], openai, "seg-002"
    ) == "The Shee walked home."



# --- system-generated lexicon + optional operator override (#352 generation) ---


def test_generated_lexicon_drops_invalid_entries_with_report():
    script = script_for(
        "The Sidhe crossed the Inishark road and met Unhonorable."
    )
    before = copy.deepcopy(script)
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        package = pathlib.Path(td)
        (package / "generated-lexicon.json").write_text(json.dumps({
            "version": 1,
            "source": "system-generated",
            "entries": [
                {"grapheme": "Sidhe", "phoneme": "SH IY1", "alphabet": "cmu"},
                # no-match
                {"grapheme": "Absent", "phoneme": "AE1 B S AH0 N T", "alphabet": "cmu"},
                # conflict (both entries dropped)
                {"grapheme": "Inishark", "phoneme": "IH1 N IH0 SH AA0 RK", "alphabet": "cmu"},
                {"grapheme": "Inishark", "phoneme": "IH1 N IH0 SH AA0 R K", "alphabet": "cmu"},
                # unhonorable on a phoneme-capable recipe (alias-only)
                {"grapheme": "Unhonorable", "alias": "Un-hon-orable"},
                # fails word validation
                {"grapheme": "Bad!", "phoneme": "B AE1 D", "alphabet": "cmu"},
            ],
            "report": [],
        }))
        component = load_pronunciation_component(
            package,
            script,
            RECIPE_ROOT / "michael-cosyvoice" / "engine" / "capabilities.yaml",
        )
    assert script == before  # clean script never edited
    assert [e["grapheme"] for e in component["entries"]] == ["Sidhe"]
    dropped_codes = {entry["code"] for entry in component["dropped"]}
    assert {
        "no_match",
        "conflict",
        "unsupported_reading",
        "word_validation",
    } <= dropped_codes
    assert all(entry["origin"] == "generated" for entry in component["dropped"])


def test_generated_unhonorable_entry_drops_per_recipe_uptake():
    script = script_for("The Sidhe walked home.")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        package = pathlib.Path(td)
        (package / "generated-lexicon.json").write_text(json.dumps({
            "entries": [
                {"grapheme": "Sidhe", "phoneme": "SH IY1", "alphabet": "cmu"},
            ],
        }))
        # Phoneme-only entry is unhonorable on the plain-text alias engine:
        # dropped with report, job proceeds.
        openai = load_pronunciation_component(
            package, script, RECIPE_ROOT / "openai-tts" / "engine" / "capabilities.yaml",
        )
    assert openai["entries"] == []
    assert [d["code"] for d in openai["dropped"]] == ["unsupported_reading"]


def test_operator_override_wins_over_generated_entry():
    script = script_for("The Sidhe walked home.")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        package = pathlib.Path(td)
        (package / "generated-lexicon.json").write_text(json.dumps({
            "entries": [
                {"grapheme": "Sidhe", "phoneme": "SH IY1", "alphabet": "cmu"},
            ],
        }))
        (package / "lexicon.json").write_text(json.dumps({
            "Sidhe": {"phoneme": "S IH1 D", "alphabet": "cmu"},
        }))
        component = load_pronunciation_component(
            package,
            script,
            RECIPE_ROOT / "michael-cosyvoice" / "engine" / "capabilities.yaml",
        )
    assert len(component["entries"]) == 1
    assert component["entries"][0]["reading"] == "S IH1 D"
    assert component["dropped"] == []


def test_generated_alias_dropped_and_operator_alias_wins_on_openai_recipe():
    script = script_for("The Sidhe walked home.")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        package = pathlib.Path(td)
        (package / "generated-lexicon.json").write_text(json.dumps({
            "entries": [{"grapheme": "Sidhe", "alias": "Shee"}],
        }))
        (package / "lexicon.pls").write_text(
            '<lexicon xmlns="http://www.w3.org/2005/01/pronunciation-lexicon">'
            "<lexeme><grapheme>Sidhe</grapheme><alias>Sigh</alias></lexeme></lexicon>"
        )
        component = load_pronunciation_component(
            package, script, RECIPE_ROOT / "openai-tts" / "engine" / "capabilities.yaml",
        )
    assert component["entries"][0]["reading"] == "Sigh"
    assert apply_pronunciation(
        script["chapters"][0]["segments"][1]["text"], component, "seg-002"
    ) == "The Sigh walked home."


def test_operator_override_keeps_fail_loud_behavior():
    script = script_for("The Sidhe walked home.")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        package = pathlib.Path(td)
        # Valid generated entry for Sidhe; operator override names an absent word.
        (package / "generated-lexicon.json").write_text(json.dumps({
            "entries": [{"grapheme": "Sidhe", "phoneme": "SH IY1", "alphabet": "cmu"}],
        }))
        (package / "lexicon.json").write_text(json.dumps({
            "Absent": {"phoneme": "AE1 B S AH0 N T", "alphabet": "cmu"},
        }))
        with pytest.raises(LexiconError) as exc:
            load_pronunciation_component(
                package,
                script,
                RECIPE_ROOT / "michael-cosyvoice" / "engine" / "capabilities.yaml",
            )
    assert [issue.code for issue in exc.value.issues] == ["no_match"]


def test_malformed_generated_lexicon_reports_and_does_not_fail():
    script = script_for("The Sidhe walked home.")
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        package = pathlib.Path(td)
        (package / "generated-lexicon.json").write_text("{not json")
        component = load_pronunciation_component(
            package, script, RECIPE_ROOT / "michael-cosyvoice" / "engine" / "capabilities.yaml",
        )
    assert component["entries"] == []
    assert [d["code"] for d in component["dropped"]] == ["parse_error"]


def test_end_to_end_generated_package_artifact_consumed_by_recipes():
    """Prep inventory -> generated-lexicon.json package artifact -> recipe loader."""
    from worker.prep.pronunciation_lexicon import generate_pronunciation_lexicon

    script = script_for("The Sidhe walked the Inishark road.")
    before = copy.deepcopy(script)
    inventory = {
        "version": "0.1",
        "languages": ["eng"],
        "sites": [
            {"page": 1, "word": "sidhe", "count": 1, "positions": [4], "class": "unknown"},
            {"page": 1, "word": "inishark", "count": 1, "positions": [23], "class": "unknown"},
        ],
    }

    class FakeClient:
        settings = type("S", (), {"configured": True, "model": "fake"})()

        def chat_json(self, *, system, user, temperature=None, max_tokens=None):
            return {
                "entries": [
                    {
                        "grapheme": "sidhe",
                        "alias": "Shee",
                        "phoneme": "SH IY1",
                        "alphabet": "cmu",
                    },
                    {
                        "grapheme": "inishark",
                        "alias": "Innish-ark",
                        "phoneme": "IH1 N IH0 SH AA0 RK",
                        "alphabet": "cmu",
                    },
                ]
            }

    artifact = generate_pronunciation_lexicon(
        inventory=inventory,
        title="The Road", author="A. Author", language="en",
        context={"subject_summary": "A journey."},
        llm_client=FakeClient(),
    )
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        package = pathlib.Path(td)
        (package / "script.json").write_text(json.dumps(script))
        (package / "generated-lexicon.json").write_text(json.dumps(artifact))
        cosy = load_pronunciation_component(
            package, script, RECIPE_ROOT / "michael-cosyvoice" / "engine" / "capabilities.yaml",
        )
        index = load_pronunciation_component(
            package, script, RECIPE_ROOT / "ggardner-indextts" / "engine" / "capabilities.yaml",
        )
        openai = load_pronunciation_component(
            package, script, RECIPE_ROOT / "openai-tts" / "engine" / "capabilities.yaml",
        )
    assert script == before
    clean = script["chapters"][0]["segments"][1]["text"]
    assert apply_pronunciation(clean, cosy, "seg-002") == (
        "The [SH][IY1] walked the [IH1][N][IH0][SH][AA0][RK] road."
    )
    assert apply_pronunciation(clean, index, "seg-002") == (
        "The <Sidhe|SH IY1> walked the <Inishark|IH1 N IH0 SH AA0 RK> road."
    )
    assert apply_pronunciation(clean, openai, "seg-002") == (
        "The Shee walked the Innish-ark road."
    )
    assert script == before
