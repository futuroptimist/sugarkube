#!/usr/bin/env bats

# Execute the actual repository shell script (not a copied script) so the usual
# kcov Bash job measures this path. All cluster-facing commands are inert fakes.
setup() {
  repo_root="$(cd "${BATS_TEST_DIRNAME}/../.." && pwd)"
  sandbox="${BATS_TEST_TMPDIR}/repo"
  mkdir -p "$sandbox"/{flux,clusters/{dev,staging,prod},bin}
  git init -q "$sandbox"
  cp "$repo_root/flux/gotk-sync.yaml" "$sandbox/flux/gotk-sync.yaml"
  for tool in kubectl flux sops; do
    printf '#!/bin/sh\nexec python3 "$BOOTSTRAP_TEST_FAKE_API" %s "$@"\n' "$tool" > "$sandbox/bin/$tool"
    chmod +x "$sandbox/bin/$tool"
  done
  export PATH="$sandbox/bin:$PATH"
  export BOOTSTRAP_TEST_STATE="$sandbox/state.json"
  export BOOTSTRAP_TEST_FAKE_API="$repo_root/tests/fixtures/flux_bootstrap_fake_api.py"
  export KUBECONFIG="$sandbox/kubeconfig"
  touch "$KUBECONFIG"
  unset CLUSTER_ENV
  cd "$sandbox"
}

set_state() {
  printf '%s\n' "$1" > "$BOOTSTRAP_TEST_STATE"
}

bootstrap() {
  bash "$repo_root/scripts/flux-bootstrap.sh" "$@"
}

# Inspect recorded API calls, not just successful script exit.
verify_state() {
  python3 - "$1" <<'PY'
import json
import os
import sys

with open(os.environ["BOOTSTRAP_TEST_STATE"]) as stream:
    state = json.load(stream)
calls = state["calls"]
reconcile = [c for c in calls if c[:2] == ["flux", "reconcile"]]
mode = sys.argv[1]
if mode.startswith("./clusters/"):
    assert state["path"] == mode
    manifests = [d for d in state["submitted"] if d["kind"] == "Kustomization"]
    assert len(manifests) == 1 and manifests[0]["spec"]["path"] == mode
    assert len(reconcile) == 2
    for name in ("gitrepositories.source.toolkit.fluxcd.io",
                 "kustomizations.kustomize.toolkit.fluxcd.io"):
        wait = ["kubectl", "wait", "--for=condition=Established", f"crd/{name}", "--timeout=60s"]
        assert calls.index(wait) < calls.index(["kubectl", "apply", "-f", "-", "--server-side",
                                               "--force-conflicts"])
elif mode == "no-api":
    assert not calls
elif mode == "read-only":
    assert calls and all(c[0] == "kubectl" and "get" in c for c in calls)
    assert "submitted" not in state and not reconcile
elif mode == "no-sync":
    assert "submitted" not in state and not reconcile
elif mode == "no-reconcile":
    assert "submitted" in state and not reconcile
elif mode == "source-only":
    assert len(reconcile) == 1 and reconcile[0][:4] == ["flux", "reconcile", "source", "git"]
else:
    raise AssertionError(mode)
PY
}

@test "bootstrap only submits selected overlay and handles deprecated alias" {
  for env in dev staging prod int; do
    set_state '{"calls":[],"crd":false,"path":null}'
    run bootstrap "$env"
    [ "$status" -eq 0 ]
    expected="$env"
    [ "$env" != int ] || expected=staging
    verify_state "./clusters/$expected"
  done
}

@test "bootstrap accepts explicit environment variable and an existing matching platform" {
  set_state '{"calls":[],"crd":true,"path":"./clusters/staging"}'
  export CLUSTER_ENV=staging
  run bootstrap
  [ "$status" -eq 0 ]
  verify_state "./clusters/staging"
}

@test "bootstrap preserves an existing secret and distinguishes missing-secret apply from sync" {
  for exists in true false; do
    set_state '{"calls":[],"crd":false,"path":null,"secret_exists":'"$exists"'}'
    run bootstrap staging
    [ "$status" -eq 0 ]
    verify_state "./clusters/staging"
    python3 - "$exists" <<'PYTEST'
import json
import os
import sys

with open(os.environ["BOOTSTRAP_TEST_STATE"]) as stream:
    state = json.load(stream)
if sys.argv[1] == "true":
    assert "secret_applied" not in state
    assert ["kubectl", "apply", "-f", "-"] not in state["calls"]
else:
    assert state["secret_created_dry_run"] is True
    assert state["secret_exists"] is True
    assert state["secret_applied"] == {
        "apiVersion": "v1", "kind": "Secret",
        "metadata": {"name": "sops-age", "namespace": "flux-system"},
    }
    assert state["calls"].index(
        ["kubectl", "apply", "-f", "-", "--server-side", "--force-conflicts"]
    ) < state["calls"].index(["kubectl", "apply", "-f", "-"])
PYTEST
  done
}

@test "bootstrap rejects missing unknown extra and missing overlay before API" {
  set_state '{"calls":[],"crd":false,"path":null}'
  run bootstrap
  [ "$status" -ne 0 ]
  verify_state no-api
  run bootstrap unknown
  [ "$status" -ne 0 ]
  verify_state no-api
  run bootstrap staging prod
  [ "$status" -ne 0 ]
  verify_state no-api
  rmdir "$sandbox/clusters/dev"
  run bootstrap dev
  [ "$status" -ne 0 ]
  verify_state no-api
}

@test "bootstrap rejects invalid template before calling API" {
  set_state '{"calls":[],"crd":false,"path":null}'
  printf '  path: ./clusters/prod\n' >> "$sandbox/flux/gotk-sync.yaml"
  run bootstrap staging
  [ "$status" -ne 0 ]
  verify_state no-api
}

@test "bootstrap stops before mutation for existing wrong blank or legacy platform" {
  for state in \
    '{"calls":[],"crd":true,"path":"./clusters/prod"}' \
    '{"calls":[],"crd":true,"path":""}' \
    '{"calls":[],"crd":true,"path":null,"legacy":true}' \
    '{"calls":[],"crd":true,"path":"./clusters/staging","legacy":true}'; do
    set_state "$state"
    run bootstrap staging
    [ "$status" -ne 0 ]
    verify_state read-only
  done
}

@test "bootstrap refuses required read or CRD establishment errors and later owner drift" {
  for failure in crd-read legacy-read platform-read \
    crd/gitrepositories.source.toolkit.fluxcd.io \
    crd/kustomizations.kustomize.toolkit.fluxcd.io; do
    set_state "{\"calls\":[],\"crd\":true,\"path\":null,\"failure\":\"$failure\"}"
    run bootstrap staging
    [ "$status" -ne 0 ]
    verify_state no-sync
  done
  for drift in controllers legacy-controllers; do
    set_state "{\"calls\":[],\"crd\":false,\"path\":null,\"drift\":\"$drift\"}"
    run bootstrap staging
    [ "$status" -ne 0 ]
    verify_state no-sync
  done
}

@test "bootstrap stops on incorrect readback after sync or source reconcile" {
  set_state '{"calls":[],"crd":false,"path":null,"drift":"sync"}'
  run bootstrap staging
  [ "$status" -ne 0 ]
  verify_state no-reconcile
  set_state '{"calls":[],"crd":false,"path":null,"drift":"source"}'
  run bootstrap staging
  [ "$status" -ne 0 ]
  verify_state source-only
}
