"""#303: nodes hold no TTS API or default recipe image config.

The coordinator owns TTS endpoints and resolves recipes at claim time, so the
supervisor neither reads a `tts_api:` block nor injects TTS_API_* or
DEFAULT_RECIPE_IMAGE into the TTS worker.
"""

from pathlib import Path

from supervisor.config import load_settings
from supervisor.coordinator_client import CoordinatorClient
from supervisor.docker_manager import DockerManager, ProbeRunner


class _StubRunner(ProbeRunner):
    def __init__(self):
        self.runs = []
        self.running_containers = set()

    def running(self, name: str) -> bool:
        return name in self.running_containers

    def start_worker(self, name, image, env, gpu, volumes, extra_devices):
        self.runs.append((name, image, env))
        self.running_containers.add(name)

    def stop_worker(self, name: str) -> None:
        self.running_containers.discard(name)


def test_supervisor_config_ignores_legacy_tts_api_and_recipe_image(tmp_path: Path, monkeypatch):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text(
        "node:\n  id: n1\n"
        "tts_api:\n  base_url: http://tts:8080/v1\n  api_key: secret\n"
        "docker:\n  images:\n    recipe: audiobook-recipe-michael-cosyvoice:local\n"
    )
    for var in ("TTS_API_BASE_URL", "TTS_API_KEY", "TTS_API_MODEL", "TTS_API_VOICE", "RECIPE_IMAGE"):
        monkeypatch.delenv(var, raising=False)
    settings = load_settings(cfg)
    assert not hasattr(settings, "tts_api_base_url")
    assert not hasattr(settings, "recipe_image")


def test_manager_does_not_inject_tts_api_or_default_recipe_image(tmp_path: Path):
    cfg = tmp_path / "supervisor.yaml"
    cfg.write_text(
        "node:\n  id: n1\n"
        "coordinator:\n  url: http://c/api/v1\n  api_key: k\n"
        "docker:\n  images:\n    tts: audiobook-worker-tts:local\n"
    )
    settings = load_settings(cfg)
    client = CoordinatorClient(settings)
    runner = _StubRunner()
    manager = DockerManager(settings, runner, client)
    manager.start_worker("tts")
    name, image, env = runner.runs[0]
    assert name == "audiobook-worker-tts"
    assert "DEFAULT_RECIPE_IMAGE" not in env
    assert not any(key.startswith("TTS_API_") for key in env)
