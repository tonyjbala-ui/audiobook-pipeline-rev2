import socket
import subprocess
from pathlib import Path

import pytest
import yaml

import cli.flows as flows
from cli.flows import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_PRECONDITION,
    EXIT_REBOOT,
    _node_task,
    apply_node,
    coordinator_packages,
    install_coordinator,
    install_node,
    install_standalone,
    invite_node,
    node_packages,
    render_node_env,
    uninstall_coordinator,
    uninstall_node,
    update_role,
)
from cli.hosts import CommandRunner, linux_paths
from cli.policy import PolicyError, validate_api_url, validate_redis_advertise
from cli.state import parse_env
from cli.hosts import MemoryHost


class FakeApi:
    def __init__(self, coordinator_id="coord-fixed", health_id=None):
        self.coordinator_id = coordinator_id
        self.health_id = coordinator_id if health_id is None else health_id
        self.node_key = "node-secret"
        self.calls = []

    def health(self, url):
        self.calls.append(("health", url))
        return {"coordinator_id": self.health_id}

    def invite(self, url, operator_key, body):
        self.calls.append(("invite", body["node_id"]))
        return {"node_api_key": self.node_key, "coordinator_id": self.coordinator_id, "node_id": body["node_id"]}

    def patch_node(self, url, operator_key, node_id, body):
        self.calls.append(("patch_node", node_id, body))
        return {"node_id": node_id, **body}

    def drain(self, url, operator_key, node_id):
        self.calls.append(("drain", node_id))

    def delete(self, url, operator_key, node_id):
        self.calls.append(("delete", node_id))


def coordinator_state():
    return {
        "api_url": "http://127.0.0.1:8000/api/v1",
        "redis_bind": "127.0.0.1",
        "redis_advertise": "127.0.0.1",
        "coordinator_id": "coord-fixed",
        "operator_api_key": "",
        "s3_endpoint": "",
    }


def node_state(**overrides):
    base = {
        "node_id": "prep-1",
        "coordinator_url": "http://10.0.0.5:8000/api/v1",
        "coordinator_id": "coord-fixed",
        "node_api_key": "node-secret",
        "operator_api_key": "operator-secret",
        "queues": ["prep"],
        "working_hours": {"enabled": True, "start": "22:00", "end": "08:00", "timezone": "UTC"},
        "redis": {"host": "10.0.0.5", "port": 6379, "password": "redis-secret"},
        "probe_image": "audiobook-probe:dev",
    }
    base.update(overrides)
    return base


def test_coordinator_install_hides_the_operator_key_and_is_stable():
    host = MemoryHost()
    messages = []
    first = install_coordinator(host, coordinator_state(), messages)
    assert first["code"] == EXIT_OK and first["changed"] is True
    env = host.read(linux_paths()["coordinator_env"])
    assert "API_KEY_OPERATOR=" in env
    secret = parse_env(env)["API_KEY_OPERATOR"]
    assert secret not in " ".join(messages)
    assert linux_paths()["coordinator_unit"] in host.units
    # MemoryHost defaults to a ready native Docker + Compose host (#349).
    assert host.packages == []
    unit = host.units[linux_paths()["coordinator_unit"]]
    assert "docker compose -f /opt/audiobook/coordinator/docker-compose.dev.yml up -d" in unit
    assert "coordinator.main" not in unit
    assert "venv" not in unit
    installed = host.read(linux_paths()["coordinator_prefix"] + "/docker-compose.dev.yml")
    assert "image: redis:7" in installed
    assert "image: postgres:16" in installed
    assert "dockerfile: coordinator.Dockerfile" in installed
    # #293: default loopback state keeps the API loopback-only.
    assert '- "127.0.0.1:8000:8000"' in installed
    # #146: the Dockerfile COPYs schemas into the image; the installed prefix
    # must carry it or the installed-path image build fails on COPY schemas.
    assert host.read(linux_paths()["coordinator_prefix"] + "/schemas/job.json")
    acme = coordinator_state()
    acme["tls"] = {"mode": "acme"}
    assert "certbot" not in host.packages
    again = install_coordinator(host, coordinator_state(), [])
    assert again["changed"] is False
    assert parse_env(host.read(linux_paths()["coordinator_env"]))["API_KEY_OPERATOR"] == secret


def test_coordinator_install_binds_api_to_advertised_host():
    """#293: the API port follows the api_url host, like the Redis bind."""
    host = MemoryHost()
    remote = coordinator_state()
    remote["api_url"] = "http://10.0.0.5:8000/api/v1"
    remote["redis_bind"] = "10.0.0.5"
    assert install_coordinator(host, remote, [])["changed"] is True
    installed = host.read(linux_paths()["coordinator_prefix"] + "/docker-compose.dev.yml")
    assert '- "10.0.0.5:8000:8000"' in installed
    assert '- "127.0.0.1:8000:8000"' not in installed
    assert '- "10.0.0.5:6379:6379"' in installed


def test_node_apply_restarts_only_when_hours_change():
    host = MemoryHost(ips=["10.0.0.5"])
    api = FakeApi()
    assert apply_node(host, node_state(), api, [])["changed"] is True
    assert host.restarts == []
    same = apply_node(host, node_state(), api, [])
    assert same["changed"] is False
    assert host.restarts == []
    changed = node_state(working_hours={"enabled": True, "start": "21:00", "end": "07:00", "timezone": "UTC"})
    assert apply_node(host, changed, api, [])["changed"] is True
    assert host.restarts == ["audiobook-supervisor.service"]


def _update_source_tree(tmp_path: Path) -> Path:
    """A minimal repo-like checkout for update_role tests."""
    (tmp_path / "cli").mkdir()
    (tmp_path / "cli" / "flows.py").write_text("# cli\n")
    (tmp_path / "coordinator").mkdir()
    (tmp_path / "coordinator" / "main.py").write_text("MAIN = 'new'\n")
    (tmp_path / "supervisor").mkdir()
    (tmp_path / "supervisor" / "__init__.py").write_text("")
    (tmp_path / "supervisor" / "supervisor.py").write_text("SUPERVISOR = 'new'\n")
    (tmp_path / "worker").mkdir()
    (tmp_path / "worker" / "__init__.py").write_text("")
    (tmp_path / "worker" / "prep.py").write_text("PREP = 'new'\n")
    # #126: the shared package-contract module ships beside coordinator/ and worker/.
    (tmp_path / "package_contract").mkdir()
    (tmp_path / "package_contract" / "__init__.py").write_text("")
    (tmp_path / "package_contract" / "contract.py").write_text("CONTRACT = 'new'\n")
    (tmp_path / "recipe").mkdir()
    (tmp_path / "recipe" / "voice.txt").write_text("voice\n")
    (tmp_path / "recipe" / "voices").mkdir()
    (tmp_path / "recipe" / "voices" / "Michael.wav").write_bytes(b"RIFF\x00\x00fake-wav-bytes\xff\xfe")
    (tmp_path / "deploy").mkdir()
    for name in (
        "coordinator.Dockerfile",
        "supervisor.Dockerfile",
        "worker-prep.Dockerfile",
        "worker-tts.Dockerfile",
        "recipe-michael-cosyvoice.Dockerfile",
        "recipe-ggardner-indextts.Dockerfile",
        "recipe-openai-tts.Dockerfile",
        "probe.Dockerfile",
        "build-images.sh",
    ):
        (tmp_path / "deploy" / name).write_text(f"# {name}\n")
    return tmp_path


def _fake_docker_run(calls: list, *, container_image: str, built_image: str):
    """Record deploy commands and answer the docker inspect/images queries."""

    def run(argv):
        calls.append(argv)
        if "inspect" in argv and "--format" in argv:
            image = container_image if argv[1] == "inspect" else built_image
            return subprocess.CompletedProcess(argv, 0, stdout=image + "\n", stderr="")
        if "ps" in argv and "-q" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout="container-id\n", stderr="")
        if "images" in argv and "-q" in argv:
            return subprocess.CompletedProcess(argv, 0, stdout=built_image + "\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    return run


def test_update_coordinator_deploys_the_nested_package_and_verifies(monkeypatch, tmp_path):
    host = MemoryHost()
    install_coordinator(host, coordinator_state(), [])
    prefix = linux_paths()["coordinator_prefix"]
    compose = prefix + "/docker-compose.dev.yml"
    # Flat-rsync residue from the #53 incident: a stale copy at the top level.
    host.write(prefix + "/main.py", "MAIN = 'stale'\n")
    host.write(prefix + "/config/coordinator.yaml", "operator: edited\n")
    before_env = host.read(linux_paths()["coordinator_env"])
    before_compose = host.read(compose)
    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "rev" + "a" * 40)
    calls: list = []
    monkeypatch.setattr(
        flows, "_run",
        _fake_docker_run(calls, container_image="sha256:" + "a" * 64, built_image="a" * 64),
    )
    messages = []
    result = update_role(host, str(_update_source_tree(tmp_path)), "coordinator", messages)
    assert result["code"] == EXIT_OK and result["changed"] is True
    # The package landed in the nested dir the build context reads; the flat
    # residue is untouched (its cleanup is a separate decision).
    assert host.read(prefix + "/coordinator/main.py") == "MAIN = 'new'\n"
    assert host.read(prefix + "/main.py") == "MAIN = 'stale'\n"
    assert host.read(prefix + "/REVISION") == "rev" + "a" * 40
    assert host.read(prefix + "/coordinator.Dockerfile") == "# coordinator.Dockerfile\n"
    assert host.read(prefix + "/recipe/voice.txt") == "voice\n"
    # Runtime state owned by install/apply is untouched.
    assert host.read(linux_paths()["coordinator_env"]) == before_env
    assert host.read(compose) == before_compose
    assert host.read(prefix + "/config/coordinator.yaml") == "operator: edited\n"
    assert prefix + "/MARKER" not in host.files
    assert any("coordinator updated" in line for line in messages)
    # Build, force-recreate, then image-verify — in that order (#53).
    build_cmd = ["docker", "compose", "-f", compose, "build", "coordinator"]
    up_cmd = ["docker", "compose", "-f", compose, "up", "-d", "--force-recreate", "coordinator"]
    assert build_cmd in calls
    assert up_cmd in calls
    assert calls.index(up_cmd) > calls.index(build_cmd)
    assert any("inspect" in argv and argv[1] == "inspect" for argv in calls)


def test_update_coordinator_fails_when_the_image_does_not_match(monkeypatch, tmp_path):
    host = MemoryHost()
    install_coordinator(host, coordinator_state(), [])
    before_revision = host.read(linux_paths()["coordinator_prefix"] + "/REVISION")
    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "rev" + "a" * 40)
    calls: list = []
    monkeypatch.setattr(
        flows, "_run",
        _fake_docker_run(calls, container_image="sha256:" + "b" * 64, built_image="a" * 64),
    )
    messages = []
    result = update_role(host, str(_update_source_tree(tmp_path)), "coordinator", messages)
    assert result["code"] == EXIT_FAILED and result["changed"] is True
    assert any("does not match" in line for line in messages)
    # The package synced, but REVISION still records the deployed (old) code.
    assert host.read(linux_paths()["coordinator_prefix"] + "/coordinator/main.py") == "MAIN = 'new'\n"
    assert host.read(linux_paths()["coordinator_prefix"] + "/REVISION") == before_revision


def test_update_node_syncs_restarts_and_keeps_operator_config(monkeypatch, tmp_path):
    host = MemoryHost(ips=["10.0.0.5"])
    install_node(host, node_state(), FakeApi(), [])
    prefix = linux_paths()["node_prefix"]
    unit = linux_paths()["node_unit"]
    # Operator-edited runtime config that update must never clobber.
    host.write(prefix + "/config/supervisor.yaml", "llm:\n  base_url: http://127.0.0.1:8081/v1\n")
    before_env = host.read(linux_paths()["node_env"])
    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "rev" + "a" * 40)
    calls: list = []
    monkeypatch.setattr(
        flows, "_run",
        _fake_docker_run(calls, container_image="sha256:" + "a" * 64, built_image="a" * 64),
    )
    messages = []
    result = update_role(host, str(_update_source_tree(tmp_path)), "node", messages)
    assert result["code"] == EXIT_OK and result["changed"] is True
    # supervisor/ nested; worker/ and recipe/ flat (#53).
    assert host.read(prefix + "/supervisor/supervisor.py") == "SUPERVISOR = 'new'\n"
    assert host.read(prefix + "/worker/prep.py") == "PREP = 'new'\n"
    assert host.read(prefix + "/recipe/voice.txt") == "voice\n"
    # Binary voice assets must survive the prefix copy byte-identical (#91).
    # The \xff\xfe tail makes the fake wav genuinely non-UTF-8, so the copy
    # must take the bytes path (a decodeable fake would exercise nothing).
    assert host.files[prefix + "/recipe/voices/Michael.wav"] == b"RIFF\x00\x00fake-wav-bytes\xff\xfe"
    for name in (
        "supervisor.Dockerfile",
        "worker-prep.Dockerfile",
        "worker-tts.Dockerfile",
        "recipe-michael-cosyvoice.Dockerfile",
        "recipe-ggardner-indextts.Dockerfile",
        "recipe-openai-tts.Dockerfile",
        "probe.Dockerfile",
        "build-images.sh",
    ):
        assert host.read(prefix + "/" + name) == f"# {name}\n"
    assert host.read(prefix + "/REVISION") == "rev" + "a" * 40
    assert host.read(linux_paths()["node_env"]) == before_env
    supervisor_yaml = host.read(prefix + "/config/supervisor.yaml")
    assert supervisor_yaml is not None and "8081" in supervisor_yaml
    assert host.restarts == [unit]
    assert any("node updated" in line for line in messages)
    assert any("heartbeat" in line for line in messages)


def test_update_coordinator_syncs_package_contract_for_image_build(monkeypatch, tmp_path):
    # #126: coordinator.Dockerfile COPYs package_contract (admission imports
    # it); the installed compose builds with context = the prefix, so the
    # update must sync the tree into the prefix, not just coordinator/.
    host = MemoryHost()
    install_coordinator(host, coordinator_state(), [])
    prefix = linux_paths()["coordinator_prefix"]
    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "rev" + "a" * 40)
    calls: list = []
    monkeypatch.setattr(
        flows, "_run",
        _fake_docker_run(calls, container_image="sha256:" + "a" * 64, built_image="a" * 64),
    )
    result = update_role(host, str(_update_source_tree(tmp_path)), "coordinator", [])
    assert result["code"] == EXIT_OK
    assert host.read(prefix + "/package_contract/contract.py") == "CONTRACT = 'new'\n"


def test_update_node_syncs_package_contract(monkeypatch, tmp_path):
    # #126: worker-prep.Dockerfile COPYs package_contract (the prep worker
    # imports build_manifest); build-images.sh builds with CONTEXT = the
    # prefix, so the node update must sync the tree there too.
    host = MemoryHost(ips=["10.0.0.5"])
    install_node(host, node_state(), FakeApi(), [])
    prefix = linux_paths()["node_prefix"]
    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "rev" + "a" * 40)
    calls: list = []
    monkeypatch.setattr(
        flows, "_run",
        _fake_docker_run(calls, container_image="sha256:" + "a" * 64, built_image="a" * 64),
    )
    result = update_role(host, str(_update_source_tree(tmp_path)), "node", [])
    assert result["code"] == EXIT_OK
    assert host.read(prefix + "/package_contract/contract.py") == "CONTRACT = 'new'\n"


def test_install_syncs_package_contract_for_both_roles():
    # #126: fresh installs must carry package_contract as well — the
    # coordinator image imports it (admission gate) and the prep worker
    # imports it (manifest build). Uses the real repo root via _repo_root().
    coord = MemoryHost()
    install_coordinator(coord, coordinator_state(), [])
    cprefix = linux_paths()["coordinator_prefix"]
    assert cprefix + "/package_contract/contract.py" in coord.files
    assert cprefix + "/recipe/openai-tts/recipe.yaml" in coord.files
    node = MemoryHost(ips=["10.0.0.5"])
    install_node(node, node_state(), FakeApi(), [])
    nprefix = linux_paths()["node_prefix"]
    assert nprefix + "/package_contract/contract.py" in node.files


def test_update_node_reports_a_unit_restart_failure(monkeypatch, tmp_path):
    class RestartFails(MemoryHost):
        def restart(self, name):
            raise RuntimeError("start-pre operation timed out")

    host = RestartFails(ips=["10.0.0.5"])
    install_node(host, node_state(), FakeApi(), [])
    before_revision = host.read(linux_paths()["node_prefix"] + "/REVISION")
    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "rev" + "a" * 40)
    calls: list = []
    monkeypatch.setattr(
        flows, "_run",
        _fake_docker_run(calls, container_image="sha256:" + "a" * 64, built_image="a" * 64),
    )
    messages = []
    result = update_role(host, str(_update_source_tree(tmp_path)), "node", messages)
    assert result["code"] == EXIT_FAILED
    assert any("timed out" in line for line in messages)
    # Files were synced before the restart failed, so a rerun is safe — but
    # REVISION still records the deployed (old) code.
    assert host.read(linux_paths()["node_prefix"] + "/supervisor/supervisor.py") == "SUPERVISOR = 'new'\n"
    assert host.read(linux_paths()["node_prefix"] + "/REVISION") == before_revision


def test_update_node_retries_the_container_inspect(monkeypatch, tmp_path):
    host = MemoryHost(ips=["10.0.0.5"])
    install_node(host, node_state(), FakeApi(), [])
    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "rev" + "a" * 40)
    state = {"inspects": 0}

    def run(argv):
        if "inspect" in argv and argv[1] == "inspect":
            state["inspects"] += 1
            if state["inspects"] == 1:
                return subprocess.CompletedProcess(argv, 1, stdout="", stderr="No such object")
            return subprocess.CompletedProcess(argv, 0, stdout="sha256:" + "a" * 64 + "\n", stderr="")
        if "inspect" in argv and argv[1] == "image":
            return subprocess.CompletedProcess(argv, 0, stdout="a" * 64 + "\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(flows, "_run", run)
    result = update_role(host, str(_update_source_tree(tmp_path)), "node", [])
    assert result["code"] == EXIT_OK
    assert state["inspects"] >= 2
    assert host.read(linux_paths()["node_prefix"] + "/REVISION") == "rev" + "a" * 40


def test_update_node_fails_when_the_container_never_appears(monkeypatch, tmp_path):
    host = MemoryHost(ips=["10.0.0.5"])
    install_node(host, node_state(), FakeApi(), [])
    monkeypatch.setattr(flows, "_git_revision", lambda cwd: "rev" + "a" * 40)
    monkeypatch.setattr(flows, "_VERIFY_WAIT_SECONDS", 0.0)

    def run(argv):
        if "inspect" in argv and argv[1] == "inspect":
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="No such object")
        if "inspect" in argv and argv[1] == "image":
            return subprocess.CompletedProcess(argv, 0, stdout="a" * 64 + "\n", stderr="")
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(flows, "_run", run)
    messages = []
    result = update_role(host, str(_update_source_tree(tmp_path)), "node", messages)
    assert result["code"] == EXIT_FAILED
    assert any("missing after restart" in line for line in messages)


def test_update_refuses_windows_non_root_bad_source_and_uninstalled(tmp_path):
    source = str(_update_source_tree(tmp_path))
    windows = MemoryHost(os_name="windows")
    assert update_role(windows, source, "coordinator", [])["code"] == EXIT_PRECONDITION
    non_root = MemoryHost(root=False)
    assert update_role(non_root, source, "node", [])["code"] == EXIT_PRECONDITION

    fresh = MemoryHost()
    assert update_role(fresh, source, "coordinator", [])["code"] == EXIT_PRECONDITION
    assert update_role(fresh, source, "node", [])["code"] == EXIT_PRECONDITION
    assert fresh.files == {}

    missing = tmp_path / "not-a-repo"
    missing.mkdir()
    installed = MemoryHost()
    install_coordinator(installed, coordinator_state(), [])
    before = dict(installed.files)
    result = update_role(installed, str(missing), "coordinator", [])
    assert result["code"] == EXIT_PRECONDITION
    assert installed.files == before


def test_uninstall_purge_and_local_only():
    host = MemoryHost(ips=["10.0.0.5"])
    api = FakeApi()
    install_node(host, node_state(), api, [])
    env = linux_paths()["node_env"]
    uninstall_node(host, node_state(), api, purge=False, local_only=False, messages=[])
    assert env in host.files
    assert "audiobook-supervisor.service" not in host.units
    assert ("drain", "prep-1") in api.calls
    host = MemoryHost(ips=["10.0.0.5"])
    api = FakeApi()
    install_node(host, node_state(), api, [])
    uninstall_node(host, node_state(), api, purge=True, local_only=True, messages=["keep"])
    assert env not in host.files
    assert not any(call[0] == "drain" for call in api.calls)


def test_windows_coordinator_is_refused_and_node_reboot_skips_the_task():
    assert install_coordinator(MemoryHost(os_name="windows"), coordinator_state(), [])["code"] == EXIT_PRECONDITION
    host = MemoryHost(os_name="windows", docker_ready=False, reboot_pending=True, gpu=False)
    result = install_node(host, node_state(queues=["prep"], coordinator_url="http://10.0.0.5:8000/api/v1"), FakeApi(), [])
    assert result["code"] == EXIT_REBOOT
    assert "Docker.DockerDesktop" in host.packages
    assert host.tasks == {}
    assert host.units == {}


def test_windows_node_task_and_prep_without_gpu():
    host = MemoryHost(os_name="windows", gpu=False, docker_ready=True)
    result = install_node(host, node_state(queues=["prep"]), FakeApi(), [])
    assert result["code"] == EXIT_OK
    assert "AudiobookSupervisor" in host.tasks
    assert host.tasks["AudiobookSupervisor"] == _node_task()
    assert "python.exe -m supervisor" not in host.tasks["AudiobookSupervisor"]
    assert "Python.Python.3.11" not in host.packages
    assert host.units == {}
    linux = MemoryHost(gpu=False, ips=["10.0.0.5"])
    messages = []
    # #303: GPU-less convert is allowed; the coordinator hands API endpoint
    # details at claim time instead of requiring node-level TTS config.
    allowed = install_node(linux, node_state(queues=["convert"]), FakeApi(), messages)
    assert allowed["code"] == EXIT_OK
    assert "nvidia-container-toolkit" not in linux.packages
    prep = MemoryHost(gpu=False, ips=["10.0.0.5"])
    assert install_node(prep, node_state(queues=["prep"]), FakeApi(), [])["code"] == EXIT_OK
    assert "nvidia-container-toolkit" not in prep.packages
    assert prep.packages == []
    node_unit = prep.units["audiobook-supervisor.service"]
    assert "/var/run/docker.sock" in node_unit
    assert "TimeoutStartSec=1800" in node_unit
    assert "venv" not in node_unit
    assert "--gpus" not in node_unit
    assert "python3" not in prep.packages


def test_non_root_writes_nothing():
    host = MemoryHost(root=False)
    assert install_coordinator(host, coordinator_state(), [])["code"] == EXIT_PRECONDITION
    assert host.files == {}


def test_node_install_refuses_wrong_coordinator_id():
    host = MemoryHost(ips=["10.0.0.5"])
    api = FakeApi(health_id="other")
    result = install_node(host, node_state(), api, [])
    assert result["code"] == EXIT_PRECONDITION
    assert api.calls == [("health", "http://10.0.0.5:8000/api/v1")]
    assert host.units == {}


def test_url_policy():
    with pytest.raises(PolicyError):
        validate_api_url("http://coordinator.example:8000/api/v1")
    with pytest.raises(PolicyError):
        validate_redis_advertise("coordinator.example", "https://coordinator.example:8000/api/v1")
    validate_api_url("http://10.0.0.5:8000/api/v1")


def test_invite_payload():
    api = FakeApi()
    payload = invite_node(api, "http://10.0.0.5:8000/api/v1", "operator-secret", "gpu-study", ["convert"], "10.0.0.5", 6379, "redis-secret")
    assert payload["coordinator_id"] == "coord-fixed"
    assert payload["coordinator_url"].startswith("http://10.0.0.5")
    assert payload["redis"] == {"host": "10.0.0.5", "port": 6379, "password": "redis-secret"}
    assert payload["node_api_key"] == "node-secret"


def test_coordinator_install_binds_redis_to_the_state_file():
    host = MemoryHost()
    state = coordinator_state()
    state["redis_bind"] = "10.0.0.5"
    state["redis_advertise"] = "10.0.0.5"
    install_coordinator(host, state, [])
    compose = host.read(linux_paths()["coordinator_prefix"] + "/docker-compose.dev.yml")
    assert '"10.0.0.5:6379:6379"' in compose
    assert '"127.0.0.1:6379:6379"' not in compose


# --- #146 reboot tolerance: enableable units + restart policies ------------


def test_generated_coordinator_unit_is_enableable_and_boot_ordered():
    host = MemoryHost()
    assert install_coordinator(host, coordinator_state(), [])["code"] == EXIT_OK
    unit = host.units[linux_paths()["coordinator_unit"]]
    # RealHost.install_unit ends with `systemctl enable --now`, which fails
    # without an [Install] section, and a reboot only re-runs the unit when
    # WantedBy=multi-user.target is present.
    assert "[Install]" in unit
    assert "WantedBy=multi-user.target" in unit
    # Cold boot must order the compose start after the docker daemon.
    assert "After=docker.service network-online.target" in unit
    assert "Requires=docker.service" in unit


def test_generated_node_unit_is_enableable_and_boot_ordered():
    host = MemoryHost(gpu=False, ips=["10.0.0.5"])
    assert install_node(host, node_state(queues=["prep"]), FakeApi(), [])["code"] == EXIT_OK
    unit = host.units["audiobook-supervisor.service"]
    assert "[Install]" in unit
    assert "WantedBy=multi-user.target" in unit
    assert "After=docker.service network-online.target" in unit
    assert "Requires=docker.service" in unit
    # #192: an unexpected exit must not leave the unit failed until a human
    # notices. systemd is the last-resort restart after the in-process retries.
    assert "Restart=always" in unit
    assert "RestartSec=10" in unit
    # The ExecStartPre chain is the cold-boot rebuild path (#146); the new
    # sections must not have disturbed it.
    for step in (
        "record-hardware.sh",
        "supervisor.Dockerfile",
        "build-images.sh",
        "docker rm -f audiobook-supervisor",
    ):
        assert step in unit


def test_installed_compose_stack_carries_unless_stopped_restart_policies():
    host = MemoryHost()
    assert install_coordinator(host, coordinator_state(), [])["code"] == EXIT_OK
    installed = host.read(linux_paths()["coordinator_prefix"] + "/docker-compose.dev.yml")
    assert isinstance(installed, str)
    compose = yaml.safe_load(installed)
    services = compose["services"]
    for name in ("redis", "postgres", "coordinator"):
        assert services[name]["restart"] == "unless-stopped", name


def test_standalone_invites_a_local_node_and_checks_its_key():
    host = MemoryHost(gpu=False)
    api = FakeApi()
    state = coordinator_state()
    state.update({
        "node_id": "local",
        "queues": ["prep"],
        "probe_image": "audiobook-probe:dev",
    })
    result = install_standalone(host, state, api, [])
    assert result["code"] == EXIT_OK
    assert "audiobook-coordinator.service" in host.units
    assert "audiobook-supervisor.service" in host.units
    node_env = parse_env(host.read(linux_paths()["node_env"]))
    coordinator_env = parse_env(host.read(linux_paths()["coordinator_env"]))
    assert node_env["COORDINATOR_URL"].startswith("http://127.0.0.1")
    assert node_env["REDIS_HOST"] == "127.0.0.1"
    assert node_env["API_KEY"] == "node-secret"
    assert node_env["API_KEY"] != coordinator_env["API_KEY_OPERATOR"]
    assert not any(key.startswith("LLM_") for key in node_env)
    supervisor = yaml.safe_load(host.read(linux_paths()["node_prefix"] + "/config/supervisor.yaml"))
    assert "llm" not in supervisor
    assert ("health", "http://127.0.0.1:8000/api/v1") in api.calls
    # Standalone install must align working_hours and allowed_queues with the
    # state file even if the node row already existed.
    patch_calls = [c for c in api.calls if c[0] == "patch_node"]
    assert len(patch_calls) == 1
    _, patched_id, patched_body = patch_calls[0]
    assert patched_id == "local"
    assert patched_body["allowed_queues"] == ["prep"]
    assert patched_body["working_hours"] == {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}


def test_standalone_flow_defaults_to_prep_convert_when_state_omits_queues():
    host = MemoryHost(gpu=False)
    api = FakeApi()
    state = coordinator_state()
    state.update({"node_id": "local", "probe_image": "audiobook-probe:dev"})
    result = install_standalone(host, state, api, [])
    assert result["code"] == EXIT_OK
    patch_calls = [c for c in api.calls if c[0] == "patch_node"]
    assert patch_calls[0][2]["allowed_queues"] == ["prep", "convert"]


def test_standalone_flow_preserves_explicit_prep_only_queues():
    host = MemoryHost(gpu=False)
    api = FakeApi()
    state = coordinator_state()
    state.update({
        "node_id": "local",
        "queues": ["prep"],
        "probe_image": "audiobook-probe:dev",
    })
    result = install_standalone(host, state, api, [])
    assert result["code"] == EXIT_OK
    patch_calls = [c for c in api.calls if c[0] == "patch_node"]
    assert patch_calls[0][2]["allowed_queues"] == ["prep"]


def test_standalone_gpu_less_node_env_carries_skip_and_no_tts_api():
    host = MemoryHost(gpu=False)
    api = FakeApi()
    state = coordinator_state()
    state.update({
        "node_id": "local",
        "queues": ["prep", "convert"],
        "probe_image": "audiobook-probe:dev",
        "gpu_images": False,
    })
    result = install_standalone(host, state, api, [])
    assert result["code"] == EXIT_OK
    node_env = parse_env(host.read(linux_paths()["node_env"]))
    assert node_env["AUDIOBOOK_SKIP_GPU_IMAGES"] == "1"
    assert not any(key.startswith("TTS_API_") for key in node_env)


def test_standalone_installs_without_llm_config():
    host = MemoryHost(gpu=False)
    api = FakeApi()
    state = coordinator_state()
    state.update({
        "node_id": "local",
        "queues": ["prep"],
        "probe_image": "audiobook-probe:dev",
    })
    messages = []
    result = install_standalone(host, state, api, messages)
    assert result["code"] == EXIT_OK
    node_env = parse_env(host.read(linux_paths()["node_env"]))
    assert not any(key.startswith("LLM_") for key in node_env)
    supervisor = yaml.safe_load(host.read(linux_paths()["node_prefix"] + "/config/supervisor.yaml"))
    assert "llm" not in supervisor
    assert ("health", "http://127.0.0.1:8000/api/v1") in api.calls


def test_node_install_ignores_legacy_llm_and_writes_no_llm_config():
    host = MemoryHost(ips=["10.0.0.5"])
    state = node_state(
        llm={
            "base_url": "http://127.0.0.1:8080/v1",
            "api_key": "secret-llm",
            "model": "local-model",
            "slots": 8,
            "timeout_seconds": 90,
        }
    )
    assert install_node(host, state, FakeApi(), [])["code"] == EXIT_OK
    prefix = linux_paths()["node_prefix"]
    supervisor = yaml.safe_load(host.read(prefix + "/config/supervisor.yaml"))
    prep = yaml.safe_load(host.read(prefix + "/config/worker-prep.yaml"))
    tts = yaml.safe_load(host.read(prefix + "/config/worker-tts.yaml"))
    assert "llm" not in supervisor
    assert "llm" not in prep
    assert "llm" not in tts
    env = parse_env(host.read(linux_paths()["node_env"]))
    assert not any(key.startswith("LLM_") for key in env)


def test_node_install_succeeds_without_declared_llm_base_url():
    host = MemoryHost(ips=["10.0.0.5"])
    messages = []
    result = install_node(host, node_state(llm={}), FakeApi(), messages)
    assert result["code"] == EXIT_OK
    assert result["changed"] is True
    assert linux_paths()["node_unit"] in host.units
    env = parse_env(host.read(linux_paths()["node_env"]))
    assert not any(key.startswith("LLM_") for key in env)


def test_node_install_ignores_legacy_yaml_llm_block():
    host = MemoryHost(ips=["10.0.0.5"])
    install_node(host, node_state(), FakeApi(), [])
    prefix = linux_paths()["node_prefix"]
    host.write(prefix + "/config/supervisor.yaml", "llm:\n  base_url: http://127.0.0.1:8082/v1\n")
    result = install_node(host, node_state(llm={}), FakeApi(), [])
    assert result["code"] == EXIT_OK
    env = parse_env(host.read(linux_paths()["node_env"]))
    assert not any(key.startswith("LLM_") for key in env)


def test_node_install_does_not_probe_llm_endpoint(monkeypatch):
    seen = []
    monkeypatch.setattr(flows, "probe_llm_endpoint", lambda url, timeout=2.0: seen.append(url) or True)
    host = MemoryHost(ips=["10.0.0.5"])
    result = install_node(host, node_state(), FakeApi(), [])
    assert result["code"] == EXIT_OK
    assert seen == []
    assert linux_paths()["node_unit"] in host.units


def test_packages_follow_detected_host_state():
    fresh = MemoryHost(docker_ready=False, compose_ready=False, gpu=False)
    assert coordinator_packages({}, fresh) == ["docker-ce", "docker-compose-plugin"]
    assert coordinator_packages({"tls": {"mode": "acme"}}, fresh) == [
        "docker-ce",
        "docker-compose-plugin",
    ]
    native = MemoryHost(docker_ready=True, compose_ready=True, gpu=False)
    assert coordinator_packages({}, native) == []
    desktop = MemoryHost(
        docker_ready=True, compose_ready=True, docker_desktop_wsl2=True, gpu=False
    )
    assert coordinator_packages({}, desktop) == []
    # A Docker-ready host can still lack the Compose plugin: docker info
    # succeeding does not prove `docker compose` works.
    no_compose = MemoryHost(docker_ready=True, compose_ready=False, gpu=False)
    assert coordinator_packages({}, no_compose) == ["docker-compose-plugin"]
    assert node_packages({"queues": ["prep"]}, no_compose, False) == (
        EXIT_OK,
        ["docker-compose-plugin"],
    )

    prep_code, prep_packages = node_packages(
        {"queues": ["prep"]}, MemoryHost(docker_ready=False, gpu=False), False
    )
    assert prep_code == EXIT_OK
    assert prep_packages == ["docker-ce", "docker-compose-plugin"]
    convert_code, convert_packages = node_packages(
        {"queues": ["convert"]}, MemoryHost(docker_ready=False, gpu=True), False
    )
    assert convert_code == EXIT_OK
    assert convert_packages == [
        "docker-ce",
        "docker-compose-plugin",
        "nvidia-container-toolkit",
    ]
    assert "python3" not in convert_packages
    ready_code, ready_packages = node_packages({"queues": ["prep"]}, MemoryHost(os_name="windows", docker_ready=True, gpu=False), True)
    assert ready_code == EXIT_OK
    assert ready_packages == []
    missing = MemoryHost(os_name="windows", docker_ready=False, gpu=False)
    missing_code, missing_packages = node_packages({"queues": ["prep"]}, missing, True)
    assert missing_code == EXIT_OK
    assert missing_packages == ["Docker.DockerDesktop"]


def test_toolkit_check_is_decoupled_from_docker_ready():
    # Docker ready, toolkit missing: still install the toolkit on a convert node.
    ready_without_toolkit = MemoryHost(
        docker_ready=True,
        compose_ready=True,
        gpu=True,
        nvidia_toolkit_ready=False,
    )
    code, packages = node_packages(
        {"queues": ["convert"]}, ready_without_toolkit, False
    )
    assert code == EXIT_OK
    assert packages == ["nvidia-container-toolkit"]
    # Toolkit present: no package even on a fresh Docker-absent node.
    toolkit_present = MemoryHost(
        docker_ready=True,
        compose_ready=True,
        gpu=True,
        nvidia_toolkit_ready=True,
    )
    assert node_packages({"queues": ["convert"]}, toolkit_present, False) == (
        EXIT_OK,
        [],
    )
    # Prep-only node never asks for the toolkit.
    assert node_packages({"queues": ["prep"]}, ready_without_toolkit, False) == (
        EXIT_OK,
        [],
    )


def test_fresh_host_coordinator_installs_docker_repo_packages():
    host = MemoryHost(docker_ready=False, compose_ready=False, gpu=False)
    assert install_coordinator(host, coordinator_state(), [])["code"] == EXIT_OK
    assert host.packages == ["docker-ce", "docker-compose-plugin"]


def test_desktop_wsl2_host_skips_docker_packages_and_uses_wants():
    host = MemoryHost(
        docker_ready=True,
        compose_ready=True,
        docker_desktop_wsl2=True,
        gpu=False,
    )
    assert install_coordinator(host, coordinator_state(), [])["code"] == EXIT_OK
    assert host.packages == []
    unit = host.units[linux_paths()["coordinator_unit"]]
    assert "After=docker.service network-online.target" in unit
    assert "Wants=docker.service network-online.target" in unit
    assert "Requires=docker.service" not in unit

    node = MemoryHost(
        docker_ready=True,
        compose_ready=True,
        docker_desktop_wsl2=True,
        gpu=False,
        ips=["10.0.0.5"],
    )
    assert install_node(node, node_state(queues=["prep"]), FakeApi(), [])["code"] == EXIT_OK
    assert node.packages == []
    node_unit = node.units["audiobook-supervisor.service"]
    assert "Wants=docker.service network-online.target" in node_unit
    assert "Requires=docker.service" not in node_unit


def test_linux_package_command_is_apt():
    seen = []
    runner = CommandRunner(run=lambda argv: seen.append(argv))
    runner.os_name = "linux"
    runner.install_packages(["redis-server", "postgresql"])
    assert seen == [["apt-get", "install", "-y", "redis-server", "postgresql"]]


def test_coordinator_uninstall_keeps_env_unless_purged():
    host = MemoryHost()
    install_coordinator(host, coordinator_state(), [])
    uninstall_coordinator(host, purge=False, messages=[])
    assert linux_paths()["coordinator_env"] in host.files
    assert "audiobook-coordinator.service" not in host.units
    uninstall_coordinator(host, purge=True, messages=[])
    assert linux_paths()["coordinator_env"] not in host.files


def test_gpu_less_convert_node_is_allowed_without_node_endpoint_config():
    state = {"queues": ["prep", "convert"]}
    code, packages = node_packages(state, MemoryHost(gpu=False), False)
    assert code == EXIT_OK
    assert packages == []


def test_render_node_env_sets_gpu_skip_and_no_tts_api():
    state = node_state(gpu_images=False)
    env = render_node_env(state)
    assert env["AUDIOBOOK_SKIP_GPU_IMAGES"] == "1"
    assert not any(key.startswith("TTS_API_") for key in env)
    env_gpu = render_node_env(node_state(gpu_images=True))
    assert env_gpu["AUDIOBOOK_SKIP_GPU_IMAGES"] == "0"
    assert not any(key.startswith("TTS_API_") for key in env_gpu)
