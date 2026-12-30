"""Per-chunk RMS leveling and seam QA (#376).

Stateless TTS calls return chunks at different loudness and with different
leading/trailing pauses. Joining them directly (even after the pipeline's
ACX loudnorm) leaves audible level jumps and silence gaps at every seam:
the Snow-Shoe Thompson field job (5543ca05) measured 626 silence gaps and
242 seams with >=6 dB level jumps (Tony/tonyjbala-ui + Gemini acoustic
audit). This module is the shared pre-join processing + QC gate:

* **Leveling:** each chunk's *active-speech* RMS is measured (silence is
  excluded so a chunk with long pauses is not over-amplified), the chunk is
  gained toward the declared target with a boost/attenuation clamp and a
  peak ceiling so scaling never clips, and a near-silent or still-too-quiet
  chunk is flagged as a dropout instead of being boosted without bound.
* **Seam QA:** for each join, measure the level jump between the tail of
  chunk N and the head of chunk N+1 (post-leveling; pre-leveling jump is
  recorded too) and the silence gap (trailing silence of N + leading
  silence of N+1). A seam is flagged when the jump >= ``max_jump_db`` or
  the gap > ``max_silence_gap_ms``; dropout chunks are flagged separately.
* **Retry where safe:** the shared retry helper can re-synthesize a flagged
  level-jump/dropout chunk a bounded number of times and keep the better
  take, updating its raw checkpoint atomically. The stateless openai-tts
  recipe wires this; the GPU recipes are flag-only because re-synthesizing
  a chunk in a priming/chaining chain changes the reference for every later
  chunk (see their run.py). Silence-gap flags are always flag-only.
* **Gate mode:** ``flag`` (default) records flags in ``qc-report.json`` and
  lets the job complete; ``fail`` fails the job loudly after the report is
  written. Thresholds and leveling parameters come from
  ``recipe.yaml qc.chunk_leveling`` / ``qc.seam_gate`` and are validated
  here — invalid config raises ``ChunkQcConfigError`` rather than silently
  defaulting.

Measurement parameters (all declared in recipe.yaml, same defaults in every
recipe):

* frame window: ``window_ms`` (default 20 ms)
* silence threshold: ``silence_threshold_db`` dBFS frame RMS (default -40)
* seam level window: ``seam_window_ms`` of active speech (default 100 ms)
* leveling target: ``target_rms_db`` dBFS active RMS (default -20)
* gain clamp: ``max_boost_db`` +18 / ``max_attenuation_db`` -24
* peak ceiling: ``peak_ceiling_db`` -1 dBFS
* dropout margin: ``dropout_margin_db`` 12 dB below target after leveling

Leveling is applied to temporary leveled copies; raw chunk checkpoints are
not mutated (except by the opt-in retry helper replacing a take atomically),
so re-leveling on resume is deterministic and idempotent.
"""

from __future__ import annotations

import array
import math
import os
import pathlib
import sys
import wave
from dataclasses import dataclass, field
from typing import Any, Callable

FULL_SCALE = 32768.0

DEFAULT_TARGET_RMS_DB = -20.0
DEFAULT_MAX_BOOST_DB = 18.0
DEFAULT_MAX_ATTENUATION_DB = 24.0
DEFAULT_PEAK_CEILING_DB = -1.0
DEFAULT_SILENCE_THRESHOLD_DB = -40.0
DEFAULT_WINDOW_MS = 20.0
DEFAULT_DROPOUT_MARGIN_DB = 12.0
DEFAULT_SEAM_MODE = "flag"
DEFAULT_MAX_JUMP_DB = 6.0
DEFAULT_MAX_SILENCE_GAP_MS = 1000.0
DEFAULT_SEAM_WINDOW_MS = 100.0
DEFAULT_RETRY_ATTEMPTS = 1

VALID_SEAM_MODES = ("flag", "fail")


class ChunkQcConfigError(ValueError):
    """The recipe's declared ``qc.chunk_leveling`` / ``qc.seam_gate`` is invalid."""


@dataclass(frozen=True)
class LevelingSettings:
    target_rms_db: float = DEFAULT_TARGET_RMS_DB
    max_boost_db: float = DEFAULT_MAX_BOOST_DB
    max_attenuation_db: float = DEFAULT_MAX_ATTENUATION_DB
    peak_ceiling_db: float = DEFAULT_PEAK_CEILING_DB
    silence_threshold_db: float = DEFAULT_SILENCE_THRESHOLD_DB
    window_ms: float = DEFAULT_WINDOW_MS
    dropout_margin_db: float = DEFAULT_DROPOUT_MARGIN_DB

    def as_dict(self) -> dict[str, Any]:
        return {
            "target_rms_db": self.target_rms_db,
            "max_boost_db": self.max_boost_db,
            "max_attenuation_db": self.max_attenuation_db,
            "peak_ceiling_db": self.peak_ceiling_db,
            "silence_threshold_db": self.silence_threshold_db,
            "window_ms": self.window_ms,
            "dropout_margin_db": self.dropout_margin_db,
        }


@dataclass(frozen=True)
class SeamGateSettings:
    mode: str = DEFAULT_SEAM_MODE
    max_jump_db: float = DEFAULT_MAX_JUMP_DB
    max_silence_gap_ms: float = DEFAULT_MAX_SILENCE_GAP_MS
    seam_window_ms: float = DEFAULT_SEAM_WINDOW_MS
    retry_attempts: int = DEFAULT_RETRY_ATTEMPTS

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "max_jump_db": self.max_jump_db,
            "max_silence_gap_ms": self.max_silence_gap_ms,
            "seam_window_ms": self.seam_window_ms,
            "retry_attempts": self.retry_attempts,
        }


@dataclass(frozen=True)
class ChunkQcConfig:
    leveling: LevelingSettings = field(default_factory=LevelingSettings)
    seam_gate: SeamGateSettings = field(default_factory=SeamGateSettings)

    def as_dict(self) -> dict[str, Any]:
        return {
            "chunk_leveling": self.leveling.as_dict(),
            "seam_gate": self.seam_gate.as_dict(),
        }


# ---------------------------------------------------------------------------
# Config loading / validation
# ---------------------------------------------------------------------------


def _number(
    value: Any,
    field_name: str,
    *,
    minimum: float | None = None,
    maximum: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ChunkQcConfigError(f"{field_name} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise ChunkQcConfigError(f"{field_name} must be finite, got {value!r}")
    if strictly_positive and number <= 0:
        raise ChunkQcConfigError(f"{field_name} must be positive, got {value!r}")
    if minimum is not None and number < minimum:
        raise ChunkQcConfigError(
            f"{field_name} must be >= {minimum:g}, got {value!r}"
        )
    if maximum is not None and number > maximum:
        raise ChunkQcConfigError(
            f"{field_name} must be <= {maximum:g}, got {value!r}"
        )
    return number


def _reject_unknown(config: dict[str, Any], allowed: set[str], block: str) -> None:
    unknown = sorted(set(config) - allowed)
    if unknown:
        raise ChunkQcConfigError(
            f"{block} has unknown field(s): {', '.join(str(k) for k in unknown)}"
        )


def _parse_leveling(config: Any) -> LevelingSettings:
    if config is None:
        return LevelingSettings()
    if not isinstance(config, dict):
        raise ChunkQcConfigError(
            f"qc.chunk_leveling must be a mapping, got {type(config).__name__}"
        )
    _reject_unknown(
        config,
        {
            "target_rms_db", "max_boost_db", "max_attenuation_db",
            "peak_ceiling_db", "silence_threshold_db", "window_ms",
            "dropout_margin_db",
        },
        "qc.chunk_leveling",
    )
    defaults = LevelingSettings()
    target = _number(
        config.get("target_rms_db", defaults.target_rms_db),
        "qc.chunk_leveling.target_rms_db",
        minimum=-60.0,
        maximum=-0.1,
    )
    max_boost = _number(
        config.get("max_boost_db", defaults.max_boost_db),
        "qc.chunk_leveling.max_boost_db",
        minimum=0.0,
        maximum=60.0,
    )
    max_attenuation = _number(
        config.get("max_attenuation_db", defaults.max_attenuation_db),
        "qc.chunk_leveling.max_attenuation_db",
        minimum=0.0,
        maximum=60.0,
    )
    peak_ceiling = _number(
        config.get("peak_ceiling_db", defaults.peak_ceiling_db),
        "qc.chunk_leveling.peak_ceiling_db",
        minimum=-60.0,
        maximum=0.0,
    )
    silence_threshold = _number(
        config.get("silence_threshold_db", defaults.silence_threshold_db),
        "qc.chunk_leveling.silence_threshold_db",
        minimum=-120.0,
        maximum=-0.1,
    )
    window_ms = _number(
        config.get("window_ms", defaults.window_ms),
        "qc.chunk_leveling.window_ms",
        maximum=1000.0,
        strictly_positive=True,
    )
    dropout_margin = _number(
        config.get("dropout_margin_db", defaults.dropout_margin_db),
        "qc.chunk_leveling.dropout_margin_db",
        minimum=0.0,
        maximum=120.0,
    )
    if target <= silence_threshold:
        raise ChunkQcConfigError(
            "qc.chunk_leveling.target_rms_db "
            f"({target:g}) must be above silence_threshold_db ({silence_threshold:g})"
        )
    return LevelingSettings(
        target_rms_db=target,
        max_boost_db=max_boost,
        max_attenuation_db=max_attenuation,
        peak_ceiling_db=peak_ceiling,
        silence_threshold_db=silence_threshold,
        window_ms=window_ms,
        dropout_margin_db=dropout_margin,
    )


def _parse_seam_gate(config: Any) -> SeamGateSettings:
    if config is None:
        return SeamGateSettings()
    if not isinstance(config, dict):
        raise ChunkQcConfigError(
            f"qc.seam_gate must be a mapping, got {type(config).__name__}"
        )
    _reject_unknown(
        config,
        {"mode", "max_jump_db", "max_silence_gap_ms", "seam_window_ms", "retry_attempts"},
        "qc.seam_gate",
    )
    defaults = SeamGateSettings()
    raw_mode = config.get("mode", defaults.mode)
    if not isinstance(raw_mode, str):
        raise ChunkQcConfigError(
            f"qc.seam_gate.mode must be 'flag' or 'fail', got {raw_mode!r}"
        )
    mode = raw_mode.strip().lower()
    if mode not in VALID_SEAM_MODES:
        raise ChunkQcConfigError(
            f"qc.seam_gate.mode must be one of {VALID_SEAM_MODES}, got {raw_mode!r}"
        )
    max_jump = _number(
        config.get("max_jump_db", defaults.max_jump_db),
        "qc.seam_gate.max_jump_db",
        minimum=0.0,
        maximum=60.0,
    )
    max_gap = _number(
        config.get("max_silence_gap_ms", defaults.max_silence_gap_ms),
        "qc.seam_gate.max_silence_gap_ms",
        minimum=0.0,
        maximum=60000.0,
    )
    seam_window = _number(
        config.get("seam_window_ms", defaults.seam_window_ms),
        "qc.seam_gate.seam_window_ms",
        maximum=5000.0,
        strictly_positive=True,
    )
    raw_retries = config.get("retry_attempts", defaults.retry_attempts)
    if isinstance(raw_retries, bool) or not isinstance(raw_retries, int):
        raise ChunkQcConfigError(
            f"qc.seam_gate.retry_attempts must be an integer, got {raw_retries!r}"
        )
    if raw_retries < 0 or raw_retries > 5:
        raise ChunkQcConfigError(
            f"qc.seam_gate.retry_attempts must be between 0 and 5, got {raw_retries!r}"
        )
    return SeamGateSettings(
        mode=mode,
        max_jump_db=max_jump,
        max_silence_gap_ms=max_gap,
        seam_window_ms=seam_window,
        retry_attempts=raw_retries,
    )


def parse_chunk_qc_config(qc: Any) -> ChunkQcConfig:
    """Validate one ``qc`` mapping (chunk_leveling + seam_gate sections)."""
    if qc is None:
        return ChunkQcConfig()
    if not isinstance(qc, dict):
        raise ChunkQcConfigError(f"recipe qc section must be a mapping, got {type(qc).__name__}")
    return ChunkQcConfig(
        leveling=_parse_leveling(qc.get("chunk_leveling")),
        seam_gate=_parse_seam_gate(qc.get("seam_gate")),
    )


def load_chunk_qc_config(manifest: dict[str, Any] | None) -> ChunkQcConfig:
    """Read ``qc.chunk_leveling`` and ``qc.seam_gate`` from recipe.yaml.

    Absent blocks use the documented pipeline-standard defaults; a present
    but invalid block (unknown key, non-mapping, non-number, out-of-range,
    bad mode, bad retry count) raises ``ChunkQcConfigError`` loudly. Partial
    overrides are allowed and start from the defaults.
    """
    if manifest is None:
        return ChunkQcConfig()
    if not isinstance(manifest, dict):
        raise ChunkQcConfigError(
            f"recipe manifest must be a mapping, got {type(manifest).__name__}"
        )
    if "qc" not in manifest:
        return ChunkQcConfig()
    return parse_chunk_qc_config(manifest["qc"])


# ---------------------------------------------------------------------------
# WAV I/O and measurement (pure Python; mono 16-bit PCM like crossfade_join)
# ---------------------------------------------------------------------------


def _read_wav(path: pathlib.Path) -> tuple[int, array.array]:
    try:
        with wave.open(str(path), "rb") as wav:
            channels = wav.getnchannels()
            sample_width = wav.getsampwidth()
            sample_rate = wav.getframerate()
            frames = wav.getnframes()
            compression = wav.getcomptype()
            data = wav.readframes(frames)
    except (wave.Error, EOFError, OSError) as exc:
        raise ValueError(f"chunk_qc: cannot read WAV {path}: {exc}") from exc
    if compression != "NONE" or sample_width != 2 or channels != 1:
        raise ValueError(
            f"chunk_qc: unsupported WAV format for {path}: "
            f"{channels} channel(s), {sample_width * 8}-bit {compression}; "
            "expected mono 16-bit PCM"
        )
    if sample_rate <= 0:
        raise ValueError(f"chunk_qc: invalid sample rate {sample_rate} in {path}")
    if frames <= 0:
        raise ValueError(f"chunk_qc: empty WAV {path}")
    samples = array.array("h")
    samples.frombytes(data)
    if len(samples) != frames:
        raise ValueError(
            f"chunk_qc: short read from {path}: expected {frames} frames, got {len(samples)}"
        )
    if sys.byteorder != "little":
        samples.byteswap()
    return sample_rate, samples


def _write_wav(path: pathlib.Path, samples: array.array, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = array.array("h", samples)
    if sys.byteorder != "little":
        out.byteswap()
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(out.tobytes())


def _round_or_none(value: float | None, digits: int = 2) -> float | None:
    if value is None or not math.isfinite(value):
        return None
    return round(value, digits)


def _db_from_sq(sq_sum: float, sample_count: int) -> float | None:
    if sample_count <= 0:
        return None
    mean_sq = sq_sum / sample_count
    if mean_sq <= 0:
        return None
    return 10.0 * math.log10(mean_sq / (FULL_SCALE * FULL_SCALE))


def _analyze_samples(
    samples: array.array,
    sample_rate: int,
    *,
    silence_threshold_db: float,
    window_ms: float,
    seam_window_ms: float,
) -> dict[str, Any]:
    n = len(samples)
    win_n = max(1, int(round(sample_rate * window_ms / 1000.0)))
    frames: list[tuple[int, int, float, bool]] = []
    peak_abs = 0
    for start in range(0, n, win_n):
        end = min(n, start + win_n)
        sq = 0
        for idx in range(start, end):
            value = samples[idx]
            sq += value * value
            magnitude = abs(value)
            if magnitude > peak_abs:
                peak_abs = magnitude
        length = end - start
        mean_sq = sq / length
        rms_db = (
            10.0 * math.log10(mean_sq / (FULL_SCALE * FULL_SCALE))
            if mean_sq > 0 else -math.inf
        )
        active = sq > 0 and rms_db >= silence_threshold_db
        frames.append((start, length, sq, active))

    active_sq = 0.0
    active_count = 0
    for _, length, sq, active in frames:
        if active:
            active_sq += sq
            active_count += length
    active_rms_db = _db_from_sq(active_sq, active_count)

    leading_ms = 0.0
    for _, length, _, active in frames:
        if active:
            break
        leading_ms += length * 1000.0 / sample_rate
    trailing_ms = 0.0
    for _, length, _, active in reversed(frames):
        if active:
            break
        trailing_ms += length * 1000.0 / sample_rate

    def _edge_level(reverse: bool) -> float | None:
        budget_ms = seam_window_ms
        sq_total = 0.0
        count = 0
        iterable = reversed(frames) if reverse else frames
        for _, length, sq, active in iterable:
            if not active:
                continue
            sq_total += sq
            count += length
            budget_ms -= length * 1000.0 / sample_rate
            if budget_ms <= 0:
                break
        return _db_from_sq(sq_total, count)

    return {
        "duration_ms": round(n * 1000.0 / sample_rate, 1),
        "active_rms_db": active_rms_db,
        "peak_db": (
            20.0 * math.log10(peak_abs / FULL_SCALE)
            if peak_abs > 0 else None
        ),
        "leading_silence_ms": round(leading_ms, 1),
        "trailing_silence_ms": round(trailing_ms, 1),
        "head_level_db": _edge_level(False),
        "tail_level_db": _edge_level(True),
    }


def _measure_wav(path: pathlib.Path, config: ChunkQcConfig) -> dict[str, Any]:
    sample_rate, samples = _read_wav(path)
    return _analyze_samples(
        samples,
        sample_rate,
        silence_threshold_db=config.leveling.silence_threshold_db,
        window_ms=config.leveling.window_ms,
        seam_window_ms=config.seam_gate.seam_window_ms,
    )


# ---------------------------------------------------------------------------
# Leveling
# ---------------------------------------------------------------------------


def _level_samples(
    samples: array.array,
    sample_rate: int,
    config: ChunkQcConfig,
) -> tuple[array.array, dict[str, Any]]:
    settings = config.leveling
    before = _analyze_samples(
        samples,
        sample_rate,
        silence_threshold_db=settings.silence_threshold_db,
        window_ms=settings.window_ms,
        seam_window_ms=config.seam_gate.seam_window_ms,
    )
    pre_active = before["active_rms_db"]
    peak_before = before["peak_db"]
    gain_db = 0.0
    dropout = False
    dropout_reason: str | None = None
    post_active: float | None = None

    if pre_active is None:
        dropout = True
        dropout_reason = "near_silent"
    else:
        desired = settings.target_rms_db - pre_active
        gain_db = max(-settings.max_attenuation_db, min(settings.max_boost_db, desired))
        if peak_before is not None:
            peak_after = peak_before + gain_db
            if peak_after > settings.peak_ceiling_db:
                gain_db -= peak_after - settings.peak_ceiling_db
        post_active = pre_active + gain_db
        if settings.target_rms_db - post_active >= settings.dropout_margin_db:
            dropout = True
            dropout_reason = "below_target_margin"

    linear = 10.0 ** (gain_db / 20.0)
    if gain_db == 0.0:
        leveled = array.array("h", samples)
    else:
        leveled = array.array("h", [0]) * len(samples)
        for i, sample in enumerate(samples):
            value = int(round(sample * linear))
            if value > 32767:
                value = 32767
            elif value < -32768:
                value = -32768
            leveled[i] = value

    peak_after_db = (
        round(peak_before + gain_db, 2)
        if peak_before is not None and math.isfinite(peak_before) else None
    )
    return leveled, {
        "pre_active_rms_db": _round_or_none(pre_active),
        "post_active_rms_db": _round_or_none(post_active),
        "gain_db": round(gain_db, 2),
        "peak_before_db": _round_or_none(peak_before),
        "peak_after_db": peak_after_db,
        "dropout": dropout,
        "dropout_reason": dropout_reason,
    }


def level_chunk_wav(
    src: pathlib.Path, dst: pathlib.Path, config: ChunkQcConfig
) -> dict[str, Any]:
    """Level one chunk WAV into ``dst``; the source file is never modified."""
    sample_rate, samples = _read_wav(pathlib.Path(src))
    leveled, stats = _level_samples(samples, sample_rate, config)
    _write_wav(pathlib.Path(dst), leveled, sample_rate)
    return stats


def level_chunks_to_dir(
    raw_paths: list[pathlib.Path],
    out_dir: pathlib.Path,
    config: ChunkQcConfig,
) -> tuple[list[pathlib.Path], list[dict[str, Any]]]:
    """Level every chunk into temporary WAV copies under ``out_dir``."""
    out_dir = pathlib.Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    leveled_paths: list[pathlib.Path] = []
    stats_list: list[dict[str, Any]] = []
    for index, raw in enumerate(raw_paths):
        dst = out_dir / f"chunk-{index:04d}.wav"
        stats = level_chunk_wav(pathlib.Path(raw), dst, config)
        stats_list.append({
            "chunk_index": index,
            "source": str(raw),
            **stats,
        })
        leveled_paths.append(dst)
    return leveled_paths, stats_list


# ---------------------------------------------------------------------------
# Seam evaluation and chapter / book reports
# ---------------------------------------------------------------------------


def _compute_seams(
    post_metrics: list[dict[str, Any]],
    pre_metrics: list[dict[str, Any]] | None,
    config: ChunkQcConfig,
) -> list[dict[str, Any]]:
    settings = config.seam_gate
    seams: list[dict[str, Any]] = []
    for index in range(max(0, len(post_metrics) - 1)):
        left = post_metrics[index]
        right = post_metrics[index + 1]
        reasons: list[str] = []
        jump_db: float | None = None
        if left["tail_level_db"] is None or right["head_level_db"] is None:
            reasons.append("silent_chunk")
        else:
            jump_db = abs(left["tail_level_db"] - right["head_level_db"])
            if jump_db >= settings.max_jump_db:
                reasons.append("level_jump")
        gap_ms = left["trailing_silence_ms"] + right["leading_silence_ms"]
        if gap_ms > settings.max_silence_gap_ms:
            reasons.append("silence_gap")
        pre_jump: float | None = None
        if (
            pre_metrics is not None
            and index < len(pre_metrics) - 1
        ):
            pre_left = pre_metrics[index]
            pre_right = pre_metrics[index + 1]
            if (
                pre_left["tail_level_db"] is not None
                and pre_right["head_level_db"] is not None
            ):
                pre_jump = abs(pre_left["tail_level_db"] - pre_right["head_level_db"])
        seams.append({
            "seam_index": index,
            "left_chunk": index,
            "right_chunk": index + 1,
            "jump_db": _round_or_none(jump_db),
            "pre_leveling_jump_db": _round_or_none(pre_jump),
            "silence_gap_ms": round(gap_ms, 1),
            "reasons": reasons,
            "flagged": bool(reasons),
        })
    return seams


def _dropout_chunk_entries(leveling_stats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    entries: list[dict[str, Any]] = []
    for stat in leveling_stats:
        if stat.get("dropout"):
            entries.append({
                "chunk_index": stat["chunk_index"],
                "post_active_rms_db": stat.get("post_active_rms_db"),
                "gain_db": stat.get("gain_db"),
                "reason": stat.get("dropout_reason"),
            })
    return entries


def _gain_range(leveling_stats: list[dict[str, Any]]) -> tuple[float | None, float | None]:
    gains = [stat["gain_db"] for stat in leveling_stats if stat.get("gain_db") is not None]
    if not gains:
        return None, None
    return round(min(gains), 2), round(max(gains), 2)


def build_chapter_qc(
    chapter_num: int,
    join_paths: list[pathlib.Path],
    raw_paths: list[pathlib.Path] | None,
    leveling_stats: list[dict[str, Any]],
    config: ChunkQcConfig,
) -> dict[str, Any]:
    """Measure one chapter's leveled joins and build its quarter-report block."""
    post_metrics = [_measure_wav(pathlib.Path(p), config) for p in join_paths]
    pre_metrics = (
        [_measure_wav(pathlib.Path(p), config) for p in raw_paths]
        if raw_paths is not None else None
    )
    seams = _compute_seams(post_metrics, pre_metrics, config)
    flagged_seams = [
        {"chapter": chapter_num, **seam} for seam in seams if seam["flagged"]
    ]
    dropout_chunks = _dropout_chunk_entries(leveling_stats)
    jumps = [seam["jump_db"] for seam in seams if seam["jump_db"] is not None]
    pre_jumps = [
        seam["pre_leveling_jump_db"]
        for seam in seams
        if seam["pre_leveling_jump_db"] is not None
    ]
    gaps = [seam["silence_gap_ms"] for seam in seams]
    gain_min, gain_max = _gain_range(leveling_stats)
    return {
        "chapter": chapter_num,
        "chunk_count": len(join_paths),
        "chunks_leveled": len(leveling_stats),
        "seam_count": len(seams),
        "worst_jump_db": max(jumps) if jumps else None,
        "worst_pre_leveling_jump_db": max(pre_jumps) if pre_jumps else None,
        "flagged_seams": flagged_seams,
        "silence_gap_count": sum(1 for s in seams if "silence_gap" in s["reasons"]),
        "worst_silence_gap_ms": max(gaps) if gaps else None,
        "dropout_chunks": dropout_chunks,
        "leveling": {
            "target_rms_db": config.leveling.target_rms_db,
            "chunks_leveled": len(leveling_stats),
            "gain_min_db": gain_min,
            "gain_max_db": gain_max,
        },
        "passed": not flagged_seams and not dropout_chunks,
    }


def build_chunk_qc_report(
    chapter_reports: list[dict[str, Any]],
    config: ChunkQcConfig,
) -> dict[str, dict[str, Any]]:
    """Aggregate per-chapter reports into whole-book qc-report blocks."""
    flagged_seams: list[dict[str, Any]] = []
    dropout_chunks: list[dict[str, Any]] = []
    seam_count = 0
    silence_gap_count = 0
    chunks_leveled = 0
    chunk_gain_min: float | None = None
    chunk_gain_max: float | None = None
    worst_jump: float | None = None
    worst_pre_jump: float | None = None
    worst_gap: float | None = None
    retries_attempted = 0
    retries_succeeded = 0
    retry_errors: list[str] = []
    chapter_seam_entries: list[dict[str, Any]] = []
    chapter_leveling_entries: list[dict[str, Any]] = []

    for report in chapter_reports:
        seam_count += int(report.get("seam_count", 0))
        silence_gap_count += int(report.get("silence_gap_count", 0))
        chunks_leveled += int(report.get("chunks_leveled", 0))
        retries_attempted += int(report.get("retries_attempted", 0))
        retries_succeeded += int(report.get("retries_succeeded", 0))
        retry_errors.extend(report.get("retry_errors", []) or [])
        for seam in report.get("flagged_seams", []):
            flagged_seams.append(seam)
        for chunk in report.get("dropout_chunks", []):
            dropout_chunks.append({"chapter": report.get("chapter"), **chunk})
        leveling = report.get("leveling") or {}
        gmin = leveling.get("gain_min_db")
        gmax = leveling.get("gain_max_db")
        if gmin is not None:
            chunk_gain_min = gmin if chunk_gain_min is None else min(chunk_gain_min, gmin)
        if gmax is not None:
            chunk_gain_max = gmax if chunk_gain_max is None else max(chunk_gain_max, gmax)
        wj = report.get("worst_jump_db")
        if wj is not None:
            worst_jump = wj if worst_jump is None else max(worst_jump, wj)
        wpj = report.get("worst_pre_leveling_jump_db")
        if wpj is not None:
            worst_pre_jump = wpj if worst_pre_jump is None else max(worst_pre_jump, wpj)
        wg = report.get("worst_silence_gap_ms")
        if wg is not None:
            worst_gap = wg if worst_gap is None else max(worst_gap, wg)
        chapter_seam_entries.append({
            "chapter": report.get("chapter"),
            "chunk_count": report.get("chunk_count"),
            "seam_count": report.get("seam_count"),
            "worst_jump_db": report.get("worst_jump_db"),
            "worst_pre_leveling_jump_db": report.get("worst_pre_leveling_jump_db"),
            "flagged_seams": report.get("flagged_seams", []),
            "silence_gap_count": report.get("silence_gap_count"),
            "worst_silence_gap_ms": report.get("worst_silence_gap_ms"),
            "dropout_chunks": report.get("dropout_chunks", []),
            "passed": report.get("passed"),
        })
        chapter_leveling_entries.append({
            "chapter": report.get("chapter"),
            "chunks_leveled": report.get("chunks_leveled"),
            "gain_min_db": gmin,
            "gain_max_db": gmax,
            "dropout_chunks": report.get("dropout_chunks", []),
        })

    clean = not flagged_seams and not dropout_chunks
    thresholds = {
        "max_jump_db": config.seam_gate.max_jump_db,
        "max_silence_gap_ms": config.seam_gate.max_silence_gap_ms,
        "seam_window_ms": config.seam_gate.seam_window_ms,
        "silence_threshold_db": config.leveling.silence_threshold_db,
        "window_ms": config.leveling.window_ms,
    }
    seam_gate = {
        "mode": config.seam_gate.mode,
        "passed": clean,
        "thresholds": thresholds,
        "seam_count": seam_count,
        "worst_jump_db": worst_jump,
        "worst_pre_leveling_jump_db": worst_pre_jump,
        "flagged_seam_count": len(flagged_seams),
        "flagged_seams": flagged_seams,
        "silence_gap_count": silence_gap_count,
        "worst_silence_gap_ms": worst_gap,
        "dropout_chunks": dropout_chunks,
        "dropout_count": len(dropout_chunks),
        "retries_attempted": retries_attempted,
        "retries_succeeded": retries_succeeded,
        "chapters": chapter_seam_entries,
    }
    if retry_errors:
        seam_gate["retry_errors"] = retry_errors
    chunk_leveling = {
        "target_rms_db": config.leveling.target_rms_db,
        "chunks_leveled": chunks_leveled,
        "gain_min_db": chunk_gain_min,
        "gain_max_db": chunk_gain_max,
        "max_boost_db": config.leveling.max_boost_db,
        "max_attenuation_db": config.leveling.max_attenuation_db,
        "peak_ceiling_db": config.leveling.peak_ceiling_db,
        "silence_threshold_db": config.leveling.silence_threshold_db,
        "window_ms": config.leveling.window_ms,
        "dropout_margin_db": config.leveling.dropout_margin_db,
        "dropout_chunks": dropout_chunks,
        "chapters": chapter_leveling_entries,
    }
    return {"chunk_leveling": chunk_leveling, "seam_gate": seam_gate}


def seam_gate_should_fail(seam_gate_block: dict[str, Any]) -> bool:
    """True only when mode is ``fail`` and seams/dropouts were flagged."""
    return (
        seam_gate_block.get("mode") == "fail"
        and not seam_gate_block.get("passed", True)
    )


def seam_gate_failure_message(seam_gate_block: dict[str, Any]) -> str | None:
    """Return a loud failure message when seams/dropouts are flagged, else None."""
    flagged = seam_gate_block.get("flagged_seams") or []
    dropouts = seam_gate_block.get("dropout_chunks") or []
    if not flagged and not dropouts:
        return None
    first = ""
    if flagged:
        sample = flagged[0]
        first = (
            f"; first flag: chapter {sample.get('chapter')} seam {sample.get('seam_index')} "
            f"(jump {sample.get('jump_db')} dB, gap {sample.get('silence_gap_ms')} ms, "
            f"reasons {','.join(sample.get('reasons') or [])})"
        )
    return (
        f"seam gate (mode={seam_gate_block.get('mode')}): "
        f"seams={seam_gate_block.get('seam_count')} "
        f"flagged_seams={len(flagged)} "
        f"worst_jump_db={seam_gate_block.get('worst_jump_db')} "
        f"silence_gaps={seam_gate_block.get('silence_gap_count')} "
        f"worst_gap_ms={seam_gate_block.get('worst_silence_gap_ms')} "
        f"dropout_chunks={len(dropouts)} "
        f"retries={seam_gate_block.get('retries_attempted', 0)}/"
        f"{seam_gate_block.get('retries_succeeded', 0)}"
        f"{first}"
    )


# ---------------------------------------------------------------------------
# Bounded retry helper (wired by openai-tts; flag-only in GPU recipes)
# ---------------------------------------------------------------------------


def _evaluate_for_retry(
    raw_paths: list[pathlib.Path],
    eval_dir: pathlib.Path,
    config: ChunkQcConfig,
) -> dict[str, Any]:
    leveled_paths, leveling_stats = level_chunks_to_dir(raw_paths, eval_dir, config)
    post_metrics = [_measure_wav(path, config) for path in leveled_paths]
    pre_metrics = [_measure_wav(path, config) for path in raw_paths]
    seams = _compute_seams(post_metrics, pre_metrics, config)
    dropout_indices = {
        stat["chunk_index"] for stat in leveling_stats if stat.get("dropout")
    }
    return {
        "leveled_paths": leveled_paths,
        "leveling_stats": leveling_stats,
        "post_metrics": post_metrics,
        "seams": seams,
        "dropout_indices": dropout_indices,
    }


def _chunk_score(state: dict[str, Any], chunk_index: int) -> tuple[int, float]:
    dropout = 1 if chunk_index in state["dropout_indices"] else 0
    jumps: list[float] = []
    for seam in state["seams"]:
        if seam["left_chunk"] == chunk_index or seam["right_chunk"] == chunk_index:
            if seam["jump_db"] is not None:
                jumps.append(float(seam["jump_db"]))
            elif "silent_chunk" in seam["reasons"]:
                jumps.append(float("inf"))
    return dropout, max(jumps) if jumps else 0.0


def _retry_candidates(state: dict[str, Any], config: ChunkQcConfig) -> set[int]:
    target = config.leveling.target_rms_db
    candidates: set[int] = set(state["dropout_indices"])
    post_by_index = {
        stat["chunk_index"]: stat.get("post_active_rms_db")
        for stat in state["leveling_stats"]
    }
    for seam in state["seams"]:
        if "level_jump" not in seam["reasons"]:
            continue
        left = seam["left_chunk"]
        right = seam["right_chunk"]
        left_level = post_by_index.get(left)
        right_level = post_by_index.get(right)
        left_dev = abs(left_level - target) if left_level is not None else float("inf")
        right_dev = abs(right_level - target) if right_level is not None else float("inf")
        candidates.add(left if left_dev > right_dev else right)
    return candidates


def retry_flagged_chunks(
    raw_paths: list[pathlib.Path],
    chapter_num: int,
    config: ChunkQcConfig,
    synthesize_take: Callable[[int, pathlib.Path], None],
    work_dir: pathlib.Path,
) -> dict[str, Any]:
    """Re-synthesize flagged level-jump/dropout chunks, bounded and safe.

    For each flagged chunk (dropout, or the worse-deviating side of a
    level-jump seam; silence-gap flags are not retried) calls
    ``synthesize_take(chunk_index, dest_path)`` up to
    ``qc.seam_gate.retry_attempts`` times. A candidate is kept only when it
    is strictly better (not a dropout, then smaller max adjacent seam jump)
    and replaces ``raw_paths[chunk_index]`` atomically via ``os.replace`` so
    the per-chunk checkpoint stays valid for resume. Retry synthesis errors
    are recorded and never fail the job — the original take is retained.
    """
    stats: dict[str, Any] = {"attempted": 0, "succeeded": 0, "errors": []}
    max_attempts = config.seam_gate.retry_attempts
    if max_attempts <= 0 or not raw_paths:
        return stats
    work_dir = pathlib.Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    raw_paths = [pathlib.Path(p) for p in raw_paths]
    current = _evaluate_for_retry(raw_paths, work_dir / "initial", config)
    candidates = sorted(_retry_candidates(current, config))
    for chunk_index in candidates:
        current_score = _chunk_score(current, chunk_index)
        for attempt in range(max_attempts):
            stats["attempted"] += 1
            target = raw_paths[chunk_index]
            candidate = target.parent / f".{target.name}.retry-{attempt}.wav"
            candidate.unlink(missing_ok=True)
            try:
                synthesize_take(chunk_index, candidate)
                if not candidate.is_file() or candidate.stat().st_size == 0:
                    raise RuntimeError("retry synthesizer produced no audio")
                temp_raws = list(raw_paths)
                temp_raws[chunk_index] = candidate
                candidate_state = _evaluate_for_retry(
                    temp_raws,
                    work_dir / f"retry-{chunk_index}-{attempt}",
                    config,
                )
                candidate_score = _chunk_score(candidate_state, chunk_index)
                if candidate_score < current_score:
                    os.replace(candidate, target)
                    stats["succeeded"] += 1
                    current = _evaluate_for_retry(
                        raw_paths,
                        work_dir / f"accepted-{chunk_index}-{attempt}",
                        config,
                    )
                    current_score = _chunk_score(current, chunk_index)
                else:
                    candidate.unlink(missing_ok=True)
            except Exception as exc:  # noqa: BLE001 - retry never fails the job
                stats["errors"].append(f"chapter {chapter_num} chunk {chunk_index}: {exc}")
                candidate.unlink(missing_ok=True)
                break
    return stats


def prepare_chapter_chunks(
    raw_paths: list[pathlib.Path],
    work_dir: pathlib.Path,
    chapter_num: int,
    config: ChunkQcConfig,
    *,
    synthesize_take: Callable[[int, pathlib.Path], None] | None = None,
    join_transform: Callable[[list[pathlib.Path]], list[pathlib.Path]] | None = None,
) -> tuple[list[pathlib.Path], dict[str, Any], dict[str, Any]]:
    """Level a chapter's chunks, run optional retry, and evaluate seam QA.

    Returns ``(join_paths, chapter_report, retry_stats)``. ``join_paths``
    are the leveled WAVs to pass to ``crossfade_join`` (after
    ``join_transform`` when supplied, e.g. IndexTTS seam-pause padding).
    Raw chunk files are not mutated except when ``synthesize_take`` is
    supplied and a bounded retry replaces a take atomically.
    """
    if not raw_paths:
        raise ValueError("prepare_chapter_chunks: no chunk WAVs to level")
    work_dir = pathlib.Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    retry_stats: dict[str, Any] = {"attempted": 0, "succeeded": 0, "errors": []}
    if synthesize_take is not None and config.seam_gate.retry_attempts > 0:
        retry_stats = retry_flagged_chunks(
            raw_paths, chapter_num, config, synthesize_take, work_dir / "retries"
        )
    leveled_paths, leveling_stats = level_chunks_to_dir(
        raw_paths, work_dir / "leveled", config
    )
    join_paths = join_transform(leveled_paths) if join_transform is not None else leveled_paths
    chapter_report = build_chapter_qc(
        chapter_num, join_paths, raw_paths, leveling_stats, config
    )
    chapter_report["retries_attempted"] = retry_stats["attempted"]
    chapter_report["retries_succeeded"] = retry_stats["succeeded"]
    if retry_stats.get("errors"):
        chapter_report["retry_errors"] = retry_stats["errors"]
    return join_paths, chapter_report, retry_stats
