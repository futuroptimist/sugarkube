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
    for filename in (
        "scripts/flux-bootstrap.sh",
        "scripts/lib/flux_platform_identity.sh",
        "flux/gotk-sync.yaml",
        "justfile",
    ):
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
        readback = calls[calls.index(call) - 1]
        assert readback[:6] == ["kubectl", "-n", "flux-system", "get", "kustomization", "platform"]
        assert "--ignore-not-found" in readback
        assert ".spec.sourceRef.kind" in readback[-1]
        assert ".spec.sourceRef.name" in readback[-1]
        source_read = calls[calls.index(call) - 3]
        assert source_read[:6] == [
            "kubectl",
            "-n",
            "flux-system",
            "get",
            "gitrepository",
            "flux-system",
        ]
        assert ".spec.url" in source_read[-1] and ".spec.secretRef.name" in source_read[-1]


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
    assert state["calls"][:2] == [
        [
            "kubectl",
            "get",
            "crd",
            "gitrepositories.source.toolkit.fluxcd.io",
            "--ignore-not-found",
            "-o",
            "name",
        ],
        [
            "kubectl",
            "get",
            "crd",
            "kustomizations.kustomize.toolkit.fluxcd.io",
            "--ignore-not-found",
            "-o",
            "name",
        ],
    ]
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
        "source-crd-read",
        "source-read",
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


CANONICAL_SOURCE = {
    "url": "ssh://git@github.com/sugarkube/platform.git",
    "branch": "main",
    "secret": "flux-git-deploy",
}


@pytest.mark.parametrize(
    "replacement",
    [
        ("    branch: main", "    tag: main"),
        ("    branch: main", "    branch: main\n    commit: abc"),
        ("    name: flux-git-deploy", "    name: flux-git-deploy\n    name: other"),
        ("    kind: GitRepository", "    kind: OCIRepository"),
        ("    name: flux-system", "    name: other"),
        (
            "  url: ssh://git@github.com/sugarkube/platform.git",
            "  url: ssh://git@github.com/sugarkube/platform.git\n"
            "  url: https://example.invalid/repo",
        ),
    ],
)
def test_unsupported_or_ambiguous_template_identity_stops_before_api(harness, replacement):
    repo, run = harness
    template = repo / "flux/gotk-sync.yaml"
    text = template.read_text()
    assert replacement[0] in text
    template.write_text(text.replace(*replacement))
    proc, state = run(bootstrap("staging"))
    assert proc.returncode != 0
    assert not state["calls"]


@pytest.mark.parametrize(
    "replacement",
    [
        (
            "  url: ssh://git@github.com/sugarkube/platform.git",
            "  url: ssh://git@github.com/sugarkube/platform.git\n"
            '  "url": https://example.invalid/other.git',
        ),
        ("  sourceRef:", '  "sourceRef": {kind: GitRepository, name: other}\n  sourceRef:'),
        ("    name: flux-system", '    name: flux-system\n    "name": other'),
        ("metadata:", '"metadata": {name: other, namespace: flux-system}\nmetadata:'),
        ("spec:", '"spec": {url: "https://example.invalid/other.git"}\nspec:'),
        ("  ref:", "  ref: &sourceRef"),
        ("  url:", "  <<: *sourceRef\n  url:"),
        ("  ref:\n    branch: main", "  ref: {branch: main}"),
        ("  name: flux-system", "  name: &sourceName flux-system"),
        ("  interval: 1m", "  interval: 1m\n  interval: 5m"),
        ("  prune: true", "  prune: true\n  prune : false"),
        ("  wait: true", "  wait: true\n  wait : false"),
    ],
)
@pytest.mark.parametrize("entrypoint", ["bootstrap", "platform-apply"])
def test_nonplain_template_grammar_stops_both_wrappers_before_api(
    harness, ensure_just_available, replacement, entrypoint
):
    repo, run = harness
    template = repo / "flux/gotk-sync.yaml"
    text = template.read_text()
    assert replacement[0] in text
    template.write_text(text.replace(*replacement, 1))
    command = (
        bootstrap("staging")
        if entrypoint == "bootstrap"
        else [str(ensure_just_available), "platform-apply", "env=staging"]
    )
    proc, state = run(command)
    assert proc.returncode != 0
    assert "unsupported or ambiguous source identity" in proc.stderr
    assert not state["calls"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("url", "ssh://git@github.com/other/repo.git"),
        ("branch", "wrong"),
        ("secret", "other-key"),
        ("tag", "v1"),
        ("semver", "v1"),
        ("name", "refs/heads/other"),
        ("commit", "abc"),
        ("provider", "azure"),
        ("service_account", "other"),
        ("proxy_secret", "other-proxy"),
    ],
)
@pytest.mark.parametrize("current", [None, "./clusters/staging"])
def test_existing_git_source_identity_mismatch_never_writes(harness, field, value, current):
    _, run = harness
    proc, state = run(
        bootstrap("staging"), crd=True, path=current, source={**CANONICAL_SOURCE, field: value}
    )
    assert proc.returncode != 0
    assert "GitRepository identity differs" in proc.stderr
    assert all(c[0] == "kubectl" and "get" in c for c in state["calls"])
    assert "submitted" not in state and not reconciliations(state)


@pytest.mark.parametrize(
    "field,value",
    [
        ("kind", "OCIRepository"),
        ("name", "other"),
        ("namespace", "other"),
    ],
)
def test_same_path_wrong_platform_source_ref_never_writes(harness, field, value):
    _, run = harness
    ref = {"kind": "GitRepository", "name": "flux-system", "namespace": "", field: value}
    proc, state = run(bootstrap("staging"), crd=True, path="./clusters/staging", platform_ref=ref)
    assert proc.returncode != 0
    assert "source reference differs" in proc.stderr
    assert all(c[0] == "kubectl" and "get" in c for c in state["calls"])
    assert "submitted" not in state and not reconciliations(state)


def test_existing_platform_without_source_never_writes(harness):
    _, run = harness
    proc, state = run(bootstrap("staging"), crd=True, path="./clusters/staging", source=None)
    assert proc.returncode != 0
    assert "GitRepository is absent" in proc.stderr
    assert all(c[0] == "kubectl" and "get" in c for c in state["calls"])


def test_partial_existing_source_only_crd_mismatch_never_writes(harness):
    _, run = harness
    proc, state = run(
        bootstrap("staging"),
        source_crd=True,
        platform_crd=False,
        source={**CANONICAL_SOURCE, "url": "https://example.invalid/other"},
    )
    assert proc.returncode != 0
    assert all(c[0] == "kubectl" and "get" in c for c in state["calls"])
    assert "submitted" not in state


def test_existing_matching_source_and_explicit_namespace_generic_provider(harness):
    _, run = harness
    proc, state = run(
        bootstrap("staging"),
        crd=True,
        path="./clusters/staging",
        source={**CANONICAL_SOURCE, "provider": "generic"},
        platform_ref={"kind": "GitRepository", "name": "flux-system", "namespace": "flux-system"},
    )
    assert proc.returncode == 0, proc.stderr
    assert state["path"] == "./clusters/staging"
    assert len(reconciliations(state)) == 2


def test_reviewed_template_url_branch_and_secret_identity_override(harness):
    repo, run = harness
    template = repo / "flux/gotk-sync.yaml"
    text = template.read_text()
    replacement = {
        "url": "https://example.invalid/repo.git",
        "branch": "review/branch",
        "secret": "reviewed-deploy-key",
    }
    for key, value in CANONICAL_SOURCE.items():
        text = text.replace(value, replacement[key])
    template.write_text(text)
    proc, state = run(bootstrap("staging"), crd=True, path="./clusters/staging", source=replacement)
    assert proc.returncode == 0, proc.stderr
    assert state["source"] == replacement
    assert len(reconciliations(state)) == 2


@pytest.mark.parametrize(
    "drift",
    [
        "git-source-controllers",
        "missing-source-crd",
        "git-source-sync",
        "source-ref-sync",
        "missing-source-sync",
        "missing-platform-sync",
        "git-source-reconcile",
    ],
)
def test_source_and_crd_drift_stops_before_next_reconciliation(harness, drift):
    _, run = harness
    proc, state = run(bootstrap("staging"), drift=drift)
    assert proc.returncode != 0
    assert len(reconciliations(state)) == (1 if drift == "git-source-reconcile" else 0)
    assert ("submitted" in state) == (drift not in ("git-source-controllers", "missing-source-crd"))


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
    assert not any(c[:3] == ["kubectl", "get", "crd"] for c in state["calls"])


@pytest.mark.parametrize(
    "overrides",
    [
        {"source": {**CANONICAL_SOURCE, "url": "https://example.invalid/other"}},
        {"source": {**CANONICAL_SOURCE, "branch": "wrong"}},
        {"source": {**CANONICAL_SOURCE, "secret": "other"}},
        {"source": None},
        {"source_crd": False},
        {"platform_crd": False},
        {"failure": "source-read"},
        {"failure": "platform-read"},
        {"failure": "legacy-read"},
        {"platform_ref": {"kind": "GitRepository", "name": "other"}},
        {"platform_ref": {"kind": "OCIRepository", "name": "flux-system"}},
        {"platform_ref": {"kind": "GitRepository", "name": "flux-system", "namespace": "other"}},
    ],
)
def test_just_platform_apply_requires_exact_source_and_platform_identity(
    ensure_just_available, harness, overrides
):
    _, run = harness
    proc, state = run(
        [str(ensure_just_available), "platform-apply", "env=staging"],
        crd=True,
        path="./clusters/staging",
        **overrides,
    )
    assert proc.returncode != 0
    assert not reconciliations(state)
    assert all(c[0] == "kubectl" and "get" in c for c in state["calls"])
    assert not any(c[:3] == ["kubectl", "get", "crd"] for c in state["calls"])


def test_just_platform_apply_needs_only_namespaced_reads(harness, ensure_just_available):
    _, run = harness
    proc, state = run(
        [str(ensure_just_available), "platform-apply", "env=staging"],
        crd=True,
        path="./clusters/staging",
        failure="crd-read",
    )
    assert proc.returncode == 0, proc.stderr
    assert reconciliations(state)
    assert not any(c[:3] == ["kubectl", "get", "crd"] for c in state["calls"])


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
