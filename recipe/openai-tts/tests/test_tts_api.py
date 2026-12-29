"""Pure-helper tests for the OpenAI-compatible TTS recipe — no network, no torch."""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from datetime import datetime, timezone
from email.utils import format_datetime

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
    def __init__(self, status_code=200, content=b"audio", headers=None, text=""):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self.text = text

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


class SequencedHTTP:
    """Return one scripted response per post() call; the last repeats."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append({"url": url, "headers": headers, "json": json, "timeout": timeout})
        index = min(len(self.calls) - 1, len(self.responses) - 1)
        return self.responses[index]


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
    client = SpeechClient(make_settings(max_retries=0), http=http, sleep=lambda _: None)
    with pytest.raises(RuntimeError, match=f"HTTP {status_code}"):
        client.speech("hi")


def test_from_env_retry_defaults_and_recipe_overrides():
    s = TTSSettings.from_env({
        "TTS_API_BASE_URL": "http://tts:8080/v1",
        "TTS_API_MODEL": "tts-1",
    })
    assert (s.max_retries, s.retry_base_seconds, s.retry_max_seconds) == (4, 1.0, 30.0)
    s2 = TTSSettings.from_env(
        {"TTS_API_BASE_URL": "http://tts:8080/v1", "TTS_API_MODEL": "tts-1"},
        recipe_tts={"retry": {
            "max_retries": 2, "base_delay_seconds": 0.5, "max_delay_seconds": 5.0,
        }},
    )
    assert (s2.max_retries, s2.retry_base_seconds, s2.retry_max_seconds) == (2, 0.5, 5.0)
    s3 = TTSSettings.from_env(
        {
            "TTS_API_BASE_URL": "http://tts:8080/v1",
            "TTS_API_MODEL": "tts-1",
            "TTS_API_MAX_RETRIES": "7",
            "TTS_API_RETRY_BASE_SECONDS": "2.5",
            "TTS_API_RETRY_MAX_SECONDS": "12",
        },
        recipe_tts={"retry": {"max_retries": 2}},
    )
    assert (s3.max_retries, s3.retry_base_seconds, s3.retry_max_seconds) == (7, 2.5, 12.0)


def test_speech_retries_429_then_succeeds():
    responses = [FakeResponse(429, headers={"Retry-After": "0"}), FakeResponse(200, content=b"ok")]
    http = SequencedHTTP(responses)
    sleeps = []
    client = SpeechClient(make_settings(max_retries=3), http=http, sleep=sleeps.append)
    assert client.speech("hello") == b"ok"
    assert len(http.calls) == 2
    assert sleeps == [0.0]


def test_speech_retries_transient_5xx_with_exponential_backoff():
    responses = [
        FakeResponse(500, headers={}),
        FakeResponse(503, headers={}),
        FakeResponse(200, content=b"ok"),
    ]
    http = SequencedHTTP(responses)
    sleeps = []
    client = SpeechClient(
        make_settings(max_retries=3, retry_base_seconds=2.0, retry_max_seconds=30.0),
        http=http,
        sleep=sleeps.append,
    )
    assert client.speech("hello") == b"ok"
    assert len(http.calls) == 3
    assert sleeps == [2.0, 4.0]


def test_retry_after_seconds_is_honored_over_backoff():
    responses = [
        FakeResponse(429, headers={"Retry-After": "7"}),
        FakeResponse(200, content=b"ok"),
    ]
    sleeps = []
    client = SpeechClient(
        make_settings(retry_base_seconds=1.0),
        http=SequencedHTTP(responses),
        sleep=sleeps.append,
    )
    assert client.speech("hello") == b"ok"
    assert sleeps == [7.0]


def test_retry_after_http_date_is_honored():
    now = 1_800_000_000.0
    retry_at = format_datetime(datetime.fromtimestamp(now + 10, tz=timezone.utc), usegmt=True)
    responses = [
        FakeResponse(429, headers={"Retry-After": retry_at}),
        FakeResponse(200, content=b"ok"),
    ]
    sleeps = []
    client = SpeechClient(
        make_settings(), http=SequencedHTTP(responses),
        sleep=sleeps.append, now=lambda: now,
    )
    assert client.speech("hello") == b"ok"
    assert sleeps == [pytest.approx(10.0, abs=0.01)]


def test_retry_backoff_is_capped():
    http = SequencedHTTP([FakeResponse(502, headers={})])
    sleeps = []
    client = SpeechClient(
        make_settings(max_retries=4, retry_base_seconds=10.0, retry_max_seconds=15.0),
        http=http,
        sleep=sleeps.append,
    )
    with pytest.raises(RuntimeError, match="HTTP 502"):
        client.speech("hello")
    assert len(http.calls) == 5
    assert sleeps == [10.0, 15.0, 15.0, 15.0]


def test_exhaustion_fails_loud_with_rate_limit_context():
    http = SequencedHTTP([FakeResponse(429, headers={"Retry-After": "3"})])
    sleeps = []
    client = SpeechClient(
        make_settings(max_retries=2), http=http, sleep=sleeps.append
    )
    with pytest.raises(RuntimeError) as exc:
        client.speech("hello")
    message = str(exc.value)
    assert len(http.calls) == 3
    assert sleeps == [3.0, 3.0]
    assert "HTTP 429" in message
    assert "3 attempt(s)" in message
    assert "max_retries=2" in message
    assert "last_retry_after=3.0" in message
    assert "last_backoff=3.0" in message


def test_exhaustion_reports_backoff_when_no_retry_after():
    http = SequencedHTTP([FakeResponse(503, headers={})])
    sleeps = []
    client = SpeechClient(
        make_settings(max_retries=1, retry_base_seconds=0.5), http=http, sleep=sleeps.append
    )
    with pytest.raises(RuntimeError) as exc:
        client.speech("hello")
    assert len(http.calls) == 2
    assert sleeps == [0.5]
    assert "last_retry_after=none" in str(exc.value)
    assert "last_backoff=0.5" in str(exc.value)


@pytest.mark.parametrize("status_code", [400, 401, 403, 404, 422])
def test_non_transient_4xx_is_not_retried(status_code):
    http = SequencedHTTP([FakeResponse(status_code, content=b"nope", text="bad request")])
    sleeps = []
    client = SpeechClient(make_settings(max_retries=4), http=http, sleep=sleeps.append)
    with pytest.raises(RuntimeError) as exc:
        client.speech("hello")
    assert len(http.calls) == 1
    assert sleeps == []
    assert f"HTTP {status_code}" in str(exc.value)
    assert "non-retryable" in str(exc.value)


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
