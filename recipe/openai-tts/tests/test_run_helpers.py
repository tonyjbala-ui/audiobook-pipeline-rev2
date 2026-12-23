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
