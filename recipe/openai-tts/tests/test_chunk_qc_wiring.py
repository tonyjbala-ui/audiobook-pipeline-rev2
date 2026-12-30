"""#376 per-chunk leveling / seam QA wired into the openai-tts recipe.

Drives the real main() with synthetic tone WAVs and mocked TTS/packaging
stages — no network, no live endpoint, no live TTS calls.
"""

from __future__ import annotations

import array
import copy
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
_spec = importlib.util.spec_from_file_location(
    "_test_openai_tts_chunk_qc_run", RECIPE_DIR / "run.py"
)
run = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = run
_spec.loader.exec_module(run)

SR = 24000
ALPHA = "Alpha alpha alpha alpha alpha alpha alpha."
BETA = "Beta beta beta beta beta beta beta."


def _write_tone(path: pathlib.Path, rms_db: float | None, seconds: float = 0.3) -> None:
    path = pathlib.Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    n = int(seconds * SR)
    if rms_db is None:
        samples = array.array("h", [0]) * n
    else:
        amp = 32768.0 * (10.0 ** (rms_db / 20.0)) * math.sqrt(2.0)
        samples = array.array(
            "h",
            [int(round(amp * math.sin(2 * math.pi * 220.0 * i / SR))) for i in range(n)],
        )
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(SR)
        wav.writeframes(samples.tobytes())


def _install(monkeypatch, tmp_path, synth_levels):
    """synth_levels(text, call_index) -> RMS dBFS (None = silence)."""
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    output_dir = tmp_path / "output"
    checkpoint_dir = tmp_path / "checkpoint"
    script = {
        "title": "Test Book",
        "author": "Test Author",
        "language": "en",
        "chapters": [
            {
                "chapter": 1,
                "title": "Chapter 1",
                # Distinct styles keep two chunks under #373 segment packing,
                # so leveling and seam QA see a real join.
                "segments": [
                    {"id": "seg-000", "text": ALPHA, "style": "neutral"},
                    {"id": "seg-001", "text": BETA, "style": "noir-mystery"},
                ],
            }
        ],
    }
    (input_dir / "script.json").write_text(json.dumps(script))
    (input_dir / "metadata.json").write_text(json.dumps({
        "title": "Test Book", "author": "Test Author",
    }))
    monkeypatch.setattr(run, "INPUT_DIR", input_dir)
    monkeypatch.setattr(run, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(run, "CHECKPOINT_DIR", checkpoint_dir)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.setenv("TTS_API_BASE_URL", "http://tts.test/v1")
    monkeypatch.setenv("TTS_API_MODEL", "fake-model")
    monkeypatch.setattr(run, "SpeechClient", lambda settings: object())

    calls: list[str] = []
    per_text_counts: dict[str, int] = {}

    def fake_synthesize_chunk(client, text, out_wav):
        calls.append(text)
        index = per_text_counts.get(text, 0)
        per_text_counts[text] = index + 1
        _write_tone(pathlib.Path(out_wav), synth_levels(text, index))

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
        lambda *args, **kwargs: {
            "acx_compliant": True,
            "measured": {
                "integrated_lufs": -19.0,
                "true_peak_db": -3.0,
                "noise_floor_db": -60.0,
            },
            "checks": {},
        },
    )
    # 14 clean words / 8 s = 105 WPM (inside default 90-220 band).
    monkeypatch.setattr(
        run, "get_audio_duration",
        lambda path: 1.0 if pathlib.Path(path).name in ("opening.wav", "closing.wav") else 8.0,
    )
    return output_dir, calls


def test_openai_recipe_records_chunk_leveling_and_seam_gate(monkeypatch, tmp_path):
    output_dir, calls = _install(
        monkeypatch, tmp_path, lambda text, index: -20.0
    )
    assert run.main() == 0
    qc = json.loads((output_dir / "qc-report.json").read_text())
    assert qc["chunk_leveling"]["target_rms_db"] == -20.0
    assert qc["chunk_leveling"]["chunks_leveled"] == 2
    assert qc["chunk_leveling"]["gain_min_db"] is not None
    seam = qc["seam_gate"]
    assert seam["mode"] == "flag"
    assert seam["passed"] is True
    assert seam["seam_count"] == 1
    assert seam["flagged_seams"] == []
    assert seam["dropout_chunks"] == []
    assert seam["retries_attempted"] == 0
    assert seam["thresholds"]["max_jump_db"] == 6.0
    assert len(seam["chapters"]) == 1
    assert seam["chapters"][0]["chapter"] == 1
    assert any(ALPHA == c for c in calls)


def test_openai_recipe_retries_flagged_dropout_chunk_and_keeps_better_take(
    monkeypatch, tmp_path
):
    # First Beta take is below the -40 dBFS silence threshold (a dropout);
    # the retry returns audible speech and replaces the chunk checkpoint.
    def levels(text: str, index: int) -> float:
        if BETA in text and index == 0:
            return -50.0
        return -20.0

    output_dir, calls = _install(monkeypatch, tmp_path, levels)
    assert run.main() == 0
    qc = json.loads((output_dir / "qc-report.json").read_text())
    seam = qc["seam_gate"]
    assert seam["retries_attempted"] == 1
    assert seam["retries_succeeded"] == 1
    assert seam["dropout_count"] == 0
    assert seam["flagged_seams"] == []
    assert sum(1 for c in calls if BETA in c) == 2


def test_openai_recipe_fail_mode_fails_after_writing_seam_report(monkeypatch, tmp_path):
    manifest = copy.deepcopy(run.MANIFEST)
    manifest["qc"]["chunk_leveling"]["max_boost_db"] = 0.0
    manifest["qc"]["chunk_leveling"]["max_attenuation_db"] = 0.0
    manifest["qc"]["seam_gate"]["mode"] = "fail"
    manifest["qc"]["seam_gate"]["retry_attempts"] = 0
    monkeypatch.setattr(run, "MANIFEST", manifest)

    def levels(text: str, index: int) -> float:
        return -30.0 if BETA in text else -20.0

    output_dir, _ = _install(monkeypatch, tmp_path, levels)
    assert run.main() == 1
    qc = json.loads((output_dir / "qc-report.json").read_text())
    seam = qc["seam_gate"]
    assert seam["mode"] == "fail"
    assert seam["passed"] is False
    assert seam["flagged_seam_count"] >= 1
    assert any("level_jump" in s["reasons"] for s in seam["flagged_seams"])
    assert seam["worst_jump_db"] >= 6.0


def test_openai_recipe_flag_mode_completes_with_flagged_seam(monkeypatch, tmp_path):
    manifest = copy.deepcopy(run.MANIFEST)
    manifest["qc"]["chunk_leveling"]["max_boost_db"] = 0.0
    manifest["qc"]["chunk_leveling"]["max_attenuation_db"] = 0.0
    manifest["qc"]["seam_gate"]["mode"] = "flag"
    manifest["qc"]["seam_gate"]["retry_attempts"] = 0
    monkeypatch.setattr(run, "MANIFEST", manifest)

    def levels(text: str, index: int) -> float:
        return -30.0 if BETA in text else -20.0

    output_dir, _ = _install(monkeypatch, tmp_path, levels)
    assert run.main() == 0
    seam = json.loads((output_dir / "qc-report.json").read_text())["seam_gate"]
    assert seam["mode"] == "flag"
    assert seam["passed"] is False
    assert seam["flagged_seam_count"] >= 1


def test_openai_recipe_invalid_chunk_qc_config_fails_before_synthesis(
    monkeypatch, tmp_path
):
    manifest = copy.deepcopy(run.MANIFEST)
    manifest["qc"]["seam_gate"]["mode"] = "warn"
    monkeypatch.setattr(run, "MANIFEST", manifest)
    output_dir, calls = _install(monkeypatch, tmp_path, lambda text, index: -20.0)
    assert run.main() == 1
    assert calls == []
    assert not (output_dir / "qc-report.json").exists()
