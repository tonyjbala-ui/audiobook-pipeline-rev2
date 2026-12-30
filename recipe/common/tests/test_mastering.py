"""Shared mastering declaration tests (#375).

The pipeline has one mastering declaration
(recipe/common/mastering-chain.yaml) that every recipe reads via
common.mastering. Changing a declaration changes the filter, room tone,
and QC thresholds the recipe uses.
"""

from __future__ import annotations

import pathlib

import yaml

from common import audio
from common.mastering import MASTERING_CHAIN_PATH, load_mastering_config

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]


def test_every_shipped_recipe_reads_the_shared_declaration():
    recipe_names = sorted(p.parent.name for p in (REPO_ROOT / "recipe").glob("*/recipe.yaml"))
    for name in recipe_names:
        cfg = load_mastering_config(name)
        af = cfg.filter()
        assert f"I={cfg.target_rms_db}" in af
        assert f"TP={cfg.tp}" in af
        assert f"LRA={cfg.lra}" in af
        assert f"aresample={cfg.resample_rate}" in af
        assert cfg.room_tone_af() == (
            f"adelay={cfg.room_tone_head_ms}:all=1,apad=pad_dur={cfg.room_tone_tail_ms / 1000.0:.3f}"
        )


def test_changing_declaration_changes_values():
    data = yaml.safe_load(MASTERING_CHAIN_PATH.read_text())
    data["chain"]["loudnorm"] = {"tp": -2.5, "lra": 9}
    data["chain"]["resample_rate"] = 48000
    data["chain"]["limiter"] = {"limit": 0.5, "level": True}
    data["loudness"]["openai-tts"] = {"target_rms_db": -20.0, "linear": True}
    data["qc"] = {"max_peak_db": -2.0, "max_noise_floor_db": -55.0}
    data["room_tone_ms"] = {"head": 500, "tail": 1500}
    path = pathlib.Path(__file__).with_name("_temp_mastering.yaml")
    try:
        path.write_text(yaml.safe_dump(data))
        cfg = load_mastering_config("openai-tts", path)
    finally:
        path.unlink(missing_ok=True)
    assert (cfg.target_rms_db, cfg.tp, cfg.lra, cfg.linear) == (-20.0, -2.5, 9.0, True)
    assert (cfg.resample_rate, cfg.limiter_limit, cfg.limiter_level) == (48000, 0.5, True)
    assert (cfg.max_peak_db, cfg.max_noise_floor_db) == (-2.0, -55.0)
    assert (cfg.room_tone_head_ms, cfg.room_tone_tail_ms) == (500, 1500)
    assert "I=-20.0:TP=-2.5:LRA=9:linear=true" in cfg.filter()
    assert "aresample=48000,alimiter=limit=0.5:level=true" in cfg.filter()
    assert cfg.room_tone_af() == "adelay=500:all=1,apad=pad_dur=1.500"


def test_acx_verdict_uses_declared_peak_and_noise_thresholds(monkeypatch):
    monkeypatch.setattr(
        audio,
        "measure_loudness",
        lambda _p: {"integrated_lufs": -20.0, "true_peak_db": -2.0},
    )
    monkeypatch.setattr(audio, "measure_noise_floor", lambda _p: -50.0)
    strict = audio.acx_verdict(pathlib.Path("x.wav"), max_peak_db=-3.0, max_noise_floor_db=-60.0)
    assert strict["checks"]["true_peak_<=_-3"] is False
    assert strict["checks"]["noise_floor_<=_-60"] is False
    relaxed = audio.acx_verdict(pathlib.Path("x.wav"), max_peak_db=-2.0, max_noise_floor_db=-50.0)
    assert relaxed["checks"]["true_peak_<=_-3"] is True
    assert relaxed["checks"]["noise_floor_<=_-60"] is True
