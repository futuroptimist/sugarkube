#!/usr/bin/env bash
set -euo pipefail

# flux-bootstrap.sh bootstraps a k3s cluster with Flux and SOPS support.
# The script is idempotent: rerunning it updates Flux components and syncs Git state.

REPO_ROOT="$(git rev-parse --show-toplevel)"
if [ "$#" -gt 1 ]; then
  echo "Usage: flux-bootstrap.sh dev|staging|prod" >&2
  exit 1
fi
if [ "$#" -eq 1 ]; then
  CLUSTER_ENV="$1"
else
  CLUSTER_ENV="${CLUSTER_ENV:-}"
fi

if [ "${CLUSTER_ENV}" = "int" ]; then
  echo "WARNING: environment 'int' is deprecated; using 'staging'." >&2
  CLUSTER_ENV="staging"
fi
case "$CLUSTER_ENV" in
  dev|staging|prod) ;;
  *)
    echo "Select an explicit environment: dev, staging or prod." >&2
    exit 1
    ;;
esac

EXPECTED_PATH="./clusters/${CLUSTER_ENV}"
if [ ! -d "${REPO_ROOT}/clusters/${CLUSTER_ENV}" ]; then
  echo "Selected environment overlay is missing." >&2
  exit 1
fi

# The checked-in sync template has a production placeholder. Render exactly
# one known path before any API operation; never apply it then patch the path.
if ! SYNC_MANIFEST="$(awk -v path="$EXPECTED_PATH" '
    $0 == "---" { kind = ""; name = ""; namespace = ""; in_spec = 0 }
    /^kind:/ { kind = $0 }
    $0 == "  name: platform" { name = $0 }
    $0 == "  namespace: flux-system" { namespace = $0 }
    $0 == "spec:" { in_spec = 1 }
    /^[[:space:]]+path[[:space:]]*:/ {
      matches++
      if ($0 != "  path: ./clusters/prod" || kind != "kind: Kustomization" ||
          name != "  name: platform" || namespace != "  namespace: flux-system" ||
          !in_spec) invalid = 1
      $0 = "  path: " path
    }
    { print }
    END { if (matches != 1 || invalid) exit 1 }
  ' "${REPO_ROOT}/flux/gotk-sync.yaml")"; then
  echo "Expected exactly one environment path placeholder in the Flux sync template." >&2
  exit 1
fi

if ! command -v flux >/dev/null 2>&1; then
  echo "flux CLI is required. Install from https://fluxcd.io/flux/ before running." >&2
  exit 1
fi

if ! command -v sops >/dev/null 2>&1; then
  echo "sops is required to decrypt secrets." >&2
  exit 1
fi

KUBECONFIG_PATH="${KUBECONFIG:-$HOME/.kube/config}"
if [ ! -f "$KUBECONFIG_PATH" ]; then
  echo "kubeconfig not found at $KUBECONFIG_PATH" >&2
  exit 1
fi

# A previously established platform may be reconciled only in its existing
# environment. A missing CRD is expected on a new installation, not an API
# error. Check before creating the namespace or updating controllers.
PLATFORM_CRD="kustomizations.kustomize.toolkit.fluxcd.io"
# An older installation may reconcile through a legacy flux-system Kustomization.
# Never introduce a second platform owner implicitly; migration is separate.
check_no_legacy_kustomization() {
  local legacy
  legacy="$(kubectl -n flux-system get kustomization flux-system \
    --ignore-not-found -o name)" || return 1
  if [ -n "$legacy" ]; then
    echo "Legacy Flux Kustomization exists; stop for a separate migration review." >&2
    return 1
  fi
}

# Include the name so an existing object with a missing path is not mistaken
# for an absent object (only --ignore-not-found may yield empty output).
check_existing_platform_path() {
  local current
  check_no_legacy_kustomization || return 1
  current="$(kubectl -n flux-system get kustomization platform \
    --ignore-not-found -o 'jsonpath={.metadata.name}{"\t"}{.spec.path}')" || return 1
  if [ -n "$current" ] && [ "$current" != "platform"$'\t'"$EXPECTED_PATH" ]; then
    echo "Existing Flux platform path differs from the selected environment; stop and reconcile identity." >&2
    return 1
  fi
}

require_platform_path() {
  local current
  check_no_legacy_kustomization || return 1
  current="$(kubectl -n flux-system get kustomization platform -o 'jsonpath={.spec.path}')" || return 1
  if [ "$current" != "$EXPECTED_PATH" ]; then
    echo "Flux platform path readback did not match the selected environment; refusing reconciliation." >&2
    return 1
  fi
}

crd="$(kubectl get crd "$PLATFORM_CRD" --ignore-not-found -o name)"
if [ -n "$crd" ]; then
  check_existing_platform_path
fi

echo ":: Ensuring flux-system namespace exists"
kubectl get namespace flux-system >/dev/null 2>&1 || kubectl create namespace flux-system

echo ":: Applying Flux components"
flux install --export >"${REPO_ROOT}/flux/tmp-install.yaml"
kubectl apply -f "${REPO_ROOT}/flux/tmp-install.yaml"
rm -f "${REPO_ROOT}/flux/tmp-install.yaml"

echo ":: Waiting for the Flux API resources"
for crd in gitrepositories.source.toolkit.fluxcd.io "$PLATFORM_CRD"; do
  kubectl wait --for=condition=Established "crd/$crd" --timeout=60s
done

# Catch a selected-path change before submitting the desired state.
check_existing_platform_path

echo ":: Applying repository and selected-environment kustomization"
printf '%s\n' "$SYNC_MANIFEST" | kubectl apply -f - --server-side --force-conflicts
require_platform_path

if kubectl get secret -n flux-system sops-age >/dev/null 2>&1; then
  echo ":: sops-age secret already present"
else
  echo ":: Creating placeholder sops-age secret"
  kubectl create secret generic sops-age \
    --namespace flux-system \
    --from-literal=age.agekey="AGE-SECRET-KEY-PLACEHOLDER" \
    --dry-run=client -o yaml | kubectl apply -f -
fi

echo ":: Labeling flux-system namespace for garbage collection safety"
kubectl label namespace flux-system toolkit.fluxcd.io/tenant=platform --overwrite

echo ":: Verifying decryption configuration"
flux get sources git flux-system || true
require_platform_path
flux reconcile source git flux-system --namespace flux-system

# Revalidate immediately before reconciling the platform.
require_platform_path
flux reconcile kustomization platform --namespace flux-system --with-source

echo "Bootstrap complete for environment '${CLUSTER_ENV}'."
