"""Exercise the real bootstrap and Just entrypoints without reaching a cluster."""

import io
import json
import os
import runpy
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FAKE_API = ROOT / "tests/fixtures/flux_bootstrap_fake_api.py"


@pytest.fixture()
def harness(tmp_path):
    """Isolated fake API, genuine repository templates and entrypoints."""
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)
    for filename in ("scripts/flux-bootstrap.sh", "flux/gotk-sync.yaml", "justfile"):
        dest = repo / filename
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / filename, dest)
    for name in ("dev", "staging", "prod"):
        (repo / "clusters" / name).mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in ("kubectl", "flux", "sops"):
        path = bin_dir / tool
        path.write_text(
            '#!/bin/sh\nexec "$BOOTSTRAP_TEST_PYTHON" "$BOOTSTRAP_TEST_FAKE_API" ' f'{tool} "$@"\n'
        )
        path.chmod(0o755)
    kubeconfig = tmp_path / "test-kubeconfig"
    kubeconfig.touch()
    statefile = tmp_path / "state.json"
    env = os.environ.copy()
    env.pop("CLUSTER_ENV", None)
    env.update(
        PATH=f"{bin_dir}:{env['PATH']}",
        KUBECONFIG=str(kubeconfig),
        BOOTSTRAP_TEST_STATE=str(statefile),
        BOOTSTRAP_TEST_PYTHON=sys.executable,
        BOOTSTRAP_TEST_FAKE_API=str(FAKE_API),
    )

    def run(args, **initial):
        state = {"calls": [], "crd": False, "path": None}
        state.update(initial)
        statefile.write_text(json.dumps(state))
        proc = subprocess.run(args, cwd=repo, env=env, text=True, capture_output=True)
        return proc, json.loads(statefile.read_text())

    return repo, run


def bootstrap(*args):
    return ["bash", str(ROOT / "scripts/flux-bootstrap.sh"), *args]


def reconciliations(state):
    return [call for call in state["calls"] if call[:2] == ["flux", "reconcile"]]


@pytest.mark.parametrize(
    "selection,expected",
    [("dev", "dev"), ("staging", "staging"), ("prod", "prod"), ("int", "staging")],
)
def test_only_selected_overlay_is_submitted(harness, selection, expected):
    repo, run = harness
    proc, state = run(bootstrap(selection))
    assert proc.returncode == 0, proc.stderr
    path = f"./clusters/{expected}"
    assert state["path"] == path
    expected_docs = list(yaml.safe_load_all((repo / "flux/gotk-sync.yaml").read_text()))
    expected_docs[1]["spec"]["path"] = path
    assert state["submitted"] == expected_docs
    calls = state["calls"]
    submit = calls.index(["kubectl", "apply", "-f", "-", "--server-side", "--force-conflicts"])
    for crd in (
        "gitrepositories.source.toolkit.fluxcd.io",
        "kustomizations.kustomize.toolkit.fluxcd.io",
    ):
        assert (
            calls.index(
                ["kubectl", "wait", "--for=condition=Established", f"crd/{crd}", "--timeout=60s"]
            )
            < submit
        )
    assert reconciliations(state) == [
        ["flux", "reconcile", "source", "git", "flux-system", "--namespace", "flux-system"],
        [
            "flux",
            "reconcile",
            "kustomization",
            "platform",
            "--namespace",
            "flux-system",
            "--with-source",
        ],
    ]
    for call in reconciliations(state):
        assert calls[calls.index(call) - 1] == [
            "kubectl",
            "-n",
            "flux-system",
            "get",
            "kustomization",
            "platform",
            "-o",
            "jsonpath={.spec.path}",
        ]


def test_stdin_consumer_waits_for_producer_before_first_state_read(tmp_path, monkeypatch):
    statefile = tmp_path / "state.json"
    # Model the producer in the middle of writing its receipt. Reading this
    # before stdin EOF is guaranteed to fail; no timing or scheduling guess.
    statefile.write_text('{"calls": [')
    producer = ["kubectl", "create", "secret", "generic", "sops-age"]
    consumer = ["kubectl", "apply", "-f", "-"]
    secret = {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": "sops-age", "namespace": "flux-system"},
    }

    class ProducerInput(io.StringIO):
        def read(self, *args, **kwargs):
            # EOF is only possible after the producer's completed save.
            statefile.write_text(
                json.dumps(
                    {
                        "calls": [producer],
                        "secret_exists": False,
                        "secret_created_dry_run": True,
                    }
                )
            )
            return super().read(*args, **kwargs)

    monkeypatch.setenv("BOOTSTRAP_TEST_STATE", str(statefile))
    monkeypatch.setattr(sys, "argv", [str(FAKE_API), *consumer])
    monkeypatch.setattr(sys, "stdin", ProducerInput(yaml.safe_dump(secret)))
    runpy.run_path(str(FAKE_API), run_name="__main__")
    state = json.loads(statefile.read_text())
    assert state["calls"] == [producer, consumer]
    assert state["secret_applied"] == secret
    assert state["secret_exists"] is True


def test_fresh_bootstrap_docs_do_not_select_unqualified_registration_endpoint():
    quickstart = (ROOT / "docs/raspi_cluster_setup.md").read_text()
    happy_path = quickstart.split("## Happy path: 3-server HA cluster in two runs", 1)[1]
    happy_path = happy_path.split("## Happy path: 3-server dev cluster in two runs", 1)[0]
    assert "unset SUGARKUBE_API_REGADDR" in happy_path
    assert "export SUGARKUBE_API_REGADDR=" not in happy_path
    registration = quickstart.split(
        "### Registration address (optional, separately qualified endpoint)", 1
    )[1].split("### Remaining control-plane peers or agents", 1)[0]
    assert "Keep `SUGARKUBE_API_REGADDR` unset" in registration
    assert "intended ready" in registration
    assert "cluster identity and valid TLS certificate/SAN" in registration
    assert "after" in registration and "three-server control plane is ready" in registration
    assert "10.99.0.5" not in registration
    exports = [
        line
        for line in registration.splitlines()
        if line.startswith("export SUGARKUBE_API_REGADDR=")
    ]
    assert exports == ['export SUGARKUBE_API_REGADDR="api.sugar.example"']
    join_example = yaml.safe_load((ROOT / "docs/k3s/config-examples/server-join.yaml").read_text())
    assert join_example["server"] == "https://first-server.example.invalid:6443"
    assert join_example["tls-san"]  # planned SANs do not become join targets
    runbook = (ROOT / "docs/runbook.md").read_text()
    assert "Leave `SUGARKUBE_API_REGADDR` unset on each Pi" in runbook


@pytest.mark.parametrize("secret_exists", [True, False])
def test_secret_apply_is_distinct_from_sync_and_preserves_existing_secret(harness, secret_exists):
    repo, run = harness
    proc, state = run(bootstrap("staging"), secret_exists=secret_exists)
    assert proc.returncode == 0, proc.stderr
    docs = list(yaml.safe_load_all((repo / "flux/gotk-sync.yaml").read_text()))
    docs[1]["spec"]["path"] = "./clusters/staging"
    assert state["submitted"] == docs
    assert state["path"] == "./clusters/staging"
    calls = state["calls"]
    secret_writes = [c for c in calls if c[:4] == ["kubectl", "create", "secret", "generic"]]
    assert len(reconciliations(state)) == 2
    if secret_exists:
        assert not secret_writes
        assert ["kubectl", "apply", "-f", "-"] not in calls
        assert "secret_applied" not in state
    else:
        assert state["secret_created_dry_run"]
        assert state["secret_exists"]
        assert state["secret_applied"] == {
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": "sops-age", "namespace": "flux-system"},
        }
        assert len(secret_writes) == 1
        apply_index = calls.index(["kubectl", "apply", "-f", "-"])
        sync_index = calls.index(
            ["kubectl", "apply", "-f", "-", "--server-side", "--force-conflicts"]
        )
        assert sync_index < calls.index(secret_writes[0]) < apply_index
        assert apply_index < calls.index(reconciliations(state)[0])


@pytest.mark.parametrize("args", [(), ("unknown",), ("staging", "prod")])
def test_invalid_selection_never_calls_api(harness, args):
    _, run = harness
    proc, state = run(bootstrap(*args))
    assert proc.returncode != 0
    assert not state["calls"]


@pytest.mark.parametrize("change", ["duplicate", "missing", "wrong"])
def test_template_drift_never_calls_api(harness, change):
    repo, run = harness
    path = repo / "flux/gotk-sync.yaml"
    text = path.read_text()
    original = "  path: ./clusters/prod"
    replacements = {
        "duplicate": original + "\n" + original,
        "missing": "",
        "wrong": "  path: ./clusters/dev",
    }
    path.write_text(text.replace(original, replacements[change]))
    proc, state = run(bootstrap("staging"))
    assert proc.returncode != 0
    assert not state["calls"]


@pytest.mark.parametrize("current", ["./clusters/prod", ""])
def test_existing_wrong_or_blank_path_fails_before_mutation(harness, current):
    _, run = harness
    proc, state = run(bootstrap("staging"), crd=True, path=current)
    assert proc.returncode != 0
    assert len(state["calls"]) == 3
    assert all(call[0] == "kubectl" and "get" in call for call in state["calls"])


@pytest.mark.parametrize("current", [None, "./clusters/prod", "./clusters/staging"])
def test_legacy_kustomization_stops_before_mutation(harness, current):
    _, run = harness
    proc, state = run(bootstrap("staging"), crd=True, path=current, legacy=True)
    assert proc.returncode != 0
    assert "Legacy Flux Kustomization" in proc.stderr
    assert "submitted" not in state
    assert not reconciliations(state)
    assert all(call[0] == "kubectl" and "get" in call for call in state["calls"])


def test_legacy_kustomization_appearing_after_controllers_stops_sync(harness):
    _, run = harness
    proc, state = run(bootstrap("staging"), drift="legacy-controllers")
    assert proc.returncode != 0
    assert "submitted" not in state
    assert not reconciliations(state)


@pytest.mark.parametrize(
    "failure",
    [
        "crd-read",
        "platform-read",
        "legacy-read",
        "crd/gitrepositories.source.toolkit.fluxcd.io",
        "crd/kustomizations.kustomize.toolkit.fluxcd.io",
    ],
)
def test_required_api_failure_never_submits_sync(harness, failure):
    _, run = harness
    proc, state = run(bootstrap("staging"), crd=True, failure=failure)
    assert proc.returncode != 0
    assert "submitted" not in state
    assert not reconciliations(state)


@pytest.mark.parametrize("drift", ["controllers", "sync", "source"])
def test_path_drift_stops_before_next_reconciliation(harness, drift):
    _, run = harness
    proc, state = run(bootstrap("staging"), drift=drift)
    assert proc.returncode != 0
    assert len(reconciliations(state)) == (1 if drift == "source" else 0)
    assert ("submitted" in state) == (drift != "controllers")


@pytest.mark.parametrize(
    "requested,current,ok",
    [
        ("staging", "./clusters/staging", True),
        ("int", "./clusters/staging", True),
        ("prod", "./clusters/staging", False),
        ("staging", "", False),
        ("invalid", "./clusters/staging", False),
    ],
)
def test_just_platform_apply_checks_selected_path(
    harness, ensure_just_available, requested, current, ok
):
    _, run = harness
    proc, state = run(
        [str(ensure_just_available), "platform-apply", f"env={requested}"], crd=True, path=current
    )
    assert (proc.returncode == 0) == ok, proc.stderr
    assert bool(reconciliations(state)) == ok


def test_just_platform_apply_refuses_legacy_kustomization(harness, ensure_just_available):
    _, run = harness
    proc, state = run(
        [str(ensure_just_available), "platform-apply", "env=staging"],
        crd=True,
        path="./clusters/staging",
        legacy=True,
    )
    assert proc.returncode != 0
    assert not reconciliations(state)
    assert all(call[0] == "kubectl" and "get" in call for call in state["calls"])


@pytest.mark.parametrize("recipe", ["flux-bootstrap", "platform-bootstrap"])
@pytest.mark.parametrize("args", [[], ["env="]])
def test_just_bootstrap_requires_explicit_environment_before_api(
    ensure_just_available, harness, recipe, args
):
    _, run = harness
    proc, state = run([str(ensure_just_available), recipe, *args])
    assert proc.returncode != 0
    assert "env must not be empty" in proc.stderr
    assert not state["calls"]


@pytest.mark.parametrize("recipe", ["flux-bootstrap", "platform-bootstrap"])
@pytest.mark.parametrize(
    "selection,expected",
    [
        ("dev", "dev"),
        ("staging", "staging"),
        ("prod", "prod"),
        ("int", "staging"),
        ("env=staging", "staging"),
    ],
)
def test_just_bootstrap_forwards_selected_environment(
    ensure_just_available, harness, recipe, selection, expected
):
    _, run = harness
    proc, state = run([str(ensure_just_available), recipe, f"env={selection}"])
    assert proc.returncode == 0, proc.stderr
    assert state["path"] == f"./clusters/{expected}"
    assert state["submitted"][1]["spec"]["path"] == f"./clusters/{expected}"
