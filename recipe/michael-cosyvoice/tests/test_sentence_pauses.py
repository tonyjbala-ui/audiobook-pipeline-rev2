"""Sentence-break pause floor for the CosyVoice recipe.

The live TonyB Docker run measured 8 of 21 sentence breaks under 0.5 s.
These tests build synthetic chapter audio (tones separated by known
silences) with synthetic ASR word times and prove that short breaks are
topped up to the ~0.7 s target, adequate breaks are untouched, and the
insertions add no sample discontinuities (clicks).
"""

from __future__ import annotations

import pathlib
import sys

import numpy as np
import pytest

RECIPE_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RECIPE_ROOT / "michael-cosyvoice"))
sys.path.insert(0, str(RECIPE_ROOT))
sys.modules.pop("run", None)

import run

SR = 24000


def _tone(seconds: float, freq: float = 220.0, amp: float = 0.3) -> np.ndarray:
    t = np.arange(int(seconds * SR)) / SR
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def _silence(seconds: float) -> np.ndarray:
    return np.zeros(round(seconds * SR), dtype=np.float32)


def _quiet_len_near(x: np.ndarray, t: float, window: float = 0.6) -> float:
    runs, _, _ = run.quiet_runs(x, SR)
    best = 0.0
    for s, e in runs:
        if e > t - window and s < t + window and s > 0 and e < len(x) / SR:
            best = max(best, e - s)
    return best


def test_script_sentences_handles_dialogue_quotes():
    text = '"Who is there?" he called, holding the lantern high. "A traveler," came the reply. "I lost the road." She sat near the stove. For a while, neither spoke.'
    sents = run.script_sentences(text)
    assert len(sents) == 5, sents
    assert sents[3].endswith("stove.")
    assert sents[4].startswith("For a while")


def test_boundary_times_use_script_not_asr_punctuation():
    sentences = ["She sat near the stove.", "For a while, neither spoke."]
    # whisper dropped the period after stove
    words = [(0.0, 0.3, " She"), (0.3, 0.6, " sat"), (0.6, 0.9, " near"), (0.9, 1.1, " the"),
             (1.1, 1.5, " stove"), (1.55, 1.8, " For"), (1.8, 1.9, " a"), (1.9, 2.2, " while,")]
    b = run.sentence_boundary_times(words, sentences)
    assert len(b) == 1
    assert b[0][0] == pytest.approx(1.5)
    assert b[0][1] == pytest.approx(1.55)


def _build(gaps: list[float], sentence_len: float = 1.0):
    parts = [_tone(sentence_len)]
    words = [(0.0, sentence_len, " one.")]
    t = sentence_len
    sentences = ["Sentence one."]
    for i, g in enumerate(gaps):
        parts.append(_silence(g))
        t += g
        start = t
        parts.append(_tone(sentence_len, freq=260.0))
        t += sentence_len
        words.append((start, t, f" w{i}."))
        sentences.append(f"Sentence w{i}.")
    return np.concatenate(parts), words, " ".join(sentences)


def test_short_sentence_gaps_are_topped_up_to_target():
    x, words, text = _build([0.05, 0.2, 0.35, 0.9])
    sentences = run.script_sentences(text)
    b = run.sentence_boundary_times(words, sentences)
    assert len(b) == 4
    inserts = run.plan_sentence_pause_inserts(x, SR, b)
    assert len(inserts) == 3  # the 0.9 s pause is already fine
    y = run.apply_silence_inserts(x, SR, inserts)
    sentences_b = run.sentence_boundary_times(words, sentences)
    # measure each break in the OUTPUT by scanning quiet runs in order
    runs, _, _ = run.quiet_runs(y, SR)
    interior = [e - s for s, e in runs if s > 0 and e < len(y) / SR]
    assert len(interior) == 4
    for gap in interior:
        assert gap >= run.SENTENCE_PAUSE_FLOOR_S, interior
    assert interior[3] == pytest.approx(0.9, abs=0.02)
    for gap in interior[:3]:
        assert gap == pytest.approx(run.SENTENCE_PAUSE_TARGET_S, abs=0.02)
    assert sentences_b  # mapping exists


def test_padding_inside_silence_adds_no_discontinuity():
    x, words, text = _build([0.05, 0.2])
    b = run.sentence_boundary_times(words, run.script_sentences(text))
    y = run.apply_silence_inserts(x, SR, run.plan_sentence_pause_inserts(x, SR, b))
    assert np.abs(np.diff(y)).max() <= np.abs(np.diff(x)).max() + 1e-6


def test_sentences_running_together_get_faded_cut_without_click():
    # Two sentences with NO pause at all: the tone runs straight through.
    x = _tone(2.0)
    words = [(0.0, 1.0, " one."), (1.0, 2.0, " two.")]
    b = run.sentence_boundary_times(words, ["Sentence one.", "Sentence two."])
    inserts = run.plan_sentence_pause_inserts(x, SR, b)
    assert len(inserts) == 1 and inserts[0][3] == "cut"
    y = run.apply_silence_inserts(x, SR, inserts)
    runs, _, _ = run.quiet_runs(y, SR)
    interior = [e - s for s, e in runs if s > 0 and e < len(y) / SR]
    assert interior and max(interior) >= run.SENTENCE_PAUSE_FLOOR_S
    # edges of the inserted silence are at (near) zero thanks to the fades
    d = np.abs(np.diff(y))
    assert d.max() <= np.abs(np.diff(x)).max() + 1e-3


def test_enforce_sentence_pauses_roundtrip_wav(tmp_path):
    sf = pytest.importorskip("soundfile")
    x, words, text = _build([0.05, 1.0])
    wav = tmp_path / "chapter.wav"
    sf.write(str(wav), x, SR, subtype="PCM_16")
    stats = run.enforce_sentence_pauses(wav, text, words=words)
    assert stats["padded"] == 1
    y, sr = sf.read(str(wav))
    assert sr == SR
    runs, _, _ = run.quiet_runs(y, SR)
    interior = sorted(e - s for s, e in runs if s > 0 and e < len(y) / SR)
    assert interior[0] >= run.SENTENCE_PAUSE_FLOOR_S
    assert interior[-1] == pytest.approx(1.0, abs=0.02)


def test_sentence_pause_kill_switch(monkeypatch):
    monkeypatch.delenv("RECIPE_SENTENCE_PAUSES", raising=False)
    assert run.sentence_pauses_enabled()
    monkeypatch.setenv("RECIPE_SENTENCE_PAUSES", "0")
    assert not run.sentence_pauses_enabled()
