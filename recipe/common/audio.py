"""Engine-neutral audio measurement, joins, and mastering — one definition.

All knobs are parameters; recipes pass their declared values, so no
module here reads any recipe.yaml. Moved from the CosyVoice recipe when
the second engine arrived (consolidation issue tracks the old copy).
"""

from __future__ import annotations

import array
import logging
import pathlib
import shutil
import subprocess
import sys
import wave

log = logging.getLogger("recipe.audio")

# crossfade_join supports the mono 16-bit PCM WAV shape all three recipes
# produce (OpenAI TTS converts with pcm_s16le; CosyVoice/IndexTTS save
# WAV at their native mono rate). Anything else fails loud instead of
# guessing/resampling.
JOIN_DURATION_TOLERANCE_S = 0.05


def get_audio_duration(path: pathlib.Path) -> float:
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=noprint_wrappers=1:nokey=1", str(path)],
        capture_output=True, text=True, check=True,
    )
    return float(result.stdout.strip())


def make_silence_wav(path: pathlib.Path, seconds: float, sample_rate: int) -> None:
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "lavfi", "-i", f"anullsrc=r={sample_rate}:cl=mono",
        "-t", str(seconds), "-ar", str(sample_rate), "-ac", "1", str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def _wav_info(path: pathlib.Path) -> tuple[int, int, int, int]:
    """Return (sample_rate, channels, sample_width, frames), validating the
    mono 16-bit PCM shape crossfade_join handles."""
    try:
        with wave.open(str(path), "rb") as wav:
            channels = wav.getnchannels()
            sample_width = wav.getsampwidth()
            sample_rate = wav.getframerate()
            frames = wav.getnframes()
            compression = wav.getcomptype()
    except (wave.Error, EOFError, OSError) as exc:
        raise ValueError(f"crossfade_join: cannot read WAV {path}: {exc}") from exc
    if compression != "NONE" or sample_width != 2 or channels != 1:
        raise ValueError(
            f"crossfade_join: unsupported WAV format for {path}: "
            f"{channels} channel(s), {sample_width * 8}-bit {compression}; "
            "expected mono 16-bit PCM"
        )
    if sample_rate <= 0:
        raise ValueError(f"crossfade_join: invalid sample rate {sample_rate} in {path}")
    if frames <= 0:
        raise ValueError(f"crossfade_join: empty WAV {path} (0 frames)")
    return sample_rate, channels, sample_width, frames


def _mix_crossfade(prev: bytes, nxt: bytes, frames: int) -> bytes:
    """Linear crossfade of two equal-length mono 16-bit PCM byte strings."""
    if frames <= 0:
        return b""
    a = array.array("h")
    a.frombytes(prev)
    b = array.array("h")
    b.frombytes(nxt)
    if sys.byteorder != "little":
        a.byteswap()
        b.byteswap()
    mixed = array.array("h", [0]) * frames
    denom = frames - 1
    for k in range(frames):
        t = k / denom if denom else 0.5
        value = int(round(a[k] * (1.0 - t) + b[k] * t))
        mixed[k] = max(-32768, min(32767, value))
    if sys.byteorder != "little":
        mixed.byteswap()
    return mixed.tobytes()


def _assert_join_duration(
    expected_frames: int,
    actual_frames: int,
    sample_rate: int,
    output_path: pathlib.Path,
) -> None:
    expected_s = expected_frames / sample_rate
    actual_s = actual_frames / sample_rate
    if abs(actual_s - expected_s) > JOIN_DURATION_TOLERANCE_S:
        raise RuntimeError(
            f"crossfade_join: duration mismatch for {output_path}: "
            f"expected {expected_s:.3f}s (sum of inputs minus effective overlaps), "
            f"got {actual_s:.3f}s (diff {actual_s - expected_s:+.3f}s; "
            f"tolerance {JOIN_DURATION_TOLERANCE_S:.3f}s)"
        )


def crossfade_join(wav_paths: list[pathlib.Path], output_path: pathlib.Path, overlap_ms: int) -> None:
    """Join chunk WAVs in one pass with a linear PCM crossfade per seam.

    #365: pure-Python mono 16-bit PCM join (the shape all three recipes
    produce: OpenAI TTS pcm_s16le, CosyVoice/IndexTTS WAV saves). Each
    seam crossfades the tail of the accumulated stream with the head of
    the next clip for `overlap_ms` (0 = plain concat), clamped to the
    shorter of the accumulated stream and the next clip so a sub-second
    clip is never consumed. One pass, O(total frames), zero ffmpeg calls
    — replacing the pairwise ffmpeg acrossfade chain that silently
    truncated accumulated audio when a next input was sub-second (field:
    Snow-Shoe Thompson job 94bb0371, ~80% of audio lost with every
    ffmpeg call exiting 0). All inputs must share one sample rate and be
    mono 16-bit PCM; unsupported or mismatched inputs raise ValueError.

    After writing, the output duration is asserted against the sum of
    input durations minus the effective seam overlaps; a mismatch beyond
    JOIN_DURATION_TOLERANCE_S (50 ms) raises RuntimeError. Empty input
    raises ValueError; a single input is passed through and checked.
    """
    if not wav_paths:
        raise ValueError("no wavs to join")
    output_path.parent.mkdir(parents=True, exist_ok=True)

    infos = [_wav_info(pathlib.Path(p)) for p in wav_paths]
    sample_rate = infos[0][0]
    for path, info in zip(wav_paths, infos):
        if info[0] != sample_rate:
            raise ValueError(
                f"crossfade_join: sample-rate mismatch: {path} is {info[0]} Hz, "
                f"expected {sample_rate} Hz (all inputs must match)"
            )

    declared_overlap = max(0, int(overlap_ms)) * sample_rate // 1000
    frame_counts = [info[3] for info in infos]
    expected_frames = frame_counts[0]
    for frames in frame_counts[1:]:
        effective = min(declared_overlap, expected_frames, frames)
        expected_frames = expected_frames + frames - effective

    pending = b""
    with wave.open(str(output_path), "wb") as out:
        out.setnchannels(1)
        out.setsampwidth(2)
        out.setframerate(sample_rate)
        for idx, path in enumerate(wav_paths):
            frames = frame_counts[idx]
            with wave.open(str(path), "rb") as inp:
                data = inp.readframes(frames)
            if len(data) != frames * 2:
                raise ValueError(
                    f"crossfade_join: short read from {path}: expected {frames} frames, "
                    f"got {len(data)} bytes"
                )
            if idx == 0:
                keep = min(declared_overlap, frames)
                split = (frames - keep) * 2
                out.writeframes(data[:split])
                pending = data[split:]
                continue
            pending_frames = len(pending) // 2
            effective = min(pending_frames, frames)
            extra_bytes = (pending_frames - effective) * 2
            mixed = _mix_crossfade(pending[extra_bytes:], data[: effective * 2], effective)
            combined = pending[:extra_bytes] + mixed + data[effective * 2 :]
            combined_frames = len(combined) // 2
            keep = min(declared_overlap, combined_frames)
            split = (combined_frames - keep) * 2
            out.writeframes(combined[:split])
            pending = combined[split:]
        if pending:
            out.writeframes(pending)

    with wave.open(str(output_path), "rb") as check:
        actual_frames = check.getnframes()
        actual_rate = check.getframerate()
    if actual_rate != sample_rate:
        raise RuntimeError(
            f"crossfade_join: output sample rate {actual_rate} Hz != expected {sample_rate} Hz"
        )
    _assert_join_duration(expected_frames, actual_frames, sample_rate, output_path)


def concat_wavs(inputs: list[pathlib.Path], output: pathlib.Path) -> None:
    if not inputs:
        raise ValueError("No input files to concatenate")
    if len(inputs) == 1:
        shutil.copy2(inputs[0], output)
        return
    list_file = output.with_suffix(".txt")
    list_file.write_text("\n".join(f"file '{p}'" for p in inputs))
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-f", "concat", "-safe", "0", "-i", str(list_file), "-c", "copy", str(output),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    list_file.unlink(missing_ok=True)


def master_wav(
    input_path: pathlib.Path,
    output_path: pathlib.Path,
    target_lufs: float = -18.0,
    pack_rate: int = 44100,
    room_tone_af: str = "",
    audio_filter: str | None = None,
) -> None:
    """Loudnorm to the declared target, resample to the pack rate, and
    append the declared room tone (adelay/apad filter chain).

    A recipe's shared mastering declaration (common/mastering.py) builds the
    complete filter and passes it as `audio_filter`.
    """
    if audio_filter is not None:
        af = audio_filter
    else:
        af = f"loudnorm=I={target_lufs}:TP=-3:LRA=11,aresample={pack_rate},alimiter=limit=0.645:level=false"
    if room_tone_af:
        af += f",{room_tone_af}"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(input_path), "-af", af, "-ac", "1", str(output_path),
    ]
    try:
        subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"mastering ffmpeg failed ({exc.returncode}): {(exc.stderr or '').strip()[:600]}") from exc


def room_tone_af(head_ms: int, tail_ms: int) -> str:
    parts = []
    if head_ms:
        parts.append(f"adelay={head_ms}:all=1")
    if tail_ms:
        parts.append(f"apad=pad_dur={tail_ms / 1000.0:.3f}")
    return ",".join(parts)


def measure_loudness(wav_path: pathlib.Path) -> dict[str, float | None]:
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(wav_path),
           "-af", "loudnorm=print_format=summary", "-f", "null", "-"]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stderr
    lufs = peak = None
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("Input Integrated:"):
            lufs = float(line.split(":")[1].split()[0])
        elif line.startswith("Input True Peak:"):
            peak = float(line.split(":")[1].split()[0])
    return {"integrated_lufs": lufs, "true_peak_db": peak}


NOISE_FLOOR_PERCENTILE = 0.10


def measure_noise_floor(wav_path: pathlib.Path) -> float | None:
    """Low-percentile per-window RMS over non-silent content — the noise floor (dB).

    FFmpeg's astats reports -inf for digital-zero windows, which is exactly
    what room-tone head/tail padding (adelay/apad) produces. Taking min()
    across every window therefore always returned -inf and the ACX
    noise-floor gate could never fail (#367). Exclude digital-zero windows
    and report the 10th-percentile RMS of the rest: that picks room tone
    between speech rather than speech peaks, and needs more than 10% of the
    windows to be quiet to game the gate. An all-digital-silence file has no
    measurable floor and returns None (the gate fails closed; JSON reports
    null, never -Infinity).
    """
    import math

    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-i", str(wav_path),
           "-af", "astats=metadata=1:reset=1:length=0.1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
           "-f", "null", "-"]
    out = subprocess.run(cmd, check=True, capture_output=True, text=True).stdout
    values = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("lavfi.astats.Overall.RMS_level="):
            raw = line.split("=", 1)[1].strip()
            try:
                values.append(float(raw))
            except ValueError:
                continue
    audible = sorted(value for value in values if math.isfinite(value))
    if not audible:
        return None
    rank = max(0, math.ceil(NOISE_FLOOR_PERCENTILE * len(audible)) - 1)
    return audible[rank]


def acx_verdict(
    full_wav: pathlib.Path,
    max_peak_db: float = -3.0,
    max_noise_floor_db: float = -60.0,
) -> dict:
    """Measure the final audiobook against the documented ACX spec:
    -23..-18 LUFS, true peak <= -3 dB, noise floor <= -60 dB. Measured,
    never asserted. The peak/floor thresholds default to the ACX spec and
    are passed from the shared mastering declaration by each recipe. A file
    with no non-silent windows has no measurable floor (None) and fails the
    noise-floor check."""
    loud = measure_loudness(full_wav)
    floor = measure_noise_floor(full_wav)
    lufs, peak = loud.get("integrated_lufs"), loud.get("true_peak_db")
    ok_loudness = lufs is not None and -23.0 <= lufs <= -18.0
    ok_peak = peak is not None and peak <= max_peak_db
    ok_floor = floor is not None and floor <= max_noise_floor_db
    return {
        "measured": {"integrated_lufs": lufs, "true_peak_db": peak, "noise_floor_db": floor},
        "checks": {"loudness_-23_-18": ok_loudness, "true_peak_<=_-3": ok_peak, "noise_floor_<=_-60": ok_floor},
        "acx_compliant": bool(ok_loudness and ok_peak and ok_floor),
    }


def wav_to_mp3(input_path: pathlib.Path, output_path: pathlib.Path, bitrate: str, pack_rate: int) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(input_path),
        "-c:a", "libmp3lame", "-b:a", bitrate, "-ar", str(pack_rate), "-ac", "1", str(output_path),
    ]
    subprocess.run(cmd, check=True, capture_output=True, text=True)


def trim_to_duration(input_path: pathlib.Path, output_path: pathlib.Path, seconds: float) -> None:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(input_path), "-t", str(seconds), "-c", "copy", str(output_path)]
    subprocess.run(cmd, check=True, capture_output=True, text=True)
