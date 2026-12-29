"""Synthetic WAV tests for common.audio.measure_noise_floor / acx_verdict (#367).

Room-tone head/tail padding (adelay/apad) is digital-zero silence; FFmpeg's
astats reports -inf RMS for those windows, so the old min() over all windows
made the noise-floor check always pass. These fixtures build real 16-bit PCM
WAVs with `wave` and drive measure_noise_floor/acx_verdict through a faithful
in-test astats/loudnorm subprocess double, so the suite runs on a bare host
without ffmpeg. A real-ffmpeg smoke test runs when ffmpeg is available.
"""

from __future__ import annotations

import array
import json
import math
import pathlib
import random
import shutil
import subprocess
import sys
import wave

import pytest

from common import audio

SR = 24000
WINDOW_FRAMES = int(0.1 * SR)


def _write_audio(
    path: pathlib.Path,
    *,
    seconds: float = 4.0,
    noise_db: float | None = -70.0,
    speech: bool = True,
    head_silence_s: float = 0.0,
    tail_silence_s: float = 0.0,
    quiet_windows: int = 0,
    sr: int = SR,
    seed: int = 7,
) -> pathlib.Path:
    """Write a mono 16-bit WAV: room-tone noise, speech-like bursts, optional
    digital-zero head/tail padding, and optional quiet windows inside the noise."""
    rng = random.Random(seed)
    sigma = (10 ** (noise_db / 20.0)) * 32768.0 if noise_db is not None else 0.0
    quiet_sigma = (10 ** (-70.0 / 20.0)) * 32768.0
    content_frames = int(round(seconds * sr))
    quiet_start = int(round(0.5 * sr))  # inside a non-speech gap (speech is t % 1 < 0.4)
    quiet_end = quiet_start + quiet_windows * WINDOW_FRAMES

    samples: list[int] = [0] * int(round(head_silence_s * sr))
    for i in range(content_frames):
        t = i / sr
        if noise_db is None:
            sample = 0.0
        elif quiet_windows and quiet_start <= i < quiet_end:
            sample = rng.gauss(0.0, quiet_sigma)
        else:
            sample = rng.gauss(0.0, sigma)
        if speech and (t % 1.0) < 0.4:
            sample += 0.20 * 32768.0 * math.sin(2 * math.pi * 180 * t)
        samples.append(max(-32768, min(32767, int(round(sample)))))
    samples.extend([0] * int(round(tail_silence_s * sr)))

    pcm = array.array("h", samples)
    if sys.byteorder != "little":
        pcm.byteswap()
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(pcm.tobytes())
    return path


def _astats_output(path: pathlib.Path) -> str:
    """Emit ffmpeg ametadata-style RMS lines, including -inf for all-zero windows."""
    with wave.open(str(path), "rb") as w:
        assert w.getnchannels() == 1 and w.getsampwidth() == 2
        sr = w.getframerate()
        raw = w.readframes(w.getnframes())
    samples = array.array("h")
    samples.frombytes(raw)
    if sys.byteorder != "little":
        samples.byteswap()
    window = int(0.1 * sr)
    lines = []
    for start in range(0, len(samples), window):
        chunk = samples[start : start + window]
        if not chunk:
            break
        energy = sum(int(s) * int(s) for s in chunk)
        if energy == 0:
            lines.append("lavfi.astats.Overall.RMS_level=-inf")
        else:
            rms = math.sqrt(energy / len(chunk)) / 32768.0
            lines.append(f"lavfi.astats.Overall.RMS_level={20 * math.log10(rms):.3f}")
    return "\n".join(lines) + "\n"


def _install_fake_ffmpeg(monkeypatch: pytest.MonkeyPatch) -> None:
    real_run = subprocess.run

    def fake_run(cmd, *args, **kwargs):
        if not isinstance(cmd, list):
            return real_run(cmd, *args, **kwargs)
        if "-i" in cmd and any("astats=" in str(arg) for arg in cmd):
            path = pathlib.Path(cmd[cmd.index("-i") + 1])
            return subprocess.CompletedProcess(cmd, 0, stdout=_astats_output(path), stderr="")
        if "-i" in cmd and any("loudnorm=print_format=summary" in str(arg) for arg in cmd):
            return subprocess.CompletedProcess(
                cmd, 0, stdout="",
                stderr="Input Integrated: -20.0 LUFS\nInput True Peak: -3.0 dBTP\n",
            )
        raise AssertionError(f"unexpected subprocess.run: {cmd}")

    monkeypatch.setattr(audio.subprocess, "run", fake_run)


@pytest.fixture
def fake_ffmpeg(monkeypatch: pytest.MonkeyPatch):
    _install_fake_ffmpeg(monkeypatch)


def test_noisy_fixture_fails_noise_floor_check(tmp_path, fake_ffmpeg):
    wav = _write_audio(tmp_path / "noisy.wav", noise_db=-40.0)
    verdict = audio.acx_verdict(wav)

    floor = verdict["measured"]["noise_floor_db"]
    assert floor is not None and math.isfinite(floor)
    assert floor > -60.0
    assert verdict["checks"]["noise_floor_<=_-60"] is False
    assert verdict["checks"]["loudness_-23_-18"] is True
    assert verdict["checks"]["true_peak_<=_-3"] is True
    assert verdict["acx_compliant"] is False


def test_clean_fixture_passes_noise_floor_check(tmp_path, fake_ffmpeg):
    wav = _write_audio(tmp_path / "clean.wav", noise_db=-70.0)
    verdict = audio.acx_verdict(wav)

    floor = verdict["measured"]["noise_floor_db"]
    assert floor is not None and math.isfinite(floor)
    assert floor <= -60.0
    assert verdict["checks"]["noise_floor_<=_-60"] is True
    assert verdict["acx_compliant"] is True
    assert json.dumps(verdict, allow_nan=False)


def test_padded_digital_zero_silence_does_not_produce_infinity(tmp_path, fake_ffmpeg):
    clean = _write_audio(tmp_path / "clean.wav", noise_db=-70.0)
    padded = _write_audio(
        tmp_path / "padded.wav", noise_db=-70.0, head_silence_s=0.5, tail_silence_s=1.0,
    )
    # Guard the fixture: the padding really is digital-zero windows.
    assert _astats_output(padded).count("-inf") == 15

    clean_floor = audio.measure_noise_floor(clean)
    padded_floor = audio.measure_noise_floor(padded)
    assert padded_floor is not None
    assert math.isfinite(padded_floor)
    assert padded_floor == pytest.approx(clean_floor, abs=0.01)
    assert padded_floor <= -60.0

    verdict = audio.acx_verdict(padded)
    assert verdict["checks"]["noise_floor_<=_-60"] is True
    assert verdict["acx_compliant"] is True


def test_all_digital_silence_is_none_and_fails_closed(tmp_path, fake_ffmpeg):
    silent = _write_audio(tmp_path / "silent.wav", seconds=1.0, noise_db=None, speech=False)
    assert audio.measure_noise_floor(silent) is None

    verdict = audio.acx_verdict(silent)
    assert verdict["measured"]["noise_floor_db"] is None
    assert verdict["checks"]["loudness_-23_-18"] is True
    assert verdict["checks"]["true_peak_<=_-3"] is True
    assert verdict["checks"]["noise_floor_<=_-60"] is False
    assert verdict["acx_compliant"] is False
    serialized = json.dumps(verdict, allow_nan=False)
    assert "Infinity" not in serialized
    assert '"noise_floor_db": null' in serialized


def test_a_few_quiet_windows_do_not_game_a_noisy_floor(tmp_path, fake_ffmpeg):
    # Two 0.1 s windows at -70 dB inside 4 s of -40 dB noise: min() would pass.
    wav = _write_audio(tmp_path / "noisy-gamed.wav", noise_db=-40.0, quiet_windows=2)
    floor = audio.measure_noise_floor(wav)
    assert floor is not None and math.isfinite(floor)
    assert floor > -60.0
    assert audio.acx_verdict(wav)["checks"]["noise_floor_<=_-60"] is False


needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg required")


@needs_ffmpeg
def test_real_ffmpeg_measures_synthetic_fixtures(tmp_path):
    noisy = _write_audio(tmp_path / "noisy.wav", noise_db=-40.0)
    clean = _write_audio(tmp_path / "clean.wav", noise_db=-70.0)
    padded = _write_audio(
        tmp_path / "padded.wav", noise_db=-70.0, head_silence_s=0.5, tail_silence_s=1.0,
    )
    silent = _write_audio(tmp_path / "silent.wav", seconds=1.0, noise_db=None, speech=False)

    noisy_floor = audio.measure_noise_floor(noisy)
    clean_floor = audio.measure_noise_floor(clean)
    padded_floor = audio.measure_noise_floor(padded)
    assert noisy_floor is not None and noisy_floor > -60.0
    assert clean_floor is not None and clean_floor <= -60.0
    assert padded_floor is not None and math.isfinite(padded_floor)
    assert padded_floor == pytest.approx(clean_floor, abs=1.0)
    assert audio.measure_noise_floor(silent) is None
