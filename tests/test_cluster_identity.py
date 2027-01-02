from __future__ import annotations

import json
import os
import subprocess
import textwrap
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "cluster_identity.py"


def _kubectl(bin_dir: Path) -> Path:
    path = bin_dir / "kubectl"
    path.write_text(
        textwrap.dedent("""#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
if len(args) >= 2 and args[0] == "--kubeconfig":
    args = args[2:]
if args[:2] == ["config", "current-context"]:
    print(os.environ.get("STUB_CONTEXT", "sugar-prod")); raise SystemExit(0)
if args[:2] == ["config", "view"]:
    print("https://127.0.0.1:6443", end=""); raise SystemExit(0)
if args == ["get", "nodes", "-o", "json"]:
    mode = os.environ.get("STUB_NODES", "staging")
    if mode == "fail":
        print("api down", file=sys.stderr); raise SystemExit(7)
    if mode == "empty":
        print('{"items": []}'); raise SystemExit(0)
    if mode == "missing":
        print(json.dumps({"items":[{"metadata":{"name":"sugarkube3","labels":{"sugarkube.cluster":"cube"}}}]})); raise SystemExit(0)
    if mode == "missing-cluster":
        print(json.dumps({"items":[{"metadata":{"name":"sugarkube3","labels":{"sugarkube.env":"staging"}}}]})); raise SystemExit(0)
    if mode == "mixed-cluster":
        print(json.dumps({"items":[{"metadata":{"name":"sugarkube3","labels":{"sugarkube.env":"staging","sugarkube.cluster":"cube-a"}}},{"metadata":{"name":"sugarkube4","labels":{"sugarkube.env":"staging","sugarkube.cluster":"cube-b"}}}]})); raise SystemExit(0)
    if mode == "malformed-labels":
        print(json.dumps({"items":[{"metadata":{"name":"sugarkube3","labels":[]}}]})); raise SystemExit(0)
    if mode == "mixed":
        envs = ["staging", "prod"]
    else:
        envs = [mode, mode]
    print(json.dumps({"items":[{"metadata":{"name":f"sugarkube{i+3}","labels":{"sugarkube.env":e,"sugarkube.cluster":"cube"}}} for i,e in enumerate(envs)]}))
    raise SystemExit(0)
raise SystemExit(1)
"""),
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


def _run(tmp_path: Path, requested: str, mode: str) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _kubectl(bin_dir)
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text("apiVersion: v1\n", encoding="utf-8")
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["STUB_NODES"] = mode
    return subprocess.run(
        ["python3", str(SCRIPT), "assert", "--kubeconfig", str(kubeconfig), "--env", requested],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )


def test_cluster_identity_matching_environment_succeeds(tmp_path: Path) -> None:
    assert _run(tmp_path, "staging", "staging").returncode == 0


def test_cluster_identity_legacy_int_normalizes_to_staging(tmp_path: Path) -> None:
    result = _run(tmp_path, "staging", "int")
    assert result.returncode == 0
    assert result.stdout.strip() == "staging"


def test_cluster_identity_requested_prod_detected_staging_fails_closed(tmp_path: Path) -> None:
    result = _run(tmp_path, "prod", "staging")
    assert result.returncode != 0
    assert "requested env=prod" in result.stderr
    assert "env=staging" in result.stderr
    assert "Connected nodes: sugarkube3, sugarkube4" in result.stderr


def test_cluster_identity_requested_staging_detected_prod_fails_closed(tmp_path: Path) -> None:
    result = _run(tmp_path, "staging", "prod")
    assert result.returncode != 0
    assert "requested env=staging" in result.stderr
    assert "env=prod" in result.stderr


def test_cluster_identity_zero_nodes_fails_closed(tmp_path: Path) -> None:
    assert "zero nodes" in _run(tmp_path, "prod", "empty").stderr


def test_cluster_identity_kubectl_failure_fails_closed(tmp_path: Path) -> None:
    assert "failed to query" in _run(tmp_path, "prod", "fail").stderr


def test_cluster_identity_missing_env_label_fails_closed(tmp_path: Path) -> None:
    assert "missing sugarkube.env" in _run(tmp_path, "prod", "missing").stderr


def test_cluster_identity_mixed_env_labels_fail_closed(tmp_path: Path) -> None:
    assert "mixed or ambiguous" in _run(tmp_path, "prod", "mixed").stderr


def test_cluster_identity_missing_cluster_label_fails_closed(tmp_path: Path) -> None:
    result = _run(tmp_path, "staging", "missing-cluster")
    assert result.returncode != 0
    assert "missing sugarkube.cluster" in result.stderr


def test_cluster_identity_mixed_cluster_labels_fail_closed(tmp_path: Path) -> None:
    result = _run(tmp_path, "staging", "mixed-cluster")
    assert result.returncode != 0
    assert "mixed or ambiguous sugarkube.cluster" in result.stderr


def test_cluster_identity_malformed_label_structure_fails_without_traceback(tmp_path: Path) -> None:
    result = _run(tmp_path, "staging", "malformed-labels")
    assert result.returncode != 0
    assert "missing sugarkube.env" in result.stderr
    assert "Traceback" not in result.stderr


def test_cluster_identity_detect_prints_details(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _kubectl(bin_dir)
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text("apiVersion: v1\n", encoding="utf-8")
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["STUB_NODES"] = "prod"
    env["STUB_CONTEXT"] = "sugar-prod"
    result = subprocess.run(
        ["python3", str(SCRIPT), "detect", "--kubeconfig", str(kubeconfig)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 0
    assert "Environment: prod" in result.stdout
    assert "Cluster: cube" in result.stdout
    assert "Nodes: sugarkube3, sugarkube4" in result.stdout
    assert "Context: sugar-prod" in result.stdout
    assert "Server: https://127.0.0.1:6443" in result.stdout


def test_cluster_identity_assert_requires_env(tmp_path: Path) -> None:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _kubectl(bin_dir)
    kubeconfig = tmp_path / "config"
    kubeconfig.write_text("apiVersion: v1\n", encoding="utf-8")
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    result = subprocess.run(
        ["python3", str(SCRIPT), "assert", "--kubeconfig", str(kubeconfig)],
        cwd=REPO_ROOT,
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert "assert requires --env" in result.stderr


# Direct in-process coverage for scripts/cluster_identity.py. The CLI-oriented
# tests above execute the helper in a subprocess, which validates operator
# behavior but does not contribute to pytest-cov patch coverage.
def _completed(
    stdout: str = "", returncode: int = 0, stderr: str = ""
) -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(["kubectl"], returncode, stdout, stderr)


def _module():
    import importlib
    import scripts.cluster_identity as cluster_identity

    return importlib.reload(cluster_identity)


def _nodes(*entries: tuple[str, str, str]) -> str:
    return json.dumps(
        {
            "items": [
                {
                    "metadata": {
                        "name": name,
                        "labels": {
                            "sugarkube.env": env,
                            "sugarkube.cluster": cluster,
                        },
                    }
                }
                for name, env, cluster in entries
            ]
        }
    )


def test_cluster_identity_in_process_run_kubectl_sets_explicit_kubeconfig(monkeypatch) -> None:
    module = _module()
    observed: dict[str, object] = {}

    def fake_run(command, **kwargs):
        observed["command"] = command
        observed["env"] = kwargs["env"]
        observed["text"] = kwargs["text"]
        observed["capture_output"] = kwargs["capture_output"]
        observed["check"] = kwargs["check"]
        return _completed("ok")

    monkeypatch.setattr(module.subprocess, "run", fake_run)

    result = module.run_kubectl("/tmp/kube", ["get", "nodes"])

    assert result.stdout == "ok"
    assert observed["command"] == ["kubectl", "--kubeconfig", "/tmp/kube", "get", "nodes"]
    assert observed["env"]["KUBECONFIG"] == "/tmp/kube"
    assert observed["text"] is True
    assert observed["capture_output"] is True
    assert observed["check"] is False


def test_cluster_identity_in_process_assert_success_and_kubectl_flags(monkeypatch, capsys) -> None:
    module = _module()
    calls: list[tuple[str, list[str]]] = []

    def fake_run_kubectl(kubeconfig: str, args: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append((kubeconfig, args))
        if args == ["get", "nodes", "-o", "json"]:
            return _completed(_nodes(("sugarkube3", "int", "cube"), ("sugarkube4", "int", "cube")))
        raise AssertionError(args)

    monkeypatch.setattr(module, "run_kubectl", fake_run_kubectl)
    monkeypatch.setattr(
        module.sys,
        "argv",
        ["cluster_identity.py", "assert", "--kubeconfig", "~/kube", "--env", "staging"],
    )

    assert module.main() == 0
    assert capsys.readouterr().out.strip() == "staging"
    assert calls == [(str(Path("~/kube").expanduser()), ["get", "nodes", "-o", "json"])]
    assert module.LAST_DETAILS["clusters"] == {"cube"}
    assert module.LAST_DETAILS["nodes"] == ["sugarkube3", "sugarkube4"]


def test_cluster_identity_in_process_detect_prints_safe_info(monkeypatch, capsys) -> None:
    module = _module()

    def fake_run_kubectl(kubeconfig: str, args: list[str]) -> subprocess.CompletedProcess[str]:
        if args == ["get", "nodes", "-o", "json"]:
            return _completed(_nodes(("sugarkube3", "prod", "cube")))
        if args == ["config", "current-context"]:
            return _completed("sugar-prod\n")
        if args == ["config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"]:
            return _completed("https://127.0.0.1:6443")
        raise AssertionError(args)

    monkeypatch.setattr(module, "run_kubectl", fake_run_kubectl)
    monkeypatch.setattr(
        module.sys, "argv", ["cluster_identity.py", "detect", "--kubeconfig", "kube"]
    )

    assert module.main() == 0
    out = capsys.readouterr().out
    assert "Environment: prod" in out
    assert "Cluster: cube" in out
    assert "Context: sugar-prod" in out
    assert "Server: https://127.0.0.1:6443" in out


def test_cluster_identity_in_process_mismatch_reports_diagnostics(monkeypatch, capsys) -> None:
    module = _module()

    def fake_run_kubectl(kubeconfig: str, args: list[str]) -> subprocess.CompletedProcess[str]:
        if args == ["get", "nodes", "-o", "json"]:
            return _completed(
                _nodes(("sugarkube3", "staging", "cube"), ("sugarkube4", "staging", "cube"))
            )
        if args == ["config", "current-context"]:
            return _completed("misleading-sugar-prod\n")
        if args == ["config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"]:
            return _completed("https://10.0.0.5:6443")
        raise AssertionError(args)

    monkeypatch.setattr(module, "run_kubectl", fake_run_kubectl)
    monkeypatch.setattr(
        module.sys,
        "argv",
        ["cluster_identity.py", "assert", "--kubeconfig", "kube", "--env", "prod"],
    )

    assert module.main() == 1
    err = capsys.readouterr().err
    assert "requested env=prod" in err
    assert "Detected env(s): staging" in err
    assert "Cluster label(s): cube" in err
    assert "Context: misleading-sugar-prod" in err
    assert "Server: https://10.0.0.5:6443" in err
    assert "Connected nodes: sugarkube3, sugarkube4" in err


def test_cluster_identity_in_process_fail_closed_modes(monkeypatch, capsys) -> None:
    module = _module()
    scenarios = [
        (_completed("", 7, "api down"), "failed to query Kubernetes nodes"),
        (_completed("not-json"), "malformed node JSON"),
        (_completed(json.dumps({"items": []})), "zero nodes"),
        (
            _completed(
                json.dumps(
                    {
                        "items": [
                            {"metadata": {"name": "node1", "labels": {"sugarkube.cluster": "cube"}}}
                        ]
                    }
                )
            ),
            "missing sugarkube.env",
        ),
        (
            _completed(
                json.dumps(
                    {
                        "items": [
                            {"metadata": {"name": "node1", "labels": {"sugarkube.env": "staging"}}}
                        ]
                    }
                )
            ),
            "missing sugarkube.cluster",
        ),
        (_completed(_nodes(("node1", "qa", "cube"))), "malformed sugarkube.env"),
        (
            _completed(_nodes(("node1", "staging", "cube-a"), ("node2", "staging", "cube-b"))),
            "mixed or ambiguous sugarkube.cluster",
        ),
        (
            _completed(_nodes(("node1", "staging", "cube"), ("node2", "prod", "cube"))),
            "mixed or ambiguous sugarkube.env",
        ),
        (
            _completed(json.dumps({"items": [{"metadata": {"name": "node1", "labels": []}}]})),
            "missing sugarkube.env",
        ),
    ]

    for completed, expected in scenarios:

        def fake_run_kubectl(
            kubeconfig: str, args: list[str], completed=completed
        ) -> subprocess.CompletedProcess[str]:
            if args == ["get", "nodes", "-o", "json"]:
                return completed
            return (
                _completed("unknown\n") if args == ["config", "current-context"] else _completed("")
            )

        monkeypatch.setattr(module, "run_kubectl", fake_run_kubectl)
        code, detected = module.load_identity("kube", "prod")
        assert (code, detected) == (1, None)
        assert expected in capsys.readouterr().err


def test_cluster_identity_in_process_main_returns_load_failure(monkeypatch) -> None:
    module = _module()
    monkeypatch.setattr(module, "load_identity", lambda kubeconfig, requested: (1, None))
    monkeypatch.setattr(
        module.sys,
        "argv",
        ["cluster_identity.py", "detect", "--kubeconfig", "kube"],
    )

    assert module.main() == 1


def test_cluster_identity_in_process_argument_validation(monkeypatch, capsys) -> None:
    module = _module()
    monkeypatch.setattr(
        module.sys, "argv", ["cluster_identity.py", "assert", "--kubeconfig", "kube"]
    )
    assert module.main() == 1
    assert "assert requires --env" in capsys.readouterr().err

    monkeypatch.setattr(
        module.sys, "argv", ["cluster_identity.py", "assert", "--kubeconfig", "kube", "--env", "qa"]
    )
    assert module.main() == 1
    assert "env must be one of" in capsys.readouterr().err


# Staging operator selection uses only an existing explicit file and two
# read-only kubectl calls. No real kubeconfig, network, or mutation in fixtures.
def _staging_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr(Path, "home", lambda: home)
    kube = home / ".kube"
    kube.mkdir()
    config = kube / "config-sugarkube-staging"
    config.write_text("synthetic-staging-fixture\n")
    default = kube / "config"
    default.write_text("synthetic-other-context\n")
    monkeypatch.setenv("KUBECONFIG", str(default))
    return config, default


def _exact_staging_nodes():
    return _nodes(*((f"sugarkube{i}", "staging", "sugar") for i in (3, 4, 5)))


def _staging_transport(module, monkeypatch, *, context=None, response=None, drift=None):
    calls = []

    def fake_run(kubeconfig, args, **kwargs):
        calls.append((kubeconfig, args, kwargs))
        if args == ["config", "current-context"]:
            result = context if context is not None else _completed("sugar-staging\n")
        else:
            assert args == ["--context", "sugar-staging", "--request-timeout=10s",
                            "get", "nodes", "-o", "json"]
            result = response if response is not None else _completed(_exact_staging_nodes())
        if drift is not None:
            drift(len(calls))
        if isinstance(result, BaseException):
            raise result
        return result

    monkeypatch.setattr(module, "run_staging_kubectl", fake_run)
    return calls


def test_select_staging_pinned_default_and_override(tmp_path, monkeypatch, capsys):
    module = _module()
    config, ambient = _staging_file(tmp_path, monkeypatch)
    calls = _staging_transport(module, monkeypatch)
    override = tmp_path / "alternate staging"
    override.write_text("synthetic-explicit-fixture\n")
    for explicit, expected in ((None, config), (str(override), override)):
        before = [p.read_bytes() for p in (config, ambient, override)]
        assert module.select_staging(explicit) == 0
        assert capsys.readouterr().out == f"{expected}\n"
        assert [p.read_bytes() for p in (config, ambient, override)] == before
        assert calls[-2:] == [
            (str(expected), ["config", "current-context"],
             {"timeout": 10, "stdout_limit": 1024}),
            (str(expected), ["--context", "sugar-staging", "--request-timeout=10s",
                             "get", "nodes", "-o", "json"],
             {"timeout": 15, "stdout_limit": 2_000_000}),
        ]
    assert len(calls) == 4


def test_select_staging_refuses_missing_nonregular_or_ambiguous_file(tmp_path, monkeypatch, capsys):
    module = _module()
    config, ambient = _staging_file(tmp_path, monkeypatch)
    calls = _staging_transport(module, monkeypatch)
    alias = tmp_path / "alias"
    alias.symlink_to(config)
    alias_dir = tmp_path / "alias-dir"
    alias_dir.symlink_to(config.parent, target_is_directory=True)
    empty = tmp_path / "empty"
    empty.touch()
    fifo = tmp_path / "fifo"
    if hasattr(os, "mkfifo"):
        os.mkfifo(fifo)
    for explicit in ("", str(alias), str(alias_dir / config.name), str(tmp_path), str(empty),
                     str(fifo), str(tmp_path / "missing"), str(tmp_path / "../other"),
                     str(tmp_path / "line\nbreak")):
        assert module.select_staging(explicit) == 1
        assert capsys.readouterr().out == ""
    config.unlink()
    assert module.select_staging(None) == 1
    assert ambient.exists()
    assert calls == []


def test_select_staging_context_and_transport_refusals(tmp_path, monkeypatch, capsys):
    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    for result in (_completed("sugar-prod"), _completed("secret-endpoint", 1, "secret-stderr"),
                   subprocess.TimeoutExpired(["kubectl"], 10), OSError("secret-path"),
                   module.StagingOutputLimit()):
        calls = _staging_transport(module, monkeypatch, context=result)
        assert module.select_staging(str(config)) == 1
        output = capsys.readouterr()
        assert not output.out and "secret" not in output.err and len(calls) == 1
    for result in (_completed("secret-payload", 1, "secret-stderr"),
                   module.StagingOutputLimit(), subprocess.TimeoutExpired(["kubectl"], 15)):
        calls = _staging_transport(module, monkeypatch, response=result)
        assert module.select_staging(str(config)) == 1
        output = capsys.readouterr()
        assert not output.out and "secret" not in output.err and len(calls) == 2


def test_select_staging_get_failure_categories_are_redacted(tmp_path, monkeypatch, capsys):
    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    for raw, category in (
        ("Unauthorized", "AUTH_STOP"), ("provide credentials", "AUTH_STOP"),
        ("Forbidden", "RBAC_STOP"), ("bad certificate", "TLS_STOP"),
        ("x509", "TLS_STOP"), ("TLS handshake", "TLS_STOP"),
        ("no such host", "DNS_STOP"), ("server misbehaving", "DNS_STOP"),
        ("connection refused", "TCP_REFUSED"), ("i/o timeout", "TIMEOUT"),
        ("context deadline exceeded", "TIMEOUT"), ("no route to host", "ROUTE_STOP"),
        ("network is unreachable", "ROUTE_STOP"), ("something else", "OTHER_READ_STOP"),
    ):
        calls = _staging_transport(module, monkeypatch, response=_completed(
            "private-payload", 1, f"{raw}: private-endpoint-and-credential"))
        assert module.select_staging(str(config)) == 1
        output = capsys.readouterr()
        assert not output.out
        assert output.err == f"ERROR: staging selection stopped: node GET: {category}\n"
        assert len(calls) == 2
    for result, category in (
        (subprocess.TimeoutExpired(["private-argv"], 15), "TIMEOUT"),
        (OSError("private-argv"), "LOCAL_EXEC_STOP"),
        (module.StagingOutputLimit(), "OUTPUT_LIMIT_STOP"),
    ):
        calls = _staging_transport(module, monkeypatch, response=result)
        assert module.select_staging(str(config)) == 1
        output = capsys.readouterr()
        assert not output.out
        assert output.err == f"ERROR: staging selection stopped: node GET: {category}\n"
        assert len(calls) == 2


def test_select_staging_rejects_wrong_node_inventory_and_labels(tmp_path, monkeypatch, capsys):
    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    correct = [(f"sugarkube{i}", "staging", "sugar") for i in (3, 4, 5)]
    wrong = [correct[:2], correct + [("sugarkube6", "staging", "sugar")],
             [correct[0], correct[0], correct[2]],
             [correct[0], correct[1], ("sugarkube0", "staging", "sugar")],
             [correct[0], correct[1], ("sugarkube5", "prod", "sugar")],
             [correct[0], correct[1], ("sugarkube5", "staging", "another-cluster")],
             [correct[0], correct[1], ("sugarkube5", "int", "sugar")]]
    payloads = [_nodes(*entries) for entries in wrong]
    payloads += ["not-json", "{}", '{"items": null}', '{"items": [1,2,3]}',
                 '{"items": [{"metadata":{"name":"sugarkube3","labels":null}},1,2]}']
    for payload in payloads:
        calls = _staging_transport(module, monkeypatch, response=_completed(payload))
        assert module.select_staging(str(config)) == 1
        output = capsys.readouterr()
        assert not output.out and "Traceback" not in output.err and len(calls) == 2


def test_select_staging_config_changes_stop_before_or_after_read(tmp_path, monkeypatch, capsys):
    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    for change_at in (1, 2):
        def drift(call):
            if call == change_at:
                with config.open("a") as f:
                    f.write("fixture drift\n")
        calls = _staging_transport(module, monkeypatch, drift=drift)
        assert module.select_staging(str(config)) == 1
        output = capsys.readouterr()
        assert not output.out and "changed during selection" in output.err
        assert len(calls) == change_at


def test_select_staging_cli_preserves_legacy_explicit_contract(tmp_path, monkeypatch, capsys):
    import pytest

    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    calls = _staging_transport(module, monkeypatch)
    monkeypatch.setattr(module.sys, "argv", ["cluster_identity.py", "select-staging"])
    assert module.main() == 0
    assert capsys.readouterr().out == f"{config}\n"
    for argv in (["cluster_identity.py", "select-staging", "--env", "prod"],
                 ["cluster_identity.py", "select-staging", "--env", ""],
                 ["cluster_identity.py", "select-staging", "--env="],
                 ["cluster_identity.py", "detect"], ["cluster_identity.py", "assert"]):
        monkeypatch.setattr(module.sys, "argv", argv)
        with pytest.raises(SystemExit) as error:
            module.main()
        assert error.value.code == 2
    assert len(calls) == 2


def test_legacy_explicit_empty_env_retains_behavior(tmp_path, monkeypatch, capsys):
    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    calls = []

    def fake_load(kubeconfig, requested):
        calls.append((kubeconfig, requested))
        return 0, "staging"

    monkeypatch.setattr(module, "load_identity", fake_load)
    monkeypatch.setattr(module, "safe_info", lambda _: ("sugar-staging", "synthetic"))
    monkeypatch.setattr(
        module.sys, "argv",
        ["cluster_identity.py", "detect", "--kubeconfig", str(config), "--env", ""],
    )
    assert module.main() == 0
    assert calls == [(str(config), None)]
    assert "Environment: staging" in capsys.readouterr().out
    monkeypatch.setattr(
        module.sys, "argv",
        ["cluster_identity.py", "assert", "--kubeconfig", str(config), "--env="],
    )
    assert module.main() == 1
    assert "assert requires --env" in capsys.readouterr().err
    assert calls == [(str(config), None)]


def _synthetic_staging_child(module, monkeypatch, script):
    import sys

    original = subprocess.Popen
    launches = []

    def launch(argv, **kwargs):
        # Never execute the requested kubectl. Only run the local Python fixture.
        assert argv[:2] == ["kubectl", "--kubeconfig"]
        assert kwargs["stdin"] == subprocess.DEVNULL
        assert kwargs["stdout"] == kwargs["stderr"] == subprocess.PIPE
        assert kwargs["bufsize"] == 0
        assert kwargs["env"]["KUBECONFIG"] == argv[2]
        fixture = script(argv) if callable(script) else script
        child = original([sys.executable, "-I", "-B", "-c", fixture], **kwargs)
        launches.append((argv, child))
        return child

    monkeypatch.setattr(module.subprocess, "Popen", launch)
    return launches


def test_bounded_staging_transport_preserves_explicit_argv(tmp_path, monkeypatch):
    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    launches = _synthetic_staging_child(
        module, monkeypatch,
        "import os; os.write(1,b'x'*16); os.write(2,b'y'*65536); raise SystemExit(7)",
    )
    args = ["--context", "sugar-staging", "--request-timeout=10s", "get", "nodes", "-o", "json"]
    result = module.run_staging_kubectl(str(config), args, timeout=5, stdout_limit=16)
    assert result.returncode == 7 and result.stdout == "x" * 16
    assert result.stderr == "y" * 65_536
    argv, child = launches[0]
    assert argv == ["kubectl", "--kubeconfig", str(config), *args]
    assert child.poll() == 7 and child.stdout.closed and child.stderr.closed


def test_bounded_staging_transport_real_stdout_and_stderr_overflow(tmp_path, monkeypatch):
    import pytest

    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    for script in (
        "import os,time; os.write(1,b'x'*65536); time.sleep(30)",
        "import os,time; os.write(2,b'y'*131072); time.sleep(30)",
    ):
        # Restore the original constructor between real-child fixtures.
        with monkeypatch.context() as mp:
            launches = _synthetic_staging_child(module, mp, script)
            with pytest.raises(module.StagingOutputLimit):
                module.run_staging_kubectl(str(config), ["get", "nodes"],
                                           timeout=5, stdout_limit=16)
            child = launches[0][1]
            assert child.poll() is not None and child.stdout.closed and child.stderr.closed
            assert len(launches) == 1


def test_bounded_staging_transport_real_timeout_reaps_child(tmp_path, monkeypatch):
    import time
    import pytest

    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    for script in ("import time; time.sleep(30)",
                   "import os,time; os.close(1); os.close(2); time.sleep(30)"):
        with monkeypatch.context() as mp:
            launches = _synthetic_staging_child(module, mp, script)
            started = time.monotonic()
            with pytest.raises(subprocess.TimeoutExpired):
                module.run_staging_kubectl(str(config), ["get", "nodes"],
                                           timeout=2, stdout_limit=16)
            assert time.monotonic() - started < 4  # generous runner scheduling margin
            child = launches[0][1]
            assert child.poll() is not None and child.stdout.closed and child.stderr.closed


def test_bounded_staging_transport_deadline_expiry_before_read(tmp_path, monkeypatch):
    import pytest

    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    launches = _synthetic_staging_child(module, monkeypatch, "import time; time.sleep(30)")
    # The read budget expires, but the reserved cleanup budget is still available.
    values = iter((0.0, 1.5, 1.6))
    monkeypatch.setattr(module.time, "monotonic", lambda: next(values))
    with pytest.raises(subprocess.TimeoutExpired):
        module.run_staging_kubectl(str(config), ["get", "nodes"], timeout=2, stdout_limit=16)
    child = launches[0][1]
    assert child.poll() is not None and child.stdout.closed and child.stderr.closed


def test_select_staging_actual_child_overflow_redacted(tmp_path, monkeypatch, capsys):
    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    for stream, size in ((1, 2_000_001), (2, 65_537)):
        def script(argv):
            if argv[-1] == "current-context":
                return "import os; os.write(1,b'sugar-staging\\n')"
            return f"import os,time; os.write({stream},b'x'*{size}); time.sleep(30)"

        with monkeypatch.context() as mp:
            launches = _synthetic_staging_child(module, mp, script)
            assert module.select_staging(str(config)) == 1
            output = capsys.readouterr()
            assert output.out == ""
            assert output.err == "ERROR: staging selection stopped: node GET: OUTPUT_LIMIT_STOP\n"
            assert len(launches) == 2
            assert all(child.poll() is not None and child.stdout.closed and child.stderr.closed
                       for _, child in launches)


def test_staging_unsupported_pipe_transport_stops_and_reaps(tmp_path, monkeypatch, capsys):
    module = _module()
    config, _ = _staging_file(tmp_path, monkeypatch)
    launches = _synthetic_staging_child(module, monkeypatch, "import time; time.sleep(30)")

    def unsupported():
        raise OSError("private pipe error")

    monkeypatch.setattr(module.selectors, "DefaultSelector", unsupported)
    assert module.select_staging(str(config)) == 1
    output = capsys.readouterr()
    assert output.out == "" and "private" not in output.err
    assert len(launches) == 1
    child = launches[0][1]
    assert child.poll() is not None and child.stdout.closed and child.stderr.closed
