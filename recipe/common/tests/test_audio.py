"""Pure-stdlib synthetic WAV tests for common.audio.crossfade_join (#365).

No ffmpeg/ffprobe required: the join is a single-pass mono 16-bit PCM
implementation, so these tests build real WAVs with `wave` and run on a
bare Python host. They cover the field shape that lost 80% of Snow-Shoe
Thompson (job 94bb0371): sub-second chunks between long ones.
"""

from __future__ import annotations

import array
import pathlib
import sys
import wave

import pytest

from common import audio

SR = 24000


def _write_wav(
    path: pathlib.Path,
    seconds: float,
    *,
    value: int = 1000,
    sr: int = SR,
    channels: int = 1,
    width: int = 2,
) -> pathlib.Path:
    frames = int(round(seconds * sr))
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(width)
        wav.setframerate(sr)
        if width == 2:
            samples = array.array("h", [value]) * (frames * channels)
            if sys.byteorder != "little":
                samples.byteswap()
            wav.writeframes(samples.tobytes())
        else:
            wav.writeframes(bytes([128]) * (frames * channels * width))
    return path


def _read_wav(path: pathlib.Path) -> tuple[int, int, array.array]:
    with wave.open(str(path), "rb") as wav:
        frames = wav.getnframes()
        sr = wav.getframerate()
        data = wav.readframes(frames)
    samples = array.array("h")
    samples.frombytes(data)
    if sys.byteorder != "little":
        samples.byteswap()
    return frames, sr, samples


def _duration(path: pathlib.Path) -> float:
    frames, sr, _ = _read_wav(path)
    return frames / sr


def _assert_duration(path: pathlib.Path, expected_s: float) -> None:
    assert _duration(path) == pytest.approx(expected_s, abs=audio.JOIN_DURATION_TOLERANCE_S)


def test_short_clip_between_long_clips_preserves_duration_and_audio(tmp_path):
    clips = [
        _write_wav(tmp_path / "a.wav", 1.0, value=1000),
        _write_wav(tmp_path / "short.wav", 0.3, value=5000),
        _write_wav(tmp_path / "b.wav", 1.0, value=1000),
    ]
    out = tmp_path / "joined.wav"
    audio.crossfade_join(clips, out, 200)
    # 1.0 + 0.3 + 1.0 - two 0.2s seams = 1.9s.
    _assert_duration(out, 1.9)
    _, _, samples = _read_wav(out)
    assert max(samples) > 2000, "the 0.3s clip's audio was dropped"


def test_short_first_clip_preserves_duration(tmp_path):
    clips = [
        _write_wav(tmp_path / "short.wav", 0.3, value=5000),
        _write_wav(tmp_path / "long.wav", 1.0, value=1000),
    ]
    out = tmp_path / "joined.wav"
    audio.crossfade_join(clips, out, 200)
    _assert_duration(out, 0.3 + 1.0 - 0.2)
    _, _, samples = _read_wav(out)
    assert max(samples) > 4000


def test_short_last_clip_preserves_duration(tmp_path):
    clips = [
        _write_wav(tmp_path / "long.wav", 1.0, value=1000),
        _write_wav(tmp_path / "short.wav", 0.3, value=5000),
    ]
    out = tmp_path / "joined.wav"
    audio.crossfade_join(clips, out, 200)
    _assert_duration(out, 1.0 + 0.3 - 0.2)
    _, _, samples = _read_wav(out)
    assert max(samples) > 4000


def test_overlap_clamps_on_clip_shorter_than_declared_overlap(tmp_path):
    clips = [
        _write_wav(tmp_path / "short.wav", 0.3, value=5000),
        _write_wav(tmp_path / "long.wav", 1.0, value=1000),
    ]
    out = tmp_path / "joined.wav"
    # 500 ms declared overlap clamps to the 0.3s first clip.
    audio.crossfade_join(clips, out, 500)
    _assert_duration(out, 0.3 + 1.0 - 0.3)


def test_very_short_middle_clip_is_not_consumed(tmp_path):
    clips = [
        _write_wav(tmp_path / "a.wav", 1.0, value=1000),
        _write_wav(tmp_path / "short.wav", 0.1, value=5000),
        _write_wav(tmp_path / "b.wav", 1.0, value=1000),
    ]
    out = tmp_path / "joined.wav"
    # Seam 1 clamps to 0.1s; seam 2 uses the full 0.2s tail of the accumulated
    # stream: 1.0 + 0.1 + 1.0 - 0.1 - 0.2 = 1.8s.
    audio.crossfade_join(clips, out, 200)
    _assert_duration(out, 1.8)
    _, _, samples = _read_wav(out)
    assert max(samples) > 1200, "the 0.1s clip's audio was lost"


def test_many_chunks_with_short_clips_field_shape(tmp_path):
    # 145 segments with 12 sub-0.35s chunks, matching the Snow-Shoe Thompson
    # job shape from the field audit (job 94bb0371).
    short_indices = {7, 19, 31, 44, 58, 72, 86, 99, 111, 122, 134, 141}
    clips: list[pathlib.Path] = []
    total = 0.0
    for i in range(145):
        seconds = 0.3 if i in short_indices else 0.5
        total += seconds
        clips.append(
            _write_wav(tmp_path / f"seg-{i:03d}.wav", seconds, value=5000 if i in short_indices else 1000)
        )
    out = tmp_path / "chapter.wav"
    audio.crossfade_join(clips, out, 200)
    _assert_duration(out, total - 144 * 0.2)


def test_single_clip_is_passed_through_and_duration_checked(tmp_path):
    clip = _write_wav(tmp_path / "only.wav", 0.75, value=1234)
    out = tmp_path / "joined.wav"
    audio.crossfade_join([clip], out, 200)
    in_frames, in_sr, in_samples = _read_wav(clip)
    out_frames, out_sr, out_samples = _read_wav(out)
    assert out_frames == in_frames
    assert out_sr == in_sr
    assert out_samples == in_samples


def test_overlap_zero_is_plain_concatenation(tmp_path):
    clips = [
        _write_wav(tmp_path / "a.wav", 0.5, value=1000),
        _write_wav(tmp_path / "b.wav", 0.5, value=2000),
    ]
    out = tmp_path / "joined.wav"
    audio.crossfade_join(clips, out, 0)
    _assert_duration(out, 1.0)
    _, _, samples = _read_wav(out)
    assert samples[0] == 1000 and samples[-1] == 2000


def test_empty_input_still_raises(tmp_path):
    with pytest.raises(ValueError, match="no wavs to join"):
        audio.crossfade_join([], tmp_path / "joined.wav", 200)


def test_sample_rate_mismatch_fails_loud(tmp_path):
    clips = [
        _write_wav(tmp_path / "a.wav", 0.5, sr=SR),
        _write_wav(tmp_path / "b.wav", 0.5, sr=22050),
    ]
    with pytest.raises(ValueError, match="sample-rate mismatch"):
        audio.crossfade_join(clips, tmp_path / "joined.wav", 200)


@pytest.mark.parametrize(("channels", "width"), [(2, 2), (1, 1)])
def test_unsupported_wav_format_fails_loud(tmp_path, channels, width):
    clip = _write_wav(tmp_path / "bad.wav", 0.5, channels=channels, width=width)
    with pytest.raises(ValueError, match="unsupported WAV format"):
        audio.crossfade_join([clip], tmp_path / "joined.wav", 200)


def test_empty_clip_fails_loud(tmp_path):
    clip = _write_wav(tmp_path / "empty.wav", 0.0)
    with pytest.raises(ValueError, match="empty WAV"):
        audio.crossfade_join([clip], tmp_path / "joined.wav", 200)


def test_duration_assertion_failure_path():
    # Exercise the assertion directly: a 1s expected joined file that came
    # out as 0.3s must raise, not return silently.
    with pytest.raises(RuntimeError, match="duration mismatch"):
        audio._assert_join_duration(
            expected_frames=SR,
            actual_frames=int(0.3 * SR),
            sample_rate=SR,
            output_path=pathlib.Path("synthetic.wav"),
        )
    audio._assert_join_duration(
        expected_frames=SR,
        actual_frames=SR + int(0.01 * SR),
        sample_rate=SR,
        output_path=pathlib.Path("synthetic.wav"),
    )


def test_crossfade_join_makes_no_external_calls(monkeypatch, tmp_path):
    clips = [
        _write_wav(tmp_path / "a.wav", 0.5, value=1000),
        _write_wav(tmp_path / "s.wav", 0.3, value=5000),
        _write_wav(tmp_path / "b.wav", 0.5, value=1000),
    ]

    def fail_subprocess(*args, **kwargs):
        raise AssertionError("crossfade_join must not invoke subprocess/ffmpeg")

    monkeypatch.setattr(audio.subprocess, "run", fail_subprocess)
    out = tmp_path / "joined.wav"
    audio.crossfade_join(clips, out, 200)
    _assert_duration(out, 0.5 + 0.3 + 0.5 - 0.4)
