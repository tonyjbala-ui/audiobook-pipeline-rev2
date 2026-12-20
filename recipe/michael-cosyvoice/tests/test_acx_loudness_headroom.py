"""ACX loudness headroom for the CosyVoice recipe.

The live TonyB Docker run mastered at the -18 LUFS ACX ceiling: the chapter
MP3 landed at -18.0 LUFS and the AAC .m4b at -17.9 LUFS, which qc-report
marked non-compliant. The declared target must leave real headroom under
the ceiling, and mastering real audio through the declared chain plus the
MP3 and AAC encodes must land inside the ACX window.
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import sys

import numpy as np
import pytest

RECIPE_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RECIPE_ROOT / "michael-cosyvoice"))
sys.path.insert(0, str(RECIPE_ROOT))
sys.modules.pop("run", None)

import run

ACX_CEILING_LUFS = -18.0
ACX_FLOOR_LUFS = -23.0
MIN_HEADROOM_LU = 1.0

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")


def test_declared_target_leaves_headroom_under_acx_ceiling():
    target = run.mastering_target_lufs()
    assert ACX_FLOOR_LUFS < target <= ACX_CEILING_LUFS - MIN_HEADROOM_LU, target
    assert -19.5 <= target <= -19.0


def test_mastering_filter_uses_headroom_target():
    assert f"I={run.mastering_target_lufs():g}" in run.mastering_filter()


def _speech_like(path: pathlib.Path, seconds: float = 20.0, sr: int = 24000) -> None:
    rng = np.random.default_rng(7)
    t = np.arange(int(seconds * sr)) / sr
    x = 0.2 * np.sin(2 * np.pi * 140 * t) + 0.1 * np.sin(2 * np.pi * 280 * t) + 0.02 * rng.standard_normal(len(t))
    # syllable-rate amplitude modulation plus sentence pauses
    x *= 0.55 + 0.45 * np.sin(2 * np.pi * 4 * t) ** 2
    for start in range(3, int(seconds) - 1, 4):
        x[int(start * sr) : int((start + 0.6) * sr)] = 0.0
    import wave

    pcm = (np.clip(x, -1, 1) * 32767).astype("<i2")
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())


def _lufs(path: pathlib.Path) -> float:
    out = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostats", "-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"],
        capture_output=True, text=True, check=True,
    ).stderr
    vals = [line for line in out.splitlines() if line.strip().startswith("I:")]
    return float(vals[-1].split()[1])


@needs_ffmpeg
def test_mastered_chapter_mp3_and_aac_m4b_land_inside_acx_with_headroom(tmp_path):
    src = tmp_path / "src.wav"
    _speech_like(src)
    mastered = tmp_path / "mastered.wav"
    run.master_wav(src, mastered)
    mp3 = tmp_path / "chapter-001.mp3"
    run.wav_to_mp3(mastered, mp3)
    m4b = tmp_path / "audiobook.m4b"
    subprocess.run(
        ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(mastered),
         "-c:a", "aac", "-b:a", run.AAC_BITRATE, "-ar", "44100", "-ac", "1", str(m4b)],
        check=True,
    )
    for f in (mastered, mp3, m4b):
        loud = _lufs(f)
        assert ACX_FLOOR_LUFS <= loud <= ACX_CEILING_LUFS - 0.5, f"{f.name}: {loud} LUFS"
        verdict = run.acx_verdict(f)
        assert verdict["checks"]["loudness_-23_-18"], (f.name, verdict)
