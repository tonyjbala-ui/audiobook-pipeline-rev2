"""#373 segment packing for the OpenAI-compatible TTS recipe.

All synthesis is mocked — no network, no ffmpeg, no live endpoint.
"""

from __future__ import annotations

import array
import copy
import hashlib
import importlib.util
import json
import math
import pathlib
import shutil
import sys
import wave

import pytest

RECIPE_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RECIPE_DIR.parent))  # recipe/common
sys.path.insert(0, str(RECIPE_DIR))         # tts_api

sys.modules.pop("run", None)
_spec = importlib.util.spec_from_file_location("_test_openai_tts_packing_run", RECIPE_DIR / "run.py")
run = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = run
_spec.loader.exec_module(run)

from common.lexicon import (  # noqa: E402
    Lexeme,
    apply_pronunciation,
    build_pronunciation_component,
    selected_occurrences,
)
from tts_api import TTSSettings  # noqa: E402


def _settings(**overrides):
    base = dict(
        base_url="http://tts:8080/v1",
        api_key="key",
        model="tts-1",
        voice="alloy",
        response_format="wav",
        timeout_seconds=120,
    )
    base.update(overrides)
    return TTSSettings(**base)


def _chapter(*segments, chapter=1, title="Chapter One", **chapter_fields):
    normalized = []
    for index, seg in enumerate(segments):
        if isinstance(seg, str):
            normalized.append({"id": f"seg-{index + 1:03d}", "text": seg})
        else:
            seg = dict(seg)
            seg.setdefault("id", f"seg-{index + 1:03d}")
            normalized.append(seg)
    return {
        "chapter": chapter,
        "title": title,
        "segments": normalized,
        **chapter_fields,
    }


def _filler(length: int, tag: str) -> str:
    unit = f"word{tag} "
    raw = (unit * (length // len(unit) + 2))[:length]
    return raw[:-1] + "."


# ---------------------------------------------------------------------------
# Packing count / Snow-Shoe-like fixture
# ---------------------------------------------------------------------------


def test_snow_shoe_like_fixture_packs_142_segments_into_54_calls(tmp_path):
    # 142 body segments, 63,864 chars: the issue's field shape before packing
    # (142 body calls + 2 credits = 144) packs to 54 body calls + 2 credits.
    total_chars = 63_864
    groups = 54
    base, extra = divmod(total_chars, groups)
    lengths = [base + (1 if index < extra else 0) for index in range(groups)]
    segments = []
    seg_num = 1
    for group_index, group_length in enumerate(lengths):
        # 34 groups of 3 segments + 20 groups of 2 = 142 segments.
        count = 3 if group_index < 34 else 2
        parts = [group_length // count] * count
        parts[-1] += group_length - sum(parts)
        for part_length in parts:
            segments.append({
                "id": f"seg-{seg_num:03d}",
                "text": _filler(part_length, f"{group_index:02d}"),
            })
            seg_num += 1
    assert len(segments) == 142
    assert sum(len(seg["text"]) for seg in segments) == total_chars
    chapter = {"chapter": 1, "title": "Snow-Shoe", "segments": segments}
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()

    planned = run.plan_chapter_chunks(chapter, {}, 1200)

    assert len(planned) == 54
    assert len(planned) + 2 == 56  # + opening and closing credits
    assert len(segments) - len(planned) == 88  # 142 -> 54 call reduction
    assert all(len(chunk.text) <= 1200 for chunk in planned)
    mapped_ids = [seg_id for chunk in planned for seg_id in chunk.segment_ids]
    assert mapped_ids == [seg["id"] for seg in segments]
    assert all(len(chunk.segment_ids) in (2, 3) for chunk in planned)
    assert " ".join(chunk.text for chunk in planned) == " ".join(
        seg["text"] for seg in segments
    )


# ---------------------------------------------------------------------------
# Boundary rules
# ---------------------------------------------------------------------------


def test_style_change_prevents_packing(tmp_path):
    chapter = _chapter(
        {"text": "First neutral line.", "style": "neutral"},
        {"text": "Noir line.", "style": "noir-mystery"},
        {"text": "Second neutral line.", "style": "neutral"},
    )
    planned = run.plan_chapter_chunks(chapter, {}, 1200)
    assert [chunk.segment_ids for chunk in planned] == [
        ("seg-001",), ("seg-002",), ("seg-003",)
    ]
    assert [chunk.style for chunk in planned] == [
        "neutral", "noir-mystery", "neutral"
    ]


def test_same_style_segments_pack_but_direction_change_does_not(tmp_path):
    chapter = _chapter(
        "Calm opening.",
        "Calm continuation.",
        "Grave turn.",
        "Still grave.",
        "No direction yet.",
    )
    annotation_cues = {
        "seg-001": {"cues": {"direction": "calm"}},
        "seg-002": {"cues": {"direction": "calm"}},
        "seg-003": {"cues": {"direction": "grave"}},
        "seg-004": {"cues": {"direction": "grave"}},
        "seg-005": {"cues": None},
    }
    planned = run.plan_chapter_chunks(
        chapter, {}, 1200, annotation_cues=annotation_cues,
        min_chunk_chars=0,
    )
    assert [chunk.segment_ids for chunk in planned] == [
        ("seg-001", "seg-002"),
        ("seg-003", "seg-004"),
        ("seg-005",),
    ]
    assert [chunk.direction for chunk in planned] == ["calm", "grave", None]
    assert planned[0].text == "Calm opening. Calm continuation."
    assert planned[1].text == "Grave turn. Still grave."


def test_explicit_segment_direction_prevents_packing():
    chapter = _chapter(
        {"text": "Calm line.", "direction": "calm"},
        {"text": "Grave line.", "direction": "grave"},
        {"text": "Calm line again.", "direction": "calm"},
    )
    planned = run.plan_chapter_chunks(chapter, {}, 1200)
    assert [chunk.segment_ids for chunk in planned] == [
        ("seg-001",), ("seg-002",), ("seg-003",)
    ]
    assert [chunk.direction for chunk in planned] == ["calm", "grave", "calm"]


def test_chapter_boundary_prevents_packing(tmp_path):
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()
    settings = _settings()
    chapter_one = _chapter("Same style chapter one.", chapter=1)
    chapter_two = _chapter("Same style chapter two.", chapter=2)

    planned1 = run.plan_chapter_chunks(chapter_one, {}, 1200)
    planned2 = run.plan_chapter_chunks(chapter_two, {}, 1200)

    assert len(planned1) == 1 and len(planned2) == 1
    assert planned1[0].text == "Same style chapter one."
    assert planned2[0].text == "Same style chapter two."
    chain1, wavs1, next_idx = run.plan_chapter_chain(
        chapter_one, 1, 0, {}, settings, 1200, cp_dir,
        style="neutral", min_chunk_chars=0, hard_max_chars=4096,
    )
    chain2, wavs2, _ = run.plan_chapter_chain(
        chapter_two, 2, next_idx, {}, settings, 1200, cp_dir,
        style="neutral", min_chunk_chars=0, hard_max_chars=4096,
    )
    assert [text for _, text, _ in chain1] == ["Same style chapter one."]
    assert [text for _, text, _ in chain2] == ["Same style chapter two."]
    assert wavs1[0].name.startswith("chapter-001-")
    assert wavs2[0].name.startswith("chapter-002-")


def test_chunk_size_accounts_for_rendered_lexicon_text_and_never_exceeds_cap(tmp_path):
    script = {
        "chapters": [
            _chapter(
                "The Sidhe.",
                "He left.",
                "Another short line.",
            )
        ]
    }
    long_alias = "Shee" + ("e" * 47)  # 51 chars
    component = build_pronunciation_component(
        [Lexeme(grapheme="Sidhe", alias=long_alias)],
        script,
        __import__("common.lexicon", fromlist=["PronunciationUptake"])
        .PronunciationUptake.from_capabilities(run.CAPABILITIES_PATH),
    )
    chapter = script["chapters"][0]
    before = copy.deepcopy(script)
    # Clean text is only 12 chars, but rendered endpoint input is 56 chars
    # ("The " + 51-char alias + "."). With chunk_size=60 the next 8-char
    # segment does not fit: 56 + 1 + 8 = 65 > 60.
    planned = run.plan_chapter_chunks(
        chapter, component, 60, min_chunk_chars=0, hard_max_chars=4096,
    )
    assert script == before
    assert len(planned) == 2
    assert planned[0].text == f"The {long_alias}."
    assert planned[0].segment_ids == ("seg-001",)
    assert planned[1].text == "He left. Another short line."
    assert planned[1].segment_ids == ("seg-002", "seg-003")
    assert all(len(chunk.text) <= 60 for chunk in planned)


def test_packing_and_fragment_merge_never_exceed_chunk_size():
    first = "a" * 39
    chapter = _chapter(first, "bc")
    planned = run.plan_chapter_chunks(
        chapter, {}, 40, min_chunk_chars=35, hard_max_chars=4096,
    )
    assert [chunk.text for chunk in planned] == [first, "bc"]
    assert all(len(chunk.text) <= 40 for chunk in planned)


def test_oversized_single_segment_still_splits_within_segment():
    long_text = (
        "First sentence of the oversized segment is here. "
        "Second sentence keeps the segment long. "
        "Third sentence finishes it."
    )
    chapter = _chapter(long_text)
    planned = run.plan_chapter_chunks(
        chapter, {}, 50, min_chunk_chars=0, hard_max_chars=50,
    )
    assert len(planned) > 1
    assert all(chunk.segment_ids == ("seg-001",) for chunk in planned)
    assert all(len(chunk.text) <= 50 for chunk in planned)
    assert " ".join(chunk.text for chunk in planned) == long_text


# ---------------------------------------------------------------------------
# Lexicon spans / annotated-script mapping / override+generated behavior
# ---------------------------------------------------------------------------


def _openai_uptake():
    from common.lexicon import PronunciationUptake

    return PronunciationUptake.from_capabilities(run.CAPABILITIES_PATH)


def test_pronunciation_spans_and_override_generated_rendering_on_packed_chunk():
    script = {
        "chapters": [
            _chapter(
                "The Sidhe read the lead sign.",
                "Sidhe found the lead again.",
                "They read slowly.",
            )
        ]
    }
    before = copy.deepcopy(script)
    component = build_pronunciation_component(
        [Lexeme(grapheme="lead", alias="led", source="lexicon.json")],
        script,
        _openai_uptake(),
        generated_lexemes=[
            Lexeme(grapheme="Sidhe", alias="Shee", source="generated-lexicon.json"),
            Lexeme(grapheme="read", alias="red", source="generated-lexicon.json"),
            Lexeme(grapheme="lead", alias="leed", source="generated-lexicon.json"),
            Lexeme(grapheme="Absent", alias="gone", source="generated-lexicon.json"),
        ],
    )
    assert script == before  # clean script never edited
    assert component["applied"] == "alias"
    assert [entry["grapheme"] for entry in component["entries"]] == [
        "lead", "Sidhe", "read"
    ]
    assert {entry["code"] for entry in component["dropped"]} == {"no_match"}
    lead_entry = component["entries"][0]
    assert lead_entry["reading"] == "led"  # operator override beats generated

    expected_segments = [
        "The Shee red the led sign.",
        "Shee found the led again.",
        "They red slowly.",
    ]
    for seg, expected in zip(script["chapters"][0]["segments"], expected_segments):
        assert apply_pronunciation(seg["text"], component, seg["id"]) == expected

    planned = run.plan_chapter_chunks(
        script["chapters"][0], component, 1200, min_chunk_chars=0,
    )
    assert len(planned) == 1
    chunk = planned[0]
    assert chunk.text == " ".join(expected_segments)
    assert chunk.segment_ids == ("seg-001", "seg-002", "seg-003")

    # Component spans remain anchored to clean-script offsets per segment.
    for entry in component["entries"]:
        for occ in entry["occurrences"]:
            seg = next(
                s for s in script["chapters"][0]["segments"]
                if s["id"] == occ["segment_id"]
            )
            surface = seg["text"][occ["char_start"]:occ["char_end"]]
            assert surface.casefold() == entry["grapheme"].casefold()
    for seg in script["chapters"][0]["segments"]:
        spans = selected_occurrences(component, seg["id"])
        assert all(
            seg["text"][start:end].casefold() in {"lead", "sidhe", "read"}
            for start, end, _ in spans
        )


# ---------------------------------------------------------------------------
# Checkpoint identity and resume with packed chunks
# ---------------------------------------------------------------------------


class _FakeClient:
    class settings:  # noqa: D106 - minimal settings double
        @staticmethod
        def speech_url():
            return "http://tts:8080/v1/audio/speech"


def _recording_synthesizer(fail_at=None):
    calls = []

    def fake(client, text, out_wav):
        calls.append(text)
        if fail_at is not None and len(calls) - 1 == fail_at:
            raise RuntimeError("HTTP 500")
        pathlib.Path(out_wav).write_bytes(b"audio")

    return calls, fake


def test_packed_chunk_checkpoint_identity_is_stable_and_resume_safe(tmp_path, monkeypatch):
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()
    settings = _settings()
    chapter = _chapter(
        "First segment has enough text for one call.",
        "Second segment packs with the first call.",
        "Third segment starts the next call here.",
        "Fourth segment packs with the third call.",
    )
    chunk_size = 90
    chain1, wavs1, next_idx = run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, chunk_size, cp_dir,
        min_chunk_chars=0, hard_max_chars=chunk_size,
        style="neutral",
    )
    assert len(chain1) == 2
    assert next_idx == 2
    texts = [text for _, text, _ in chain1]
    names = [path.name for path in wavs1]

    # Re-plan is deterministic: same inputs/config -> same checkpoint names.
    chain2, wavs2, _ = run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, chunk_size, cp_dir,
        min_chunk_chars=0, hard_max_chars=chunk_size,
        style="neutral",
    )
    assert [p.name for p in wavs2] == names
    assert [text for _, text, _ in chain2] == texts

    # Interrupt after the first packed chunk completes.
    calls1, fake1 = _recording_synthesizer(fail_at=1)
    monkeypatch.setattr(run, "synthesize_chunk", fake1)
    client = _FakeClient()
    with pytest.raises(RuntimeError, match="TTS chunk 1 failed"):
        run.synthesize_chapter(client, chain2)
    assert calls1 == texts[:2]
    assert wavs2[0].is_file()
    assert not wavs2[1].exists()

    # Resume: completed packed chunk is one checkpoint unit and is not
    # re-called; only the remaining packed chunk is synthesized.
    calls2, fake2 = _recording_synthesizer()
    monkeypatch.setattr(run, "synthesize_chunk", fake2)
    chain3, wavs3, _ = run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, chunk_size, cp_dir,
        min_chunk_chars=0, hard_max_chars=chunk_size,
        style="neutral",
    )
    assert [p.name for p in wavs3] == names
    run.synthesize_chapter(client, chain3)
    assert calls2 == texts[1:]
    assert all(path.is_file() for path in wavs3)
    assert len(list(cp_dir.glob("chapter-001-chunk-*.wav"))) == len(chain3)


def test_changed_chunk_size_or_packing_inputs_invalidates_old_packed_checkpoints(
    tmp_path, caplog, monkeypatch
):
    settings = _settings()
    chapter = _chapter(
        "Alpha segment one text.",
        "Beta segment two text.",
        "Gamma segment three text.",
        "Delta segment four text.",
    )

    cp_dir = tmp_path / "cp-size"
    cp_dir.mkdir()
    chain_old, wavs_old, _ = run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, 70, cp_dir,
        min_chunk_chars=0, hard_max_chars=70,
    )
    calls, fake = _recording_synthesizer()
    monkeypatch.setattr(run, "synthesize_chunk", fake)
    run.synthesize_chapter(object(), chain_old)
    assert calls == [text for _, text, _ in chain_old]
    assert all(path.is_file() for path in wavs_old)

    with caplog.at_level("WARNING", logger="recipe.openai-tts"):
        chain_new, wavs_new, _ = run.plan_chapter_chain(
            chapter, 1, 0, {}, settings, 200, cp_dir,
            min_chunk_chars=0, hard_max_chars=200,
        )
    assert len(chain_new) < len(chain_old)
    assert all(not path.exists() for path in wavs_old)
    assert "invalidating stale chunk checkpoint" in caplog.text
    calls2, fake2 = _recording_synthesizer()
    monkeypatch.setattr(run, "synthesize_chunk", fake2)
    run.synthesize_chapter(object(), chain_new)
    assert calls2 == [text for _, text, _ in chain_new]

    # Style/direction are packing inputs in the checkpoint identity: changing
    # one for otherwise identical text makes the old checkpoint stale.
    cp_style = tmp_path / "cp-style"
    cp_style.mkdir()
    neutral = _chapter({"text": "Same words here.", "style": "neutral"})
    chain_s1, wavs_s1, _ = run.plan_chapter_chain(
        neutral, 1, 0, {}, settings, 500, cp_style,
        min_chunk_chars=0, hard_max_chars=500,
    )
    calls_s1, fake_s1 = _recording_synthesizer()
    monkeypatch.setattr(run, "synthesize_chunk", fake_s1)
    run.synthesize_chapter(object(), chain_s1)
    assert calls_s1 == ["Same words here."]
    noir = _chapter({"text": "Same words here.", "style": "noir-mystery"})
    caplog.clear()
    with caplog.at_level("WARNING", logger="recipe.openai-tts"):
        chain_s2, wavs_s2, _ = run.plan_chapter_chain(
            noir, 1, 0, {}, settings, 500, cp_style,
            min_chunk_chars=0, hard_max_chars=500,
        )
    assert wavs_s2[0] != wavs_s1[0]
    assert not wavs_s1[0].exists()
    assert "invalidating stale chunk checkpoint" in caplog.text
    calls_s2, fake_s2 = _recording_synthesizer()
    monkeypatch.setattr(run, "synthesize_chunk", fake_s2)
    run.synthesize_chapter(object(), chain_s2)
    assert calls_s2 == ["Same words here."]

    # Direction is also in the checkpoint identity.
    cp_dir_cp = tmp_path / "cp-direction"
    cp_dir_cp.mkdir()
    same = _chapter("Same words here.")
    calm_cues = {"seg-001": {"cues": {"direction": "calm"}}}
    grave_cues = {"seg-001": {"cues": {"direction": "grave"}}}
    chain_d1, wavs_d1, _ = run.plan_chapter_chain(
        same, 1, 0, {}, settings, 500, cp_dir_cp,
        min_chunk_chars=0, hard_max_chars=500, annotation_cues=calm_cues,
    )
    calls_d1, fake_d1 = _recording_synthesizer()
    monkeypatch.setattr(run, "synthesize_chunk", fake_d1)
    run.synthesize_chapter(object(), chain_d1)
    assert calls_d1 == ["Same words here."]
    caplog.clear()
    with caplog.at_level("WARNING", logger="recipe.openai-tts"):
        chain_d2, wavs_d2, _ = run.plan_chapter_chain(
            same, 1, 0, {}, settings, 500, cp_dir_cp,
            min_chunk_chars=0, hard_max_chars=500, annotation_cues=grave_cues,
        )
    assert wavs_d2[0] != wavs_d1[0]
    assert not wavs_d1[0].exists()
    assert "invalidating stale chunk checkpoint" in caplog.text
    calls_d2, fake_d2 = _recording_synthesizer()
    monkeypatch.setattr(run, "synthesize_chunk", fake_d2)
    run.synthesize_chapter(object(), chain_d2)
    assert calls_d2 == ["Same words here."]


def test_pre_packing_v1_chunk_checkpoints_are_invalidated_not_reused(
    tmp_path, caplog, monkeypatch
):
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()
    settings = _settings()
    text = "Alpha text."
    legacy_payload = {
        "version": 1,
        "text": text,
        "model": settings.model,
        "voice": settings.voice,
        "base_url": settings.base_url,
        "response_format": settings.response_format,
        "sample_rate": run.TTS_SAMPLE_RATE,
    }
    legacy_key = hashlib.sha256(
        json.dumps(legacy_payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()[:16]
    legacy = cp_dir / f"chapter-001-chunk-0000-{legacy_key}.wav"
    legacy.write_bytes(b"old-audio")

    chapter = _chapter(text)
    with caplog.at_level("WARNING", logger="recipe.openai-tts"):
        chain, wavs, _ = run.plan_chapter_chain(
            chapter, 1, 0, {}, settings, 100, cp_dir,
            min_chunk_chars=0, hard_max_chars=100,
        )
    assert wavs[0] != legacy
    assert not legacy.exists()
    assert "invalidating stale chunk checkpoint" in caplog.text
    calls, fake = _recording_synthesizer()
    monkeypatch.setattr(run, "synthesize_chunk", fake)
    run.synthesize_chapter(object(), chain)
    assert calls == [text]  # old v1 audio was not silently reused


# ---------------------------------------------------------------------------
# main() wiring: packing, chapter/credits boundaries, annotated mapping
# ---------------------------------------------------------------------------


def _install_main(monkeypatch, tmp_path, chapters, lexicon_json=None):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    output_dir = tmp_path / "output"
    checkpoint_dir = tmp_path / "checkpoint"
    script = {
        "title": "Packed Book",
        "author": "Test Author",
        "language": "en",
        "chapters": chapters,
    }
    script_text = json.dumps(script)
    (input_dir / "script.json").write_text(script_text)
    (input_dir / "metadata.json").write_text(json.dumps({
        "title": "Packed Book",
        "author": "Test Author",
    }))
    if lexicon_json is not None:
        (input_dir / "lexicon.json").write_text(json.dumps(lexicon_json))

    monkeypatch.setattr(run, "INPUT_DIR", input_dir)
    monkeypatch.setattr(run, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(run, "CHECKPOINT_DIR", checkpoint_dir)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("PERFORMANCE_STYLE", "neutral")
    monkeypatch.setenv("TTS_API_BASE_URL", "http://tts.test/v1")
    monkeypatch.setenv("TTS_API_MODEL", "fake-model")
    monkeypatch.setattr(run, "SpeechClient", lambda settings: object())

    calls: list[str] = []

    def fake_synthesize_chunk(client, text, out_wav):
        calls.append(text)
        path = pathlib.Path(out_wav)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Valid audible WAV at the default -20 dBFS leveling target so #376
        # chunk leveling/seam QA runs without flags or retries.
        sample_rate = 24000
        samples = array.array(
            "h",
            [
                int(round(
                    32768.0 * (10.0 ** (-20.0 / 20.0)) * math.sqrt(2.0)
                    * math.sin(2 * math.pi * 220.0 * i / sample_rate)
                ))
                for i in range(int(0.3 * sample_rate))
            ],
        )
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sample_rate)
            wav.writeframes(samples.tobytes())

    monkeypatch.setattr(run, "synthesize_chunk", fake_synthesize_chunk)
    monkeypatch.setattr(
        run, "master_wav",
        lambda src, dst, *args, **kw: (
            pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
            shutil.copy2(src, dst),
        ),
    )
    monkeypatch.setattr(
        run, "crossfade_join",
        lambda paths, out, overlap: (
            pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True),
            shutil.copy2(paths[0], out),
        ),
    )
    monkeypatch.setattr(
        run, "concat_wavs",
        lambda inputs, out: (
            pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True),
            shutil.copy2(inputs[0], out),
        ),
    )
    monkeypatch.setattr(
        run, "wav_to_mp3",
        lambda src, dst, *args, **kw: (
            pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
            pathlib.Path(dst).write_bytes(b"fake mp3"),
        ),
    )
    monkeypatch.setattr(
        run, "trim_to_duration",
        lambda src, dst, seconds: (
            pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
            shutil.copy2(src, dst),
        ),
    )
    monkeypatch.setattr(
        run, "build_m4b_from_wav",
        lambda *args, **kw: (
            pathlib.Path(args[1]).parent.mkdir(parents=True, exist_ok=True),
            pathlib.Path(args[1]).write_bytes(b"fake m4b"),
        ),
    )
    monkeypatch.setattr(
        run, "acx_verdict",
        lambda path, **kw: {
            "acx_compliant": True,
            "measured": {
                "integrated_lufs": -19.0,
                "true_peak_db": -3.0,
                "noise_floor_db": -60.0,
            },
            "checks": {},
        },
    )
    durations = {}
    chapter_words = {}
    for chapter in chapters:
        number = chapter["chapter"]
        words = sum(len(str(seg.get("text") or "").split()) for seg in chapter["segments"])
        chapter_words[number] = words
        durations[f"chapter-{number:03d}.wav"] = max(1.0, words * 0.4)
    durations["full.wav"] = sum(
        durations[f"chapter-{ch['chapter']:03d}.wav"] for ch in chapters
    )

    def fake_duration(path):
        name = pathlib.Path(path).name
        if name in ("opening.wav", "closing.wav"):
            return 1.0
        return float(durations[name])

    monkeypatch.setattr(run, "get_audio_duration", fake_duration)
    return output_dir, calls, script_text


def test_main_wiring_packs_within_chapters_keeps_credits_separate_and_maps_chunks(
    monkeypatch, tmp_path
):
    chapters = [
        _chapter(
            "Sidhe began chapter one with a steady clear voice and many careful words to open the scene today.",
            "The story continued forward with another line of clean text and a second sentence for the narrator now.",
            chapter=1,
            title="Chapter One",
        ),
        _chapter(
            {"id": "seg-003", "text": "Chapter two started with a fresh sentence of clean text and a calm narrator continuing here."},
            {"id": "seg-004", "text": "It ended with a final line of clean text and enough words to keep the pace steady today."},
            chapter=2,
            title="Chapter Two",
        ),
    ]
    output_dir, calls, script_text = _install_main(
        monkeypatch, tmp_path, chapters,
        lexicon_json={"Sidhe": "Shee"},
    )

    exit_code = run.main()

    assert exit_code == 0
    segs = [seg for ch in chapters for seg in ch["segments"]]
    chapter1_text = f"{segs[0]['text']} {segs[1]['text']}".replace("Sidhe", "Shee")
    chapter2_text = f"{segs[2]['text']} {segs[3]['text']}"
    opening = run.compose_opening_text("Packed Book", "Test Author")
    closing = "Thank you for listening to Packed Book."
    assert calls == [chapter1_text, chapter2_text, opening, closing]
    assert opening != closing
    assert len(set(calls)) == 4  # chapters and credits never packed together

    # Clean input script is untouched.
    assert (tmp_path / "input" / "script.json").read_text() == script_text
    annotated = json.loads((output_dir / "annotated-script.json").read_text())
    assert [chunk["segment_ids"] for chunk in annotated["chunks"]] == [
        ["seg-001", "seg-002"],
        ["seg-003", "seg-004"],
    ]
    assert [chunk["chapter"] for chunk in annotated["chunks"]] == [1, 2]
    assert all(
        chunk["checkpoint"].startswith(f"chapter-{chunk['chapter']:03d}-chunk-")
        for chunk in annotated["chunks"]
    )
    # Pronunciation component spans still point at the clean segments.
    pron = annotated["pronunciation"]
    assert [entry["grapheme"] for entry in pron["entries"]] == ["Sidhe"]
    assert {occ["segment_id"] for occ in pron["entries"][0]["occurrences"]} == {"seg-001"}
    qc = json.loads((output_dir / "qc-report.json").read_text())
    assert qc["failed_segments"] == 0
    assert qc["duration_gate"]["passed"] is True


def test_non_narrated_frontmatter_is_not_packed_into_chapters(tmp_path):
    script = {
        "chapters": [
            {
                "chapter": 0,
                "title": "Title Page",
                "section": "frontmatter-title",
                "segments": [{"id": "seg-000", "text": "Title page text."}],
            },
            _chapter("Chapter body text.", chapter=1),
        ]
    }
    (tmp_path / "script.json").write_text(json.dumps(script))
    loaded = run.load_script(tmp_path)
    assert [ch["chapter"] for ch in loaded["chapters"]] == [1]
    planned = run.plan_chapter_chunks(loaded["chapters"][0], {}, 1200)
    assert [seg_id for chunk in planned for seg_id in chunk.segment_ids] == ["seg-001"]
    assert all("Title page" not in chunk.text for chunk in planned)
