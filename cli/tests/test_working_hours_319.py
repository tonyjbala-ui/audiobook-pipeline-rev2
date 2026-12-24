"""#319: install state's working_hours must reach the installed supervisor.yaml.

The repo template ships `working_hours.enabled: true` (22:00-08:00
America/New_York) while `install.sh` writes `enabled: false` into the install
state. Before #319 the rendered `<prefix>/config/supervisor.yaml` kept the
template window, so a freshly installed node refused to spawn workers during
daytime hours. State fixtures and the API fake mirror cli/tests/test_flows.py
so this file stays self-contained.
"""
from __future__ import annotations

import yaml

from cli.flows import EXIT_OK, apply_node, install_node, install_standalone
from cli.hosts import MemoryHost, linux_paths

# What the repo template (config/supervisor.yaml) ships and what install.sh
# writes into the state file.
TEMPLATE_WINDOW = {
    "enabled": True,
    "start": "22:00",
    "end": "08:00",
    "timezone": "America/New_York",
}
STATE_WINDOW_OFF = {"enabled": False, "start": "00:00", "end": "23:59", "timezone": "UTC"}
NODE_UNIT = "audiobook-supervisor.service"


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
        "node_api_key": "node-secret",
        "operator_api_key": "operator-secret",
        "queues": ["prep"],
        "working_hours": dict(STATE_WINDOW_OFF),
        "redis": {"host": "10.0.0.5", "port": 6379, "password": "redis-secret"},
        "probe_image": "audiobook-probe:dev",
        "llm": {"base_url": "http://127.0.0.1:8081/v1"},
    }
    state.update(overrides)
    return state


class _FakeApi:
    def __init__(self, coordinator_id="coord-fixed"):
        self.coordinator_id = coordinator_id
        self.node_key = "node-secret"
        self.calls = []

    def health(self, url):
        self.calls.append(("health", url))
        return {"coordinator_id": self.coordinator_id}

    def invite(self, url, operator_key, body):
        self.calls.append(("invite", body["node_id"]))
        return {"node_api_key": self.node_key, "coordinator_id": self.coordinator_id}

    def patch_node(self, url, operator_key, node_id, body):
        self.calls.append(("patch_node", node_id, body))
        return {"node_id": node_id, **body}


def _installed_hours(host) -> dict:
    text = host.read(linux_paths()["node_prefix"] + "/config/supervisor.yaml")
    assert isinstance(text, str), "install must write <prefix>/config/supervisor.yaml"
    return yaml.safe_load(text)["working_hours"]


def test_install_node_renders_disabled_working_hours_from_state():
    """install.sh's `working_hours.enabled: false` must survive into the file
    the supervisor actually reads, not just into node.env and the coordinator."""
    host = MemoryHost(ips=["10.0.0.5"])
    state = _node_state(working_hours=dict(STATE_WINDOW_OFF))
    assert install_node(host, state, _FakeApi(), [])["code"] == EXIT_OK
    assert _installed_hours(host) == STATE_WINDOW_OFF
    assert _installed_hours(host) != TEMPLATE_WINDOW


def test_install_node_renders_state_window_when_enabled():
    host = MemoryHost(ips=["10.0.0.5"])
    window = {"enabled": True, "start": "21:00", "end": "07:00", "timezone": "America/New_York"}
    state = _node_state(working_hours=dict(window))
    assert install_node(host, state, _FakeApi(), [])["code"] == EXIT_OK
    assert _installed_hours(host) == window


def test_install_node_disables_working_hours_when_state_omits_the_block():
    """A state file without `working_hours` means "no window", never the
    template's 22:00-08:00 gate."""
    host = MemoryHost(ips=["10.0.0.5"])
    state = _node_state()
    del state["working_hours"]
    assert install_node(host, state, _FakeApi(), [])["code"] == EXIT_OK
    assert _installed_hours(host) == STATE_WINDOW_OFF


def test_install_standalone_renders_disabled_working_hours():
    """The standalone flow installs the same supervisor.yaml from the state
    file install.sh renders (enabled: false)."""
    host = MemoryHost(gpu=False)
    state = _coordinator_state()
    state.update({
        "node_id": "local",
        "queues": ["prep"],
        "probe_image": "audiobook-probe:dev",
        "working_hours": dict(STATE_WINDOW_OFF),
        "llm": {"base_url": "http://127.0.0.1:8080/v1"},
    })
    result = install_standalone(host, state, _FakeApi(), [])
    assert result["code"] == EXIT_OK
    assert _installed_hours(host) == STATE_WINDOW_OFF


def test_apply_node_updates_supervisor_yaml_and_restarts_when_hours_change():
    """Changing working_hours in state must rewrite the installed file and
    restart the supervisor unit, which reads the file only at startup."""
    host = MemoryHost(ips=["10.0.0.5"])
    api = _FakeApi()
    assert apply_node(host, _node_state(), api, [])["changed"] is True
    assert host.restarts == []
    assert _installed_hours(host) == STATE_WINDOW_OFF

    window = {"enabled": True, "start": "21:00", "end": "07:00", "timezone": "America/New_York"}
    result = apply_node(host, _node_state(working_hours=dict(window)), api, [])
    assert result["changed"] is True
    assert _installed_hours(host) == window
    assert host.restarts == [NODE_UNIT]

    # Idempotent: a rerun with the same state changes nothing and restarts nothing.
    again = apply_node(host, _node_state(working_hours=dict(window)), api, [])
    assert again["changed"] is False
    assert host.restarts == [NODE_UNIT]


def test_apply_node_heals_an_installed_yaml_with_the_template_window():
    """An install rendered before #319 (or hand-edited back) keeps the
    template window while node.env already says disabled: the rerun must
    detect the supervisor.yaml drift itself, not only an env diff."""
    host = MemoryHost(ips=["10.0.0.5"])
    api = _FakeApi()
    state = _node_state()
    assert install_node(host, state, api, [])["changed"] is True
    prefix = linux_paths()["node_prefix"]
    # Simulate the pre-#319 file: only the hours block is the template's.
    data = yaml.safe_load(host.read(prefix + "/config/supervisor.yaml"))
    data["working_hours"] = dict(TEMPLATE_WINDOW)
    host.write(prefix + "/config/supervisor.yaml", yaml.safe_dump(data, sort_keys=False))

    result = apply_node(host, state, api, [])
    assert result["changed"] is True
    assert _installed_hours(host) == STATE_WINDOW_OFF
    assert host.restarts == [NODE_UNIT]
    # The healed file matches state, so the next rerun is a no-op.
    assert apply_node(host, state, api, [])["changed"] is False
    assert host.restarts == [NODE_UNIT]
