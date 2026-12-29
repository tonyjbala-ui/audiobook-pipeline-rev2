"""Distro-aware Docker package install and the fail-fast support matrix (#127).

Covers:
- ``_distro_from_release`` maps /etc/os-release content to a distro name,
  including arch derivatives (Omarchy) via ID_LIKE, and never maps a
  fedora-lineage derivative (RHEL/CentOS) to fedora.
- ``SUPPORTED_DISTROS`` is exactly the documented matrix.
- ``RealHost.install_packages`` maps the logical ``docker-ce`` name to the
  distro's real packages and uses the distro's package manager.
- install/uninstall flows accept supported distros and fail fast naming
  unsupported ones.
- deploy/README.md documents the support matrix.
"""

import subprocess
from pathlib import Path

import pytest

import cli.realhost as realhost
from cli.flows import (
    EXIT_OK,
    EXIT_PRECONDITION,
    install_coordinator,
    install_node,
    uninstall_coordinator,
    uninstall_node,
)
from cli.hosts import MemoryHost
from cli.realhost import SUPPORTED_DISTROS, RealHost, _distro_from_release

REPO_ROOT = Path(__file__).resolve().parents[2]
README = REPO_ROOT / "deploy" / "README.md"

# --- /etc/os-release fixtures ----------------------------------------------

UBUNTU_RELEASE = 'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="24.04"\n'
DEBIAN_RELEASE = 'PRETTY_NAME="Debian GNU/Linux 12 (bookworm)"\nID=debian\n'
ARCH_RELEASE = 'NAME="Arch Linux"\nID=arch\n'
FEDORA_RELEASE = 'NAME="Fedora Linux"\nID=fedora\nVERSION_ID="41"\n'
OMARCHY_RELEASE = 'NAME="Omarchy"\nID=omarchy\nID_LIKE=arch\nVERSION_ID="4.0.6"\n'
CENTOS_RELEASE = 'NAME="CentOS Stream"\nID="centos"\nID_LIKE="rhel"\n'
RHEL_RELEASE = 'NAME="Red Hat Enterprise Linux"\nID="rhel"\nID_LIKE="fedora"\n'


@pytest.mark.parametrize(
    "release,expected",
    [
        (UBUNTU_RELEASE, "ubuntu"),
        (DEBIAN_RELEASE, "debian"),
        (ARCH_RELEASE, "arch"),
        (FEDORA_RELEASE, "fedora"),
        # Omarchy declares ID_LIKE=arch; detection must land on the pacman family.
        (OMARCHY_RELEASE, "arch"),
        # CentOS/RHEL declare fedora lineage but ship their own repos; they must
        # be named as themselves (unsupported) instead of silently treated as fedora.
        (CENTOS_RELEASE, "centos"),
        (RHEL_RELEASE, "rhel"),
    ],
)
def test_distro_detection_covers_the_support_matrix(release, expected):
    assert _distro_from_release(release) == expected


def test_distro_falls_back_to_platform_when_os_release_is_missing(monkeypatch):
    assert _distro_from_release("") == ""

    class _MissingOsRelease:
        def __init__(self, *args, **kwargs):
            pass

        def exists(self):
            return False

    monkeypatch.setattr(realhost, "Path", _MissingOsRelease)
    monkeypatch.setattr(realhost.platform, "system", lambda: "Linux")
    assert realhost._distro() == "linux"


def test_supported_distros_are_the_documented_matrix():
    assert set(SUPPORTED_DISTROS) == {"debian", "ubuntu", "arch", "fedora"}


# --- RealHost.install_packages ----------------------------------------------


@pytest.fixture
def captured_runs(monkeypatch, tmp_path):
    runs = []

    def fake_run(argv, **kwargs):
        runs.append(list(argv))
        return subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(realhost.subprocess, "run", fake_run)
    # Keep repo setup inside tmp_path and avoid network access in tests.
    monkeypatch.setattr(realhost, "DOCKER_KEY_PATH", tmp_path / "docker.asc")
    monkeypatch.setattr(realhost, "DOCKER_LIST_PATH", tmp_path / "docker.list")
    monkeypatch.setattr(realhost, "NVIDIA_KEY_PATH", tmp_path / "nvidia.asc")
    monkeypatch.setattr(realhost, "NVIDIA_LIST_PATH", tmp_path / "nvidia.list")

    def fake_download(url):
        if "nvidia" in url and url.endswith(".list"):
            return b"deb https://nvidia.github.io/libnvidia-container/stable/deb/$(ARCH) /\n"
        return b"FAKEKEY\n"

    monkeypatch.setattr(realhost, "_download_bytes", fake_download)
    monkeypatch.setattr(realhost, "_apt_codename", lambda: "noble")
    return runs


def _real_host(distro, monkeypatch):
    monkeypatch.setattr(realhost, "_distro", lambda: distro)
    # Keep host detection deterministic regardless of the test machine.
    monkeypatch.setattr(realhost, "_is_wsl2", lambda: False)
    return RealHost()


@pytest.mark.parametrize("distro", ["debian", "ubuntu"])
def test_debian_family_installs_docker_ce_with_apt(distro, captured_runs, monkeypatch):
    host = _real_host(distro, monkeypatch)
    host.install_packages(["docker-ce"])
    assert ["apt-get", "install", "-y", "docker-ce"] in captured_runs


@pytest.mark.parametrize("distro", ["debian", "ubuntu"])
def test_debian_fresh_host_configures_docker_repo_before_install(
    distro, captured_runs, monkeypatch
):
    host = _real_host(distro, monkeypatch)
    host.install_packages(["docker-ce", "docker-compose-plugin"])
    repo_file = Path(realhost.DOCKER_LIST_PATH)
    key_file = Path(realhost.DOCKER_KEY_PATH)
    repo_text = repo_file.read_text()
    assert f"https://download.docker.com/linux/{distro}" in repo_text
    assert "noble stable" in repo_text
    assert f"signed-by={key_file}" in repo_text
    assert key_file.read_bytes() == b"FAKEKEY\n"
    assert repo_text.count("download.docker.com") == 1
    update_index = captured_runs.index(["apt-get", "update"])
    install_index = captured_runs.index(
        ["apt-get", "install", "-y", "docker-ce", "docker-compose-plugin"]
    )
    assert update_index < install_index

    # Rerun is idempotent: no duplicate source entry, no key rewrite, no
    # extra apt-get update.
    before_runs = list(captured_runs)
    assert host._ensure_docker_apt_repo() is False
    assert repo_file.read_text() == repo_text
    assert captured_runs == before_runs


def test_debian_fresh_gpu_host_configures_nvidia_repo(captured_runs, monkeypatch):
    host = _real_host("ubuntu", monkeypatch)
    host.install_packages(["nvidia-container-toolkit"])
    list_file = Path(realhost.NVIDIA_LIST_PATH)
    key_file = Path(realhost.NVIDIA_KEY_PATH)
    text = list_file.read_text()
    assert "nvidia.github.io/libnvidia-container" in text
    assert f"signed-by={key_file}" in text
    assert key_file.read_bytes() == b"FAKEKEY\n"
    update_index = captured_runs.index(["apt-get", "update"])
    install_index = captured_runs.index(["apt-get", "install", "-y", "nvidia-container-toolkit"])
    assert update_index < install_index
    assert host._ensure_nvidia_apt_repo() is False


def test_arch_installs_distribution_docker_with_pacman(captured_runs, monkeypatch):
    host = _real_host("arch", monkeypatch)
    host.install_packages(["docker-ce", "docker-compose-plugin"])
    # Arch's docker package does not pull in the `docker compose` plugin; it is
    # the separate docker-compose package (verified on the live Omarchy host).
    assert ["pacman", "-S", "--noconfirm", "--needed", "docker", "docker-compose"] in captured_runs
    assert not any(run[0] == "apt-get" for run in captured_runs)


def test_fedora_installs_distribution_docker_with_dnf(captured_runs, monkeypatch):
    host = _real_host("fedora", monkeypatch)
    host.install_packages(["docker-ce", "docker-compose-plugin"])
    # Fedora ships no package named "docker"; moby-engine is the engine,
    # docker-cli the CLI, docker-compose the Compose v2 plugin (F41+ official set).
    assert ["dnf", "install", "-y", "moby-engine", "docker-cli", "docker-compose"] in captured_runs
    assert not any(run[0] == "apt-get" for run in captured_runs)


def test_unknown_distro_install_fails_fast_naming_itself(captured_runs, monkeypatch):
    host = _real_host("centos", monkeypatch)
    with pytest.raises(RuntimeError, match="centos"):
        host.install_packages(["docker-ce"])
    assert not any(run[0] in {"apt-get", "pacman", "dnf"} for run in captured_runs)


def test_compose_ready_probes_the_plugin_not_just_docker_info(monkeypatch):
    calls = []

    def fake_run(argv, **kwargs):
        calls.append(list(argv))
        # docker info succeeds, but `docker compose version` fails.
        code = 0 if argv == ["docker", "info"] else 1
        return subprocess.CompletedProcess(argv, code, stdout="", stderr="")

    monkeypatch.setattr(realhost.subprocess, "run", fake_run)
    monkeypatch.setattr(realhost.shutil, "which", lambda name: "/usr/bin/docker")
    assert realhost._docker_ready() is True
    assert realhost._compose_ready() is False
    assert ["docker", "compose", "version"] in calls


def test_nvidia_toolkit_ready_checks_toolkit_binaries(monkeypatch):
    monkeypatch.setattr(
        realhost.shutil,
        "which",
        lambda name: "/usr/bin/nvidia-ctk" if name == "nvidia-ctk" else None,
    )
    assert realhost._nvidia_toolkit_ready() is True
    monkeypatch.setattr(realhost.shutil, "which", lambda name: None)
    assert realhost._nvidia_toolkit_ready() is False


def test_docker_desktop_wsl2_detects_wsl_and_desktop_context(monkeypatch):
    monkeypatch.setenv("WSL_DISTRO_NAME", "Ubuntu")
    assert realhost._is_wsl2() is True
    monkeypatch.setattr(realhost, "_is_wsl2", lambda: False)
    assert realhost._docker_desktop_wsl2() is False

    def fake_run(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, stdout="desktop-linux\n", stderr="")

    monkeypatch.setattr(realhost.subprocess, "run", fake_run)
    monkeypatch.setattr(realhost.shutil, "which", lambda name: "/usr/bin/docker")
    assert realhost._docker_desktop_wsl2() is True


# --- install/uninstall flows -------------------------------------------------
# State fixtures and the API fake mirror cli/tests/test_flows.py so this file
# stays self-contained.


def _coordinator_state():
    return {
        "api_url": "http://127.0.0.1:8000/api/v1",
        "redis_bind": "127.0.0.1",
        "redis_advertise": "127.0.0.1",
        "coordinator_id": "coord-fixed",
        "operator_api_key": "",
        "s3_endpoint": "",
    }


def _node_state(**overrides):
    state = {
        "node_id": "prep-1",
        "coordinator_url": "http://10.0.0.5:8000/api/v1",
        "coordinator_id": "coord-fixed",
        "node_api_key": "***",
        "operator_api_key": "***",
        "queues": ["prep"],
        "working_hours": {"enabled": True, "start": "22:00", "end": "08:00", "timezone": "UTC"},
        "redis": {"host": "10.0.0.5", "port": 6379, "password": "***"},
        "probe_image": "audiobook-probe:dev",
    }
    state.update(overrides)
    return state


class _FakeApi:
    def __init__(self, coordinator_id="coord-fixed"):
        self.coordinator_id = coordinator_id
        self.calls = []

    def health(self, url):
        self.calls.append(("health", url))
        return {"coordinator_id": self.coordinator_id}

    def drain(self, url, operator_key, node_id):
        self.calls.append(("drain", node_id))

    def delete(self, url, operator_key, node_id):
        self.calls.append(("delete", node_id))


@pytest.mark.parametrize("distro", ["debian", "ubuntu", "arch", "fedora"])
def test_supported_distros_install_coordinator(distro):
    host = MemoryHost(
        os_name="linux",
        distro=distro,
        docker_ready=False,
        compose_ready=False,
    )
    messages = []
    result = install_coordinator(host, _coordinator_state(), messages)
    assert result["code"] == EXIT_OK
    assert result["changed"] is True
    assert "audiobook-coordinator.service" in host.units
    # The flow still asks for the logical names; RealHost maps them per distro.
    assert host.packages == ["docker-ce", "docker-compose-plugin"]


@pytest.mark.parametrize("distro", ["debian", "ubuntu", "arch", "fedora"])
def test_supported_distros_install_node(distro, monkeypatch):
    host = MemoryHost(os_name="linux", distro=distro, ips=["10.0.0.5"])
    messages = []
    result = install_node(host, _node_state(), _FakeApi(), messages)
    assert result["code"] == EXIT_OK
    assert "audiobook-supervisor.service" in host.units


@pytest.mark.parametrize("distro", ["centos", "rhel"])
def test_unsupported_distro_coordinator_install_fails_fast_naming_itself(distro):
    host = MemoryHost(os_name="linux", distro=distro)
    messages = []
    result = install_coordinator(host, _coordinator_state(), messages)
    assert result["code"] == EXIT_PRECONDITION
    assert result["changed"] is False
    assert any(distro in message for message in messages)
    assert host.files == {}
    assert host.units == {}
    assert host.packages == []


@pytest.mark.parametrize("distro", ["centos", "rhel"])
def test_unsupported_distro_node_install_fails_fast_naming_itself(distro):
    host = MemoryHost(os_name="linux", distro=distro, ips=["10.0.0.5"])
    messages = []
    result = install_node(host, _node_state(), _FakeApi(), messages)
    assert result["code"] == EXIT_PRECONDITION
    assert result["changed"] is False
    assert any(distro in message for message in messages)
    assert host.files == {}
    assert host.units == {}


@pytest.mark.parametrize("distro", ["centos", "rhel"])
def test_unsupported_distro_uninstall_fails_fast_naming_itself(distro):
    host = MemoryHost(os_name="linux", distro=distro, ips=["10.0.0.5"])
    api = _FakeApi()
    messages = []
    node_result = uninstall_node(
        host, _node_state(), api, purge=True, local_only=False, messages=messages
    )
    assert node_result["code"] == EXIT_PRECONDITION
    assert any(distro in message for message in messages)
    assert api.calls == []  # no drain/delete before the guard fires
    assert host.files == {}

    messages = []
    coord_result = uninstall_coordinator(host, purge=True, messages=messages)
    assert coord_result["code"] == EXIT_PRECONDITION
    assert any(distro in message for message in messages)
    assert host.files == {}


def test_windows_uninstall_needs_no_distro_support():
    host = MemoryHost(os_name="windows", distro="windows")
    api = _FakeApi()
    messages = []
    result = uninstall_node(
        host, _node_state(), api, purge=False, local_only=False, messages=messages
    )
    assert result["code"] == EXIT_OK
    assert ("drain", "prep-1") in api.calls


# --- documentation ------------------------------------------------------------


def test_readme_documents_the_support_matrix():
    text = README.read_text()
    assert "## Supported Linux distributions" in text
    section = text.split("## Supported Linux distributions", 1)[1]
    section = section.split("\n## ", 1)[0].lower()
    for distro in SUPPORTED_DISTROS:
        assert distro in section
    for manager in ("apt-get", "pacman", "dnf"):
        assert manager in section
    assert "docker-ce" in section
    assert "`docker`" in section
    assert "omarchy" in section