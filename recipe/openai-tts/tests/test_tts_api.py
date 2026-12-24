"""Pure-helper tests for the OpenAI-compatible TTS recipe — no network, no torch."""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tts_api import SpeechClient, TTSSettings


def make_settings(**overrides):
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


def test_from_env_defaults():
    s = TTSSettings.from_env({
        "TTS_API_BASE_URL": "http://tts:8080/v1",
        "TTS_API_VOICE": "alloy",
        "TTS_API_MODEL": "tts-1",
    })
    assert s.response_format == "wav"
    assert s.timeout_seconds == 120
    assert s.api_key == ""


def test_from_env_int_timeout_and_default():
    s = TTSSettings.from_env({
        "TTS_API_BASE_URL": "http://tts:8080/v1",
        "TTS_API_VOICE": "alloy",
        "TTS_API_MODEL": "tts-1",
        "TTS_API_TIMEOUT_SECONDS": "not-an-int",
    })
    assert s.timeout_seconds == 120
    s2 = TTSSettings.from_env({
        "TTS_API_BASE_URL": "http://tts:8080/v1",
        "TTS_API_VOICE": "alloy",
        "TTS_API_MODEL": "tts-1",
        "TTS_API_TIMEOUT_SECONDS": "30",
        "TTS_API_RESPONSE_FORMAT": "mp3",
    })
    assert s2.timeout_seconds == 30
    assert s2.response_format == "mp3"


def test_speech_url_appends_v1_and_audio_speech():
    assert make_settings(base_url="http://tts:8080").speech_url() == "http://tts:8080/v1/audio/speech"
    assert make_settings(base_url="http://tts:8080/v1").speech_url() == "http://tts:8080/v1/audio/speech"
    assert make_settings(base_url="http://tts:8080/v1/").speech_url() == "http://tts:8080/v1/audio/speech"


def test_missing_config_reported():
    assert TTSSettings(base_url="", api_key="", model="", voice="").missing() == [
        "TTS_API_BASE_URL", "TTS_API_MODEL"
    ]
    assert TTSSettings(base_url="http://tts/v1", api_key="", model="m", voice="").missing() == []


class FakeResponse:
    def __init__(self, status_code=200, content=b"audio"):
        self.status_code = status_code
        self.content = content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError("HTTP error")


class FakeHTTP:
    def __init__(self, response=None, error=None):
        self.response = response or FakeResponse()
        self.error = error
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        if self.error:
            raise self.error
        return self.response


def test_speech_request_body_and_headers():
    http = FakeHTTP()
    client = SpeechClient(make_settings(), http=http)
    content = client.speech("hello world")
    assert content == b"audio"
    call = http.calls[0]
    assert call["url"] == "http://tts:8080/v1/audio/speech"
    assert call["headers"]["Authorization"] == "Bearer key"
    assert call["json"] == {"model": "tts-1", "input": "hello world", "voice": "alloy", "response_format": "wav"}
    assert call["timeout"] == 120


def test_speech_omits_auth_when_no_key():
    http = FakeHTTP()
    client = SpeechClient(make_settings(api_key=""), http=http)
    client.speech("hi")
    assert "Authorization" not in http.calls[0]["headers"]


def test_speech_omits_voice_when_unset():
    http = FakeHTTP()
    client = SpeechClient(make_settings(voice=""), http=http)
    client.speech("hi")
    assert "voice" not in http.calls[0]["json"]


def test_speech_fails_on_missing_config():
    http = FakeHTTP()
    client = SpeechClient(make_settings(base_url=""), http=http)
    with pytest.raises(RuntimeError, match="TTS_API_BASE_URL"):
        client.speech("hi")
    assert http.calls == []


@pytest.mark.parametrize("status_code", [400, 500])
def test_speech_fails_on_http_error_with_status_code(status_code):
    http = FakeHTTP(response=FakeResponse(status_code=status_code))
    client = SpeechClient(make_settings(), http=http)
    with pytest.raises(RuntimeError, match=f"HTTP {status_code}"):
        client.speech("hi")


def test_speech_fails_on_empty_body():
    http = FakeHTTP(response=FakeResponse(content=b""))
    client = SpeechClient(make_settings(), http=http)
    with pytest.raises(RuntimeError, match="empty audio"):
        client.speech("hi")


def test_speech_fails_on_empty_text():
    http = FakeHTTP()
    client = SpeechClient(make_settings(), http=http)
    with pytest.raises(ValueError):
        client.speech("   ")
    assert http.calls == []
