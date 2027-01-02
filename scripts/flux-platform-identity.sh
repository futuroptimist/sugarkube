#!/usr/bin/env bash
# Internal metadata-only Flux ownership checks shared by bootstrap/reconcile.
# Never read a Secret object or print the source identity fields.

flux_platform_load_template() {
  local template="$1"
  local expected
  # This repository's sync template deliberately uses simple scalar identity
  # fields. Reject ambiguous or unsupported source shapes instead of guessing.
  if ! expected="$(awk '
    function record(key, prefix, pattern, value) {
      if (++seen[key] != 1 || index($0, prefix) != 1) bad = 1
      value = substr($0, length(prefix) + 1)
      if (value !~ pattern) bad = 1
      values[key] = value
    }
    BEGIN { doc = 1 }
    /^[ ]*(#.*)?$/ { next }
    # No YAML directives, tabs, quoted keys, flow mappings, anchors, aliases,
    # merge keys or scalar continuations. Only the reviewed plain grammar.
    /\t/ { bad = 1; next }
    $0 == "---" { doc++; top = ""; section = ""; next }
    /^[^[:space:]]/ {
      top = ""; section = ""
      if ($0 ~ /^apiVersion[[:space:]]*:/)
        record("api" doc, "apiVersion: ", "^[[:alnum:]./]+$")
      else if ($0 ~ /^kind[[:space:]]*:/)
        record("kind" doc, "kind: ", "^[[:alnum:]]+$")
      else if ($0 ~ /^metadata[[:space:]]*:/) {
        if (++seen["metadata" doc] != 1 || $0 != "metadata:") bad = 1
        top = "metadata"
      } else if ($0 ~ /^spec[[:space:]]*:/) {
        if (++seen["spec" doc] != 1 || $0 != "spec:") bad = 1
        top = "spec"
      } else bad = 1
      next
    }
    top == "metadata" && /^  name[[:space:]]*:/ {
      record("name" doc, "  name: ", "^[[:alnum:].-]+$"); next
    }
    top == "metadata" && /^  namespace[[:space:]]*:/ {
      record("namespace" doc, "  namespace: ", "^[[:alnum:].-]+$"); next
    }
    top == "metadata" { bad = 1; next }
    top == "spec" && /^  [^[:space:]]/ {
      section = ""
      if (doc == 1 && $0 ~ /^  url[[:space:]]*:/)
        record("url", "  url: ", "^(ssh|https?)://[[:alnum:]_.:/@%+~-]+$")
      else if (doc == 1 && $0 ~ /^  ref[[:space:]]*:/) {
        if (++seen["ref"] != 1 || $0 != "  ref:") bad = 1
        section = "ref"
      } else if (doc == 1 && $0 ~ /^  secretRef[[:space:]]*:/) {
        if (++seen["secretRef"] != 1 || $0 != "  secretRef:") bad = 1
        section = "secretRef"
      } else if ($0 ~ /^  interval[[:space:]]*:/) {
        record("interval" doc, "  interval: ", "^[0-9]+[smh]$")
      } else if (doc == 2 && $0 ~ /^  sourceRef[[:space:]]*:/) {
        if (++seen["sourceRef"] != 1 || $0 != "  sourceRef:") bad = 1
        section = "sourceRef"
      } else if (doc == 2 && $0 ~ /^  prune[[:space:]]*:/) {
        record("prune", "  prune: ", "^(true|false)$")
      } else if (doc == 2 && $0 ~ /^  wait[[:space:]]*:/) {
        record("wait", "  wait: ", "^(true|false)$")
      } else if (doc == 2 && $0 ~ /^  path[[:space:]]*:/) {
        record("path", "  path: ", "^\\./clusters/(dev|staging|prod)$")
      } else if (doc == 2 && $0 ~ /^  (healthChecks|decryption|postBuild)[[:space:]]*:/) {
        key = $0; sub(/:.*/, "", key); sub(/^  /, "", key)
        if (++seen[key] != 1 || $0 != "  " key ":") bad = 1
        section = key
      } else bad = 1
      next
    }
    top == "spec" && section == "ref" {
      if ($0 ~ /^    branch[[:space:]]*:/)
        record("branch", "    branch: ", "^[[:alnum:]_./-]+$")
      else bad = 1
      next
    }
    top == "spec" && section == "secretRef" {
      if ($0 ~ /^    name[[:space:]]*:/)
        record("secret", "    name: ", "^[[:alnum:].-]+$")
      else bad = 1
      next
    }
    top == "spec" && section == "sourceRef" {
      if ($0 ~ /^    kind[[:space:]]*:/)
        record("sourceKind", "    kind: ", "^[[:alnum:]]+$")
      else if ($0 ~ /^    name[[:space:]]*:/)
        record("sourceName", "    name: ", "^[[:alnum:].-]+$")
      else if ($0 ~ /^    namespace[[:space:]]*:/)
        record("sourceNamespace", "    namespace: ", "^[[:alnum:].-]+$")
      else bad = 1
      next
    }
    top == "spec" && section == "healthChecks" {
      if ($0 ~ /^    - apiVersion: [[:alnum:]./]+$/) healthItem++
      else if ($0 ~ /^      (kind|name|namespace): [[:alnum:].-]+$/ && healthItem) {
        key = $0; sub(/:.*/, "", key)
        if (++seen["health" healthItem key] != 1) bad = 1
      } else bad = 1
      next
    }
    top == "spec" && section == "decryption" {
      if ($0 ~ /^    provider: [[:alnum:].-]+$/)
        record("decryptionProvider", "    provider: ", "^[[:alnum:].-]+$")
      else if ($0 == "    secretRef:" && ++seen["decryptionSecretRef"] == 1)
        section = "decryptionSecret"
      else bad = 1
      next
    }
    top == "spec" && section == "decryptionSecret" {
      if ($0 ~ /^      name: [[:alnum:].-]+$/)
        record("decryptionSecret", "      name: ", "^[[:alnum:].-]+$")
      else bad = 1
      next
    }
    top == "spec" && section == "postBuild" {
      if ($0 == "    substituteFrom:" && ++seen["substituteFrom"] == 1)
        section = "substituteFrom"
      else bad = 1
      next
    }
    top == "spec" && section == "substituteFrom" {
      if ($0 ~ /^      - kind: [[:alnum:]]+$/) substituteItem++
      else if ($0 ~ /^        name: [[:alnum:].-]+$/ && substituteItem) {
        if (++seen["substituteName" substituteItem] != 1) bad = 1
      } else bad = 1
      next
    }
    { bad = 1 }
    END {
      if (doc != 2 || values["api1"] != "source.toolkit.fluxcd.io/v1" ||
          values["api2"] != "kustomize.toolkit.fluxcd.io/v1" ||
          values["kind1"] != "GitRepository" || values["kind2"] != "Kustomization" ||
          values["name1"] != "flux-system" || values["name2"] != "platform" ||
          values["namespace1"] != "flux-system" || values["namespace2"] != "flux-system" ||
          values["sourceKind"] != "GitRepository" || values["sourceName"] != "flux-system" ||
          (seen["sourceNamespace"] && values["sourceNamespace"] != "flux-system") ||
          !values["url"] || !values["branch"] || !values["secret"] || bad)
        exit 1
      printf "%s\t%s\t%s\n", values["url"], values["branch"], values["secret"]
    }
  ' "$template")"; then
    echo "Flux sync template has unsupported or ambiguous source identity; refusing operation." >&2
    return 1
  fi
  IFS=$'\t' read -r FLUX_EXPECTED_URL FLUX_EXPECTED_BRANCH FLUX_EXPECTED_SECRET <<< "$expected"
}

# Allow absent CRDs/objects only during explicitly fresh bootstrap phases.
# Once a platform exists its referenced source must also exist and match.
flux_platform_check_identity() {
  local expected_path="$1"
  local require_crds="$2"
  local require_objects="$3"
  local probe_crds="${4:-1}"
  local source_crd platform_crd source="" platform="" legacy=""
  local source_expected platform_expected
  if [ "$probe_crds" = 1 ]; then
    source_crd="$(kubectl get crd gitrepositories.source.toolkit.fluxcd.io --ignore-not-found -o name)" || return 1
    platform_crd="$(kubectl get crd kustomizations.kustomize.toolkit.fluxcd.io --ignore-not-found -o name)" || return 1
    if [ "$require_crds" = 1 ] && { [ -z "$source_crd" ] || [ -z "$platform_crd" ]; }; then
      echo "Required Flux CRDs are missing; refusing operation." >&2
      return 1
    fi
  else
    # Reconcile only needs the existing namespaced resources, not permission
    # to inspect CRDs. Missing APIs/read errors are fatal on the direct GETs.
    source_crd=present
    platform_crd=present
  fi
  if [ -n "$source_crd" ]; then
    source="$(kubectl -n flux-system get gitrepository flux-system --ignore-not-found \
      -o 'jsonpath={.metadata.name}{"\t"}{.spec.url}{"\t"}{.spec.ref.branch}{"\t"}{.spec.ref.tag}{"\t"}{.spec.ref.semver}{"\t"}{.spec.ref.name}{"\t"}{.spec.ref.commit}{"\t"}{.spec.secretRef.name}{"\t"}{.spec.provider}{"\t"}{.spec.serviceAccountName}{"\t"}{.spec.proxySecretRef.name}')" || return 1
    source_expected="flux-system"$'\t'"$FLUX_EXPECTED_URL"$'\t'"$FLUX_EXPECTED_BRANCH"$'\t\t\t\t\t'"$FLUX_EXPECTED_SECRET"
    if [ -n "$source" ] && [ "$source" != "$source_expected"$'\t\t\t' ] && \
      [ "$source" != "$source_expected"$'\tgeneric\t\t' ]; then
      echo "Existing Flux GitRepository identity differs from the reviewed sync template; refusing operation." >&2
      return 1
    fi
  fi
  if [ -n "$platform_crd" ]; then
    legacy="$(kubectl -n flux-system get kustomization flux-system --ignore-not-found -o name)" || return 1
    if [ -n "$legacy" ]; then
      echo "Legacy Flux Kustomization exists; stop for a separate migration review." >&2
      return 1
    fi
    platform="$(kubectl -n flux-system get kustomization platform --ignore-not-found \
      -o 'jsonpath={.metadata.name}{"\t"}{.spec.path}{"\t"}{.spec.sourceRef.kind}{"\t"}{.spec.sourceRef.name}{"\t"}{.spec.sourceRef.namespace}')" || return 1
    platform_expected="platform"$'\t'"$expected_path"$'\tGitRepository\tflux-system\t'
    if [ -n "$platform" ] && [ "$platform" != "$platform_expected" ] && \
      [ "$platform" != "${platform_expected}flux-system" ]; then
      echo "Existing Flux platform path or source reference differs from the reviewed sync template; refusing operation." >&2
      return 1
    fi
  fi
  if { [ -n "$platform" ] || [ "$require_objects" = 1 ]; } && [ -z "$source" ]; then
    echo "Expected Flux GitRepository is absent; refusing operation." >&2
    return 1
  fi
  if [ "$require_objects" = 1 ] && [ -z "$platform" ]; then
    echo "Expected Flux platform is absent; refusing operation." >&2
    return 1
  fi
}
