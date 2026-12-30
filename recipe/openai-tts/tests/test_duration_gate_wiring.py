"""#366 duration-vs-word-count QC gate wired into the openai-tts recipe.

Runs the real main() with fake TTS/audio/packaging stages (mocked/synthetic
only): no network, no ffmpeg, no live endpoint.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import math
import pathlib
import shutil
import struct
import sys
import wave

RECIPE_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RECIPE_DIR.parent))  # recipe/common
sys.path.insert(0, str(RECIPE_DIR))         # tts_api

sys.modules.pop("run", None)
_spec = importlib.util.spec_from_file_location(
    "_test_openai_tts_duration_gate_run", RECIPE_DIR / "run.py"
)
run = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = run
_spec.loader.exec_module(run)


def _install(monkeypatch, tmp_path, chapters, durations):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    output_dir = tmp_path / "output"
    checkpoint_dir = tmp_path / "checkpoint"
    script = {
        "title": "Test Book",
        "author": "Test Author",
        "language": "en",
        "chapters": chapters,
    }
    (input_dir / "script.json").write_text(json.dumps(script))
    (input_dir / "metadata.json").write_text(json.dumps({
        "title": "Test Book",
        "author": "Test Author",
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

    def fake_synthesize_chunk(client, text, out_wav):
        calls.append(text)
        path = pathlib.Path(out_wav)
        path.parent.mkdir(parents=True, exist_ok=True)
        sr = 24000
        n = int(0.25 * sr)
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sr)
            frames = bytearray()
            for i in range(n):
                frames += struct.pack(
                    "<h", int(12000 * math.sin(2 * math.pi * 220.0 * i / sr))
                )
            wav.writeframes(bytes(frames))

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

    def fake_duration(path):
        name = pathlib.Path(path).name
        if name in ("opening.wav", "closing.wav"):
            return 1.0
        return float(durations[name])

    monkeypatch.setattr(run, "get_audio_duration", fake_duration)
    return output_dir, calls


def _chapter(n: int, words: int):
    return {
        "chapter": n,
        "title": f"Chapter {n}",
        "segments": [{"id": f"seg-{n:03d}", "text": "word " * words}],
    }


def test_openai_recipe_passes_normal_fixture_and_records_duration_gate(monkeypatch, tmp_path):
    output_dir, calls = _install(
        monkeypatch,
        tmp_path,
        [_chapter(1, 100), _chapter(2, 100)],
        {
            "chapter-001.wav": 40.0,  # 150 WPM
            "chapter-002.wav": 40.0,  # 150 WPM
            "full.wav": 80.0,         # 200 words / 80s = 150 WPM
        },
    )

    exit_code = run.main()

    assert exit_code == 0
    assert calls
    qc = json.loads((output_dir / "qc-report.json").read_text())
    gate = qc["duration_gate"]
    assert gate["passed"] is True
    assert gate["band"] == {"min_wpm": 90.0, "max_wpm": 220.0}
    assert len(gate["chapters"]) == 2
    for chapter in gate["chapters"]:
        assert chapter["passed"] is True
        assert chapter["word_count"] == 100
        assert chapter["duration_seconds"] == 40.0
        assert chapter["wpm"] == 150.0
        assert chapter["min_wpm"] == 90.0
        assert chapter["max_wpm"] == 220.0
    whole = gate["whole_book"]
    assert whole["word_count"] == 200
    assert whole["duration_seconds"] == 80.0
    assert whole["wpm"] == 150.0
    assert whole["passed"] is True


def test_openai_recipe_fails_truncated_field_shape_and_writes_gate_report(monkeypatch, tmp_path):
    output_dir, _ = _install(
        monkeypatch,
        tmp_path,
        [{
            "chapter": 1,
            "title": "Snow-Shoe Thompson",
            "segments": [{"id": "seg-001", "text": "word " * 11786}],
        }],
        {
            "chapter-001.wav": 823.0,
            "full.wav": 823.0,
        },
    )

    exit_code = run.main()

    assert exit_code == 1
    qc = json.loads((output_dir / "qc-report.json").read_text())
    gate = qc["duration_gate"]
    assert gate["passed"] is False
    assert gate["chapters"][0]["word_count"] == 11786
    assert gate["chapters"][0]["duration_seconds"] == 823.0
    assert abs(gate["chapters"][0]["wpm"] - 859.25) < 0.05
    assert gate["chapters"][0]["passed"] is False
    assert gate["whole_book"]["passed"] is False
    assert "above max 220" in gate["chapters"][0]["reason"]


def test_openai_recipe_invalid_band_config_fails_loud_before_synthesis(monkeypatch, tmp_path):
    output_dir, calls = _install(
        monkeypatch,
        tmp_path,
        [_chapter(1, 100)],
        {"chapter-001.wav": 40.0, "full.wav": 40.0},
    )
    manifest = copy.deepcopy(run.MANIFEST)
    manifest["qc"]["wpm_band"] = {"min_wpm": 0, "max_wpm": 220}
    monkeypatch.setattr(run, "MANIFEST", manifest)

    exit_code = run.main()

    assert exit_code == 1
    assert calls == []
    assert not (output_dir / "qc-report.json").exists()
