"""Synthetic tests for per-chunk leveling and seam QA (#376).

All audio is generated in-memory as mono 16-bit PCM tones/silence; no
network, no live TTS, no ffmpeg.
"""

from __future__ import annotations

import array
import math
import pathlib
import sys
import wave

import pytest
import yaml

from common import chunk_qc
from common.chunk_qc import (
    ChunkQcConfig,
    ChunkQcConfigError,
    DEFAULT_MAX_JUMP_DB,
    DEFAULT_MAX_SILENCE_GAP_MS,
    DEFAULT_SEAM_MODE,
    DEFAULT_TARGET_RMS_DB,
    LevelingSettings,
    SeamGateSettings,
    build_chapter_qc,
    build_chunk_qc_report,
    level_chunk_wav,
    level_chunks_to_dir,
    load_chunk_qc_config,
    parse_chunk_qc_config,
    prepare_chapter_chunks,
    retry_flagged_chunks,
    seam_gate_failure_message,
    seam_gate_should_fail,
)

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
RECIPES = ("openai-tts", "michael-cosyvoice", "ggardner-indextts")
SR = 8000


def _tone_samples(
    seconds: float, rms_db: float | None, *, sr: int = SR, freq: float = 220.0
) -> array.array:
    n = int(round(seconds * sr))
    if rms_db is None:
        return array.array("h", [0]) * n
    amplitude = 32768.0 * (10.0 ** (rms_db / 20.0)) * math.sqrt(2.0)
    return array.array(
        "h",
        [
            int(round(amplitude * math.sin(2.0 * math.pi * freq * i / sr)))
            for i in range(n)
        ],
    )


def _concat(*parts: array.array) -> array.array:
    out = array.array("h")
    for part in parts:
        out.extend(part)
    return out


def _write_wav(path: pathlib.Path, samples: array.array, sr: int = SR) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sr)
        wav.writeframes(samples.tobytes())
    return path


def _write_tone(path: pathlib.Path, rms_db: float | None, seconds: float = 0.4) -> pathlib.Path:
    return _write_wav(path, _tone_samples(seconds, rms_db))


def _read_samples(path: pathlib.Path) -> tuple[int, array.array]:
    with wave.open(str(path), "rb") as wav:
        sr = wav.getframerate()
        data = wav.readframes(wav.getnframes())
    samples = array.array("h")
    samples.frombytes(data)
    return sr, samples


def _rms_db(samples: array.array) -> float:
    mean_sq = sum(x * x for x in samples) / len(samples)
    return 10.0 * math.log10(mean_sq / (32768.0 * 32768.0))


def _dummy_stats(count: int = 2) -> list[dict]:
    return [
        {
            "chunk_index": i,
            "pre_active_rms_db": -20.0,
            "post_active_rms_db": -20.0,
            "gain_db": 0.0,
            "peak_before_db": -10.0,
            "peak_after_db": -10.0,
            "dropout": False,
            "dropout_reason": None,
        }
        for i in range(count)
    ]


# ---------------------------------------------------------------------------
# Config loader: defaults, identical recipe declarations, validation
# ---------------------------------------------------------------------------


def test_defaults_and_recipe_declarations_are_identical():
    defaults = load_chunk_qc_config({})
    assert defaults.leveling.target_rms_db == DEFAULT_TARGET_RMS_DB == -20.0
    assert defaults.leveling.max_boost_db == 18.0
    assert defaults.leveling.max_attenuation_db == 24.0
    assert defaults.leveling.peak_ceiling_db == -1.0
    assert defaults.leveling.silence_threshold_db == -40.0
    assert defaults.leveling.window_ms == 20.0
    assert defaults.leveling.dropout_margin_db == 12.0
    assert defaults.seam_gate.mode == DEFAULT_SEAM_MODE == "flag"
    assert defaults.seam_gate.max_jump_db == DEFAULT_MAX_JUMP_DB == 6.0
    assert defaults.seam_gate.max_silence_gap_ms == DEFAULT_MAX_SILENCE_GAP_MS == 1000.0
    assert defaults.seam_gate.seam_window_ms == 100.0
    assert defaults.seam_gate.retry_attempts == 1

    declared_blocks = []
    for recipe in RECIPES:
        manifest = yaml.safe_load((REPO_ROOT / "recipe" / recipe / "recipe.yaml").read_text())
        qc = manifest["qc"]
        declared_blocks.append(
            {"chunk_leveling": qc["chunk_leveling"], "seam_gate": qc["seam_gate"]}
        )
        loaded = load_chunk_qc_config(manifest)
        assert loaded == defaults, f"{recipe} recipe.yaml drifted from shared defaults"
    assert declared_blocks[0] == declared_blocks[1] == declared_blocks[2]

    # Every declared key maps to a reader field (no dead declarations).
    declared_keys = set(declared_blocks[0]["chunk_leveling"]) | set(
        declared_blocks[0]["seam_gate"]
    )
    assert declared_keys == set(LevelingSettings.__dataclass_fields__) | set(
        SeamGateSettings.__dataclass_fields__
    )


@pytest.mark.parametrize(
    "qc_payload",
    [
        {"chunk_leveling": {"unknown_key": 1}},
        {"chunk_leveling": "nope"},
        {"chunk_leveling": {"target_rms_db": 0}},
        {"chunk_leveling": {"target_rms_db": -50, "silence_threshold_db": -40}},
        {"chunk_leveling": {"max_boost_db": -1}},
        {"chunk_leveling": {"max_attenuation_db": -1}},
        {"chunk_leveling": {"peak_ceiling_db": 1}},
        {"chunk_leveling": {"silence_threshold_db": 0}},
        {"chunk_leveling": {"window_ms": 0}},
        {"chunk_leveling": {"window_ms": 2000}},
        {"chunk_leveling": {"dropout_margin_db": -1}},
        {"chunk_leveling": {"target_rms_db": "loud"}},
        {"seam_gate": {"unknown_key": 1}},
        {"seam_gate": "nope"},
        {"seam_gate": {"mode": "warn"}},
        {"seam_gate": {"mode": 1}},
        {"seam_gate": {"max_jump_db": -1}},
        {"seam_gate": {"max_silence_gap_ms": -1}},
        {"seam_gate": {"seam_window_ms": 0}},
        {"seam_gate": {"retry_attempts": -1}},
        {"seam_gate": {"retry_attempts": 6}},
        {"seam_gate": {"retry_attempts": 1.5}},
        {"seam_gate": {"retry_attempts": True}},
        {"seam_gate": {"retry_attempts": "1"}},
    ],
)
def test_invalid_qc_config_fails_loudly(qc_payload):
    with pytest.raises(ChunkQcConfigError):
        parse_chunk_qc_config(qc_payload)


def test_non_mapping_qc_and_manifest_fail_loudly():
    with pytest.raises(ChunkQcConfigError):
        load_chunk_qc_config([])
    with pytest.raises(ChunkQcConfigError):
        load_chunk_qc_config({"qc": []})


# ---------------------------------------------------------------------------
# Leveling
# ---------------------------------------------------------------------------


def test_leveling_reduces_known_level_seam_below_6db(tmp_path):
    a = _write_tone(tmp_path / "a.wav", -12.0)
    b = _write_tone(tmp_path / "b.wav", -24.0)
    join_paths, report, _ = prepare_chapter_chunks(
        [a, b], tmp_path / "work", 1, ChunkQcConfig()
    )
    assert report["seam_count"] == 1
    seam = report["flagged_seams"]
    assert seam == []
    assert report["passed"] is True
    assert report["worst_jump_db"] is not None
    assert report["worst_jump_db"] < 6.0
    # Pre-leveling jump recorded: -12 vs -24 = 12 dB.
    assert report["worst_pre_leveling_jump_db"] == pytest.approx(12.0, abs=0.3)
    # Gains: -12 -> -20 is -8 dB; -24 -> -20 is +4 dB.
    assert report["leveling"]["gain_min_db"] == pytest.approx(-8.0, abs=0.2)
    assert report["leveling"]["gain_max_db"] == pytest.approx(4.0, abs=0.2)
    # The leveled chunks really measure at the target and the seam is aligned.
    _, a_samples = _read_samples(join_paths[0])
    _, b_samples = _read_samples(join_paths[1])
    assert _rms_db(a_samples) == pytest.approx(-20.0, abs=0.3)
    assert _rms_db(b_samples) == pytest.approx(-20.0, abs=0.3)
    # Pre-leveling jump is recorded: -12 vs -24 = 12 dB.
    pre = chunk_qc._compute_seams(
        [chunk_qc._measure_wav(join_paths[0], ChunkQcConfig()),
         chunk_qc._measure_wav(join_paths[1], ChunkQcConfig())],
        [chunk_qc._measure_wav(a, ChunkQcConfig()),
         chunk_qc._measure_wav(b, ChunkQcConfig())],
        ChunkQcConfig(),
    )
    assert pre[0]["pre_leveling_jump_db"] == pytest.approx(12.0, abs=0.3)
    assert pre[0]["jump_db"] == pytest.approx(0.0, abs=0.5)


def test_active_rms_excludes_long_pauses_when_leveling(tmp_path):
    continuous = _write_tone(tmp_path / "continuous.wav", -12.0, seconds=0.4)
    paused = _write_wav(
        tmp_path / "paused.wav",
        _concat(
            _tone_samples(0.2, -12.0),
            _tone_samples(0.6, None),
            _tone_samples(0.2, -12.0),
        ),
    )
    out_cont = tmp_path / "out_cont.wav"
    out_paused = tmp_path / "out_paused.wav"
    stats_cont = level_chunk_wav(continuous, out_cont, ChunkQcConfig())
    stats_paused = level_chunk_wav(paused, out_paused, ChunkQcConfig())
    # Same active speech level -> same gain; the pause was not amplified into
    # the average (a whole-file RMS would have asked for ~+5 dB instead of -8).
    assert stats_cont["gain_db"] == pytest.approx(-8.0, abs=0.2)
    assert stats_paused["gain_db"] == pytest.approx(stats_cont["gain_db"], abs=0.3)
    assert stats_paused["pre_active_rms_db"] == pytest.approx(-12.0, abs=0.3)
    _, paused_out = _read_samples(out_paused)
    # Pause remains silent (zero), not boosted noise.
    assert max(abs(x) for x in paused_out[int(0.25 * SR): int(0.75 * SR)]) == 0


def test_dropout_and_near_silent_chunk_not_boosted_past_clamp(tmp_path):
    # Near-silent: no active speech -> gain 0, flagged near_silent.
    silent = _write_wav(tmp_path / "silent.wav", _tone_samples(0.4, None))
    silent_out = tmp_path / "silent_out.wav"
    silent_stats = level_chunk_wav(silent, silent_out, ChunkQcConfig())
    assert silent_stats["dropout"] is True
    assert silent_stats["dropout_reason"] == "near_silent"
    assert silent_stats["gain_db"] == 0.0
    _, silent_samples = _read_samples(silent_out)
    assert all(x == 0 for x in silent_samples)

    # Quiet but active (-35 dBFS, above the -40 threshold); max boost 2 dB
    # clamps the gain, leaving it -33 dBFS (13 dB below target -20) — past
    # the 12 dB dropout margin, so it is flagged and gain is the clamp.
    quiet = _write_tone(tmp_path / "quiet.wav", -35.0)
    config = parse_chunk_qc_config({"chunk_leveling": {"max_boost_db": 2.0}})
    quiet_out = tmp_path / "quiet_out.wav"
    quiet_stats = level_chunk_wav(quiet, quiet_out, config)
    assert quiet_stats["gain_db"] == pytest.approx(2.0, abs=0.05)
    assert quiet_stats["post_active_rms_db"] == pytest.approx(-33.0, abs=0.3)
    assert quiet_stats["dropout"] is True
    assert quiet_stats["dropout_reason"] == "below_target_margin"

    _paths, report, _ = prepare_chapter_chunks(
        [silent, quiet], tmp_path / "work", 1, config
    )
    dropout_indices = {entry["chunk_index"] for entry in report["dropout_chunks"]}
    assert dropout_indices == {0, 1}
    reasons = {entry["chunk_index"]: entry["reason"] for entry in report["dropout_chunks"]}
    assert reasons[0] == "near_silent"
    assert reasons[1] == "below_target_margin"


def test_peak_ceiling_prevents_clipping_on_hot_crest_chunk(tmp_path):
    # Low speech-level body plus one near-full-scale transient: desired boost
    # toward -20 dB would clip; the -1 dBFS ceiling must bound the gain.
    body = _tone_samples(0.35, -30.0)
    samples = array.array("h", body)
    samples[100] = 30000
    chunk = _write_wav(tmp_path / "crest.wav", samples)
    out = tmp_path / "crest_out.wav"
    stats = level_chunk_wav(chunk, out, ChunkQcConfig())
    assert stats["peak_before_db"] > -1.0
    assert stats["peak_after_db"] <= -1.0 + 0.02
    assert stats["gain_db"] < 0.0  # desired gain was positive before ceiling
    sr, leveled = _read_samples(out)
    assert sr == SR
    ceiling_sample = 32768.0 * (10.0 ** (-1.0 / 20.0))
    assert max(abs(x) for x in leveled) <= int(math.ceil(ceiling_sample)) + 1
    assert 32767 not in leveled and -32768 not in leveled


# ---------------------------------------------------------------------------
# Seam gate
# ---------------------------------------------------------------------------


def test_seam_gate_flags_8db_fixture_and_passes_clean_fixture(tmp_path):
    loud = _write_tone(tmp_path / "loud.wav", -20.0)
    quiet = _write_tone(tmp_path / "quiet.wav", -28.0)
    same = _write_tone(tmp_path / "same.wav", -20.0)
    config = ChunkQcConfig()
    flagged = build_chapter_qc(
        1, [loud, quiet], None, _dummy_stats(2), config
    )
    assert flagged["passed"] is False
    assert flagged["seam_count"] == 1
    assert flagged["worst_jump_db"] == pytest.approx(8.0, abs=0.4)
    assert len(flagged["flagged_seams"]) == 1
    seam = flagged["flagged_seams"][0]
    assert seam["chapter"] == 1
    assert seam["seam_index"] == 0
    assert "level_jump" in seam["reasons"]

    clean = build_chapter_qc(1, [loud, same], None, _dummy_stats(2), config)
    assert clean["passed"] is True
    assert clean["flagged_seams"] == []
    assert clean["worst_jump_db"] == pytest.approx(0.0, abs=0.4)


def test_silence_gap_fixture_flags_and_clean_passes(tmp_path):
    gap_left = _write_wav(
        tmp_path / "gap_left.wav",
        _concat(_tone_samples(0.2, -20.0), _tone_samples(0.6, None)),
    )
    gap_right = _write_wav(
        tmp_path / "gap_right.wav",
        _concat(_tone_samples(0.6, None), _tone_samples(0.2, -20.0)),
    )
    config = ChunkQcConfig()
    report = build_chapter_qc(2, [gap_left, gap_right], None, _dummy_stats(2), config)
    assert report["passed"] is False
    assert report["silence_gap_count"] == 1
    assert report["worst_silence_gap_ms"] == pytest.approx(1200.0, abs=80.0)
    seam = report["flagged_seams"][0]
    assert "silence_gap" in seam["reasons"]
    assert "level_jump" not in seam["reasons"]  # both sides at -20

    clean_left = _write_wav(
        tmp_path / "clean_left.wav",
        _concat(_tone_samples(0.2, -20.0), _tone_samples(0.05, None)),
    )
    clean_right = _write_wav(
        tmp_path / "clean_right.wav",
        _concat(_tone_samples(0.05, None), _tone_samples(0.2, -20.0)),
    )
    clean = build_chapter_qc(2, [clean_left, clean_right], None, _dummy_stats(2), config)
    assert clean["passed"] is True
    assert clean["silence_gap_count"] == 0
    assert clean["worst_silence_gap_ms"] == pytest.approx(100.0, abs=40.0)


# ---------------------------------------------------------------------------
# Every declared config key changes behavior (no dead declarations)
# ---------------------------------------------------------------------------


def _gain_for(tmp_path, samples, qc_payload=None):
    src = _write_wav(tmp_path / "src.wav", samples)
    dst = tmp_path / "dst.wav"
    config = parse_chunk_qc_config(qc_payload or {})
    return level_chunk_wav(src, dst, config), dst


def test_config_target_rms_changes_gain(tmp_path):
    tone = _tone_samples(0.3, -20.0)
    s1, _ = _gain_for(tmp_path, tone, {"chunk_leveling": {"target_rms_db": -20.0}})
    s2, _ = _gain_for(tmp_path, tone, {"chunk_leveling": {"target_rms_db": -14.0}})
    assert s1["gain_db"] == pytest.approx(0.0, abs=0.1)
    assert s2["gain_db"] == pytest.approx(6.0, abs=0.1)


def test_config_max_boost_clamp_changes_gain(tmp_path):
    quiet = _tone_samples(0.3, -35.0)
    s1, _ = _gain_for(tmp_path, quiet, {"chunk_leveling": {"max_boost_db": 2.0}})
    s2, _ = _gain_for(tmp_path, quiet, {"chunk_leveling": {"max_boost_db": 10.0}})
    assert s1["gain_db"] == pytest.approx(2.0, abs=0.1)
    assert s2["gain_db"] == pytest.approx(10.0, abs=0.1)


def test_config_max_attenuation_clamp_changes_gain(tmp_path):
    hot = _tone_samples(0.3, -5.0)
    s1, _ = _gain_for(tmp_path, hot, {"chunk_leveling": {"max_attenuation_db": 5.0}})
    s2, _ = _gain_for(tmp_path, hot, {"chunk_leveling": {"max_attenuation_db": 20.0}})
    assert s1["gain_db"] == pytest.approx(-5.0, abs=0.1)
    assert s2["gain_db"] == pytest.approx(-15.0, abs=0.1)


def test_config_peak_ceiling_changes_gain(tmp_path):
    body = _tone_samples(0.3, -30.0)
    body[100] = 30000
    s1, _ = _gain_for(tmp_path, body, {"chunk_leveling": {"peak_ceiling_db": -1.0}})
    s2, _ = _gain_for(tmp_path, body, {"chunk_leveling": {"peak_ceiling_db": -6.0}})
    assert s1["gain_db"] - s2["gain_db"] == pytest.approx(5.0, abs=0.2)


def test_config_silence_threshold_changes_active_detection(tmp_path):
    low = _tone_samples(0.3, -45.0)
    s1, _ = _gain_for(tmp_path, low, {"chunk_leveling": {"silence_threshold_db": -50.0}})
    s2, _ = _gain_for(tmp_path, low, {"chunk_leveling": {"silence_threshold_db": -40.0}})
    assert s1["dropout"] is False
    assert s1["gain_db"] > 0.0
    assert s2["dropout"] is True
    assert s2["dropout_reason"] == "near_silent"
    assert s2["gain_db"] == 0.0


def test_config_window_ms_changes_active_measurement(tmp_path):
    # 100 ms of -20 tone + 100 ms of silence: a 20 ms window sees only the
    # active half (-20 -> gain 0); a 200 ms window averages silence in (-23
    # -> +3 dB boost).
    half = _concat(_tone_samples(0.1, -20.0), _tone_samples(0.1, None))
    s1, _ = _gain_for(tmp_path, half, {"chunk_leveling": {"window_ms": 20}})
    s2, _ = _gain_for(tmp_path, half, {"chunk_leveling": {"window_ms": 200}})
    assert s1["gain_db"] == pytest.approx(0.0, abs=0.2)
    assert s2["gain_db"] > 2.0


def test_config_dropout_margin_changes_dropout_flag(tmp_path):
    quiet = _tone_samples(0.3, -35.0)
    s1, _ = _gain_for(
        tmp_path, quiet,
        {"chunk_leveling": {"max_boost_db": 2.0, "dropout_margin_db": 12.0}},
    )
    s2, _ = _gain_for(
        tmp_path, quiet,
        {"chunk_leveling": {"max_boost_db": 2.0, "dropout_margin_db": 15.0}},
    )
    # -35 + 2 = -33, 13 dB below target -20: past a 12 dB margin, inside 15.
    assert s1["dropout"] is True
    assert s2["dropout"] is False


def test_config_seam_max_jump_db_changes_flag(tmp_path):
    loud = _write_tone(tmp_path / "loud.wav", -20.0)
    quiet = _write_tone(tmp_path / "quiet.wav", -28.0)
    strict = build_chapter_qc(
        1, [loud, quiet], None, _dummy_stats(2), parse_chunk_qc_config({})
    )
    loose = build_chapter_qc(
        1, [loud, quiet], None, _dummy_stats(2),
        parse_chunk_qc_config({"seam_gate": {"max_jump_db": 10.0}}),
    )
    assert "level_jump" in strict["flagged_seams"][0]["reasons"]
    assert loose["flagged_seams"] == []


def test_config_seam_max_silence_gap_changes_flag(tmp_path):
    left = _write_wav(
        tmp_path / "left.wav",
        _concat(_tone_samples(0.2, -20.0), _tone_samples(0.6, None)),
    )
    right = _write_wav(
        tmp_path / "right.wav",
        _concat(_tone_samples(0.5, None), _tone_samples(0.2, -20.0)),
    )
    strict = build_chapter_qc(
        2, [left, right], None, _dummy_stats(2), parse_chunk_qc_config({})
    )
    loose = build_chapter_qc(
        2, [left, right], None, _dummy_stats(2),
        parse_chunk_qc_config({"seam_gate": {"max_silence_gap_ms": 1500.0}}),
    )
    assert "silence_gap" in strict["flagged_seams"][0]["reasons"]
    assert loose["flagged_seams"] == []


def test_config_seam_window_ms_changes_jump_measurement(tmp_path):
    # A ends with 100 ms at -20 after 200 ms at -10; B is -20. A 100 ms tail
    # window sees only -20 (no jump); a 200 ms window includes -10 (~7 dB).
    a = _write_wav(
        tmp_path / "a.wav",
        _concat(_tone_samples(0.2, -10.0), _tone_samples(0.1, -20.0)),
    )
    b = _write_tone(tmp_path / "b.wav", -20.0, seconds=0.3)
    short = build_chapter_qc(
        1, [a, b], None, _dummy_stats(2),
        parse_chunk_qc_config({"seam_gate": {"seam_window_ms": 100.0}}),
    )
    long = build_chapter_qc(
        1, [a, b], None, _dummy_stats(2),
        parse_chunk_qc_config({"seam_gate": {"seam_window_ms": 200.0}}),
    )
    assert short["worst_jump_db"] == pytest.approx(0.0, abs=0.5)
    assert short["flagged_seams"] == []
    assert long["worst_jump_db"] > 6.0
    assert "level_jump" in long["flagged_seams"][0]["reasons"]


def test_config_mode_changes_fail_decision(tmp_path):
    loud = _write_tone(tmp_path / "loud.wav", -20.0)
    quiet = _write_tone(tmp_path / "quiet.wav", -28.0)
    flag_report = build_chunk_qc_report(
        [build_chapter_qc(1, [loud, quiet], None, _dummy_stats(2), parse_chunk_qc_config({}))],
        parse_chunk_qc_config({"seam_gate": {"mode": "flag"}}),
    )
    fail_report = build_chunk_qc_report(
        [build_chapter_qc(1, [loud, quiet], None, _dummy_stats(2), parse_chunk_qc_config({}))],
        parse_chunk_qc_config({"seam_gate": {"mode": "fail"}}),
    )
    assert seam_gate_should_fail(flag_report["seam_gate"]) is False
    assert seam_gate_should_fail(fail_report["seam_gate"]) is True
    assert seam_gate_failure_message(flag_report["seam_gate"])
    assert seam_gate_failure_message(fail_report["seam_gate"])


def test_config_retry_attempts_changes_bounded_retry_calls(tmp_path):
    def _flagged_config(retries: int) -> ChunkQcConfig:
        return parse_chunk_qc_config({
            "chunk_leveling": {"max_boost_db": 0.0, "max_attenuation_db": 0.0},
            "seam_gate": {"retry_attempts": retries},
        })

    for retries, expected in ((0, 0), (2, 2)):
        a = _write_tone(tmp_path / f"a{retries}.wav", -20.0)
        b = _write_tone(tmp_path / f"b{retries}.wav", -30.0)
        calls: list[int] = []

        def synth(index, dest, _calls=calls):
            _calls.append(index)
            _write_tone(pathlib.Path(dest), -35.0)  # never better

        stats = retry_flagged_chunks(
            [a, b], 1, _flagged_config(retries), synth, tmp_path / f"work{retries}"
        )
        assert len(calls) == expected
        assert stats["attempted"] == expected
        assert stats["succeeded"] == 0


# ---------------------------------------------------------------------------
# Retry helper
# ---------------------------------------------------------------------------


def _retry_config(retries: int = 1) -> ChunkQcConfig:
    # max_boost/attenuation 0 keeps the known offset so leveling cannot fix
    # it; the seam gate must flag the level jump and retry must fix it.
    return parse_chunk_qc_config({
        "chunk_leveling": {"max_boost_db": 0.0, "max_attenuation_db": 0.0},
        "seam_gate": {"retry_attempts": retries},
    })


def test_retry_keeps_better_take_and_updates_checkpoint_atomically(tmp_path):
    a = _write_tone(tmp_path / "a.wav", -20.0)
    b = _write_tone(tmp_path / "b.wav", -30.0)
    original_b_bytes = b.read_bytes()
    config = _retry_config(1)
    calls: list[int] = []

    def synth(index, dest):
        calls.append(index)
        _write_tone(pathlib.Path(dest), -20.0)  # better take for chunk 1

    stats = retry_flagged_chunks([a, b], 1, config, synth, tmp_path / "work")
    assert calls == [1]
    assert stats["attempted"] == 1
    assert stats["succeeded"] == 1
    assert b.read_bytes() != original_b_bytes
    assert [p.name for p in tmp_path.glob(".*.retry-*.wav")] == []
    _, b_samples = _read_samples(b)
    assert _rms_db(b_samples) == pytest.approx(-20.0, abs=0.3)

    _paths, report, _ = prepare_chapter_chunks([a, b], tmp_path / "final", 1, config)
    assert report["worst_jump_db"] < 6.0
    assert report["flagged_seams"] == []


def test_retry_bounded_keeps_original_when_candidate_is_worse(tmp_path):
    a = _write_tone(tmp_path / "a.wav", -20.0)
    b = _write_tone(tmp_path / "b.wav", -30.0)
    original_bytes = b.read_bytes()
    calls: list[int] = []

    def synth(index, dest):
        calls.append(index)
        _write_tone(pathlib.Path(dest), -38.0)  # worse

    stats = retry_flagged_chunks(
        [a, b], 1, _retry_config(2), synth, tmp_path / "work"
    )
    assert len(calls) == 2  # bounded declared attempts
    assert stats["attempted"] == 2
    assert stats["succeeded"] == 0
    assert b.read_bytes() == original_bytes


def test_retry_dropout_chunk_is_replaced_by_audible_take(tmp_path):
    silent = _write_wav(tmp_path / "silent.wav", _tone_samples(0.3, None))
    config = ChunkQcConfig()
    calls: list[int] = []

    def synth(index, dest):
        calls.append(index)
        _write_tone(pathlib.Path(dest), -20.0)

    stats = retry_flagged_chunks([silent], 1, config, synth, tmp_path / "work")
    assert calls == [0]
    assert stats["succeeded"] == 1
    _, samples = _read_samples(silent)
    assert _rms_db(samples) == pytest.approx(-20.0, abs=0.5)


def test_retry_does_not_retry_silence_gap_only(tmp_path):
    left = _write_wav(
        tmp_path / "left.wav",
        _concat(_tone_samples(0.2, -20.0), _tone_samples(0.6, None)),
    )
    right = _write_wav(
        tmp_path / "right.wav",
        _concat(_tone_samples(0.6, None), _tone_samples(0.2, -20.0)),
    )
    calls: list[int] = []

    def synth(index, dest):
        calls.append(index)
        _write_tone(pathlib.Path(dest), -20.0)

    stats = retry_flagged_chunks(
        [left, right], 1, _retry_config(1), synth, tmp_path / "work"
    )
    assert calls == []
    assert stats["attempted"] == 0


# ---------------------------------------------------------------------------
# qc-report aggregation shape
# ---------------------------------------------------------------------------


def test_qc_report_aggregation_shape(tmp_path):
    # Chapter 1 clean; chapter 2 has a flagged seam, a long gap, and a
    # dropout chunk.
    c1a = _write_tone(tmp_path / "c1a.wav", -20.0)
    c1b = _write_tone(tmp_path / "c1b.wav", -20.0)
    c2a = _write_tone(tmp_path / "c2a.wav", -20.0)
    c2b = _write_tone(tmp_path / "c2b.wav", -28.0)
    c2c = _write_wav(tmp_path / "c2c.wav", _tone_samples(1.2, None))
    config = ChunkQcConfig()
    report1 = build_chapter_qc(1, [c1a, c1b], None, _dummy_stats(2), config)
    report2 = build_chapter_qc(
        2, [c2a, c2b, c2c], None,
        [
            *_dummy_stats(2),
            {**_dummy_stats(1)[0], "chunk_index": 2, "dropout": True,
             "dropout_reason": "near_silent", "post_active_rms_db": None},
        ],
        config,
    )
    block = build_chunk_qc_report([report1, report2], config)
    assert set(block) == {"chunk_leveling", "seam_gate"}
    seam = block["seam_gate"]
    assert seam["mode"] == "flag"
    assert seam["passed"] is False
    assert seam["seam_count"] == 3
    assert seam["flagged_seam_count"] == len(seam["flagged_seams"]) >= 2
    assert seam["worst_jump_db"] >= 6.0
    assert seam["silence_gap_count"] >= 1
    assert seam["dropout_count"] == 1
    assert seam["dropout_chunks"][0]["chapter"] == 2
    assert seam["dropout_chunks"][0]["chunk_index"] == 2
    assert seam["retries_attempted"] == 0
    assert seam["retries_succeeded"] == 0
    assert seam["thresholds"]["max_jump_db"] == 6.0
    assert seam["thresholds"]["max_silence_gap_ms"] == 1000.0
    assert seam["thresholds"]["seam_window_ms"] == 100.0
    assert len(seam["chapters"]) == 2
    assert [c["chapter"] for c in seam["chapters"]] == [1, 2]
    assert set(seam["chapters"][1]) >= {
        "seam_count", "worst_jump_db", "flagged_seams",
        "silence_gap_count", "worst_silence_gap_ms", "dropout_chunks",
    }
    leveling = block["chunk_leveling"]
    assert leveling["target_rms_db"] == -20.0
    assert leveling["chunks_leveled"] == 5
    assert leveling["gain_min_db"] is not None and leveling["gain_max_db"] is not None
    assert set(leveling["chapters"][0]) >= {
        "chunks_leveled", "gain_min_db", "gain_max_db", "dropout_chunks",
    }
    assert seam_gate_should_fail(seam) is False
    msg = seam_gate_failure_message(seam)
    assert "flagged_seams=" in msg and "worst_jump_db=" in msg
