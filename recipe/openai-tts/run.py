"""OpenAI-compatible TTS API recipe.

Runs inside the recipe Docker container — CPU-only, no GPU, no torch:
  /input  <- book package (script.json, cover.jpg, metadata.json, ...)
  /output <- audiobook package (m4b/, mp3/, metadata.json, qc-report.json)

Stages:
  1. LLM annotation (optional, LLM_BASE_URL + LLM_MODEL set): the SYSTEM
     layer builds the prompt from the engine's DECLARED capabilities. This
     engine declares no annotation contract (no inline tags, no instruct
     channel), so this pass runs clean-text only.
  2. TTS via the OpenAI-compatible API (recipe/openai-tts/tts_api.py): one
     speech call per packed chunk, chunks serial within a chapter (#373).
     Consecutive segments with identical style/direction pack up to the
     configured chunk_size (a strict cap on rendered endpoint input); chapters,
     styles, directions, and credits are hard boundaries. Chunk size and
     retry/backoff are configured from recipe.yaml/env (#363). Each completed
     packed chunk is written atomically to a per-chunk checkpoint in
     CHECKPOINT_DIR keyed by its rendered text, constituent segment IDs,
     style/direction, and audio-determining config (#362); a resumed run never
     re-calls a completed chunk and invalidates stale packing plans. The
     response bytes are converted to a mono WAV at the declared sample rate
     (24000) with ffmpeg before the pipeline's standard mastering.
  3. Mastering (ffmpeg loudnorm to -18 LUFS + room tone). On chapter
     completion the per-chunk checkpoints roll up into the mastered
     chapter-NNN.wav checkpoint and are cleaned up, unless
     tts.retain_chunk_wavs / TTS_API_RETAIN_CHUNK_WAVS is enabled (#374), in
     which case the raw chunk WAVs are retained under /output/retained-chunks/.
  4. Packaging (M4B with stik=2 + nero chapters, per-chapter MP3s, credits,
     retail sample).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from typing import Any

import yaml

from common.annotation import AnnotationContract
from common.annotate_exec import (
    annotate_chapter,
    load_llm_settings,
    merge_annotation_stats,
    probe_llm,
    write_annotated_script,
)
from common.audio import (
    acx_verdict,
    concat_wavs,
    crossfade_join,
    get_audio_duration,
    master_wav,
    trim_to_duration,
    wav_to_mp3,
)
from common.mastering import load_mastering_config
from common.pkg import build_m4b_from_wav, chapter_filename, output_layout
from common.qc import (
    WpmBandError,
    chapter_word_count,
    evaluate_duration_gate,
    load_wpm_band,
)
from common.chunk_qc import (
    ChunkQcConfigError,
    build_chunk_qc_report,
    load_chunk_qc_config,
    prepare_chapter_chunks,
    seam_gate_failure_message,
    seam_gate_should_fail,
)
from common.text import chunk_text, filter_narrated_chapters
from common.lexicon import (
    LexiconError,
    apply_pronunciation,
    lexicon_summary,
    load_pronunciation_component,
)

from tts_api import SpeechClient, TTSSettings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("recipe.openai-tts")

RECIPE_DIR = pathlib.Path(__file__).resolve().parent
INPUT_DIR = pathlib.Path(os.environ.get("INPUT_DIR", "/input"))
OUTPUT_DIR = pathlib.Path(os.environ.get("OUTPUT_DIR", "/output"))
CHECKPOINT_DIR = pathlib.Path(os.environ.get("CHECKPOINT_DIR") or (OUTPUT_DIR / "checkpoint"))


def recipe_manifest() -> dict[str, Any]:
    try:
        return yaml.safe_load((RECIPE_DIR / "recipe.yaml").read_text()) or {}
    except Exception:
        return {}


MANIFEST = recipe_manifest()
ENGINE_MANIFEST = MANIFEST.get("engine") or {}
CAPABILITIES_PATH = RECIPE_DIR / ENGINE_MANIFEST.get("capabilities", "engine/capabilities.yaml")
ANNOTATION_PROMPT_PATH = RECIPE_DIR / ENGINE_MANIFEST.get("annotation_prompt", "engine/annotation-prompt.j2")
MARKUP_EXAMPLES_PATH = RECIPE_DIR / ENGINE_MANIFEST.get("markup_examples", "engine/markup-examples.md")

T = MANIFEST.get("tts") or {}
P = MANIFEST.get("packaging") or {}
MASTERING = load_mastering_config("openai-tts")

TTS_SAMPLE_RATE = int(T.get("sample_rate", 24000) or 24000)
PACK_SAMPLE_RATE = MASTERING.resample_rate
MP3_BITRATE = str(T.get("bitrate", "192k"))
AAC_BITRATE = "96k"
DEFAULT_CHUNK_SIZE = 1200
DEFAULT_MIN_CHUNK_CHARS = 35
DEFAULT_HARD_MAX_CHARS = 4096
RETAIL_SAMPLE_SECONDS = 60
_CHAPTER_CHECKPOINT_RE = re.compile(r"^chapter-(\d+)\.wav$")
RETAINED_CHUNKS_DIRNAME = "retained-chunks"
RETAINED_MANIFEST_FILENAME = "manifest.json"
_RETAINED_CHUNK_RE = re.compile(r"^chapter-(\d{3})-chunk-(\d{4})-[0-9a-f]{16}\.wav$")
# #373: packed chunks have their own checkpoint identity (constituent segment
# IDs + style + direction + rendered endpoint text). Bumping from v1 makes
# pre-packing checkpoints for multi-segment chapters invalid rather than
# silently reused under a different packed-text identity.
TTS_PACKING_VERSION = 2


@dataclass(frozen=True)
class PlannedChunk:
    """One TTS call's rendered input plus its constituent script segments."""

    text: str
    segment_ids: tuple[str, ...]
    style: str = ""
    direction: str | None = None


def _positive_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return parsed if parsed >= 1 else default


def declared_chunk_size(recipe_tts: dict | None = None) -> int:
    tts = recipe_tts if isinstance(recipe_tts, dict) else T
    return _positive_int(tts.get("chunk_size"), DEFAULT_CHUNK_SIZE)


def configured_chunk_size(
    environ: dict | None = None, recipe_tts: dict | None = None
) -> int:
    """Chunk size precedence: endpoint env override > recipe.yaml > default 1200."""
    env = environ if environ is not None else os.environ
    raw = env.get("TTS_API_CHUNK_SIZE")
    if raw is not None and str(raw).strip() != "":
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError):
            value = 0
        if value >= 1:
            return value
    return declared_chunk_size(recipe_tts)


def configured_min_chunk_chars(recipe_tts: dict | None = None) -> int:
    tts = recipe_tts if isinstance(recipe_tts, dict) else T
    try:
        value = int(tts.get("min_chunk_chars", DEFAULT_MIN_CHUNK_CHARS))
    except (TypeError, ValueError):
        value = DEFAULT_MIN_CHUNK_CHARS
    return max(0, value)


def configured_hard_max_chars(recipe_tts: dict | None = None) -> int:
    tts = recipe_tts if isinstance(recipe_tts, dict) else T
    return _positive_int(tts.get("hard_max_chars"), DEFAULT_HARD_MAX_CHARS)


def _parse_bool(value: Any) -> bool | None:
    if isinstance(value, bool):
        return value
    if value is None:
        return None
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return None


def declared_retain_chunk_wavs(recipe_tts: dict | None = None) -> bool:
    tts = recipe_tts if isinstance(recipe_tts, dict) else T
    parsed = _parse_bool(tts.get("retain_chunk_wavs"))
    return bool(parsed) if parsed is not None else False


def configured_retain_chunk_wavs(
    environ: dict | None = None, recipe_tts: dict | None = None
) -> bool:
    """Retention precedence: env override > recipe.yaml > default off (#374)."""
    env = environ if environ is not None else os.environ
    raw = env.get("TTS_API_RETAIN_CHUNK_WAVS")
    if raw is not None and str(raw).strip() != "":
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return declared_retain_chunk_wavs(recipe_tts)


MAX_CHARS_PER_TTS = declared_chunk_size()


def declared_overlap_ms() -> int:
    try:
        return max(0, int(T.get("overlap_ms", 200)))
    except (TypeError, ValueError):
        return 200


def declared_target_lufs() -> float:
    return MASTERING.target_rms_db


def declared_room_tone_head_ms() -> int:
    return MASTERING.room_tone_head_ms


def declared_room_tone_tail_ms() -> int:
    return MASTERING.room_tone_tail_ms


def style_description(style: str) -> str:
    for entry in MANIFEST.get("styles", []):
        if entry.get("name") == style:
            return str(entry.get("description", ""))
    return ""


# ---------------------------------------------------------------------------
# Synthesis
# ---------------------------------------------------------------------------


def convert_to_wav(data: bytes, fmt: str, out_wav: pathlib.Path, sample_rate: int) -> None:
    """Convert raw API response bytes to a mono WAV at the declared sample rate."""
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_wav.with_suffix(".tmp." + (fmt if fmt != "wav" else "wav"))
    tmp.write_bytes(data)
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
             "-i", str(tmp), "-ar", str(sample_rate), "-ac", "1", "-c:a", "pcm_s16le", str(out_wav)],
            check=True, capture_output=True, text=True,
        )
    finally:
        tmp.unlink(missing_ok=True)


def synthesize_chunk(client: SpeechClient, text: str, out_wav: pathlib.Path) -> None:
    """One speech call for one chunk, written atomically (write-then-rename).

    The final out_wav path only appears after the response was converted to a
    complete WAV, so a crash mid-write leaves only a hidden temp file that can
    never be mistaken for a completed chunk checkpoint.
    """
    out_wav = pathlib.Path(out_wav)
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_wav.with_name(f".{out_wav.name}.{os.getpid()}.tmp.wav")
    try:
        data = client.speech(text)
        fmt = client.settings.response_format
        convert_to_wav(data, fmt, tmp, TTS_SAMPLE_RATE)
        if not tmp.is_file() or tmp.stat().st_size == 0:
            raise RuntimeError("TTS conversion produced no audio")
        os.replace(tmp, out_wav)
    finally:
        tmp.unlink(missing_ok=True)


def make_silence_wav_stub(out_wav: pathlib.Path, seconds: float) -> None:
    from common.audio import make_silence_wav

    make_silence_wav(out_wav, seconds, TTS_SAMPLE_RATE)


def chunk_cache_key(
    text: str,
    settings: TTSSettings,
    sample_rate: int = TTS_SAMPLE_RATE,
    *,
    segment_ids: tuple[str, ...] | list[str] = (),
    style: str = "",
    direction: str | None = None,
) -> str:
    """Hash the inputs that determine a chunk's audio and packing identity (#362, #373).

    A change to the packed endpoint text (script text, chunking, applied
    pronunciation), the constituent segment mapping, packing style/direction,
    or recipe/endpoint audio config (model, voice, base URL, response format,
    output sample rate) yields a different key, so stale audio is never
    silently reused.
    """
    payload = {
        "version": TTS_PACKING_VERSION,
        "text": text,
        "segment_ids": [str(segment_id) for segment_id in segment_ids],
        "style": str(style or ""),
        "direction": direction if direction else None,
        "model": settings.model,
        "voice": settings.voice,
        "base_url": settings.base_url,
        "response_format": settings.response_format,
        "sample_rate": int(sample_rate),
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:16]


def chunk_checkpoint_path(
    checkpoint_dir: pathlib.Path,
    chapter_num: int,
    chunk_index: int,
    text: str,
    settings: TTSSettings,
    sample_rate: int = TTS_SAMPLE_RATE,
    *,
    segment_ids: tuple[str, ...] | list[str] = (),
    style: str = "",
    direction: str | None = None,
) -> pathlib.Path:
    """Flat chapter-prefixed name so the worker's chapter-*.wav checkpoint
    persistence/restore handles per-chunk checkpoints without changes."""
    key = chunk_cache_key(
        text, settings, sample_rate,
        segment_ids=segment_ids, style=style, direction=direction,
    )
    return pathlib.Path(checkpoint_dir) / (
        f"chapter-{chapter_num:03d}-chunk-{chunk_index:04d}-{key}.wav"
    )


def chunk_checkpoint_is_complete(path: pathlib.Path) -> bool:
    try:
        return path.is_file() and path.stat().st_size > 0
    except OSError:
        return False


def retained_chunks_dir(output_dir: pathlib.Path) -> pathlib.Path:
    return pathlib.Path(output_dir) / RETAINED_CHUNKS_DIRNAME


def cleanup_chapter_chunk_checkpoints(
    checkpoint_dir: pathlib.Path,
    chapter_num: int,
    retain_to: pathlib.Path | None = None,
) -> int:
    """Remove a chapter's per-chunk checkpoints, or retain them first (#374).

    With retain_to set, each raw chunk WAV is copied to the deterministic
    retained location before the checkpoint copy is removed. The retained
    copy is never auto-deleted; the operator prunes it explicitly.
    """
    paths = sorted(pathlib.Path(checkpoint_dir).glob(f"chapter-{chapter_num:03d}-chunk-*.wav"))
    if retain_to is not None:
        retain_to = pathlib.Path(retain_to)
        retain_to.mkdir(parents=True, exist_ok=True)
    removed = 0
    for path in paths:
        try:
            if retain_to is not None:
                shutil.copy2(path, retain_to / path.name)
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
    return removed


def cleanup_stale_chapter_chunks(
    checkpoint_dir: pathlib.Path,
    chapter_num: int,
    expected_names: set[str],
) -> int:
    removed = 0
    for path in pathlib.Path(checkpoint_dir).glob(f"chapter-{chapter_num:03d}-chunk-*.wav"):
        if path.name in expected_names:
            continue
        log.warning(
            "Chapter %d: invalidating stale chunk checkpoint %s "
            "(script, chunking, recipe/voice/endpoint, or format changed)",
            chapter_num, path.name,
        )
        try:
            path.unlink()
            removed += 1
        except FileNotFoundError:
            pass
    return removed


def load_chapter_checkpoints(
    checkpoint_dir: pathlib.Path, narrated_chapter_nums: set[int]
) -> dict[int, pathlib.Path]:
    """Load mastered chapter-NNN.wav checkpoints; ignore per-chunk files."""
    existing: dict[int, pathlib.Path] = {}
    for path in pathlib.Path(checkpoint_dir).glob("chapter-*.wav"):
        match = _CHAPTER_CHECKPOINT_RE.fullmatch(path.name)
        if not match:
            continue
        ch_num = int(match.group(1))
        if ch_num not in narrated_chapter_nums:
            log.info("Ignoring checkpoint %s (chapter %d not in narrated script)", path.name, ch_num)
            continue
        existing[ch_num] = path
    return existing


def _effective_chunk_limit(chunk_size: int, hard_max_chars: int) -> int:
    """Strict endpoint input cap: the smaller of chunk_size and hard_max_chars."""
    limit = max(1, int(chunk_size))
    try:
        hard_max = int(hard_max_chars)
    except (TypeError, ValueError):
        hard_max = limit
    if hard_max >= 1:
        limit = min(limit, hard_max)
    return limit


def chapter_default_style(chapter: dict[str, Any], default_style: str = "") -> str:
    for key in ("style", "performance_style"):
        value = chapter.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return str(default_style or "").strip()


def segment_style(segment: dict[str, Any], default_style: str = "") -> str:
    for key in ("style", "performance_style"):
        value = segment.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return str(default_style or "").strip()


def segment_direction(
    segment: dict[str, Any],
    seg_id: str,
    annotation_cues: dict[str, dict[str, Any]] | None = None,
) -> str | None:
    explicit = segment.get("direction")
    if explicit is not None and str(explicit).strip():
        return str(explicit).strip()
    entry = (annotation_cues or {}).get(seg_id) or {}
    cues = entry.get("cues") or {}
    direction = str(cues.get("direction") or "").strip()
    return direction or None


def _combine_chunks(parts: list[PlannedChunk]) -> PlannedChunk:
    segment_ids: list[str] = []
    for part in parts:
        for seg_id in part.segment_ids:
            if seg_id not in segment_ids:
                segment_ids.append(seg_id)
    return PlannedChunk(
        text=" ".join(part.text for part in parts),
        segment_ids=tuple(segment_ids),
        style=parts[0].style,
        direction=parts[0].direction,
    )


def _merge_short_groups(
    chunks: list[PlannedChunk],
    *,
    max_chars: int,
    min_chunk_chars: int,
    hard_max_chars: int,
) -> list[PlannedChunk]:
    """Boundary-aware short-fragment merge (#363) under the strict chunk cap.

    Never merges across style/direction groups and never exceeds the effective
    chunk limit (the smaller of chunk_size and hard_max_chars).
    """
    max_chars = max(1, int(max_chars))
    min_chunk_chars = max(0, int(min_chunk_chars))
    if min_chunk_chars <= 0 or len(chunks) <= 1:
        return chunks
    hard_max_chars = max(max_chars, int(hard_max_chars))
    merge_ceiling = min(hard_max_chars, max_chars + min_chunk_chars)

    groups: list[list[PlannedChunk]] = []
    for chunk in chunks:
        key = (chunk.style, chunk.direction)
        if groups and (groups[-1][0].style, groups[-1][0].direction) == key:
            groups[-1].append(chunk)
        else:
            groups.append([chunk])

    result: list[PlannedChunk] = []
    for group in groups:
        if len(group) <= 1:
            result.extend(group)
            continue
        merged: list[PlannedChunk] = []
        for chunk in group:
            if (
                merged
                and len(chunk.text) < min_chunk_chars
                and len(merged[-1].text) + 1 + len(chunk.text) <= merge_ceiling
            ):
                merged[-1] = _combine_chunks([merged[-1], chunk])
            else:
                merged.append(chunk)
        combined: list[PlannedChunk] = []
        for index, chunk in enumerate(merged):
            if (
                len(chunk.text) < min_chunk_chars
                and index + 1 < len(merged)
                and len(chunk.text) + 1 + len(merged[index + 1].text) <= merge_ceiling
            ):
                merged[index + 1] = _combine_chunks([chunk, merged[index + 1]])
            else:
                combined.append(chunk)
        if (
            len(combined) > 1
            and len(combined[-1].text) < min_chunk_chars
            and len(combined[-2].text) + 1 + len(combined[-1].text) <= hard_max_chars
        ):
            combined[-2] = _combine_chunks([combined[-2], combined[-1]])
            combined.pop()
        result.extend(combined)
    return result


def plan_chapter_chunks(
    chapter: dict[str, Any],
    pronunciation: dict[str, Any],
    chunk_size: int,
    *,
    style: str = "",
    annotation_cues: dict[str, dict[str, Any]] | None = None,
    min_chunk_chars: int = DEFAULT_MIN_CHUNK_CHARS,
    hard_max_chars: int = DEFAULT_HARD_MAX_CHARS,
) -> list[PlannedChunk]:
    """Pack consecutive same-style/direction segments into TTS calls (#373).

    chunk_size is a strict cap measured on the rendered endpoint input
    (post-pronunciation text, including the single spaces inserted between
    packed segments), bounded further by hard_max_chars. Chapters are planned
    independently, so packing never crosses chapter boundaries. Segments with
    a different style or direction always start a new chunk. A single segment
    longer than the cap splits within itself at sentence/word boundaries just
    as before. Lexicon rendering happens per constituent segment before
    packing, preserving each segment's own spans and never editing clean text.
    """
    limit = _effective_chunk_limit(chunk_size, hard_max_chars)
    default_style = chapter_default_style(chapter, style)
    chunks: list[PlannedChunk] = []
    current: PlannedChunk | None = None

    for i, seg in enumerate(chapter.get("segments", [])):
        seg_id = str(seg.get("id", f"seg-{i:03d}"))
        raw_text = str(seg.get("text", ""))
        if not raw_text.strip():
            continue
        rendered = apply_pronunciation(raw_text, pronunciation, seg_id).strip()
        if not rendered:
            continue
        seg_style = segment_style(seg, default_style)
        seg_direction = segment_direction(seg, seg_id, annotation_cues)

        if len(rendered) > limit:
            if current is not None:
                chunks.append(current)
                current = None
            for subchunk in chunk_text(
                rendered,
                limit,
                min_chunk_chars=0,
                hard_max_chars=limit,
                avoid_abbreviation_splits=True,
            ):
                chunks.append(
                    PlannedChunk(subchunk, (seg_id,), seg_style, seg_direction)
                )
            continue

        if current is not None and (
            current.style != seg_style or current.direction != seg_direction
        ):
            chunks.append(current)
            current = None

        if current is None:
            current = PlannedChunk(rendered, (seg_id,), seg_style, seg_direction)
            continue

        candidate_text = f"{current.text} {rendered}"
        if len(candidate_text) <= limit:
            current = PlannedChunk(
                candidate_text,
                current.segment_ids + (seg_id,),
                current.style,
                current.direction,
            )
        else:
            chunks.append(current)
            current = PlannedChunk(rendered, (seg_id,), seg_style, seg_direction)

    if current is not None:
        chunks.append(current)

    return _merge_short_groups(
        chunks,
        max_chars=limit,
        min_chunk_chars=min_chunk_chars,
        hard_max_chars=limit,
    )


def plan_chapter_packing(
    chapter: dict[str, Any],
    chapter_num: int,
    pronunciation: dict[str, Any],
    settings: TTSSettings,
    chunk_size: int,
    checkpoint_dir: pathlib.Path,
    *,
    min_chunk_chars: int = DEFAULT_MIN_CHUNK_CHARS,
    hard_max_chars: int = DEFAULT_HARD_MAX_CHARS,
    style: str = "",
    annotation_cues: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[PlannedChunk], list[pathlib.Path]]:
    """Plan packed chunks and their checkpoint paths; invalidate stale chunks."""
    planned = plan_chapter_chunks(
        chapter,
        pronunciation,
        chunk_size,
        style=style,
        annotation_cues=annotation_cues,
        min_chunk_chars=min_chunk_chars,
        hard_max_chars=hard_max_chars,
    )
    wav_list: list[pathlib.Path] = []
    expected_names: set[str] = set()
    for chunk_index, planned_chunk in enumerate(planned):
        cp_path = chunk_checkpoint_path(
            checkpoint_dir,
            chapter_num,
            chunk_index,
            planned_chunk.text,
            settings,
            segment_ids=planned_chunk.segment_ids,
            style=planned_chunk.style,
            direction=planned_chunk.direction,
        )
        wav_list.append(cp_path)
        expected_names.add(cp_path.name)
    cleanup_stale_chapter_chunks(checkpoint_dir, chapter_num, expected_names)
    return planned, wav_list


def plan_chapter_chain(
    chapter: dict[str, Any],
    chapter_num: int,
    start_index: int,
    pronunciation: dict[str, Any],
    settings: TTSSettings,
    chunk_size: int,
    checkpoint_dir: pathlib.Path,
    *,
    min_chunk_chars: int = DEFAULT_MIN_CHUNK_CHARS,
    hard_max_chars: int = DEFAULT_HARD_MAX_CHARS,
    style: str = "",
    annotation_cues: dict[str, dict[str, Any]] | None = None,
) -> tuple[list[tuple[int, str, str]], list[pathlib.Path], int]:
    """Build the chunk chain for one chapter and invalidate stale chunks."""
    planned, wav_list = plan_chapter_packing(
        chapter, chapter_num, pronunciation, settings, chunk_size, checkpoint_dir,
        min_chunk_chars=min_chunk_chars, hard_max_chars=hard_max_chars,
        style=style, annotation_cues=annotation_cues,
    )
    chain: list[tuple[int, str, str]] = []
    next_idx = start_index
    for planned_chunk, cp_path in zip(planned, wav_list):
        chain.append((next_idx, planned_chunk.text, str(cp_path)))
        next_idx += 1
    return chain, wav_list, next_idx


def synthesize_chapter(client: SpeechClient, chain: list[tuple]) -> None:
    """Synthesize one chapter's chunks serially, skipping completed checkpoints.

    Raises on failure — the author's words are never silently dropped.
    """
    for idx, text, out_path in chain:
        path = pathlib.Path(out_path)
        if chunk_checkpoint_is_complete(path):
            log.info("TTS chunk %d already checkpointed (%s); skipping call", idx, path.name)
            continue
        try:
            synthesize_chunk(client, text, path)
        except Exception as exc:  # noqa: BLE001 - re-raised with chunk context
            raise RuntimeError(
                f"TTS chunk {idx} failed (endpoint {client.settings.speech_url()}): {exc}"
            ) from exc


def rollup_chapter_checkpoint(
    checkpoint_dir: pathlib.Path,
    chapter_num: int,
    mastered_wav: pathlib.Path,
    retain_dir: pathlib.Path | None = None,
) -> pathlib.Path:
    """Atomically install the mastered chapter checkpoint, then clean its chunks."""
    cp_path = pathlib.Path(checkpoint_dir) / f"chapter-{chapter_num:03d}.wav"
    tmp_path = cp_path.with_name(f".{cp_path.name}.{os.getpid()}.tmp.wav")
    try:
        shutil.copy2(mastered_wav, tmp_path)
        os.replace(tmp_path, cp_path)
    finally:
        tmp_path.unlink(missing_ok=True)
    removed = cleanup_chapter_chunk_checkpoints(
        checkpoint_dir, chapter_num, retain_to=retain_dir
    )
    if removed:
        if retain_dir is not None:
            log.info(
                "Chapter %d: rolled up and retained %d per-chunk checkpoint(s) in %s",
                chapter_num, removed, retain_dir,
            )
        else:
            log.info(
                "Chapter %d: rolled up and removed %d per-chunk checkpoint(s)",
                chapter_num, removed,
            )
    return cp_path


def write_retained_chunks_manifest(
    output_dir: pathlib.Path,
    chapter_info: list[dict[str, Any]],
) -> dict[str, Any]:
    """Write retained-chunks/manifest.json and return the QC disk-usage summary.

    The manifest records chapter association, chunk order, per-file bytes, and
    the join/mastering parameters so an operator can re-master retained chunk
    WAVs with zero TTS calls (#374).
    """
    retained_dir = retained_chunks_dir(output_dir)
    retained_dir.mkdir(parents=True, exist_ok=True)
    by_chapter: dict[int, list[tuple[int, str, int]]] = {}
    for path in sorted(retained_dir.iterdir()):
        if not path.is_file():
            continue
        match = _RETAINED_CHUNK_RE.fullmatch(path.name)
        if not match:
            continue
        chapter_num = int(match.group(1))
        chunk_index = int(match.group(2))
        by_chapter.setdefault(chapter_num, []).append(
            (chunk_index, path.name, path.stat().st_size)
        )
    total_count = sum(len(chunks) for chunks in by_chapter.values())
    total_bytes = sum(size for chunks in by_chapter.values() for _, _, size in chunks)
    chapters: list[dict[str, Any]] = []
    for ch in chapter_info:
        ch_num = int(ch["chapter"])
        chunks = sorted(by_chapter.get(ch_num, []), key=lambda item: (item[0], item[1]))
        if not chunks:
            continue
        chapters.append({
            "chapter": ch_num,
            "title": ch.get("title", f"Chapter {ch_num}"),
            "word_count": ch.get("word_count"),
            "chunks": [
                {
                    "index": chunk_index,
                    "file": f"{RETAINED_CHUNKS_DIRNAME}/{name}",
                    "bytes": size,
                }
                for chunk_index, name, size in chunks
            ],
        })
    manifest = {
        "version": 1,
        "recipe": "openai-tts",
        "location": RETAINED_CHUNKS_DIRNAME,
        "naming": "chapter-NNN-chunk-IIII-<hash>.wav",
        "join": {
            "method": "crossfade_join",
            "overlap_ms": declared_overlap_ms(),
            "sample_rate": TTS_SAMPLE_RATE,
            "pack_sample_rate": PACK_SAMPLE_RATE,
        },
        "mastering": {
            "target_lufs": declared_target_lufs(),
            "room_tone_head_ms": declared_room_tone_head_ms(),
            "room_tone_tail_ms": declared_room_tone_tail_ms(),
        },
        "chapters": chapters,
        "totals": {"count": total_count, "bytes": total_bytes},
    }
    (retained_dir / RETAINED_MANIFEST_FILENAME).write_text(
        json.dumps(manifest, indent=2)
    )
    return {
        "enabled": True,
        "location": RETAINED_CHUNKS_DIRNAME,
        "manifest": f"{RETAINED_CHUNKS_DIRNAME}/{RETAINED_MANIFEST_FILENAME}",
        "count": total_count,
        "bytes": total_bytes,
    }


def prune_retained_chunks(output_dir: pathlib.Path) -> dict[str, Any]:
    """Explicitly delete retained chunk WAVs (#374) and nothing else.

    Only files matching the documented retained-chunk naming under
    OUTPUT_DIR/retained-chunks/ are removed, together with its manifest. Other
    job artifacts (m4b, mp3, metadata, qc-report) and any unrecognized file
    are left untouched.
    """
    retained_dir = retained_chunks_dir(output_dir)
    result: dict[str, Any] = {
        "location": str(retained_dir),
        "removed": 0,
        "bytes": 0,
    }
    if not retained_dir.is_dir():
        return result
    for path in sorted(retained_dir.iterdir()):
        if not path.is_file() or not _RETAINED_CHUNK_RE.fullmatch(path.name):
            continue
        size = path.stat().st_size
        try:
            path.unlink()
        except FileNotFoundError:
            continue
        result["removed"] += 1
        result["bytes"] += size
    manifest = retained_dir / RETAINED_MANIFEST_FILENAME
    if manifest.is_file():
        manifest.unlink()
        result["manifest_removed"] = True
    else:
        result["manifest_removed"] = False
    try:
        retained_dir.rmdir()
    except OSError:
        pass
    return result


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def load_script(input_dir: pathlib.Path) -> dict[str, Any]:
    script_path = input_dir / "script.json"
    if not script_path.exists():
        raise FileNotFoundError(f"Missing {script_path}")
    with open(script_path) as f:
        script = json.load(f)
    if not script.get("chapters"):
        raise ValueError("script.json has no chapters")
    narrated, skipped = filter_narrated_chapters(script["chapters"])
    if skipped:
        log.info("Skipping %d non-narrated frontmatter chapter(s)", len(skipped))
    if not narrated:
        raise ValueError("script.json has no narratable chapters")
    script["chapters"] = narrated
    return script


def compose_opening_text(title: str, author: str) -> str:
    return f"{title} by {author}, an audiobook."


def candidate_chapters(script: dict[str, Any]) -> list[dict[str, Any]]:
    return [ch for ch in script["chapters"] if ch.get("segments")]


def main() -> int:
    start_time = time.time()
    log.info("Recipe starting: input=%s output=%s", INPUT_DIR, OUTPUT_DIR)

    if not INPUT_DIR.exists():
        log.error("Input directory %s does not exist", INPUT_DIR)
        return 1

    try:
        wpm_band = load_wpm_band(MANIFEST)
    except WpmBandError as exc:
        log.error("Invalid QC WPM band configuration: %s", exc)
        return 1
    try:
        chunk_qc_config = load_chunk_qc_config(MANIFEST)
    except ChunkQcConfigError as exc:
        log.error("Invalid chunk leveling/seam QC configuration: %s", exc)
        return 1
    log.info(
        "Chunk QC: leveling target=%s dB clamp=+%s/-%s peak=%s dB; "
        "seam gate mode=%s jump>=%s dB gap>%s ms retry_attempts=%d",
        chunk_qc_config.leveling.target_rms_db,
        chunk_qc_config.leveling.max_boost_db,
        chunk_qc_config.leveling.max_attenuation_db,
        chunk_qc_config.leveling.peak_ceiling_db,
        chunk_qc_config.seam_gate.mode,
        chunk_qc_config.seam_gate.max_jump_db,
        chunk_qc_config.seam_gate.max_silence_gap_ms,
        chunk_qc_config.seam_gate.retry_attempts,
    )

    settings = TTSSettings.from_env(recipe_tts=T)
    missing = settings.missing()
    if missing:
        log.error("Missing required TTS API config: %s", ", ".join(missing))
        return 1
    chunk_size = configured_chunk_size()
    min_chunk_chars = configured_min_chunk_chars()
    hard_max_chars = configured_hard_max_chars()
    retain_chunk_wavs = configured_retain_chunk_wavs()
    retain_dir = retained_chunks_dir(OUTPUT_DIR) if retain_chunk_wavs else None
    log.info(
        "TTS config: chunk_size=%d min_chunk_chars=%d hard_max_chars=%d "
        "max_retries=%d retry_backoff=%.1fs..%.1fs retain_chunk_wavs=%s",
        chunk_size, min_chunk_chars, hard_max_chars,
        settings.max_retries, settings.retry_base_seconds, settings.retry_max_seconds,
        retain_chunk_wavs,
    )

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "m4b").mkdir(parents=True, exist_ok=True)
    (OUTPUT_DIR / "mp3").mkdir(parents=True, exist_ok=True)
    CHECKPOINT_DIR.mkdir(parents=True, exist_ok=True)

    script = load_script(INPUT_DIR)
    metadata = json.loads((INPUT_DIR / "metadata.json").read_text()) if (INPUT_DIR / "metadata.json").exists() else {}
    title = metadata.get("title") or script.get("title", "Untitled")
    author = metadata.get("author") or script.get("author", "Unknown")
    style = os.environ.get("PERFORMANCE_STYLE", "neutral")
    recipe_version = os.environ.get("RECIPE_VERSION", "unknown")
    cover_path = INPUT_DIR / "cover.jpg"
    if not cover_path.exists():
        cover_env = os.environ.get("COVER_ART", "")
        if cover_env and pathlib.Path(cover_env).exists():
            cover_path = pathlib.Path(cover_env)

    log.info("Book: %s by %s (%d chapters), style=%s", title, author, len(script["chapters"]), style)

    contract = AnnotationContract.from_capabilities(CAPABILITIES_PATH)
    if not contract.configured:
        log.info("No annotation contract declared — clean text, no directions")

    # #352: operator per-book pronunciation lexicon -> annotated script's
    # pronunciation component (metadata only; this plain-text engine declares
    # alias respelling as its uptake path; clean script/EPUB untouched).
    try:
        pronunciation = load_pronunciation_component(INPUT_DIR, script, CAPABILITIES_PATH)
    except LexiconError as exc:
        log.error("Pronunciation lexicon rejected: %s", exc)
        return 1
    if pronunciation.get("entries"):
        log.info(
            "Pronunciation lexicon: %d entries, uptake=%s, applied=%s",
            len(pronunciation["entries"]), pronunciation["uptake"].get("engine"),
            pronunciation.get("applied"),
        )

    llm_settings = load_llm_settings()
    llm_endpoint = probe_llm(llm_settings) if llm_settings else None
    if llm_settings and llm_endpoint:
        if llm_endpoint["reachable"]:
            log.info("LLM endpoint reachable from inside the container: %s", llm_settings["base_url"])
        else:
            log.error("LLM endpoint UNREACHABLE (%s) — annotation pass skipped (#118)", llm_endpoint["error"])

    annotation_stats: dict[str, int] = {}
    annotation_cues: dict[str, dict[str, Any]] = {}
    if llm_settings and contract.configured and (llm_endpoint or {}).get("reachable"):
        chapters_to_annotate = candidate_chapters(script)
        for ch in chapters_to_annotate:
            cues_map, stats = annotate_chapter(
                ch, contract, llm_settings, style, style_description(style),
                ANNOTATION_PROMPT_PATH, MARKUP_EXAMPLES_PATH)
            annotation_cues.update(cues_map)
            merge_annotation_stats(annotation_stats, stats)
        log.info("Annotation pass complete: %s", annotation_stats)
    client = SpeechClient(settings)

    temp_dir = tempfile.mkdtemp(prefix="recipe-")

    narrated_chapter_nums = {
        ch["chapter"] if ch.get("chapter") is not None else idx
        for idx, ch in enumerate(candidate_chapters(script), start=1)
    }
    chapter_info: list[dict[str, Any]] = []
    existing_checkpoints = load_chapter_checkpoints(CHECKPOINT_DIR, narrated_chapter_nums)
    if existing_checkpoints:
        log.info("Loaded %d chapter checkpoints from %s", len(existing_checkpoints), CHECKPOINT_DIR)

    chapter_wav_lists: dict[int, list[pathlib.Path]] = {}
    next_idx = 0

    chapter_temp: dict[int, pathlib.Path] = {}
    chains: dict[int, list[tuple]] = {}
    annotated_chunk_records: list[dict[str, Any]] = []

    for chapter in script["chapters"]:
        ch_num = chapter.get("chapter", len(chapter_info) + 1)
        ch_title = chapter.get("title", f"Chapter {ch_num}")
        segments = chapter.get("segments", [])
        if not segments:
            continue
        word_count = chapter_word_count(chapter)
        if ch_num in existing_checkpoints:
            cp_wav = existing_checkpoints[ch_num]
            cleanup_chapter_chunk_checkpoints(
                CHECKPOINT_DIR, ch_num, retain_to=retain_dir
            )
            chapter_info.append({
                "chapter": ch_num, "title": ch_title, "word_count": word_count,
                "temp_dir": None, "wav": cp_wav, "mastered": cp_wav,
            })
            log.info("Chapter %d loaded from checkpoint", ch_num)
            continue

        ch_temp_dir = pathlib.Path(temp_dir) / f"ch{ch_num:03d}"
        ch_temp_dir.mkdir(parents=True, exist_ok=True)
        chapter_temp[ch_num] = ch_temp_dir
        chapter_info.append({
            "chapter": ch_num, "title": ch_title, "word_count": word_count,
            "temp_dir": ch_temp_dir,
        })
        planned, wav_list = plan_chapter_packing(
            chapter, ch_num, pronunciation, settings,
            chunk_size, CHECKPOINT_DIR,
            min_chunk_chars=min_chunk_chars, hard_max_chars=hard_max_chars,
            style=style, annotation_cues=annotation_cues,
        )
        chain: list[tuple] = []
        for chunk_index, (planned_chunk, cp_path) in enumerate(zip(planned, wav_list)):
            chain.append((next_idx, planned_chunk.text, str(cp_path)))
            annotated_chunk_records.append({
                "chapter": ch_num,
                "index": chunk_index,
                "segment_ids": list(planned_chunk.segment_ids),
                "style": planned_chunk.style,
                "direction": planned_chunk.direction,
                "checkpoint": cp_path.name,
            })
            next_idx += 1
        log.info(
            "Chapter %d: %d segments -> %d packed TTS call(s)",
            ch_num, len(segments), len(planned),
        )
        chapter_wav_lists[ch_num] = wav_list
        if chain:
            chains[ch_num] = chain

    write_annotated_script(
        OUTPUT_DIR / "annotated-script.json",
        contract.engine,
        annotation_cues,
        pronunciation,
        chunks=annotated_chunk_records,
    )

    # Credits synthesize through the same path — standalone single-chunk chains.
    credits_dir = pathlib.Path(temp_dir) / "credits"
    credits_dir.mkdir(parents=True, exist_ok=True)
    opening_text = compose_opening_text(title, author)
    closing_text = f"Thank you for listening to {title}."
    opening_wav = credits_dir / "opening.wav"
    closing_wav = credits_dir / "closing.wav"

    synthesis_seconds = 0.0
    mastered_dir = pathlib.Path(temp_dir) / "mastered"
    mastered_dir.mkdir(parents=True, exist_ok=True)
    rt_af = MASTERING.room_tone_af()
    mastering_af = MASTERING.filter()
    chunk_qc_chapters: list[dict[str, Any]] = []

    # Synthesize, join, master, and roll up one chapter at a time: chapter 1
    # becomes a mastered chapter checkpoint with its per-chunk state removed
    # before chapter 2 starts, so a later failure never strands completed work.
    for ch in chapter_info:
        if "mastered" in ch:
            continue
        ch_num = ch["chapter"]
        chain = chains.get(ch_num, [])
        if chain:
            synthesis_start = time.time()
            try:
                synthesize_chapter(client, chain)
            except RuntimeError as exc:
                # The author's words must not be silently dropped (principle 2):
                # fail the chapter loudly, never degrade to silence.
                log.error("Chapter %d: %s", ch_num, exc)
                raise
            synthesis_seconds += time.time() - synthesis_start
        wav_list = chapter_wav_lists.get(ch_num, [])
        if not wav_list:
            continue
        ch_wav = ch["temp_dir"] / f"chapter-{ch_num:03d}.wav"
        # #376: level chunks before joining; stateless API calls are safe to
        # re-synthesize for a flagged level-jump/dropout chunk (bounded by
        # qc.seam_gate.retry_attempts), atomically updating the chunk
        # checkpoint when a better take is kept.
        def synthesize_take(index: int, dest: pathlib.Path, _chain=chain) -> None:
            try:
                synthesize_chunk(client, _chain[index][1], dest)
            except Exception as exc:  # noqa: BLE001 - surfaced by retry helper
                raise RuntimeError(
                    f"TTS retry chunk {_chain[index][0]} failed "
                    f"(endpoint {client.settings.speech_url()}): {exc}"
                ) from exc

        wav_list, chapter_qc, _ = prepare_chapter_chunks(
            wav_list,
            ch["temp_dir"] / "chunk-qc",
            ch_num,
            chunk_qc_config,
            synthesize_take=synthesize_take if chain else None,
        )
        chunk_qc_chapters.append(chapter_qc)
        crossfade_join(wav_list, ch_wav, declared_overlap_ms())
        ch["wav"] = ch_wav
        log.info("Chapter %d complete", ch_num)

        # Stage 3: Mastering
        mastered = mastered_dir / f"chapter-{ch_num:03d}.wav"
        master_wav(ch_wav, mastered, audio_filter=mastering_af, room_tone_af=rt_af)
        rollup_chapter_checkpoint(
            CHECKPOINT_DIR, ch_num, mastered, retain_dir=retain_dir
        )
        ch["mastered"] = mastered
        log.info("Chapter %d mastered and checkpointed", ch_num)

    if not any("mastered" in ch for ch in chapter_info):
        log.error("No chapters were generated")
        return 1

    mastered_opening = mastered_dir / "opening.wav"
    mastered_closing = mastered_dir / "closing.wav"
    credits_start = time.time()
    for name, text, wav in (("Opening", opening_text, opening_wav), ("Closing", closing_text, closing_wav)):
        try:
            synthesize_chunk(client, text, wav)
        except Exception as exc:  # noqa: BLE001 - credits degrade to silence
            log.warning("%s credits TTS failed (%s), using silence", name, exc)
            make_silence_wav_stub(wav, 2.0)
    synthesis_seconds += time.time() - credits_start
    master_wav(opening_wav, mastered_opening, audio_filter=mastering_af, room_tone_af=rt_af)
    master_wav(closing_wav, mastered_closing, audio_filter=mastering_af, room_tone_af=rt_af)

    mastered_chapters = [ch["mastered"] for ch in chapter_info]

    # Stage 4: Packaging
    log.info("Packaging...")
    layout = output_layout(OUTPUT_DIR)
    narrator = str(((P.get("metadata") or {}).get("narrator")) or "OpenAI TTS (API)")

    for ch in chapter_info:
        wav_to_mp3(ch["mastered"], layout["mp3_dir"] / chapter_filename(ch["chapter"]), MP3_BITRATE, PACK_SAMPLE_RATE)
    wav_to_mp3(mastered_opening, layout["opening_credits"], MP3_BITRATE, PACK_SAMPLE_RATE)
    wav_to_mp3(mastered_closing, layout["closing_credits"], MP3_BITRATE, PACK_SAMPLE_RATE)

    full_wav = mastered_dir / "full.wav"
    concat_wavs([mastered_opening] + mastered_chapters + [mastered_closing], full_wav)
    full_duration = get_audio_duration(full_wav)

    m4b_chapters = []
    current_ms = 0
    opening_dur_ms = int(get_audio_duration(mastered_opening) * 1000)
    m4b_chapters.append({"start_ms": 0, "end_ms": opening_dur_ms, "title": "Opening Credits"})
    current_ms = opening_dur_ms
    for ch in chapter_info:
        ch_dur_ms = int(get_audio_duration(ch["mastered"]) * 1000)
        m4b_chapters.append({"start_ms": current_ms, "end_ms": current_ms + ch_dur_ms, "title": ch["title"]})
        current_ms += ch_dur_ms
    closing_dur_ms = int(get_audio_duration(mastered_closing) * 1000)
    m4b_chapters.append({"start_ms": current_ms, "end_ms": current_ms + closing_dur_ms, "title": "Closing Credits"})

    build_m4b_from_wav(full_wav, layout["m4b"], title, author, narrator,
                       AAC_BITRATE, PACK_SAMPLE_RATE, cover_path, m4b_chapters)

    trim_to_duration(full_wav, layout["retail_sample"].with_suffix(".wav"), RETAIL_SAMPLE_SECONDS)
    wav_to_mp3(layout["retail_sample"].with_suffix(".wav"), layout["retail_sample"], MP3_BITRATE, PACK_SAMPLE_RATE)
    layout["retail_sample"].with_suffix(".wav").unlink(missing_ok=True)

    layout["metadata"].write_text(json.dumps({
        "title": title,
        "author": author,
        "narrator": narrator,
        "recipe": "openai-tts",
        "recipe_version": recipe_version,
        "performance_style": style,
        "language": script.get("language", "en"),
        "total_chapters": len(chapter_info),
        "total_duration_seconds": round(full_duration, 1),
        "sample_rate": PACK_SAMPLE_RATE,
        "mp3_bitrate": MP3_BITRATE,
        "m4b_codec": "aac",
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }, indent=2))

    acx = acx_verdict(
        full_wav,
        max_peak_db=MASTERING.max_peak_db,
        max_noise_floor_db=MASTERING.max_noise_floor_db,
    )
    log.info("ACX measured: LUFS=%s peak=%s dB floor=%s dB -> compliant=%s",
             acx["measured"]["integrated_lufs"], acx["measured"]["true_peak_db"],
             acx["measured"]["noise_floor_db"], acx["acx_compliant"])

    duration_gate = evaluate_duration_gate(
        [
            {
                "chapter": ch["chapter"],
                "title": ch["title"],
                "word_count": ch.get("word_count"),
                "duration_seconds": get_audio_duration(ch["mastered"]),
            }
            for ch in chapter_info
        ],
        whole_book_duration=full_duration,
        band=wpm_band,
    )
    log.info("Duration gate: passed=%s band=%s reason=%s",
             duration_gate["passed"], duration_gate["band"], duration_gate["reason"])

    retained_summary = (
        write_retained_chunks_manifest(OUTPUT_DIR, chapter_info)
        if retain_chunk_wavs else None
    )
    chunk_qc_block = build_chunk_qc_report(chunk_qc_chapters, chunk_qc_config)
    qc_report = {
        "acx_compliant": acx["acx_compliant"],
        "acx_measurements": acx["measured"],
        "acx_checks": acx["checks"],
        "duration_gate": duration_gate,
        **chunk_qc_block,
        "failed_segments": 0,
        "total_chapters": len(chapter_info),
        "total_duration_seconds": round(full_duration, 1),
        "sample_rate": PACK_SAMPLE_RATE,
        "channels": 1,
        "files": {
            "m4b": str(layout["m4b"].relative_to(OUTPUT_DIR)),
            "mp3_chapters": [chapter_filename(ch["chapter"]) for ch in chapter_info],
            "opening_credits": "mp3/opening-credits.mp3",
            "closing_credits": "mp3/closing-credits.mp3",
            "retail_sample": "mp3/retail-sample.mp3",
        },
        "engine": {
            "name": "openai-tts-api",
            "model": settings.model,
            "voice": settings.voice,
            "response_format": settings.response_format,
            "synthesis_seconds": round(synthesis_seconds, 1),
        },
        "llm_annotation": llm_settings is not None,
        "annotation": {"engine_contract": contract.engine if contract.configured else None, "stats": annotation_stats},
        "pronunciation": lexicon_summary(pronunciation),
        "elapsed_seconds": round(time.time() - start_time, 1),
    }
    if retained_summary is not None:
        qc_report["retained_chunks"] = retained_summary
    layout["qc_report"].write_text(json.dumps(qc_report, indent=2))

    shutil.rmtree(temp_dir, ignore_errors=True)

    seam_failure = seam_gate_failure_message(chunk_qc_block["seam_gate"])
    if seam_failure:
        if seam_gate_should_fail(chunk_qc_block["seam_gate"]):
            log.error("SEAM GATE FAILED: %s", seam_failure)
        else:
            log.warning("Seam gate flagged (mode=flag): %s", seam_failure)

    if not duration_gate["passed"]:
        log.error("DURATION GATE FAILED: %s", duration_gate["reason"])
        return 1
    if seam_gate_should_fail(chunk_qc_block["seam_gate"]):
        return 1

    log.info("Recipe complete in %.1fs: %s", time.time() - start_time, layout["m4b"])
    return 0


def cli(argv: list[str] | None = None) -> int:
    """Recipe entry point; `--prune-retained-chunks DIR` is the operator prune."""
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        return main()
    import argparse

    parser = argparse.ArgumentParser(prog="run.py")
    parser.add_argument(
        "--prune-retained-chunks",
        metavar="OUTPUT_DIR",
        required=True,
        help="remove retained chunk WAVs under OUTPUT_DIR/retained-chunks",
    )
    parsed = parser.parse_args(args)
    result = prune_retained_chunks(pathlib.Path(parsed.prune_retained_chunks))
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(cli())
