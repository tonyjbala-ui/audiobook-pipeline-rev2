"""#374: optional retention of raw openai-tts chunk WAVs after rollup.

All TTS, audio, and packaging steps are mocked: no network, no ffmpeg, no
live endpoint.
"""

from __future__ import annotations

import array
import importlib.util
import json
import math
import pathlib
import shutil
import sys
import wave

RECIPE_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RECIPE_DIR.parent))  # recipe/common
sys.path.insert(0, str(RECIPE_DIR))         # tts_api

sys.modules.pop("run", None)
_spec = importlib.util.spec_from_file_location(
    "_test_openai_tts_chunk_retention_run", RECIPE_DIR / "run.py"
)
recipe_run = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = recipe_run
_spec.loader.exec_module(recipe_run)


def _chapter(n: int):
    return {
        "chapter": n,
        "title": f"Chapter {n}",
        "segments": [{
            "id": f"seg-{n:03d}",
            "text": (
                "The first long sentence crosses the yard and finds the trail uncovered. "
                "The second long sentence calls him John A. Smith at dawn. "
                "The third long sentence waits beside the gate for the morning."
            ),
        }],
    }


def _install(monkeypatch, tmp_path, chapters):
    input_dir = tmp_path / "input"
    input_dir.mkdir()
    output_dir = tmp_path / "output"
    checkpoint_dir = tmp_path / "checkpoint"
    script = {
        "title": "Retention Test",
        "author": "Test Author",
        "language": "en",
        "chapters": chapters,
    }
    (input_dir / "script.json").write_text(json.dumps(script))
    (input_dir / "metadata.json").write_text(json.dumps({
        "title": "Retention Test",
        "author": "Test Author",
    }))

    monkeypatch.setattr(recipe_run, "INPUT_DIR", input_dir)
    monkeypatch.setattr(recipe_run, "OUTPUT_DIR", output_dir)
    monkeypatch.setattr(recipe_run, "CHECKPOINT_DIR", checkpoint_dir)
    monkeypatch.delenv("LLM_BASE_URL", raising=False)
    monkeypatch.delenv("LLM_MODEL", raising=False)
    monkeypatch.delenv("TTS_API_RETAIN_CHUNK_WAVS", raising=False)
    monkeypatch.setenv("TTS_API_BASE_URL", "http://tts.test/v1")
    monkeypatch.setenv("TTS_API_MODEL", "fake-model")
    monkeypatch.setenv("TTS_API_CHUNK_SIZE", "45")
    monkeypatch.setattr(recipe_run, "SpeechClient", lambda settings: object())

    calls: list[str] = []

    def fake_synthesize_chunk(client, text, out_wav):
        calls.append(text)
        out_wav = pathlib.Path(out_wav)
        out_wav.parent.mkdir(parents=True, exist_ok=True)
        # #376 chunk QC reads raw chunks as WAVs, so synthesize valid audio
        # (a steady -20 dBFS tone avoids leveling/retry flags).
        sr = 24000
        amp = 32768.0 * (10.0 ** (-20.0 / 20.0)) * math.sqrt(2.0)
        samples = array.array(
            "h",
            [int(round(amp * math.sin(2 * math.pi * 220.0 * i / sr)))
             for i in range(int(0.3 * sr))],
        )
        with wave.open(str(out_wav), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(sr)
            wav.writeframes(samples.tobytes())

    monkeypatch.setattr(recipe_run, "synthesize_chunk", fake_synthesize_chunk)
    monkeypatch.setattr(
        recipe_run, "master_wav",
        lambda src, dst, *args, **kw: (
            pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
            shutil.copy2(src, dst),
        ),
    )
    monkeypatch.setattr(
        recipe_run, "crossfade_join",
        lambda paths, out, overlap: (
            pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True),
            shutil.copy2(paths[0], out),
        ),
    )
    monkeypatch.setattr(
        recipe_run, "concat_wavs",
        lambda inputs, out: (
            pathlib.Path(out).parent.mkdir(parents=True, exist_ok=True),
            shutil.copy2(inputs[0], out),
        ),
    )
    monkeypatch.setattr(
        recipe_run, "wav_to_mp3",
        lambda src, dst, *args, **kw: (
            pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
            pathlib.Path(dst).write_bytes(b"fake mp3"),
        ),
    )
    monkeypatch.setattr(
        recipe_run, "trim_to_duration",
        lambda src, dst, seconds: (
            pathlib.Path(dst).parent.mkdir(parents=True, exist_ok=True),
            shutil.copy2(src, dst),
        ),
    )
    monkeypatch.setattr(
        recipe_run, "build_m4b_from_wav",
        lambda *args, **kw: (
            pathlib.Path(args[1]).parent.mkdir(parents=True, exist_ok=True),
            pathlib.Path(args[1]).write_bytes(b"fake m4b"),
        ),
    )
    monkeypatch.setattr(
        recipe_run, "acx_verdict",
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
        if name == "full.wav":
            return 12.0 * len(chapters)
        return 12.0

    monkeypatch.setattr(recipe_run, "get_audio_duration", fake_duration)
    return output_dir, checkpoint_dir, calls


def test_declared_retain_flag_defaults_off_and_reaches_loader():
    assert recipe_run.T["retain_chunk_wavs"] is False
    assert recipe_run.declared_retain_chunk_wavs() is False
    assert recipe_run.configured_retain_chunk_wavs({}, {}) is False
    assert recipe_run.declared_retain_chunk_wavs({"retain_chunk_wavs": True}) is True
    assert recipe_run.configured_retain_chunk_wavs({}, {"retain_chunk_wavs": True}) is True
    assert recipe_run.configured_retain_chunk_wavs(
        {"TTS_API_RETAIN_CHUNK_WAVS": "1"}, {"retain_chunk_wavs": False}
    ) is True
    assert recipe_run.configured_retain_chunk_wavs(
        {"TTS_API_RETAIN_CHUNK_WAVS": "0"}, {"retain_chunk_wavs": True}
    ) is False
    # Invalid env override falls back to the declared value.
    assert recipe_run.configured_retain_chunk_wavs(
        {"TTS_API_RETAIN_CHUNK_WAVS": "nope"}, {"retain_chunk_wavs": True}
    ) is True


def test_default_off_rollup_deletes_chunks_and_report_unchanged(monkeypatch, tmp_path):
    output_dir, checkpoint_dir, calls = _install(
        monkeypatch, tmp_path, [_chapter(1), _chapter(2)]
    )
    assert recipe_run.main() == 0
    assert calls
    assert not (output_dir / "retained-chunks").exists()
    assert list(checkpoint_dir.glob("chapter-*-chunk-*.wav")) == []
    report = json.loads((output_dir / "qc-report.json").read_text())
    assert "retained_chunks" not in report


def test_flag_on_retains_chunks_writes_manifest_and_reports_disk_usage(monkeypatch, tmp_path):
    output_dir, checkpoint_dir, _ = _install(
        monkeypatch, tmp_path, [_chapter(1), _chapter(2)]
    )
    monkeypatch.setenv("TTS_API_RETAIN_CHUNK_WAVS", "1")

    assert recipe_run.main() == 0

    retained_dir = output_dir / "retained-chunks"
    files = sorted(retained_dir.glob("chapter-*-chunk-*.wav"))
    assert files
    assert all(recipe_run._RETAINED_CHUNK_RE.fullmatch(p.name) for p in files)
    assert list(checkpoint_dir.glob("chapter-*-chunk-*.wav")) == []
    total_bytes = sum(p.stat().st_size for p in files)

    report = json.loads((output_dir / "qc-report.json").read_text())
    block = report["retained_chunks"]
    assert block["enabled"] is True
    assert block["location"] == "retained-chunks"
    assert block["manifest"] == "retained-chunks/manifest.json"
    assert block["count"] == len(files)
    assert block["bytes"] == total_bytes

    manifest = json.loads((retained_dir / "manifest.json").read_text())
    assert manifest["location"] == "retained-chunks"
    assert manifest["join"]["method"] == "crossfade_join"
    assert manifest["join"]["overlap_ms"] == recipe_run.declared_overlap_ms()
    assert manifest["join"]["sample_rate"] == recipe_run.TTS_SAMPLE_RATE
    assert manifest["mastering"]["target_lufs"] == recipe_run.declared_target_lufs()
    assert manifest["totals"] == {"count": len(files), "bytes": total_bytes}
    assert [entry["chapter"] for entry in manifest["chapters"]] == [1, 2]
    for entry in manifest["chapters"]:
        assert entry["chunks"]
        indices = [chunk["index"] for chunk in entry["chunks"]]
        assert indices == sorted(indices)
        for chunk in entry["chunks"]:
            assert (output_dir / chunk["file"]).is_file()
            assert chunk["bytes"] == (output_dir / chunk["file"]).stat().st_size


def test_main_reads_declared_retain_flag_from_recipe_config(monkeypatch, tmp_path):
    output_dir, _, _ = _install(monkeypatch, tmp_path, [_chapter(1)])
    monkeypatch.setitem(recipe_run.T, "retain_chunk_wavs", True)

    assert recipe_run.main() == 0
    assert list((output_dir / "retained-chunks").glob("chapter-*-chunk-*.wav"))
    report = json.loads((output_dir / "qc-report.json").read_text())
    assert report["retained_chunks"]["count"] >= 1


def test_prune_removes_only_retained_chunks_and_is_safe_when_empty(tmp_path):
    output_dir = tmp_path / "output"
    retained_dir = output_dir / "retained-chunks"
    retained_dir.mkdir(parents=True)
    (output_dir / "m4b").mkdir()
    (output_dir / "m4b" / "audiobook.m4b").write_bytes(b"m4b")
    (output_dir / "mp3").mkdir()
    (output_dir / "mp3" / "chapter-001.mp3").write_bytes(b"mp3")
    (output_dir / "metadata.json").write_text("{}")
    (output_dir / "qc-report.json").write_text("{}")
    chunk = retained_dir / "chapter-001-chunk-0000-0123456789abcdef.wav"
    chunk.write_bytes(b"raw chunk")
    (retained_dir / "manifest.json").write_text("{}")
    keep = retained_dir / "operator-notes.txt"
    keep.write_text("not a retained chunk")

    result = recipe_run.prune_retained_chunks(output_dir)

    assert result["removed"] == 1
    assert result["bytes"] == len(b"raw chunk")
    assert result["manifest_removed"] is True
    assert not chunk.exists()
    assert not (retained_dir / "manifest.json").exists()
    assert keep.exists(), "prune must leave non-retained files untouched"
    assert (output_dir / "m4b" / "audiobook.m4b").read_bytes() == b"m4b"
    assert (output_dir / "mp3" / "chapter-001.mp3").read_bytes() == b"mp3"
    assert (output_dir / "metadata.json").is_file()
    assert (output_dir / "qc-report.json").is_file()

    # Prune with nothing retained (or a missing output dir) is a safe no-op.
    assert recipe_run.prune_retained_chunks(tmp_path / "missing")["removed"] == 0
    keep.unlink()
    retained_dir.rmdir()
    assert recipe_run.prune_retained_chunks(output_dir)["removed"] == 0


def test_prune_cli_entry_point(tmp_path, capsys):
    output_dir = tmp_path / "output"
    retained_dir = output_dir / "retained-chunks"
    retained_dir.mkdir(parents=True)
    (retained_dir / "chapter-002-chunk-0001-fedcba9876543210.wav").write_bytes(b"x")

    assert recipe_run.cli(["--prune-retained-chunks", str(output_dir)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["removed"] == 1
    assert not retained_dir.exists()
