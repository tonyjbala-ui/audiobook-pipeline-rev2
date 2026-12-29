"""#364: a TTS worker refused on queue mismatch fails loud and backs off."""

from __future__ import annotations

import logging

import pytest

from worker.tts.worker import (
    RecipeRunner,
    TTSWorker,
    WorkerRegistrationRefused,
    _registration_refused_message,
)


class _Resp:
    def __init__(self, status_code: int, body: dict | None = None):
        self.status_code = status_code
        self._body = body if body is not None else {}
        self.text = str(self._body)

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _SequenceHttp:
    def __init__(self, register_responses: list[_Resp]):
        self._register_responses = list(register_responses)
        self.calls: list = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.calls.append(("POST", url, json))
        if url.endswith("/workers/register"):
            assert self._register_responses, "unexpected extra register call"
            return self._register_responses.pop(0)
        return _Resp(200, {})

    def delete(self, url, headers=None):
        self.calls.append(("DELETE", url, None))
        return _Resp(200, {})


class _StubRunner(RecipeRunner):
    def run(self, *args, **kwargs):
        raise AssertionError("runner is not used in registration tests")


class _Redis:
    def delete(self, *args, **kwargs):
        return 1


def _settings():
    return {
        "node_id": "local",
        "coordinator_url": "http://coordinator.test/api/v1",
        "api_key": "node-key",
        "redis_host": "localhost",
        "redis_port": 6379,
    }


def _mismatch():
    return _Resp(
        409,
        {
            "error": {
                "code": "invalid_state",
                "message": "queues are outside the node's effective queues",
                "details": {
                    "reason": "queue_mismatch",
                    "node_id": "local",
                    "worker_type": "tts",
                    "required_queue": "convert",
                    "requested_queues": ["convert"],
                    "allowed_queues": ["prep"],
                    "effective_queues": ["prep"],
                },
            }
        },
    )


def test_register_409_logs_actionable_message_and_retries_with_capped_backoff(
    monkeypatch, caplog
):
    http = _SequenceHttp([_mismatch(), _mismatch(), _mismatch(), _Resp(201, {})])
    worker = TTSWorker(
        _settings(), runner=_StubRunner(), http=http, redis_client=_Redis()
    )
    worker.register_backoff_initial = 1.0
    worker.register_backoff_max = 4.0
    sleeps: list[float] = []
    monkeypatch.setattr("worker.tts.worker.time.sleep", sleeps.append)
    caplog.set_level(logging.ERROR, logger="worker.tts")

    # max_jobs=0 still registers; the process stays alive through refusals
    # instead of crashing into a Docker restart loop.
    worker.run(max_jobs=0)

    assert sleeps == [1.0, 2.0, 4.0]
    register_calls = [
        c for c in http.calls if c[1].endswith("/workers/register")
    ]
    assert len(register_calls) == 4
    messages = "\n".join(r.message for r in caplog.records)
    assert "needs queue 'convert'" in messages
    assert "allowed_queues=['prep']" in messages
    assert "effective_queues=['prep']" in messages
    assert "Fix:" in messages
    assert "Retrying registration" in messages


def test_non_queue_409_message_surfaces_node_state():
    message = _registration_refused_message(
        "tts",
        "local",
        _Resp(
            409,
            {
                "error": {
                    "code": "invalid_state",
                    "message": "worker registration refused for this node state",
                    "details": {"state": "draining"},
                }
            },
        ),
    )
    assert "worker registration refused for this node state" in message
    assert "node state: draining" in message


def test_register_non_409_still_raises():
    http = _SequenceHttp([_Resp(401, {"error": {"message": "unauthorized"}})])
    worker = TTSWorker(
        _settings(), runner=_StubRunner(), http=http, redis_client=_Redis()
    )
    with pytest.raises(RuntimeError, match="HTTP 401"):
        worker.register()


def test_queue_mismatch_is_typed_refusal():
    http = _SequenceHttp([_mismatch()])
    worker = TTSWorker(
        _settings(), runner=_StubRunner(), http=http, redis_client=_Redis()
    )
    with pytest.raises(WorkerRegistrationRefused, match="needs queue 'convert'"):
        worker.register()
