"""Pure-helper tests for the OpenAI-compatible TTS recipe run.py."""

import importlib.util
import pathlib
import sys

import pytest

RECIPE_DIR = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(RECIPE_DIR))  # for tts_api
sys.path.insert(0, str(RECIPE_DIR.parent))  # for recipe/common

# Suite-order isolation: another recipe's tests may have cached a module
# named `run` (their run.py). Load this recipe's entry point under its own
# name so the helper under test is always the API recipe's.
sys.modules.pop("run", None)
_spec = importlib.util.spec_from_file_location("_test_openai_tts_run", RECIPE_DIR / "run.py")
recipe_run = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = recipe_run
_spec.loader.exec_module(recipe_run)

from tts_api import TTSSettings  # noqa: E402


def _settings(**overrides):
    base = dict(
        base_url="http://tts:8080/v1",
        api_key="key",
        model="tts-1",
        voice="alloy",
        response_format="wav",
        timeout_seconds=120,
    )
    base.update(overrides)
    return TTSSettings(**base)


class _FakeClient:
    class settings:  # noqa: D106 - minimal settings double
        @staticmethod
        def speech_url():
            return "http://tts:8080/v1/audio/speech"

    def __init__(self, fail_at=None):
        self.fail_at = fail_at
        self.calls = []


def _fake_synthesize_chunk(client, text, out_wav):
    idx = len(client.calls)
    client.calls.append(text)
    if idx == client.fail_at:
        raise RuntimeError("HTTP 500")


def test_synthesize_chapter_raises_with_chunk_index_and_endpoint(tmp_path, monkeypatch):
    monkeypatch.setattr(recipe_run, "synthesize_chunk", _fake_synthesize_chunk)
    client = _FakeClient(fail_at=1)
    chain = [
        (0, "first", str(tmp_path / "a.wav")),
        (1, "second", str(tmp_path / "b.wav")),
    ]
    with pytest.raises(RuntimeError) as exc:
        recipe_run.synthesize_chapter(client, chain)
    msg = str(exc.value)
    assert "chunk 1" in msg
    assert "http://tts:8080/v1/audio/speech" in msg
    assert "HTTP 500" in msg
    assert client.calls == ["first", "second"]


def test_synthesize_chapter_success_path(tmp_path, monkeypatch):
    monkeypatch.setattr(recipe_run, "synthesize_chunk", _fake_synthesize_chunk)
    client = _FakeClient()
    chain = [
        (0, "first", str(tmp_path / "a.wav")),
        (1, "second", str(tmp_path / "b.wav")),
    ]
    recipe_run.synthesize_chapter(client, chain)
    assert client.calls == ["first", "second"]


# ---------------------------------------------------------------------------
# #362 per-chunk checkpoints
# ---------------------------------------------------------------------------

def _chapter(*texts):
    return {
        "chapter": 1,
        "title": "One",
        "segments": [{"id": f"seg-{i:03d}", "text": text} for i, text in enumerate(texts)],
    }


def _recording_synthesizer(fail_at=None, chunk_bytes=b"audio"):
    calls = []

    def fake(client, text, out_wav):
        calls.append(text)
        if fail_at is not None and len(calls) - 1 == fail_at:
            raise RuntimeError("HTTP 500")
        pathlib.Path(out_wav).write_bytes(chunk_bytes)

    return calls, fake


def test_resume_mid_chapter_skips_completed_chunks_and_rolls_up(tmp_path, monkeypatch):
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()
    settings = _settings()
    chapter = _chapter(
        "First sentence is here. Second sentence is here. "
        "Third sentence is here. Fourth sentence is here."
    )
    chain, wav_list, next_idx = recipe_run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, 40, cp_dir,
        min_chunk_chars=0, hard_max_chars=40,
    )
    assert len(chain) == 4
    assert next_idx == 4
    texts = [text for _, text, _ in chain]

    # Attempt 1: chunks 0 and 1 complete, chunk 2 fails. No chapter checkpoint
    # exists yet; completed per-chunk checkpoints are durable.
    calls1, fake1 = _recording_synthesizer(fail_at=2)
    monkeypatch.setattr(recipe_run, "synthesize_chunk", fake1)
    client1 = _FakeClient()
    with pytest.raises(RuntimeError, match="TTS chunk 2 failed"):
        recipe_run.synthesize_chapter(client1, chain)
    assert calls1 == texts[:3]
    assert wav_list[0].is_file() and wav_list[1].is_file()
    assert not wav_list[2].exists()
    assert not (cp_dir / "chapter-001.wav").exists()

    # Attempt 2 plans the same chapter and skips completed chunks 0 and 1:
    # exact API calls are chunks 2 and 3 only.
    chain2, wav_list2, _ = recipe_run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, 40, cp_dir,
        min_chunk_chars=0, hard_max_chars=40,
    )
    assert [p.name for p in wav_list2] == [p.name for p in wav_list]
    calls2, fake2 = _recording_synthesizer()
    monkeypatch.setattr(recipe_run, "synthesize_chunk", fake2)
    recipe_run.synthesize_chapter(_FakeClient(), chain2)
    assert calls1 == texts[:3]
    assert calls2 == texts[2:]
    assert all(p.is_file() for p in wav_list2)

    # Chapter completion rolls the chunks up into chapter-001.wav and cleans
    # the per-chunk state; existing chapter checkpoint loading keeps working.
    mastered = tmp_path / "mastered.wav"
    mastered.write_bytes(b"MASTERED")
    cp_path = recipe_run.rollup_chapter_checkpoint(cp_dir, 1, mastered)
    assert cp_path == cp_dir / "chapter-001.wav"
    assert cp_path.read_bytes() == b"MASTERED"
    assert list(cp_dir.glob("chapter-001-chunk-*.wav")) == []
    assert recipe_run.load_chapter_checkpoints(cp_dir, {1}) == {1: cp_path}


def test_load_chapter_checkpoints_ignores_chunk_files(tmp_path):
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()
    chapter_cp = cp_dir / "chapter-001.wav"
    chapter_cp.write_bytes(b"mastered")
    (cp_dir / "chapter-001-chunk-0000-deadbeef.wav").write_bytes(b"chunk")
    (cp_dir / "chapter-002-chunk-0000-deadbeef.wav").write_bytes(b"chunk")
    assert recipe_run.load_chapter_checkpoints(cp_dir, {1, 2}) == {1: chapter_cp}


def test_stale_chunk_checkpoint_is_invalidated_when_text_changes(tmp_path, caplog, monkeypatch):
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()
    settings = _settings()
    alpha = "Alpha text. " * 5
    beta = "Beta text. " * 5
    chapter = _chapter(alpha.strip(), beta.strip())
    chain, wav_list, _ = recipe_run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, 100, cp_dir,
        min_chunk_chars=0, hard_max_chars=100,
    )
    assert len(chain) == 2
    calls, fake = _recording_synthesizer()
    monkeypatch.setattr(recipe_run, "synthesize_chunk", fake)
    recipe_run.synthesize_chapter(_FakeClient(), chain)
    assert calls == [alpha.strip(), beta.strip()]
    old_beta = wav_list[1]

    # Only the second segment changes: its hash changes and the old chunk is
    # removed loudly; the unchanged first chunk is reused without a new call.
    changed_beta = ("Beta changed. " * 5).strip()
    changed = _chapter(alpha.strip(), changed_beta)
    with caplog.at_level("WARNING", logger="recipe.openai-tts"):
        chain2, wav_list2, _ = recipe_run.plan_chapter_chain(
            changed, 1, 0, {}, settings, 100, cp_dir,
            min_chunk_chars=0, hard_max_chars=100,
        )
    assert wav_list2[0] == wav_list[0]
    assert wav_list2[1] != old_beta
    assert not old_beta.exists()
    assert "invalidating stale chunk checkpoint" in caplog.text
    calls2, fake2 = _recording_synthesizer()
    monkeypatch.setattr(recipe_run, "synthesize_chunk", fake2)
    recipe_run.synthesize_chapter(_FakeClient(), chain2)
    assert calls2 == [changed_beta]
    assert wav_list2[1].is_file()


def test_stale_chunk_checkpoint_is_invalidated_when_voice_changes(tmp_path, monkeypatch):
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()
    chapter = _chapter("Alpha text.", "Beta text.")
    old_settings = _settings(voice="alloy")
    chain, wav_list, _ = recipe_run.plan_chapter_chain(
        chapter, 1, 0, {}, old_settings, 100, cp_dir,
        min_chunk_chars=0, hard_max_chars=100,
    )
    assert len(chain) == 1  # consecutive same-style segments pack into one call
    calls, fake = _recording_synthesizer()
    monkeypatch.setattr(recipe_run, "synthesize_chunk", fake)
    recipe_run.synthesize_chapter(_FakeClient(), chain)
    assert calls == ["Alpha text. Beta text."]

    new_chain, new_wavs, _ = recipe_run.plan_chapter_chain(
        chapter, 1, 0, {}, _settings(voice="nova"), 100, cp_dir,
        min_chunk_chars=0, hard_max_chars=100,
    )
    assert all(new != old for new, old in zip(new_wavs, wav_list))
    assert not any(p.exists() for p in wav_list)
    calls2, fake2 = _recording_synthesizer()
    monkeypatch.setattr(recipe_run, "synthesize_chunk", fake2)
    recipe_run.synthesize_chapter(_FakeClient(), new_chain)
    assert calls2 == ["Alpha text. Beta text."]
    assert all(p.is_file() for p in new_wavs)


def test_synthesize_chunk_is_atomic_on_conversion_failure(tmp_path, monkeypatch):
    out = tmp_path / "chapter-001-chunk-0000-abcd.wav"

    def failing_convert(data, fmt, out_wav, sample_rate):
        pathlib.Path(out_wav).write_bytes(b"partial")
        raise RuntimeError("ffmpeg failed")

    monkeypatch.setattr(recipe_run, "convert_to_wav", failing_convert)
    client = _FakeClient()
    client.speech = lambda text: b"audio"
    client.settings = type("S", (), {"response_format": "wav"})()
    with pytest.raises(RuntimeError, match="ffmpeg failed"):
        recipe_run.synthesize_chunk(client, "text", out)
    assert not out.exists()
    assert list(tmp_path.glob(".*.tmp.wav")) == []


def test_synthesize_chunk_writes_atomically_on_success(tmp_path, monkeypatch):
    out = tmp_path / "chapter-001-chunk-0000-abcd.wav"

    def convert(data, fmt, out_wav, sample_rate):
        pathlib.Path(out_wav).write_bytes(b"complete-wav")

    monkeypatch.setattr(recipe_run, "convert_to_wav", convert)
    client = _FakeClient()
    client.speech = lambda text: b"audio"
    client.settings = type("S", (), {"response_format": "wav"})()
    recipe_run.synthesize_chunk(client, "text", out)
    assert out.read_bytes() == b"complete-wav"
    assert list(tmp_path.glob(".*.tmp.wav")) == []


def test_recipe_constants_come_from_manifest_and_shared_mastering():
    assert recipe_run.TTS_SAMPLE_RATE == recipe_run.T["sample_rate"]
    assert recipe_run.MP3_BITRATE == recipe_run.T["bitrate"]
    assert recipe_run.MASTERING.recipe == "openai-tts"
    assert recipe_run.MASTERING.target_rms_db == -18.0
    assert "I=-18.0" in recipe_run.MASTERING.filter()


def test_configured_chunk_size_precedence_and_recipe_default():
    assert recipe_run.configured_chunk_size({}, {}) == 1200
    assert recipe_run.configured_chunk_size({}, {"chunk_size": 800}) == 800
    assert recipe_run.configured_chunk_size(
        {"TTS_API_CHUNK_SIZE": "450"}, {"chunk_size": 1200}
    ) == 450
    # Invalid env override falls back to recipe.yaml.
    assert recipe_run.configured_chunk_size(
        {"TTS_API_CHUNK_SIZE": "nope"}, {"chunk_size": 900}
    ) == 900


def test_chunk_size_config_changes_chunk_boundaries(tmp_path):
    chapter = _chapter(
        "First sentence is here. Second sentence is here. "
        "Third sentence is here. Fourth sentence is here."
    )
    settings = _settings()
    cp_small = tmp_path / "small"
    cp_large = tmp_path / "large"
    cp_small.mkdir()
    cp_large.mkdir()
    small, _, _ = recipe_run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, 40, cp_small,
        min_chunk_chars=0, hard_max_chars=40,
    )
    large, _, _ = recipe_run.plan_chapter_chain(
        chapter, 1, 0, {}, settings, 1000, cp_large,
        min_chunk_chars=0, hard_max_chars=1000,
    )
    assert len(small) == 4
    assert len(large) == 1
    assert [text for _, text, _ in small] != [text for _, text, _ in large]


def test_plan_chapter_chain_merges_short_tail_and_keeps_abbreviation(tmp_path):
    cp_dir = tmp_path / "checkpoint"
    cp_dir.mkdir()
    chapter = _chapter(
        "They crossed the yard and found the trail uncovered. "
        "It was then that they called him John A. Smith.",
        "daring.",
    )
    chain, _, _ = recipe_run.plan_chapter_chain(
        chapter, 1, 0, {}, _settings(), 1200, cp_dir,
        min_chunk_chars=35, hard_max_chars=4096,
    )
    texts = [text for _, text, _ in chain]
    assert all(len(text) >= 35 for text in texts)
    assert any("John A. Smith" in text for text in texts)
    assert any("daring." in text for text in texts)
    assert not any(text.strip() in {"John A.", "uncovered.", "daring."} for text in texts)
