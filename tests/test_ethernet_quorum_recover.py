"""Offline failure-safety tests for opt-in, single-member quorum recovery."""

import base64
import copy
import importlib.util
import json
import os
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/ethernet_quorum_recover.py"
SPEC = importlib.util.spec_from_file_location("quorum_recover", SCRIPT)
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


@pytest.fixture
def enrollment():
    return {
        "schema_version": 1,
        "k3s_version": "v1.35.4+k3s1",
        "interface": "eth0",
        "local_ipv4": "10.0.0.10",
        "cluster_id": "100",
        "local_member_id": "1",
        "verified_backup": True,
        "files": {"/synthetic": "0" * 64},
        "members": [
            {
                "id": str(i + 1),
                "name": f"member{i}",
                "hostname": f"pi{i}.local",
                "node_uid": f"uid{i}",
            }
            for i in range(3)
        ],
    }


class FakeBackend:
    def __init__(self, e):
        self.e = e
        self.ip = "10.0.0.20"
        self.calls = []
        self.owner = None
        self.fail = None
        self.members = [
            {"ID": i + 1, "name": f"member{i}", "peerURLs": [f"https://10.0.0.{10+i}:2380"]}
            for i in range(3)
        ]
        self.object = {
            "metadata": {
                "uid": "uid0",
                "annotations": {
                    "etcd.k3s.cattle.io/node-name": "member0",
                    "k3s.io/internal-ip": self.ip,
                },
            },
            "status": {
                "addresses": [{"type": "InternalIP", "address": self.ip}],
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }

    def close(self):
        pass

    def config(self):
        if self.fail == "config":
            raise MODULE.Stop("changed configuration")

    def network(self, ip):
        pass

    def running(self):
        return {"MainPID": "123", "InvocationID": "0" * 32, "NRestarts": "0"}

    def address(self):
        return self.ip

    def resolve(self, host):
        if self.fail == "mdns":
            return "10.0.0.250"
        return self.ip if host == "pi0.local" else "10.0.0." + str(10 + int(host[2]))

    def node(self, host, name):
        return copy.deepcopy(self.object)

    def etcd(self, host, *args, input_text=None):
        self.calls.append((host, args))
        if self.fail == "command":
            raise MODULE.Stop("authentication/timeout failure")
        if args == ("member", "list"):
            return {"header": {"cluster_id": 100}, "members": copy.deepcopy(self.members)}
        if args == ("endpoint", "status"):
            member = 99 if self.fail == "identity" else int(host[2]) + 1
            cluster = 999 if self.fail == "cluster" else 100
            return [{"Status": {"header": {"cluster_id": cluster, "member_id": member}}}]
        if args == ("endpoint", "health"):
            return [{"health": self.fail != "quorum"}]
        if args == ("txn",):
            payload = json.loads(input_text)
            compare = payload["compare"][0]
            if compare["target"] == "VERSION":
                if self.owner is not None:
                    return {"succeeded": False}
                self.owner = base64.b64decode(
                    payload["success"][0]["request_put"]["value"]
                ).decode()
            else:
                if base64.b64decode(compare["value"]).decode() != self.owner:
                    return {"succeeded": False}
                self.owner = None
            return {"succeeded": True}
        if args == ("get", MODULE.KEY):
            return {
                "kvs": [
                    {"value": MODULE.encode("other" if self.fail == "ownership" else self.owner)}
                ]
            }
        assert args[:2] == ("member", "update")
        assert args[2] == "1"  # Never update either surviving member.
        self.members[0]["peerURLs"] = [args[3].removeprefix("--peer-urls=")]
        if self.fail == "address_after_update":
            self.ip = "10.0.0.21"
        if self.fail == "unknown_update":
            raise MODULE.Stop("timeout after server committed update")
        return {"header": {"cluster_id": 100}}


def complete(recovery):
    assert recovery.post_start() == "verifying"
    saved = json.loads(recovery.path.read_text())
    saved["verified_at_monotonic"] -= 31
    recovery.path.write_text(json.dumps(saved))
    return recovery.post_start()


def updates(backend):
    return [args for _, args in backend.calls if args[:2] == ("member", "update")]


def test_repair_preserves_members_and_replay_is_blocked(enrollment, tmp_path):
    backend = FakeBackend(enrollment)
    original = copy.deepcopy(backend.members)
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    assert recovery.pre_start() == "one-start-authorized"
    assert len(updates(backend)) == 1
    assert backend.members[1:] == original[1:]
    assert [m["ID"] for m in backend.members] == [m["ID"] for m in original]
    assert backend.members[0]["peerURLs"] == ["https://10.0.0.20:2380"]
    with pytest.raises(MODULE.Stop, match="unfinished"):
        recovery.pre_start()
    assert len(updates(backend)) == 1
    assert complete(recovery) == "complete"
    assert backend.owner is None
    backend.calls.clear()
    assert recovery.pre_start() == "unchanged"
    assert not backend.calls  # Cold restart does not require an existing quorum.
    assert recovery.post_start() == "unchanged"


def test_unchanged_voters_can_cold_start_without_quorum(enrollment, tmp_path):
    backend = FakeBackend(enrollment)
    backend.ip = enrollment["local_ipv4"]
    backend.fail = "quorum"
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    assert recovery.pre_start() == "unchanged"
    assert recovery.post_start() == "unchanged"
    assert backend.calls == []


@pytest.mark.parametrize("failure", ["config", "mdns", "identity", "cluster", "quorum", "command"])
def test_unproven_identity_or_quorum_cannot_mutate(enrollment, tmp_path, failure):
    backend = FakeBackend(enrollment)
    original = copy.deepcopy(backend.members)
    backend.fail = failure
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    with pytest.raises(MODULE.Stop):
        recovery.pre_start()
    assert backend.members == original
    assert not updates(backend)
    assert not recovery.path.exists()


@pytest.mark.parametrize("failure", ["held", "ownership", "unknown_update", "address_after_update"])
def test_failed_incident_stays_latched_without_blind_retry(enrollment, tmp_path, failure):
    backend = FakeBackend(enrollment)
    if failure == "held":
        backend.owner = "another-host"
    else:
        backend.fail = failure
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    with pytest.raises(MODULE.Stop):
        recovery.pre_start()
    assert recovery.path.exists()
    previous_calls = list(backend.calls)
    with pytest.raises(MODULE.Stop, match="unfinished"):
        recovery.pre_start()
    assert backend.calls == previous_calls
    assert len(updates(backend)) == (
        1 if failure in ("unknown_update", "address_after_update") else 0
    )
    assert backend.owner is not None


def test_stale_node_status_prevents_completion_without_patch(enrollment, tmp_path):
    backend = FakeBackend(enrollment)
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    assert recovery.pre_start() == "one-start-authorized"
    backend.object["status"]["addresses"][0]["address"] = "10.0.0.10"
    before = copy.deepcopy(backend.object)
    with pytest.raises(MODULE.Stop, match="status has not converged"):
        recovery.post_start()
    assert backend.object == before
    assert backend.owner is not None
    backend.object["status"]["addresses"][0]["address"] = backend.ip
    assert complete(recovery) == "complete"


def test_unknown_lock_transaction_preserves_intent_and_blocks_replay(enrollment, tmp_path):
    backend = FakeBackend(enrollment)
    original_etcd = backend.etcd

    def lose_response(host, *args, input_text=None):
        result = original_etcd(host, *args, input_text=input_text)
        if args == ("txn",):
            raise MODULE.Stop("unknown CAS outcome after dispatch")
        return result

    backend.etcd = lose_response
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    with pytest.raises(MODULE.Stop, match="unknown CAS"):
        recovery.pre_start()
    before = recovery.path.read_bytes()
    calls = list(backend.calls)
    assert backend.owner == json.loads(before)["token"]
    assert not updates(backend)
    with pytest.raises(MODULE.Stop, match="unfinished"):
        recovery.watch()
    assert recovery.path.read_bytes() == before and backend.calls == calls


@pytest.mark.parametrize("change", ["uid", "name", "learner", "unknown_member", "external_url"])
def test_membership_and_node_binding_changes_are_refused(enrollment, tmp_path, change):
    backend = FakeBackend(enrollment)
    if change == "uid":
        backend.object["metadata"]["uid"] = "replacement"
    elif change == "name":
        backend.members[0]["name"] = "replacement"
    elif change == "learner":
        backend.members[1]["isLearner"] = True
    elif change == "unknown_member":
        backend.members[1]["ID"] = 99
    else:
        backend.members[0]["peerURLs"] = ["https://pi0.local:2380"]
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    with pytest.raises(MODULE.Stop):
        recovery.pre_start()
    assert not updates(backend)


def test_failed_journal_write_prevents_cluster_mutation(enrollment, tmp_path, monkeypatch):
    backend = FakeBackend(enrollment)
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")

    def fail(*args):
        raise OSError("disk full")

    monkeypatch.setattr(MODULE, "atomic_json", fail)
    with pytest.raises(OSError):
        recovery.pre_start()
    assert backend.owner is None
    assert not updates(backend)


def test_watcher_debounces_and_requests_exactly_one_restart(enrollment, tmp_path, monkeypatch):
    backend = FakeBackend(enrollment)
    backend.active = lambda: True
    refreshed = []
    backend.refresh = lambda: refreshed.append(True)
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    clock = [1000]
    monkeypatch.setattr(MODULE.time, "time", lambda: clock[0])
    assert recovery.watch() == "observing"
    clock[0] += 10
    assert recovery.watch() == "observing"
    assert not updates(backend)
    clock[0] += 21
    assert recovery.watch() == "restart-requested"
    assert refreshed == [True]
    with pytest.raises(MODULE.Stop, match="unfinished"):
        recovery.watch()
    assert recovery.pre_start() == "one-start-authorized"
    with pytest.raises(MODULE.Stop, match="unfinished"):
        recovery.pre_start()
    assert len(updates(backend)) == 1
    # Completion can retry after Node status catches up, without another restart/update.
    backend.object["status"]["addresses"][0]["address"] = "10.0.0.10"
    with pytest.raises(MODULE.Stop):
        recovery.watch()
    backend.object["status"]["addresses"][0]["address"] = backend.ip
    assert recovery.watch() == "verifying"
    assert complete(recovery) == "complete"
    assert len(updates(backend)) == 1


def test_watcher_lease_flap_resets_stability_window(enrollment, tmp_path, monkeypatch):
    backend = FakeBackend(enrollment)
    backend.active = lambda: True
    backend.refresh = lambda: None
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    clock = [1000]
    monkeypatch.setattr(MODULE.time, "time", lambda: clock[0])
    assert recovery.watch() == "observing"
    backend.ip = enrollment["local_ipv4"]
    clock[0] += 15
    assert recovery.watch() == "unchanged"
    backend.ip = "10.0.0.20"
    clock[0] += 20
    assert recovery.watch() == "observing"
    assert not updates(backend)


def test_backend_session_failure_never_reconnects(enrollment):
    from types import SimpleNamespace

    backend = MODULE.Backend(enrollment)
    opened, calls, closed = [], [], []
    backend.resolve = lambda host: "10.0.0.11"

    def request(route, payload):
        calls.append((route, payload))
        if len(calls) > 1:
            raise RuntimeError("session lost after possible mutation")
        return {"header": {"cluster_id": "100", "member_id": "2"}}

    def open_session(host, address, expected):
        opened.append((host, address, expected["id"]))
        return SimpleNamespace(request=request, close=lambda: closed.append(True))

    backend.open_session = open_session
    assert backend.request("pi1.local", "/v3/kv/range", {})["header"]["member_id"] == "2"
    for _ in range(2):
        with pytest.raises(MODULE.Stop, match="no automatic reconnect"):
            backend.request("pi1.local", "/v3/kv/range", {})
    assert opened == [("pi1.local", "10.0.0.11", "2")]
    assert len(calls) == 2 and closed == [True]


@pytest.mark.parametrize("schema_version", [1, 2])
def test_backend_inventory_pins_all_inputs_and_rejects_overrides(
    enrollment, tmp_path, monkeypatch, schema_version
):
    from test_ethernet_mdns_resolver import DNS

    enrollment["schema_version"] = schema_version
    enrollment["pod_resolv_source"] = "/run/systemd/resolve/resolv.conf"
    enrollment["local_database"] = {}
    monkeypatch.setattr(MODULE, "sibling", lambda name: DNS)
    monkeypatch.setattr(MODULE.Backend, "local_database", lambda self: {})
    monkeypatch.setattr(MODULE.Backend, "resolver_ready", lambda self: None)
    real_path = Path

    def redirected(value):
        value = str(value)
        if value.startswith(("/etc/", "/var/lib/")):
            return tmp_path / value.lstrip("/")
        return real_path(value)

    monkeypatch.setattr(MODULE, "Path", redirected)
    monkeypatch.setattr(MODULE, "trusted_file", lambda path: None)
    for filename, content in {
        "/etc/machine-id": "synthetic-machine",
        "/etc/rancher/k3s/config.yaml": (
            "write-kubeconfig-mode: '0644'\nserver: https://pi1.local:6443\n"
        ),
        "/etc/rancher/k3s/config.yaml.d/10-tls.yaml": "tls-san: [pi0.local]\n",
        "/etc/systemd/system/k3s.service.env": ("K3S_URL='https://pi1.local:6443'\n"),
        "/etc/rancher/k3s/sugarkube-network-prestart.sh": "synthetic-helper",
        MODULE.NETWORK_HOOK: "synthetic-hook",
        "/etc/rancher/k3s/k3s.yaml": (
            "clusters:\n  - name: default\n    cluster:\n"
            "      certificate-authority-data: synthetic-ca\n      server: https://127.0.0.1:6443\n"
            "contexts:\n  - name: default\n    context: {cluster: default, user: default}\n"
            "current-context: default\nusers:\n  - name: default\n    user:\n"
            "      client-certificate-data: synthetic-cert\n      client-key-data: synthetic-key\n"
        ),
        "/etc/ca": "synthetic-ca",
        "/etc/cert": "synthetic-cert",
        "/etc/key": "synthetic-key",
    }.items():
        path = redirected(filename)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    redirected("/var/lib/rancher/k3s/server/db/etcd/member").mkdir(parents=True)
    enrollment.update(
        {
            "kubeconfig": "/etc/rancher/k3s/k3s.yaml",
            "etcd_tls": {"ca": "/etc/ca", "cert": "/etc/cert", "key": "/etc/key"},
        }
    )
    backend = MODULE.Backend(enrollment)
    command = ["/usr/local/bin/k3s server --server https://pi1.local:6443"]

    def output(argv, input_text=None):
        if argv[-1] == "--version":
            return "k3s version v1.35.4+k3s1 (synthetic)\n"
        return (
            f"ExecStart={{ path=/usr/local/bin/k3s ; argv[]={command[0]} ; "
            "ignore_errors=no ; pid=42 }\n"
            "Environment=K3S_KUBECONFIG_MODE=0644\n"
            "EnvironmentFiles=/etc/systemd/system/k3s.service.env (ignore_errors=yes)\n"
            f"DropInPaths={MODULE.NETWORK_HOOK}\n"
        )

    backend.command = output
    monkeypatch.setattr(backend, "recovery_hook_loaded", lambda: None)
    enrollment.update(backend.inventory())
    assert "/etc/systemd/system/k3s.service.env" in enrollment["files"]
    assert "/etc/key" not in enrollment["files"]
    backend.config()
    redirected("/etc/cert").write_text("renewed-client-certificate")
    redirected("/etc/key").write_text("renewed-client-key")
    backend.config()  # Native leaf renewal does not strand a future normal reboot.
    kubeconfig = redirected("/etc/rancher/k3s/k3s.yaml")
    original = kubeconfig.read_text()
    for override in ("insecure-skip-tls-verify: true", "proxy-url: http://untrusted"):
        kubeconfig.write_text(
            original.replace("    cluster:\n", f"    cluster:\n      {override}\n")
        )
        with pytest.raises(MODULE.Stop, match="insecure/proxy"):
            backend.inventory()
    kubeconfig.write_text(original)
    redirected("/etc/ca").write_text("changed-trust-root")
    with pytest.raises(MODULE.Stop, match="trust material changed"):
        backend.config()
    command[0] += " --node-ip=10.0.0.1"
    with pytest.raises(MODULE.Stop, match="CLI override"):
        backend.inventory()
    command[0] = "/usr/local/bin/k3s server --server=https://10.0.0.11:6443"
    with pytest.raises(MODULE.Stop, match="join target"):
        backend.inventory()
    command[0] = "/usr/local/bin/k3s server"
    redirected("/etc/rancher/k3s/config.yaml").write_text("node-ip: 10.0.0.1\n")
    with pytest.raises(MODULE.Stop, match="network/reset override"):
        backend.inventory()


def test_backend_address_discovery_commands_are_bounded(enrollment, tmp_path, monkeypatch):
    import subprocess
    from types import SimpleNamespace

    backend = MODULE.Backend(enrollment)
    executed = []

    def execute(argv, **kwargs):
        executed.append((argv, kwargs))
        assert kwargs["timeout"] == 12 and kwargs["check"]
        assert set(kwargs["env"]) == {"PATH", "ETCDCTL_API"}
        return SimpleNamespace(stdout="ok")

    monkeypatch.setattr(MODULE.subprocess, "run", execute)
    assert backend.command(["synthetic"]) == "ok"

    def failure(*args, **kwargs):
        raise subprocess.TimeoutExpired("do-not-echo", 12)

    monkeypatch.setattr(MODULE.subprocess, "run", failure)
    with pytest.raises(MODULE.Stop, match="bounded authenticated"):
        backend.command(["synthetic"])
    responses = [
        json.dumps([{"addr_info": [{"local": "10.0.0.20", "scope": "global"}]}]),
        "pi0.local\t10.0.0.20\n",
        "10.0.0.20 STREAM pi0.local\n10.0.0.20 DGRAM\n",
        "pi0.local\t10.0.0.21\n",
        "10.0.0.21 STREAM pi0.local\n",
    ]
    backend.command = lambda *a, **k: responses.pop(0)
    assert backend.address() == "10.0.0.20"
    assert backend.resolve("pi0.local") == "10.0.0.20"
    with pytest.raises(MODULE.Stop, match="address changed"):
        backend.resolve("pi0.local")
    backend.command = lambda *a, **k: json.dumps([{"addr_info": []}])
    with pytest.raises(MODULE.Stop, match="primary Ethernet"):
        backend.address()
    commands = []
    backend.command = lambda argv, **kw: commands.append(argv) or "active"
    backend.refresh()
    assert commands[-1][-2] == "/var/lib/sugarkube/logs"
    assert backend.active()
    backend.restart()
    backend.restart(operator=True)
    assert commands[-2][2] == "try-restart" and commands[-1][2] == "restart"
    enrollment["kubeconfig"] = "/synthetic/kubeconfig"
    backend.resolve = lambda host: "10.0.0.11"
    backend.command = lambda argv: commands.append(argv) or "{}"
    assert backend.node("pi1.local", "pi0") == {}
    assert "--server=https://10.0.0.11:6443" in commands[-1]
    assert "--tls-server-name=pi1.local" in commands[-1]


def test_grpc_routes_are_limited_to_approved_operations(enrollment):
    backend = MODULE.Backend(enrollment)
    requests = []
    backend.request = lambda host, route, payload: requests.append((route, payload)) or {
        "header": {}
    }
    backend.etcd("pi1.local", "member", "list")
    backend.etcd("pi1.local", "member", "update", "a", "--peer-urls=https://10.0.0.20:2380")
    backend.etcd("pi1.local", "endpoint", "status")
    assert backend.etcd("pi1.local", "endpoint", "health") == [{"health": True}]
    backend.etcd("pi1.local", "get", MODULE.KEY)
    backend.etcd("pi1.local", "txn", input_text='{"compare": []}')
    assert requests[1] == (
        "/v3/cluster/member/update",
        {"ID": "10", "peerURLs": ["https://10.0.0.20:2380"]},
    )
    assert requests[3][1]["serializable"] is False
    assert requests[0][1]["linearizable"] is True
    backend.etcd(
        "pi1.local",
        "member",
        "update",
        "fffffffffffffffd",
        "--peer-urls=https://10.0.0.20:2380,https://pi1.local:2380",
    )
    assert requests[-1][1] == {
        "ID": "18446744073709551613",
        "peerURLs": ["https://10.0.0.20:2380", "https://pi1.local:2380"],
    }
    with pytest.raises(MODULE.Stop, match="unsupported"):
        backend.etcd("pi1.local", "member", "remove", "1")


@pytest.mark.parametrize(
    "failure,after_write",
    [(None, False)]
    + [
        (name, after)
        for name in ("RUNTIME", "WATCH_SERVICE", "WATCH_TIMER", "ENROLLMENT", "HOOK")
        for after in (False, True)
    ],
)
@pytest.mark.parametrize("schema_version,directory_view", [(1, False), (2, False), (2, True)])
def test_explicit_enrollment_installs_inactive_units_only(
    enrollment, tmp_path, monkeypatch, failure, after_write, schema_version, directory_view
):
    from types import SimpleNamespace

    from test_ethernet_mdns_resolver import DNS

    enrollment["schema_version"] = schema_version
    enrollment["completion_https_urls"] = ["https://app.example/health"]
    dns_config = tmp_path / "dns-config"
    config = {"pod_resolv_source": "/run/systemd/resolve/resolv.conf"}
    if directory_view:
        config["resolver_view"] = {
            "kind": DNS.VIEW_KIND,
            "symlink": "../run/systemd/resolve/stub-resolv.conf",
            "uid": 991,
            "gid": 991,
        }
        enrollment["resolver_view"] = {"kind": "untrusted-request-override"}
    dns_config.write_text(json.dumps(config))
    monkeypatch.setattr(
        MODULE,
        "sibling",
        lambda name: SimpleNamespace(CONFIG=dns_config, view_enabled=DNS.view_enabled),
    )
    backend = FakeBackend(enrollment)
    backend.ip = enrollment["local_ipv4"]
    inventory = {
        "files": enrollment["files"],
        "machine_id_sha256": "0" * 64,
        "systemd_sha256": "1" * 64,
        "yaml_fragments": [],
    }
    backend.inventory = lambda: copy.deepcopy(inventory)
    backend.local_database = lambda: {"member_id": "1", "cluster_id": "100"}
    backend.peer_tls = lambda host: None

    def node(host, name):
        i = int(name[2])
        ip = f"10.0.0.{10+i}"
        return {
            "metadata": {
                "uid": f"uid{i}",
                "annotations": {
                    "etcd.k3s.cattle.io/node-name": f"member{i}",
                    "k3s.io/internal-ip": ip,
                },
            },
            "status": {
                "addresses": [{"type": "InternalIP", "address": ip}],
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }

    backend.node = node
    monkeypatch.setattr(MODULE, "Backend", lambda e: backend)
    monkeypatch.setattr(MODULE, "trusted_file", lambda path: None)
    paths = {
        key: tmp_path / key
        for key in [
            "RUNTIME",
            "TRANSPORT",
            "DESCRIPTOR",
            *(["WAL_RUNTIME"] if schema_version == 2 else []),
            "HOOK",
            "WATCH_SERVICE",
            "WATCH_TIMER",
            "ENROLLMENT",
        ]
    }
    for key, path in paths.items():
        monkeypatch.setattr(MODULE, key, path)
    request = tmp_path / "request.json"
    request.write_text(json.dumps(enrollment))
    written = []
    real_write = MODULE.atomic_write

    def write(path, content):
        if failure and path == paths[failure] and not after_write:
            raise OSError("injected enrollment interruption")
        real_write(path, content)
        written.append(path)
        if path == paths["HOOK"]:
            # Simulate reboot discovery at the instant the hook becomes visible.
            assert all(paths[key].is_file() for key in paths)
            captured = json.loads(paths["ENROLLMENT"].read_text())
            assert captured["local_ipv4"] == "10.0.0.10"
            if directory_view:
                assert captured["resolver_view"] == config["resolver_view"]
        if failure and path == paths[failure] and after_write:
            raise OSError("injected enrollment interruption")

    monkeypatch.setattr(MODULE, "atomic_write", write)
    if failure:
        with pytest.raises(OSError, match="injected enrollment"):
            MODULE.enroll(request, paths["ENROLLMENT"])
        assert paths["HOOK"].exists() == (failure == "HOOK" and after_write)
        assert not updates(backend) and backend.owner is None
        return
    assert "not reloaded or enabled" in MODULE.enroll(request, paths["ENROLLMENT"])
    assert written[-1] == paths["HOOK"]
    assert paths["RUNTIME"].read_bytes() == SCRIPT.read_bytes()
    assert "ExecStartPre=" in paths["HOOK"].read_text()
    assert "ExecStartPost=-" in paths["HOOK"].read_text()
    assert "OnUnitInactiveSec=30s" in paths["WATCH_TIMER"].read_text()
    saved = json.loads(paths["ENROLLMENT"].read_text())
    assert saved["local_ipv4"] == "10.0.0.10"
    assert not updates(backend) and backend.owner is None
    before = paths["ENROLLMENT"].read_bytes()
    with pytest.raises(MODULE.Stop, match="existing enrollment"):
        MODULE.enroll(request, paths["ENROLLMENT"])
    assert paths["ENROLLMENT"].read_bytes() == before


def test_operator_resume_requires_reconciled_status_and_ownership(enrollment, tmp_path):
    backend = FakeBackend(enrollment)
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    assert recovery.pre_start() == "one-start-authorized"
    backend.object["status"]["addresses"][0]["address"] = "10.0.0.10"
    with pytest.raises(MODULE.Stop, match="must be reconciled"):
        recovery.resume()
    backend.object["status"]["addresses"][0]["address"] = backend.ip
    assert recovery.resume() == "operator-restart-requested"
    assert json.loads(recovery.path.read_text())["operator_resumes"] == 1
    assert recovery.pre_start() == "one-start-authorized"
    assert complete(recovery) == "complete"
    assert len(updates(backend)) == 1  # Resume did not issue another membership update.


def test_connection_uses_only_enrolled_ethernet_and_closes_on_failure(enrollment, monkeypatch):
    from types import SimpleNamespace

    calls = []
    raw = SimpleNamespace(
        settimeout=lambda n: calls.append(("timeout", n)),
        setsockopt=lambda *args: calls.append(("interface", args[-1])),
        bind=lambda address: calls.append(("bind", address)),
        connect=lambda address: calls.append(("connect", address)),
        close=lambda: calls.append(("closed",)),
    )
    monkeypatch.setattr(MODULE.socket, "socket", lambda *a: raw)
    backend = MODULE.Backend(enrollment)
    backend.address = lambda: "10.0.0.20"
    assert backend.connect_peer("10.0.0.11") is raw
    assert ("interface", b"eth0\0") in calls
    assert ("bind", ("10.0.0.20", 0)) in calls
    assert ("connect", ("10.0.0.11", 2379)) in calls

    def fail(*args):
        raise OSError("unreachable")

    raw.connect = fail
    with pytest.raises(OSError):
        backend.connect_peer("10.0.0.11")
    assert calls[-1] == ("closed",)


def test_failed_tls_handshake_cannot_issue_request(enrollment):
    backend = MODULE.Backend(enrollment)
    backend.resolve = lambda host: "10.0.0.11"
    attempts = []

    def fail(*args):
        attempts.append(args)
        raise RuntimeError("untrusted peer")

    backend.open_session = fail
    for _ in range(2):
        with pytest.raises(MODULE.Stop, match="no automatic reconnect"):
            backend.request("pi1.local", "/v3/kv/range", {})
    assert len(attempts) == 1 and backend.connections == {"pi1.local": None}


def test_network_snapshot_must_match_current_address(enrollment, tmp_path, monkeypatch):
    path = tmp_path / "network.yaml"
    monkeypatch.setattr(MODULE, "Path", lambda value: path)
    backend = MODULE.Backend(enrollment)
    path.write_text(
        '# Managed by configure_k3s_node_ip.sh\nnode-ip: "10.0.0.20"\nflannel-iface: "eth0"\n'
    )
    backend.network("10.0.0.20")
    with pytest.raises(MODULE.Stop, match="does not match"):
        backend.network("10.0.0.21")


def test_atomic_journal_replace_failure_preserves_previous_record(tmp_path, monkeypatch):
    path = tmp_path / "incident.json"
    path.write_text('{"phase":"reserved"}')

    def fail(*args):
        raise OSError("replace failed")

    monkeypatch.setattr(MODULE.os, "replace", fail)
    with pytest.raises(OSError):
        MODULE.atomic_json(path, {"phase": "complete"})
    assert path.read_text() == '{"phase":"reserved"}'
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize(
    "uid,mode,symlink",
    [(0, 0o600, False), (1000, 0o600, False), (0, 0o622, False), (0, 0o600, True)],
)
def test_enrollment_and_state_permissions_are_enforced(uid, mode, symlink, monkeypatch):
    from types import SimpleNamespace

    path = SimpleNamespace(
        lstat=lambda: SimpleNamespace(st_uid=uid, st_mode=mode),
        is_symlink=lambda: symlink,
        exists=lambda: True,
        is_dir=lambda: True,
        mkdir=lambda **kwargs: None,
        parents=[],
    )
    monkeypatch.setattr(MODULE, "install_directory", lambda path, mode: MODULE.trusted_file(path))
    if uid == 0 and mode == 0o600 and not symlink:
        MODULE.trusted_file(path)
        MODULE.private_state(path)
    else:
        with pytest.raises(MODULE.Stop):
            MODULE.trusted_file(path)
        with pytest.raises(MODULE.Stop):
            MODULE.private_state(path)


@pytest.mark.parametrize(
    "phase,action",
    [
        ("watch", "restart-requested"),
        ("resume", "operator-restart-requested"),
        ("post-start", "complete"),
        ("pre-start", "unchanged"),
    ],
)
def test_cli_releases_lock_before_requesting_restart(
    enrollment, tmp_path, monkeypatch, capsys, phase, action
):
    import fcntl
    import sys
    from types import SimpleNamespace

    path = tmp_path / "enrollment.json"
    path.write_text(json.dumps(enrollment))
    state = tmp_path / "state"
    monkeypatch.setattr(MODULE.os, "geteuid", lambda: 0)
    monkeypatch.setattr(MODULE, "trusted_file", lambda p: None)
    monkeypatch.setattr(MODULE, "private_state", lambda p: p.mkdir(mode=0o700))
    restarts = []

    def restart(operator=False):
        with (state / "lock").open("a") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            restarts.append(operator)

    monkeypatch.setattr(
        MODULE, "Backend", lambda e: SimpleNamespace(restart=restart, close=lambda: None)
    )
    monkeypatch.setattr(
        MODULE,
        "Recovery",
        lambda *args: SimpleNamespace(
            pre_start=lambda: action,
            post_start=lambda: action,
            watch=lambda: action,
            resume=lambda: action,
        ),
    )
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), phase, "--enrollment", str(path), "--state-dir", str(state)]
    )
    assert MODULE.main() == 0
    assert capsys.readouterr().out.strip() == action
    assert restarts == {"watch": [False], "resume": [True]}.get(phase, [])


def test_cli_enrollment_and_malformed_input_fail_safely(tmp_path, monkeypatch, capsys):
    import sys

    path = tmp_path / "request.json"
    path.write_text("do-not-echo malformed private input")
    monkeypatch.setattr(MODULE.os, "geteuid", lambda: 0)
    monkeypatch.setattr(MODULE, "trusted_file", lambda p: None)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "watch", "--enrollment", str(path)])
    assert MODULE.main() == 2
    assert "do-not-echo" not in capsys.readouterr().out
    monkeypatch.setattr(MODULE, "enroll", lambda request, dest: "enrolled-inactive")
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "enroll", "--request", str(path)])
    assert MODULE.main() == 0
    assert capsys.readouterr().out.strip() == "enrolled-inactive"
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "enroll"])
    assert MODULE.main() == 2
    assert "explicit healthy-time" in capsys.readouterr().out


def test_actual_entrypoint_requires_root_without_network(monkeypatch, capsys):
    import runpy
    import sys

    monkeypatch.setattr(MODULE.os, "geteuid", lambda: 1000)
    monkeypatch.setattr(sys, "argv", [str(SCRIPT), "watch"])
    with pytest.raises(SystemExit) as result:
        runpy.run_path(str(SCRIPT), run_name="__main__")
    assert result.value.code == 2
    assert "root-owned" in capsys.readouterr().out


def test_process_restart_during_verification_keeps_incident_latched(enrollment, tmp_path):
    backend = FakeBackend(enrollment)
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    assert recovery.pre_start() == "one-start-authorized"
    assert recovery.post_start() == "verifying"
    backend.running = lambda: {"MainPID": "456", "InvocationID": "1" * 32, "NRestarts": "1"}
    with pytest.raises(MODULE.Stop, match="restarted during"):
        recovery.post_start()
    assert backend.owner is not None
    with pytest.raises(MODULE.Stop, match="unfinished"):
        recovery.pre_start()


def test_backend_running_requires_active_service_identity(enrollment):
    backend = MODULE.Backend(enrollment)
    backend.command = (
        lambda argv: "ActiveState=active\nMainPID=123\nInvocationID=" + "a" * 32 + "\nNRestarts=2\n"
    )
    assert backend.running()["MainPID"] == "123"
    backend.command = (
        lambda argv: "ActiveState=activating\nMainPID=123\nInvocationID="
        + "a" * 32
        + "\nNRestarts=2\n"
    )
    with pytest.raises(MODULE.Stop, match="active service"):
        backend.running()


def test_operator_can_resume_confirmed_update_before_first_start(enrollment, tmp_path):
    backend = FakeBackend(enrollment)
    backend.fail = "unknown_update"
    backend.object["metadata"]["annotations"]["k3s.io/internal-ip"] = "10.0.0.10"
    backend.object["status"]["addresses"][0]["address"] = "10.0.0.10"
    recovery = MODULE.Recovery(enrollment, backend, tmp_path / "incident.json")
    with pytest.raises(MODULE.Stop):
        recovery.pre_start()
    backend.fail = None
    assert recovery.resume() == "operator-restart-requested"
    assert len(updates(backend)) == 1
    assert recovery.pre_start() == "one-start-authorized"


@pytest.mark.parametrize("start_mode", ["boot", "watch"])
def test_disposable_etcd_preserves_identity_and_data(tmp_path, monkeypatch, start_mode):
    """Real TLS/consensus/member-update protocol; K3s/systemd/Node API remain synthetic."""
    import http.client
    import os
    import socket
    import ssl
    import subprocess
    import time
    import urllib.request
    import uuid

    binary = os.environ.get("SUGARKUBE_TEST_ETCD_BINARY")
    if not binary:
        # TODO: Provide the pinned disposable etcd binary to exercise real protocol recovery.
        # Root cause: Ordinary local environments may not have a compatible etcd executable.
        # Estimated fix: Set SUGARKUBE_TEST_ETCD_BINARY; ordinary PR CI provisions it.
        pytest.skip("set SUGARKUBE_TEST_ETCD_BINARY for disposable etcd protocol tests")
    ca, key, cert = (tmp_path / name for name in ("ca.crt", "tls.key", "tls.crt"))
    subnet = uuid.uuid4().bytes
    ips = [f"127.{subnet[0]}.{subnet[1]}.{i}" for i in range(10, 15)]
    for ip in ips:
        for port in (2379, 2380):
            with socket.socket() as probe:
                probe.bind((ip, port))  # Never attach to an existing local service.

    def openssl(*args):
        subprocess.run(["openssl", *args], check=True, capture_output=True, timeout=15)

    openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(tmp_path / "ca.key"),
        "-out",
        str(ca),
        "-days",
        "1",
        "-subj",
        "/CN=disposable-k339-ca",
        "-addext",
        "basicConstraints=critical,CA:TRUE",
        "-addext",
        "keyUsage=critical,keyCertSign,cRLSign",
        "-addext",
        "subjectKeyIdentifier=hash",
    )
    openssl(
        "req",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key),
        "-out",
        str(tmp_path / "tls.csr"),
        "-subj",
        "/CN=disposable-k339",
    )
    (tmp_path / "extensions").write_text(
        "subjectAltName=DNS:pi0.local,DNS:pi1.local,DNS:pi2.local,IP:127.0.0.1,"
        + ",".join("IP:" + ip for ip in ips)
        + "\nextendedKeyUsage=serverAuth,clientAuth\n"
        + "basicConstraints=critical,CA:FALSE\n"
        + "keyUsage=critical,digitalSignature,keyEncipherment\n"
        + "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid,issuer\n"
    )
    openssl(
        "x509",
        "-req",
        "-in",
        str(tmp_path / "tls.csr"),
        "-CA",
        str(ca),
        "-CAkey",
        str(tmp_path / "ca.key"),
        "-CAcreateserial",
        "-out",
        str(cert),
        "-days",
        "1",
        "-extfile",
        str(tmp_path / "extensions"),
    )
    default_context = ssl.create_default_context

    def strict_context(*args, **kwargs):
        context = default_context(*args, **kwargs)
        context.verify_flags |= ssl.VERIFY_X509_STRICT
        return context

    # Exercise current Python defaults even when the local interpreter is older.
    monkeypatch.setattr(ssl, "create_default_context", strict_context)
    context = ssl.create_default_context(cafile=str(ca))
    context.load_cert_chain(str(cert), str(key))
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=context)
    )
    cluster = ",".join(f"n{i}=https://{ip}:2380" for i, ip in enumerate(ips[:3]))
    processes = []

    def start(index, address):
        with (tmp_path / f"{index}-{address}.log").open("w") as log:
            process = subprocess.Popen(
                [
                    binary,
                    "--name",
                    f"n{index}",
                    "--data-dir",
                    str(tmp_path / f"db{index}"),
                    "--listen-client-urls",
                    f"https://{address}:2379",
                    "--advertise-client-urls",
                    f"https://{address}:2379",
                    "--listen-peer-urls",
                    f"https://{address}:2380",
                    "--initial-advertise-peer-urls",
                    f"https://{address}:2380",
                    "--initial-cluster",
                    cluster,
                    "--initial-cluster-token",
                    "disposable-k339",
                    "--cert-file",
                    str(cert),
                    "--key-file",
                    str(key),
                    "--trusted-ca-file",
                    str(ca),
                    "--client-cert-auth",
                    "--peer-cert-file",
                    str(cert),
                    "--peer-key-file",
                    str(key),
                    "--peer-trusted-ca-file",
                    str(ca),
                    "--peer-client-cert-auth",
                    "--log-level",
                    "error",
                ],
                stdout=log,
                stderr=log,
                env={k: v for k, v in os.environ.items() if "proxy" not in k.lower()},
            )
        processes.append(process)
        return process

    def request(address, route, payload):
        req = urllib.request.Request(
            f"https://{address}:2379{route}",
            json.dumps(payload).encode(),
            {"Content-Type": "application/json"},
        )
        with opener.open(req, timeout=2) as response:
            return json.load(response)

    def ready(address):
        deadline = time.monotonic() + 20
        while True:
            try:
                return request(address, "/v3/kv/range", {"key": MODULE.encode("test-marker")})
            except (OSError, http.client.HTTPException):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.1)

    try:
        initial = [start(i, ip) for i, ip in enumerate(ips[:3])]
        for ip in ips[:3]:
            ready(ip)
        membership = request(ips[1], "/v3/cluster/member/list", {})
        members = sorted(membership["members"], key=lambda value: value["name"])
        e = {
            "schema_version": 1,
            "k3s_version": "v1.35.4+k3s1",
            "interface": "eth0",
            "local_ipv4": ips[0],
            "cluster_id": str(membership["header"]["cluster_id"]),
            "local_member_id": str(members[0]["ID"]),
            "verified_backup": True,
            "files": {"/synthetic": "0" * 64},
            "members": [
                {
                    "id": str(value["ID"]),
                    "name": value["name"],
                    "hostname": f"pi{i}.local",
                    "node_uid": f"uid{i}",
                }
                for i, value in enumerate(members)
            ],
            "etcd_tls": {"ca": str(ca), "cert": str(cert), "key": str(key)},
        }
        request(
            ips[1],
            "/v3/kv/put",
            {"key": MODULE.encode("test-marker"), "value": MODULE.encode("persistent-data")},
        )

        class LocalBackend(MODULE.Backend):
            current_ip = ips[3]

            def config(self):
                pass  # This test does not claim real systemd/K3s configuration validation.

            def network(self, ip):
                assert ip == self.current_ip

            def refresh(self):
                pass  # The installed refresh hook has separate reboot/installation regressions.

            def active(self):
                return True

            def running(self):
                return {
                    "MainPID": str(replacement.pid),
                    "InvocationID": "synthetic",
                    "NRestarts": "0",
                }

            def address(self):
                return self.current_ip

            def resolve(self, host):
                return self.current_ip if host == "pi0.local" else ips[int(host[2])]

            def connect_peer(self, address):
                return socket.create_connection((address, 2379), timeout=2)

            def node(self, host, name):
                return {
                    "metadata": {
                        "uid": "uid0",
                        "annotations": {
                            "etcd.k3s.cattle.io/node-name": "n0",
                            "k3s.io/internal-ip": self.current_ip,
                        },
                    },
                    "status": {
                        "addresses": [{"type": "InternalIP", "address": self.current_ip}],
                        "conditions": [{"type": "Ready", "status": "True"}],
                    },
                }

        # Real certificate hostname rejection, before any recovery mutation.
        bad = copy.deepcopy(e)
        bad["members"][1]["hostname"] = "wrong.local"
        untrusted = LocalBackend(bad)
        untrusted.resolve = lambda host: ips[1]
        with pytest.raises(MODULE.Stop, match="authenticated gRPC failed"):
            untrusted.request("wrong.local", "/v3/kv/range", {"key": MODULE.encode("test-marker")})
        backend = LocalBackend(e)
        recovery = MODULE.Recovery(e, backend, tmp_path / "incident.json")
        if start_mode == "boot":
            initial[0].terminate()
            initial[0].wait(timeout=10)
            assert recovery.pre_start() == "one-start-authorized"
        else:
            assert recovery.watch() == "observing"
            observation = tmp_path / "observation.json"
            observed = json.loads(observation.read_text())
            observed["time"] -= 31
            observation.write_text(json.dumps(observed))
            assert recovery.watch() == "restart-requested"
            initial[0].terminate()
            initial[0].wait(timeout=10)
            assert recovery.pre_start() == "one-start-authorized"
        with pytest.raises(MODULE.Stop, match="unfinished"):
            recovery.pre_start()
        replacement = start(0, ips[3])  # Same database directory and persisted identity.
        ready(ips[3])
        assert recovery.post_start() == "verifying"
        time.sleep(31)  # Real stable-process verification interval in this protocol test.
        assert recovery.post_start() == "complete"
        assert recovery.pre_start() == "unchanged"
        marker = ready(ips[3])
        assert base64.b64decode(marker["kvs"][0]["value"]) == b"persistent-data"
        final = request(ips[1], "/v3/cluster/member/list", {})
        assert {str(value["ID"]) for value in final["members"]} == {
            value["id"] for value in e["members"]
        }
        assert next(v for v in final["members"] if v["name"] == "n0")["peerURLs"] == [
            f"https://{ips[3]}:2380"
        ]
        # Loss of both survivors cannot authorize another mutation/start or alter the journal.
        before = recovery.path.read_bytes()
        for process in initial[1:]:
            process.terminate()
            process.wait(timeout=10)
        backend.current_ip = ips[4]
        with pytest.raises((MODULE.Stop, OSError, http.client.HTTPException)):
            recovery.pre_start()
        assert recovery.path.read_bytes() == before
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)


def test_mutable_parent_directory_cannot_supply_root_credentials():
    from types import SimpleNamespace

    parent = SimpleNamespace(
        lstat=lambda: SimpleNamespace(st_uid=1000, st_mode=0o755), is_symlink=lambda: False
    )
    path = SimpleNamespace(
        lstat=lambda: SimpleNamespace(st_uid=0, st_mode=0o600),
        is_symlink=lambda: False,
        parents=[parent],
    )
    with pytest.raises(MODULE.Stop, match="parent directory"):
        MODULE.trusted_file(path)
    parent.lstat = lambda: SimpleNamespace(st_uid=0, st_mode=0o755)
    MODULE.trusted_file(path)


def test_new_install_directories_have_fixed_modes_and_durable_parent_entries(tmp_path, monkeypatch):
    import os
    import stat

    checked, synced = [], []
    monkeypatch.setattr(MODULE, "trusted_file", lambda path: checked.append(path))
    real_sync = os.fsync

    def sync(fd):
        synced.append(Path(os.readlink(f"/proc/self/fd/{fd}")))
        real_sync(fd)

    monkeypatch.setattr(MODULE.os, "fsync", sync)
    destination = tmp_path / "libexec" / "sugarkube"
    previous_umask = os.umask(0)
    try:
        MODULE.install_directory(destination)
    finally:
        os.umask(previous_umask)
    assert checked == [tmp_path, destination.parent, destination]
    assert synced == [
        tmp_path,
        tmp_path.parent,
        destination.parent,
        tmp_path,
        destination,
        destination.parent,
    ]
    assert stat.S_IMODE(destination.stat().st_mode) == 0o755
    assert stat.S_IMODE(destination.parent.stat().st_mode) == 0o755
    state = destination / "state"
    MODULE.install_directory(state, mode=0o700)
    assert stat.S_IMODE(state.stat().st_mode) == 0o700
    assert synced[-2:] == [state, destination]


@pytest.mark.parametrize(
    "uid,mode,symlink,is_directory",
    [
        (1000, 0o755, False, True),
        (0, 0o777, False, True),
        (0, 0o775, False, True),
        (0, 0o755, True, True),
        (0, 0o644, False, False),
    ],
)
def test_install_directory_rejects_untrusted_existing_paths(uid, mode, symlink, is_directory):
    from types import SimpleNamespace

    path = SimpleNamespace(
        exists=lambda: True,
        is_symlink=lambda: symlink,
        is_dir=lambda: is_directory,
        lstat=lambda: SimpleNamespace(st_uid=uid, st_mode=mode),
        parents=[],
    )
    with pytest.raises(MODULE.Stop):
        MODULE.install_directory(path)


def test_directory_persistence_failure_prevents_child_creation(tmp_path, monkeypatch):
    monkeypatch.setattr(MODULE, "trusted_file", lambda path: None)

    def fail(fd):
        raise OSError("directory persistence failed")

    monkeypatch.setattr(MODULE.os, "fsync", fail)
    with pytest.raises(OSError, match="persistence failed"):
        MODULE.install_directory(tmp_path / "libexec" / "sugarkube")
    assert not (tmp_path / "libexec" / "sugarkube").exists()


@pytest.mark.parametrize(
    "damage", [None, "missing", "changed", "unloaded", "dirty", "pre", "post", "ignore"]
)
def test_recovery_requires_exact_installed_and_loaded_hook(
    enrollment, tmp_path, monkeypatch, damage
):
    hook = tmp_path / "recovery.conf"
    monkeypatch.setattr(MODULE, "HOOK", hook)
    monkeypatch.setattr(MODULE, "trusted_file", lambda path: None)
    hook.write_bytes(MODULE.recovery_hook())
    properties = {"NeedDaemonReload": "no", "DropInPaths": str(hook)}
    for line in MODULE.recovery_hook().decode().splitlines()[2:]:
        key, value = line.split("=", 1)
        ignore = "yes" if value.startswith("-") else "no"
        properties[key] = f"{{ argv[]={value.lstrip('-')} ; ignore_errors={ignore} ; pid=0 }}"
    if damage == "missing":
        hook.unlink()
    elif damage == "changed":
        hook.write_text("[Service]\nExecStartPre=\n")
    elif damage == "unloaded":
        properties["DropInPaths"] = ""
    elif damage == "dirty":
        properties["NeedDaemonReload"] = "yes"
    elif damage in ("pre", "post"):
        properties["ExecStart" + damage.title()] = ""
    elif damage == "ignore":
        properties["ExecStartPre"] = properties["ExecStartPre"].replace("errors=no", "errors=yes")
    backend = MODULE.Backend(enrollment)
    backend.command = lambda argv: "\n".join(f"{k}={v}" for k, v in properties.items())
    backend.inventory = lambda: {}
    if damage:
        with pytest.raises(MODULE.Stop, match="recovery"):
            backend.config()
        for watch in (False, True):
            fake = FakeBackend(enrollment)
            fake.config = backend.config
            recovery = MODULE.Recovery(enrollment, fake, tmp_path / "incident.json")
            with pytest.raises(MODULE.Stop, match="recovery"):
                recovery.pre_start(watch=watch)
            assert not fake.calls and fake.owner is None
            assert not recovery.path.exists()
    else:
        backend.config()


def test_only_explicit_enrollment_can_prove_before_hook_installation(enrollment, monkeypatch):
    backend = MODULE.Backend(enrollment)
    backend.inventory = lambda: {}

    def missing():
        raise MODULE.Stop("missing recovery hook")

    backend.recovery_hook_loaded = missing
    with pytest.raises(MODULE.Stop, match="missing recovery hook"):
        backend.config()
    backend.enrolling = True
    backend.config()


@pytest.mark.parametrize("failure", [None, "tls", "conflict", "redirect", "lost-response"])
def test_node_api_single_request_pins_tls_and_never_retries(
    enrollment, tmp_path, monkeypatch, failure
):
    import ssl
    from types import SimpleNamespace

    config = tmp_path / "kubeconfig"
    config.write_text(
        json.dumps(
            {
                "clusters": [{"cluster": {"certificate-authority-data": MODULE.encode("CA")}}],
                "users": [
                    {
                        "user": {
                            "client-certificate-data": MODULE.encode("CERT"),
                            "client-key-data": MODULE.encode("KEY"),
                        }
                    }
                ],
            }
        )
    )
    enrollment["kubeconfig"] = str(config)
    backend = MODULE.Backend(enrollment)
    calls, paths = [], []

    class Context:
        def load_cert_chain(self, cert, key):
            paths.extend([Path(cert), Path(key)])
            assert [p.read_text() for p in paths] == ["CERT", "KEY"]
            assert all(p.stat().st_mode & 0o077 == 0 for p in paths)

        def wrap_socket(self, raw, server_hostname):
            assert server_hostname == "pi1.local"
            if failure == "tls":
                raise ssl.SSLError("wrong certificate")
            return raw

    def context(**kwargs):
        assert kwargs == {"cadata": "CA"}
        return Context()

    class Connection:
        def __init__(self, host, port, timeout):
            assert (host, port, timeout) == ("pi1.local", 6443, 5)

        def request(self, method, route, body, headers):
            assert not any(p.exists() for p in paths)
            calls.append((method, route, body, headers))

        def getresponse(self):
            if failure == "lost-response":
                raise OSError("response lost")
            return SimpleNamespace(
                status={"conflict": 409, "redirect": 307}.get(failure, 200),
                read=lambda size: b'{"metadata": {"uid": "original"}}',
            )

        def close(self):
            pass

    def connect(address, port):
        assert (address, port) == ("10.0.0.11", 6443)
        return SimpleNamespace(close=lambda: None)

    monkeypatch.setattr(MODULE.ssl, "create_default_context", context)
    monkeypatch.setattr(MODULE.http.client, "HTTPConnection", Connection)
    monkeypatch.setattr(backend, "connect_peer", connect)
    monkeypatch.setattr(backend, "resolve", lambda host: "10.0.0.11")
    patch = [{"op": "test", "path": "/metadata/uid", "value": "original"}]
    if failure:
        with pytest.raises(MODULE.Stop):
            backend.address_node("pi1.local", "pi0", patch, status=True)
    else:
        assert (
            backend.address_node("pi1.local", "pi0", patch, status=True)["metadata"]["uid"]
            == "original"
        )
    assert len(calls) == (0 if failure == "tls" else 1)
    if calls:
        method, route, body, headers = calls[0]
        assert method == "PATCH" and route == "/api/v1/nodes/pi0/status"
        assert json.loads(body) == patch
        assert headers["Content-Type"] == "application/json-patch+json"
    assert not any(p.exists() for p in paths)


@pytest.fixture
def virtual_root(tmp_path, monkeypatch):
    def mapped(value):
        path = Path(value)
        if path.is_absolute() and not path.is_relative_to(tmp_path):
            return tmp_path / str(path).lstrip("/")
        return path

    def write(value, content):
        path = mapped(value)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
        return path

    monkeypatch.setattr(MODULE, "Path", mapped)
    monkeypatch.setattr(MODULE, "trusted_file", lambda path: None)
    return mapped, write


def test_local_database_guard_uses_original_identity_and_never_writes(
    enrollment, virtual_root, monkeypatch
):
    from types import SimpleNamespace

    path, write = virtual_root
    member = "/var/lib/rancher/k3s/server/db/etcd/member"
    write(member + "/snap/db", "database")
    write(member + "/wal/0000.wal", "immutable header")
    write("/var/lib/rancher/k3s/server/db/etcd/name", "member0")
    backend = MODULE.Backend(enrollment)
    identity = {"member_id": "1", "cluster_id": "100"}
    monkeypatch.setattr(
        MODULE, "sibling", lambda name: SimpleNamespace(identity=lambda directory: identity)
    )
    result = backend.local_database()
    assert result["member_id"] == "1" and result["inode"] == path(member).stat().st_ino
    assert path(member + "/snap/db").read_text() == "database"
    identity["member_id"] = "2"
    with pytest.raises(MODULE.Stop, match="WAL identity"):
        backend.local_database()
    identity["member_id"] = "1"
    write("/var/lib/rancher/k3s/server/db/reset-flag", "")
    with pytest.raises(MODULE.Stop, match="reset state"):
        backend.local_database()


@pytest.fixture
def resolver_backend(enrollment, virtual_root, monkeypatch, tmp_path):
    from types import SimpleNamespace

    from test_ethernet_mdns_resolver import DNS

    path, write = virtual_root
    state = tmp_path / "dns-state"
    state.mkdir()
    dns = SimpleNamespace(
        STATE=state,
        RUNTIME="/runtime/dns.py",
        CONFIG="/config/dns.json",
        resolver_text=DNS.resolver_text,
        pod_resolver_text=DNS.pod_resolver_text,
    )
    installed = write("/runtime/dns.py", "reviewed runtime")
    dns.service_files = lambda e: {installed: b"reviewed runtime"}
    monkeypatch.setattr(MODULE, "sibling", lambda name: dns)
    enrollment.update(schema_version=2, pod_resolv_source="/run/systemd/resolve/resolv.conf")
    text = "nameserver 10.0.0.53\nsearch lab.test\n"
    expected = DNS.resolver_text(text)[1]
    for filename, value in (
        ("upstream-resolv.conf", text),
        ("process-resolv.conf", expected),
        ("kubelet-resolv.conf", text),
    ):
        (state / filename).write_text(value)
    write("/proc/42/root/run/systemd/resolve/resolv.conf", text)
    write("/proc/43/root/etc/resolv.conf", expected)
    properties = {
        "dns": {
            "ActiveState": "active",
            "NeedDaemonReload": "no",
            "DropInPaths": "",
            "MainPID": "42",
            "ExecStart": (
                "{ argv[]=/usr/bin/python3 -I /runtime/dns.py "
                "--enrollment /config/dns.json ; ignore_errors=no ; }"
            ),
        },
        "k3s": {
            "NeedDaemonReload": "no",
            "DropInPaths": MODULE.DNS_HOOK,
            "MainPID": "43",
            "BindReadOnlyPaths": f"{state}/process-resolv.conf:/etc/resolv.conf",
        },
    }
    backend = MODULE.Backend(enrollment)
    backend.command = lambda argv: "\n".join(
        f"{k}={v}"
        for k, v in properties[
            "dns" if argv[2] == "sugarkube-ethernet-dns.service" else "k3s"
        ].items()
    )
    return backend, properties, state


@pytest.mark.parametrize(
    "damage", [None, "inactive", "dirty", "binding", "process", "pod", "running"]
)
def test_scoped_resolver_guard_refuses_each_drift_without_restart(
    resolver_backend, virtual_root, damage
):
    backend, props, state = resolver_backend
    path, write = virtual_root
    commands = []
    command = backend.command

    def read_only(argv):
        commands.append(argv)
        assert argv[:2] == ["/usr/bin/systemctl", "show"]
        assert argv[2] in {"sugarkube-ethernet-dns.service", "k3s.service"}
        assert len(argv) == 4 and argv[3].startswith("--property=")
        return command(argv)

    backend.command = read_only
    if damage == "inactive":
        props["dns"]["ActiveState"] = "inactive"
    elif damage == "dirty":
        props["k3s"]["NeedDaemonReload"] = "yes"
    elif damage == "binding":
        props["k3s"]["BindReadOnlyPaths"] = ""
    elif damage == "process":
        (state / "process-resolv.conf").write_text("nameserver 8.8.8.8\n")
    elif damage == "pod":
        (state / "kubelet-resolv.conf").write_text("nameserver 127.0.0.1\n")
    elif damage == "running":
        write("/proc/43/root/etc/resolv.conf", "nameserver 127.0.0.55\nsearch previous.test\n")
    if damage:
        with pytest.raises(MODULE.Stop):
            backend.resolver_ready()
    else:
        backend.resolver_ready()
    assert commands


def test_v2_config_proves_database_and_resolver(resolver_backend, monkeypatch):
    backend, _, _ = resolver_backend
    calls = []
    backend.e["local_database"] = {"member_id": "1"}
    monkeypatch.setattr(backend, "recovery_hook_loaded", lambda: None)
    monkeypatch.setattr(backend, "inventory", lambda: {})
    monkeypatch.setattr(backend, "local_database", lambda: calls.append("db") or {"member_id": "1"})
    backend.config()
    assert calls == ["db"]
    backend.e["local_database"] = {"member_id": "2"}
    with pytest.raises(MODULE.Stop, match="database identity"):
        backend.config()


def test_backend_stability_transport_state_and_pinned_stub(enrollment, monkeypatch):
    from types import SimpleNamespace

    backend = MODULE.Backend(enrollment)
    backend.command = lambda _: "ActiveState=activating\nMainPID=42"
    assert backend.transport_running()
    backend.command = lambda _: "ActiveState=inactive\nMainPID=0"
    assert not backend.transport_running()
    sleeps = []
    backend.address = lambda: "10.0.0.20"
    monkeypatch.setattr(MODULE.time, "sleep", sleeps.append)
    backend.stable_address("10.0.0.20")
    assert sleeps == [15, 15]
    with pytest.raises(MODULE.Stop, match="stable"):
        backend.stable_address("10.0.0.21")
    enrollment["schema_version"] = 2
    answer = ["10.0.0.11"]
    monkeypatch.setattr(
        MODULE, "sibling", lambda name: SimpleNamespace(query_stub=lambda host: answer[0])
    )
    assert backend.resolve("pi1.local") == "10.0.0.11"
    answer[0] = "10.0.0.12"
    with pytest.raises(MODULE.Stop, match="changed during recovery"):
        backend.resolve("pi1.local")
    with pytest.raises(MODULE.Stop, match="unenrolled"):
        backend.resolve("foreign.local")


@pytest.mark.parametrize("damage", [None, "peer-name", "peer-response"])
def test_peer_certificate_probe_requires_specific_name_and_source_acceptance(
    enrollment, monkeypatch, damage
):
    from types import SimpleNamespace

    backend = MODULE.Backend(enrollment)
    calls = []
    tls = SimpleNamespace(
        getpeercert=lambda: {
            "subjectAltName": [("DNS", "pi0.local" if damage == "peer-name" else "pi1.local")]
        }
    )
    context = SimpleNamespace(
        load_cert_chain=lambda *a: None, wrap_socket=lambda raw, server_hostname: tls
    )
    monkeypatch.setattr(MODULE.ssl, "create_default_context", lambda **kw: context)
    raw = SimpleNamespace(close=lambda: calls.append("raw-close"))
    backend.connect_peer = lambda address, port: raw
    backend.resolve = lambda host: "10.0.0.11"
    connection = SimpleNamespace(
        request=lambda *args: calls.append(args),
        getresponse=lambda: SimpleNamespace(
            status=403 if damage == "peer-response" else 200, read=lambda size: b"members"
        ),
        close=lambda: calls.append("close"),
    )
    monkeypatch.setattr(MODULE.http.client, "HTTPConnection", lambda *a, **kw: connection)
    if damage:
        with pytest.raises(MODULE.Stop):
            backend.peer_tls("pi1.local")
    else:
        backend.peer_tls("pi1.local")
        assert ("GET", "/members") in calls
    assert calls[-2:] == ["raw-close", "close"]


@pytest.mark.parametrize("damage", [None, "pod", "generation", "daemonset", "replicas", "https"])
def test_workload_completion_checks_real_shapes(enrollment, monkeypatch, damage):
    from types import SimpleNamespace

    backend = MODULE.Backend(enrollment)
    enrollment.update(kubeconfig="/synthetic", completion_https_urls=["https://app.example/health"])
    backend.resolve = lambda host: "10.0.0.11"
    items = [
        {
            "kind": "Pod",
            "status": {"phase": "Running", "conditions": [{"type": "Ready", "status": "True"}]},
        },
        {"kind": "Pod", "status": {"phase": "Succeeded"}},
        {
            "kind": "DaemonSet",
            "metadata": {"generation": 2},
            "status": {"observedGeneration": 2, "desiredNumberScheduled": 3, "numberReady": 3},
        },
        {
            "kind": "Deployment",
            "metadata": {"generation": 2},
            "spec": {"replicas": 2},
            "status": {"observedGeneration": 2, "readyReplicas": 2},
        },
    ]
    if damage == "pod":
        items[0]["status"]["phase"] = "Pending"
    if damage == "generation":
        items[2]["status"]["observedGeneration"] = 1
    if damage == "daemonset":
        items[2]["status"]["numberReady"] = 2
    if damage == "replicas":
        items[3]["status"]["readyReplicas"] = 1
    backend.command = lambda argv: json.dumps({"items": items})
    calls = []
    connection = SimpleNamespace(
        request=lambda *args: calls.append(args),
        getresponse=lambda: SimpleNamespace(
            status=503 if damage == "https" else 200, read=lambda n: b"ok"
        ),
        close=lambda: calls.append("closed"),
    )
    monkeypatch.setattr(MODULE.http.client, "HTTPSConnection", lambda *a, **kw: connection)
    if damage:
        with pytest.raises(MODULE.Stop):
            backend.workloads("pi1.local")
    else:
        backend.workloads("pi1.local")
        assert calls == [("GET", "/health"), "closed"]
    if damage == "https":
        assert calls[-1] == "closed"


@pytest.fixture
def resolver_preparation(enrollment, tmp_path, monkeypatch):
    from types import SimpleNamespace

    enrollment.update(schema_version=2, completion_https_urls=["https://app.example/health"])
    backend = FakeBackend(enrollment)
    backend.ip = enrollment["local_ipv4"]
    backend.inventory = lambda: {"files": enrollment["files"]}
    backend.local_database = lambda: {"member_id": "1", "cluster_id": "100"}
    installed = tmp_path / "installed"
    files = {
        installed / "runtime": b"reviewed",
        installed / "config": b"resolver config",
        installed / "service": b"resolver producer",
        installed / "hook": b"Requires=resolver producer",
        installed / "kubelet.yaml": b"resolv-conf: generated-by-resolver",
    }
    dns = SimpleNamespace(
        HOOK=installed / "hook",
        KUBELET_CONFIG=installed / "kubelet.yaml",
        select_pod_source=lambda: Path("/run/systemd/resolve/resolv.conf"),
        resolved_layout=lambda: {"kind": "resolved-stub-directory-v1"},
        service_files=lambda e: dict(files),
    )
    monkeypatch.setattr(MODULE, "Backend", lambda e: backend)
    monkeypatch.setattr(MODULE, "sibling", lambda name: dns)
    monkeypatch.setattr(MODULE, "trusted_file", lambda path: None)
    monkeypatch.setattr(MODULE, "ENROLLMENT", tmp_path / "enrollment.json")
    request = tmp_path / "request.json"
    request.write_text(json.dumps(enrollment))
    return request, files, dns, backend


def test_prepare_resolver_publishes_kubelet_config_last_and_never_overwrites(
    resolver_preparation, monkeypatch
):
    request, files, dns, backend = resolver_preparation
    writes = []
    atomic = MODULE.atomic_write

    def record(path, content):
        writes.append(path)
        atomic(path, content)

    monkeypatch.setattr(MODULE, "atomic_write", record)
    assert "prepared inactive" in MODULE.prepare_resolver(request)
    assert writes[-2:] == [dns.HOOK, dns.KUBELET_CONFIG]
    assert all(p.read_bytes() == v for p, v in files.items())
    assert not updates(backend)
    with pytest.raises(MODULE.Stop, match="existing resolver"):
        MODULE.prepare_resolver(request)
    assert writes == list(files)


@pytest.mark.parametrize("boundary", range(5))
@pytest.mark.parametrize("after_write", [False, True])
def test_resolver_preparation_interruption_preserves_dependency_order(
    resolver_preparation, monkeypatch, boundary, after_write
):
    request, files, dns, backend = resolver_preparation
    atomic = MODULE.atomic_write
    writes = []

    def interrupted(path, content):
        index = len(writes)
        writes.append(path)
        if index == boundary and not after_write:
            raise OSError("injected publication failure")
        atomic(path, content)
        if index == boundary and after_write:
            raise OSError("injected post-publication failure")

    monkeypatch.setattr(MODULE, "atomic_write", interrupted)
    with pytest.raises(OSError, match="publication failure"):
        MODULE.prepare_resolver(request)
    # Model reboot discovery from persisted files, not the successful return path.
    if dns.HOOK.exists():
        for path in files.keys() - {dns.HOOK, dns.KUBELET_CONFIG}:
            assert path.read_bytes() == files[path]
    if dns.KUBELET_CONFIG.exists():
        assert dns.HOOK.read_bytes() == files[dns.HOOK]
        assert all(path.read_bytes() == content for path, content in files.items())
    assert not updates(backend)
    persisted = {path: path.read_bytes() for path in files if path.exists()}
    if persisted:
        with pytest.raises(MODULE.Stop, match="existing resolver"):
            MODULE.prepare_resolver(request)
        assert {path: path.read_bytes() for path in files if path.exists()} == persisted


@pytest.mark.parametrize("existing", ["v1", "v2", "invalid", "directory", "dangling-link"])
def test_resolver_preparation_refuses_existing_enrollment_before_any_proof(
    tmp_path, monkeypatch, existing
):
    path = tmp_path / "enrollment.json"
    if existing == "directory":
        path.mkdir()
    elif existing == "dangling-link":
        path.symlink_to(tmp_path / "missing")
    else:
        path.write_text(
            json.dumps({"schema_version": int(existing[1])})
            if existing.startswith("v")
            else "invalid but must not be replaced"
        )
        os.utime(path, ns=(0, path.stat().st_mtime_ns))
    original = path.read_bytes() if path.is_file() else None
    # The fixture read may update atime; snapshot only the operation under test.
    before = path.lstat()
    monkeypatch.setattr(MODULE, "ENROLLMENT", path)

    def unexpected(*args, **kwargs):
        pytest.fail("existing enrollment must refuse before proof or publication")

    for name in ("Backend", "trusted_file", "install_directory", "atomic_write"):
        monkeypatch.setattr(MODULE, name, unexpected)
    with pytest.raises(MODULE.Stop, match="existing enrollment requires explicit migration"):
        MODULE.prepare_resolver(tmp_path / "unread-request.json")
    assert path.lstat() == before
    assert (path.read_bytes() if path.is_file() else None) == original


def test_sibling_import_and_etcd_health_request_are_bounded(enrollment, monkeypatch):
    from types import SimpleNamespace

    assert callable(MODULE.sibling("ethernet_wal_identity").identity)
    backend = MODULE.Backend(enrollment)
    calls = []
    backend.request = lambda host, route, body: calls.append((host, route, body)) or {}
    assert backend.etcd("pi1.local", "endpoint", "health") == [{"health": True}]
    assert calls[0][2]["serializable"] is False
    assert calls[0][2]["count_only"] is True
    enrollment["etcd_tls"] = {"ca": "/ca", "cert": "/cert", "key": "/key"}
    monkeypatch.setattr(MODULE, "sibling", lambda name: SimpleNamespace(Session=lambda *args: args))
    args = backend.open_session("pi1.local", "10.0.0.11", enrollment["members"][1])
    assert args[:4] == ("pi1.local", "100", "2", enrollment["etcd_tls"])
    backend.connect_peer = lambda address: address
    assert args[4]() == "10.0.0.11"


def test_missing_dependency_is_explicit_not_imported_from_environment(monkeypatch):
    from types import SimpleNamespace

    def fail(module):
        raise ImportError("dependency unavailable")

    monkeypatch.setattr(
        MODULE.importlib.util,
        "spec_from_file_location",
        lambda *a: SimpleNamespace(loader=SimpleNamespace(exec_module=fail)),
    )
    monkeypatch.setattr(MODULE.importlib.util, "module_from_spec", lambda spec: object())
    with pytest.raises(MODULE.Stop, match="dependency unavailable"):
        MODULE.sibling("ethernet_etcd_grpc")


@pytest.mark.parametrize("state", ["old-incident", "no-match", "unavailable"])
def test_startup_diagnostics_do_not_mask_original_failure(
    tmp_path, enrollment, monkeypatch, capsys, state
):
    backend = MODULE.Backend(enrollment)
    incident = {"token": "synthetic-incident"}
    if state != "old-incident":
        incident["created_at"] = 1
    MODULE.atomic_json(tmp_path / "incident.json", incident)

    def command(argv):
        if state == "unavailable":
            raise MODULE.Stop("journal unavailable")
        return json.dumps({"MESSAGE": "ordinary startup"})

    monkeypatch.setattr(backend, "command", command)
    MODULE.report_startup_failure(backend, tmp_path)
    assert capsys.readouterr().out == ""
    assert not (tmp_path / "startup-failure.json").exists()


def test_backend_close_is_idempotent_and_leaves_no_reusable_session(enrollment):
    from types import SimpleNamespace

    backend = MODULE.Backend(enrollment)
    calls = []
    backend.connections = {
        "pi1.local": SimpleNamespace(close=lambda: calls.append("closed")),
        "pi2.local": None,
    }
    backend.close()
    backend.close()
    assert calls == ["closed"] and set(backend.connections.values()) == {None}


@pytest.mark.parametrize(
    "phase,flag,action",
    [("arm", "armed", "armed"), ("enroll-peer", "dual_enrolled", "peer-enrolled")],
)
def test_v2_cli_records_only_confirmed_enrollment_transition(
    enrollment, tmp_path, monkeypatch, phase, flag, action
):
    import sys
    from types import SimpleNamespace

    enrollment.update(schema_version=2, armed=False, dual_enrolled=False)
    path = tmp_path / "enrollment.json"
    path.write_text(json.dumps(enrollment))
    state = tmp_path / "state"
    monkeypatch.setattr(MODULE.os, "geteuid", lambda: 0)
    monkeypatch.setattr(MODULE, "trusted_file", lambda p: None)
    monkeypatch.setattr(MODULE, "private_state", lambda p: p.mkdir())
    monkeypatch.setattr(MODULE, "Backend", lambda e: SimpleNamespace(close=lambda: None))
    methods = {
        name: (lambda **kwargs: action)
        for name in (
            "pre_start",
            "post_start",
            "watch",
            "resume",
            "enroll_peer",
            "arm",
            "resume_transport",
            "resume_node_address",
        )
    }
    monkeypatch.setattr(MODULE, "DualRecovery", lambda *args: SimpleNamespace(**methods))
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), phase, "--enrollment", str(path), "--state-dir", str(state)]
    )
    assert MODULE.main() == 0
    saved = json.loads(path.read_text())
    assert saved[flag] is True
    assert saved["dual_enrolled" if flag == "armed" else "armed"] is False


@pytest.mark.parametrize("damage", [None, "lifetime", "binding", "source", "view", "mount"])
@pytest.mark.parametrize("k3s_pid", ["0", "43"])
def test_directory_resolver_controller_guard_keeps_exact_checks(
    resolver_backend, virtual_root, monkeypatch, damage, k3s_pid
):
    backend, props, state = resolver_backend
    props["k3s"]["MainPID"] = k3s_pid
    path, write = virtual_root
    dns = MODULE.sibling("ethernet_mdns_resolver")
    backend.e["resolver_view"] = {"kind": "resolved-stub-directory-v1"}
    props["dns"].update(RuntimeDirectory="sugarkube-ethernet-dns", RuntimeDirectoryPreserve="yes")
    bindings = ["/original:/alias:norbind", "/view:/target:norbind"]
    props["k3s"]["BindReadOnlyPaths"] = " ".join(bindings)
    dns.resolver_bindings = lambda e: bindings
    calls = []
    dns.check_view = lambda *args: calls.append("directory")

    def running(*args):
        calls.append("running")
        if damage == "mount":
            raise ValueError("mount drift")

    dns.check_process_view = running
    (state / "resolved").mkdir()
    (state / "resolved/stub-resolv.conf").write_text((state / "process-resolv.conf").read_text())
    write(
        "/proc/42/root/run/systemd/resolve/stub-resolv.conf",
        (state / "upstream-resolv.conf").read_text(),
    )
    if damage == "lifetime":
        props["dns"]["RuntimeDirectoryPreserve"] = "no"
    elif damage == "binding":
        props["k3s"]["BindReadOnlyPaths"] += " /unexpected:/extra"
    elif damage == "source":
        write(
            "/proc/42/root/run/systemd/resolve/stub-resolv.conf",
            "nameserver 127.0.0.53\nsearch changed\n",
        )
    elif damage == "view":
        (state / "resolved/stub-resolv.conf").write_text("wrong")
    if damage and not (damage == "mount" and k3s_pid == "0"):
        with pytest.raises((MODULE.Stop, ValueError)):
            backend.resolver_ready()
    else:
        backend.resolver_ready()
        assert calls == (["directory", "running"] if int(k3s_pid) else ["directory"])


def test_invalid_prepared_view_stops_enrollment_before_inventory_or_writes(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from test_ethernet_mdns_resolver import DNS

    config = tmp_path / "dns.json"
    config.write_text(
        json.dumps(
            {
                "pod_resolv_source": "/run/systemd/resolve/resolv.conf",
                "resolver_view": {"kind": "unsupported"},
            }
        )
    )
    monkeypatch.setattr(
        MODULE,
        "sibling",
        lambda name: SimpleNamespace(CONFIG=config, view_enabled=DNS.view_enabled),
    )
    monkeypatch.setattr(MODULE, "trusted_file", lambda path: None)
    backend = SimpleNamespace(inventory=lambda: pytest.fail("invalid view reached inventory"))
    destination = tmp_path / "enrollment.json"
    with pytest.raises(DNS.Unavailable, match="unsupported enrolled resolver view"):
        MODULE.enroll_checked({"schema_version": 2}, destination, backend)
    assert not destination.exists()
