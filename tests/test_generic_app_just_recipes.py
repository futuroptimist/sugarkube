"""Stubbed just tests for generic Sugarkube app recipes."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import pty
import select
import subprocess
import sys
import time
import warnings
from pathlib import Path

import pytest

from scripts import app_chart
from scripts import app_verify
from scripts import dspace_release_manifest as release_manifest
from scripts.app_verify import base_url_from_host, tokenplace_meta_failure

REPO_ROOT = Path(__file__).resolve().parents[1]

CHART_BLOB = b"offline chart archive stub"
CHART_BLOB_DIGEST = "sha256:" + hashlib.sha256(CHART_BLOB).hexdigest()
CHART_MANIFEST = json.dumps(
    {
        "schemaVersion": 2,
        "config": {"digest": "sha256:" + "5" * 64},
        "layers": [
            {
                "mediaType": app_chart.HELM_CHART_LAYER,
                "digest": CHART_BLOB_DIGEST,
                "size": len(CHART_BLOB),
            }
        ],
    }
)
CHART_DIGEST = "sha256:" + hashlib.sha256(CHART_MANIFEST.encode()).hexdigest()


def _release_deployment(app: str, body: str = "") -> str:
    container = "relay" if app == "tokenplace" else app
    return f"""apiVersion: apps/v1
kind: Deployment
metadata:
  name: {app}
  labels:
    app.kubernetes.io/instance: {app}
spec:
  template:
    spec:
      containers:
        - name: {container}
          image: ghcr.io/example/{app}:main-deadbee
{body}"""


def _write_executable(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)


@pytest.fixture()
def generic_app_stub_env(tmp_path: Path, ensure_just_available: Path) -> dict[str, str]:
    assert ensure_just_available.exists()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_path = tmp_path / "helm.log"
    smoke = bin_dir / "dspace-smoke"
    _write_executable(smoke, "#!/bin/sh\nexit 0\n")
    runtime_verifier = bin_dir / "dspace-runtime-verifier"
    _write_executable(
        runtime_verifier,
        """#!/usr/bin/env python3
import json
import sys
args = sys.argv[1:]
def value(flag):
    return args[args.index(flag) + 1]
if args[0] == "capabilities":
    print(json.dumps({"schemaVersion": 1, "environment": value("--environment"), "release": value("--release"), "namespace": value("--namespace"), "capabilities": ["applicationVersion", "runtimeSourceRevision", "frontendSourceRevision", "defaultProvider", "publicJourneys"]}))
else:
    manifest = json.load(open(value("--manifest"), encoding="utf-8"))
    print(json.dumps({"schemaVersion": 1, "environment": value("--environment"), "release": value("--release"), "namespace": value("--namespace"), "applicationVersion": manifest["applicationVersion"], "runtimeSourceRevision": manifest["sourceRevision"], "frontendSourceRevision": manifest["sourceRevision"], "defaultProvider": manifest["expectedDefaultChatProvider"], "journeys": [{"name": "/build-info.json", "passed": True}, {"name": "/", "passed": True}, {"name": "/chat", "passed": True}]}))
""",
    )
    runtime_verifier_log = tmp_path / "runtime-verifier.log"
    _write_executable(
        bin_dir / "python3",
        f"""#!/bin/sh
if [ "${{1:-}}" = {str(REPO_ROOT / 'scripts/dspace_runtime_verifier.py')!r} ]; then
  printf '%s\\n' "$*" >> {str(runtime_verifier_log)!r}
  environment=""
  previous=""
  for argument in "$@"; do
    [ "$previous" != --environment ] || environment="$argument"
    previous="$argument"
  done
  printf 'runtime-verifier %s\\n' "$environment" >> {str(tmp_path / 'commands.log')!r}
  if [ "$environment" = prod ] && [ "${{SUGARKUBE_STUB_PROD_VERIFIER_FAIL:-}}" = 1 ]; then
    exit 1
  fi
  shift
  exec {sys.executable!r} {str(runtime_verifier)!r} "$@"
fi
if [ "${{1:-}}" = {str(REPO_ROOT / 'scripts/dspace_release_manifest.py')!r} ]; then
  printf 'release-manifest %s\\n' "${{2:-}}" >> {str(tmp_path / 'commands.log')!r}
fi
exec {sys.executable!r} "$@"
""",
    )
    kubeconfig = """apiVersion: v1
clusters:
- cluster:
    server: https://127.0.0.1:6443
  name: default
contexts:
- context:
    cluster: default
    user: default
  name: default
current-context: default
users:
- name: default
  user: {}
"""
    _write_executable(
        bin_dir / "sudo",
        f"""#!/usr/bin/env bash
set -euo pipefail
if [ "${{1:-}}" = "cp" ]; then
  mkdir -p "$(dirname "${{3}}")"
  cat > "${{3}}" <<'KUBECONFIG'
{kubeconfig}KUBECONFIG
  exit 0
fi
if [ "${{1:-}}" = "chown" ]; then
  exit 0
fi
"$@"
""",
    )
    _write_executable(
        bin_dir / "kubectl",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> {str(tmp_path / "kubectl.log")!r}
printf 'kubectl %s\n' "$*" >> {str(tmp_path / "commands.log")!r}
if [[ "$*" == *"get pods"* && "$*" == *"-o json"* ]]; then
  printf '{{"items":[{{"metadata":{{"name":"dspace-0","labels":{{"app.kubernetes.io/name":"dspace","app.kubernetes.io/instance":"dspace"}},"ownerReferences":[{{"kind":"ReplicaSet","name":"dspace-rs","uid":"rs-uid","controller":true}}]}},"spec":{{"containers":[{{"name":"dspace","image":"ghcr.io/democratizedspace/dspace:main-abcdef0@sha256:1111111111111111111111111111111111111111111111111111111111111111"}}]}},"status":{{"phase":"Running","startTime":"2026-07-26T12:10:00Z","conditions":[{{"type":"Ready","status":"True"}}],"containerStatuses":[{{"name":"dspace","imageID":"ghcr.io/democratizedspace/dspace@sha256:%s","state":{{"running":{{}}}}}}]}}}}]}}\n' "${{SUGARKUBE_STUB_IMAGE_DIGEST_HEX:-1111111111111111111111111111111111111111111111111111111111111111}}"
  exit 0
fi
if [[ "$*" == *"get replicasets,deployments"* && "$*" == *"-o json"* ]]; then
  printf '{{"items":[{{"kind":"ReplicaSet","metadata":{{"name":"dspace-rs","uid":"rs-uid","labels":{{"app.kubernetes.io/name":"dspace","app.kubernetes.io/instance":"dspace"}},"ownerReferences":[{{"kind":"Deployment","name":"dspace","uid":"deploy-uid","controller":true}}]}}}},{{"kind":"Deployment","metadata":{{"name":"dspace","uid":"deploy-uid","labels":{{"app.kubernetes.io/name":"dspace","app.kubernetes.io/instance":"dspace","app.kubernetes.io/managed-by":"Helm"}},"annotations":{{"meta.helm.sh/release-name":"dspace","meta.helm.sh/release-namespace":"dspace"}}}}}}]}}\n'
  exit 0
fi
if [[ "$*" == *"get nodes -o json"* ]]; then
  env_label="${{SUGARKUBE_STUB_NODE_ENV:-staging}}"
  [[ "$*" != *"staging-kubeconfig"* ]] || env_label=staging
  cluster_label="${{SUGARKUBE_STUB_CLUSTER:-sugar}}"
  printf '{{"items":[{{"metadata":{{"name":"sugarkube3","labels":{{"sugarkube.env":"%s","sugarkube.cluster":"%s"}}}}}},{{"metadata":{{"name":"sugarkube4","labels":{{"sugarkube.env":"%s","sugarkube.cluster":"%s"}}}}}}]}}\n' "$env_label" "$cluster_label" "$env_label" "$cluster_label"
  exit 0
fi
if [[ "$*" == *"config current-context"* ]]; then printf 'sugar-prod\n'; exit 0; fi
if [[ "$*" == *"config view"* ]]; then printf 'https://127.0.0.1:6443'; exit 0; fi
if [[ "$*" == *"get deploy,statefulset,daemonset"* ]]; then
  printf 'Deployment/danielsmith\n'
  exit 0
fi
if [[ "$*" == *"get deploy,statefulset"* ]]; then
  printf 'Deployment/tokenplace\n'
  exit 0
fi
if [[ "$*" == *"get ingress"* && "$*" == *"jsonpath"* ]]; then
  if [ "${{SUGARKUBE_STUB_KUBECTL_INGRESS_FAIL:-}}" = "1" ]; then
    echo 'error: context sugar-staging does not exist' >&2
    exit 1
  fi
  printf 'example.test'
  exit 0
fi
if [[ "$*" == *"get deploy/tokenplace"* || "$*" == *"get deploy dspace"* ]]; then
  printf 'app=ghcr.io/example/app:main-deadbee\n'
  exit 0
fi
if [[ "$*" == *"get Deployment/danielsmith"* ]]; then
  printf 'app=ghcr.io/example/app:main-deadbee\n'
  exit 0
fi
exit 0
""",
    )
    _write_executable(
        bin_dir / "helm",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> {str(log_path)!r}
printf 'helm %s\n' "$*" >> {str(tmp_path / "commands.log")!r}
if [ "${{1:-}}" = upgrade ]; then
  previous=""
  for argument in "$@"; do
    if [ "$previous" = --description ]; then
      printf '%s' "$argument" > {str(tmp_path / "helm-description")!r}
      break
    fi
    previous="$argument"
  done
fi
if [[ "$*" == *"status dspace --namespace dspace -o json" ]]; then
  chart_version="${{SUGARKUBE_STUB_CHART_VERSION:-3.1.2}}"
  if [ -z "${{SUGARKUBE_STUB_CHART_VERSION:-}}" ] && [ "${{SUGARKUBE_STUB_NODE_ENV:-staging}}" = prod ]; then chart_version=3.0.3; fi
  description="$(cat {str(tmp_path / "helm-description")!r} 2>/dev/null || true)"
  revision=7
  if [[ "$*" == *"staging-kubeconfig"* ]]; then
    revision="${{SUGARKUBE_STUB_STAGING_HELM_REVISION:-7}}"
  fi
  printf '{{"name":"dspace","namespace":"dspace","version":%s,"info":{{"status":"deployed","description":"%s"}},"chart":{{"metadata":{{"name":"dspace","version":"%s"}}}}}}\n' "$revision" "$description" "$chart_version"
  exit 0
fi
if [[ "$*" == *"get values"* ]]; then
  if [ "${{SUGARKUBE_STUB_HELM_GET_VALUES_FAIL:-}}" = "1" ]; then
    echo 'Error: Kubernetes cluster unreachable for context sugar-staging' >&2
    exit 1
  fi
  if [ "${{SUGARKUBE_STUB_NODE_ENV:-staging}}" = prod ]; then
    printf '{{"image":{{"repository":"%s","tag":"%s","pullPolicy":"%s"}},"metrics":{{"enabled":true,"auth":{{"existingSecret":"dspace-prod-metrics-token","secretKey":"token"}}}},"serviceMonitor":{{"enabled":true,"interval":"30s","scrapeTimeout":"10s","additionalLabels":{{"release":"kube-prometheus-stack"}},"cluster":"sugarkube-prod"}},"ingress":{{"host":"%s"}}}}\n' \
      "${{SUGARKUBE_STUB_HELM_REPOSITORY:-ghcr.io/democratizedspace/dspace}}" \
      "${{SUGARKUBE_STUB_HELM_TAG:-main-abcdef0@sha256:1111111111111111111111111111111111111111111111111111111111111111}}" \
      "${{SUGARKUBE_STUB_HELM_PULL_POLICY:-Always}}" \
      "${{SUGARKUBE_STUB_HELM_HOST:-example.test}}"
  else
    printf '{{"image":{{"repository":"%s","tag":"%s","pullPolicy":"%s"}},"metrics":{{"enabled":false}},"serviceMonitor":{{"enabled":false}},"ingress":{{"host":"%s"}}}}\n' \
      "${{SUGARKUBE_STUB_HELM_REPOSITORY:-ghcr.io/democratizedspace/dspace}}" \
      "${{SUGARKUBE_STUB_HELM_TAG:-main-abcdef0@sha256:1111111111111111111111111111111111111111111111111111111111111111}}" \
      "${{SUGARKUBE_STUB_HELM_PULL_POLICY:-Always}}" \
      "${{SUGARKUBE_STUB_HELM_HOST:-example.test}}"
  fi
  exit 0
fi
if [[ "$*" == show\ chart* ]]; then
  if [[ "$*" == *"charts/dspace"* || "$*" == *"/chart.tgz" ]]; then
    version="${{*: -1}}"
    if [[ "$version" == oci://*@sha256:* || "$version" == */chart.tgz ]]; then
      version="${{SUGARKUBE_STUB_CHART_VERSION:-3.1.2}}"
      if [ -z "${{SUGARKUBE_STUB_CHART_VERSION:-}}" ] && [ "${{SUGARKUBE_STUB_NODE_ENV:-staging}}" = prod ]; then version=3.0.3; fi
    fi
    printf 'apiVersion: v2\nname: dspace\nversion: %s\nappVersion: main-abcdef0\n' "$version"
    exit 0
  fi
  printf 'apiVersion: v2\nname: tokenplace\nversion: 0.1.4\nappVersion: main-deadbee\ndigest: sha256:abc123\n'
  exit 0
fi
if [[ "$*" == template* ]]; then
  if [[ "$*" == *"charts/dspace@sha256:"* ]] && [ "${{SUGARKUBE_STUB_HELM4_NOISE:-}}" = "1" ]; then
    printf 'Pulled: synthetic-oci-reference\nDigest: sha256:synthetic\n---\n'
  fi
  if [ "${{SUGARKUBE_STUB_KINDLESS_RENDER:-}}" = "1" ]; then
    printf 'unexpected: document-without-kind\n---\n'
  fi
  if [ "${{SUGARKUBE_STUB_HELM_TEMPLATE_FAIL:-}}" = "1" ]; then
    echo 'Error: synthetic helm template failure' >&2
    exit 1
  fi
  if [ "${{SUGARKUBE_STUB_HELM_TEMPLATE_MISSING_META:-}}" = "1" ] ||
     [ "${{SUGARKUBE_STUB_HELM_TEMPLATE_COMMENT_META:-}}" = "1" ]; then
    printf '# TOKENPLACE_IMAGE_TAG TOKENPLACE_RELEASE_VERSION TOKENPLACE_CHART_VERSION TOKENPLACE_DEPLOY_ENV
apiVersion: apps/v1
kind: Deployment
metadata:
  name: tokenplace
  labels:
    app.kubernetes.io/instance: tokenplace
spec:
  selector:
    matchLabels:
      app.kubernetes.io/instance: tokenplace
  template:
    metadata:
      labels:
        app.kubernetes.io/instance: tokenplace
    spec:
      containers:
        - name: relay
          image: ghcr.io/futuroptimist/tokenplace-relay:main-deadbee
---
apiVersion: v1
kind: Service
metadata:
  name: tokenplace
  labels:
    app.kubernetes.io/instance: tokenplace
spec:
  selector:
    app.kubernetes.io/instance: tokenplace
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: tokenplace
  labels:
    app.kubernetes.io/instance: tokenplace
spec:
  rules:
    - host: staging.token.place
'
  else
    release="${{2}}"
    app="${{release}}"
    workload="${{release}}"
    if [[ "$*" == *charts/tokenplace* ]]; then container=relay; app=tokenplace; workload="${{release}}"; fi
    container="${{container:-${{app}}}}"
    tag=main-deadbee
    previous=""
    for argument in "$@"; do
      if [ "${{previous}}" = --set ] && [[ "${{argument}}" == image.tag=* ]]; then tag="${{argument#image.tag=}}"; fi
      previous="${{argument}}"
    done
    host=example.test
    [[ "$*" != *dspace.values.staging.yaml* ]] || host=staging.democratized.space
    [[ "$*" != *dspace.values.prod.yaml* ]] || host=democratized.space
    [[ "$*" != *dspace.values.prod-subdomain.yaml* ]] || host=prod.democratized.space
    [[ "$*" != *tokenplace.values.staging.yaml* ]] || host=staging.token.place
    [[ "$*" != *tokenplace.values.prod.yaml* ]] || host=token.place
    [[ "$*" != *danielsmith.values.staging.yaml* ]] || host=staging.danielsmith.io
    [[ "$*" != *danielsmith.values.prod.yaml* ]] || host=danielsmith.io
    [[ "$*" != *jobbot3000.values.staging.yaml* ]] || host=staging.jobbot3000.tech
    [[ "$*" != *jobbot3000.values.prod.yaml* ]] || host=jobbot3000.example.test
    [[ "$*" != *gitshelves.values.staging.yaml* ]] || host=staging.gitshelves.com
    [[ "$*" != *gitshelves.values.prod.yaml* ]] || host=gitshelves.com
    metrics_secret=dspace-prod-metrics-token
    deploy_environment=staging
    metrics_cluster=sugarkube-int
    if [[ "$*" == *charts/tokenplace* ]]; then
      metrics_secret=tokenplace-staging-metrics-token
      if [[ "$*" == *tokenplace.values.prod.yaml* ]]; then
        metrics_secret=tokenplace-prod-metrics-token
        deploy_environment=prod
        metrics_cluster=sugarkube-prod
      fi
    fi
    repository=ghcr.io/example/${{app}}
    if [ "${{app}}" = tokenplace ]; then repository=ghcr.io/futuroptimist/tokenplace-relay; fi
    if [ "${{app}}" = dspace ]; then repository=ghcr.io/democratizedspace/dspace; fi
    cat <<YAML
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${{workload}}
  labels:
    app.kubernetes.io/instance: ${{release}}
spec:
  selector:
    matchLabels:
      app.kubernetes.io/instance: ${{release}}
  template:
    metadata:
      labels:
        app.kubernetes.io/instance: ${{release}}
    spec:
      containers:
        - name: ${{container}}
          image: ${{repository}}:${{tag}}
          env:
            - name: METRICS_TOKEN
              valueFrom:
                secretKeyRef:
                  name: ${{metrics_secret}}
                  key: token
            - name: TOKENPLACE_IMAGE_TAG
              value: ${{tag}}
            - name: TOKENPLACE_RELEASE_VERSION
              value: "0.1.1"
            - name: TOKENPLACE_CHART_VERSION
              value: "0.1.4"
            - name: TOKENPLACE_DEPLOY_ENV
              value: ${{deploy_environment}}
---
apiVersion: v1
kind: Service
metadata:
  name: ${{release}}
  labels:
    app.kubernetes.io/name: ${{app}}
    app.kubernetes.io/instance: ${{release}}
spec:
  selector:
    app.kubernetes.io/instance: ${{release}}
---
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: ${{release}}
  labels:
    app.kubernetes.io/instance: ${{release}}
spec:
  rules:
    - host: ${{host}}
YAML
    if [[ "$*" == *charts/tokenplace* ]]; then
      cat <<YAML
---
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: ${{release}}
  labels:
    app.kubernetes.io/instance: ${{release}}
    release: kube-prometheus-stack
spec:
  namespaceSelector:
    matchNames:
      - tokenplace
  selector:
    matchLabels:
      app.kubernetes.io/instance: ${{release}}
      app.kubernetes.io/name: tokenplace
  endpoints:
    - path: /metrics
      interval: 30s
      scrapeTimeout: 10s
      authorization:
        type: Bearer
        credentials:
          name: ${{metrics_secret}}
          key: token
      relabelings:
        - action: replace
          targetLabel: app
          replacement: tokenplace
        - action: replace
          targetLabel: environment
          replacement: ${{deploy_environment}}
        - action: replace
          targetLabel: release
          replacement: tokenplace
        - action: replace
          targetLabel: cluster
          replacement: ${{metrics_cluster}}
YAML
    fi
    if [ "${{app}}" = dspace ] && [[ "$*" == *dspace.values.staging.yaml* ]]; then
      cat <<'YAML'
---
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
    release: kube-prometheus-stack
spec:
  namespaceSelector:
    matchNames:
      - dspace
  selector:
    matchLabels:
      app.kubernetes.io/instance: dspace
      app.kubernetes.io/name: dspace
  targetLabels:
    - app.kubernetes.io/name
    - app.kubernetes.io/instance
    - app.kubernetes.io/managed-by
    - dspace.dev/app
    - dspace.dev/environment
    - dspace.dev/release
    - dspace.dev/cluster
  endpoints:
    - port: http
      path: /metrics
      interval: 30s
      scrapeTimeout: 10s
      bearerTokenSecret:
        name: dspace-staging-metrics-token
        key: token
      relabelings:
        - action: replace
          targetLabel: app
          replacement: dspace
        - action: replace
          targetLabel: environment
          replacement: staging
        - action: replace
          targetLabel: namespace
          replacement: dspace
        - action: replace
          targetLabel: release
          replacement: dspace
        - action: replace
          targetLabel: cluster
          replacement: sugarkube-int
YAML
    fi
    if [ "${{app}}" = dspace ] && [[ "$*" == *dspace.values.prod.yaml* ]]; then
      cat <<'YAML'
---
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
    release: kube-prometheus-stack
spec:
  namespaceSelector:
    matchNames:
      - dspace
  selector:
    matchLabels:
      app.kubernetes.io/instance: dspace
      app.kubernetes.io/name: dspace
  endpoints:
    - port: http
      path: /metrics
      interval: 30s
      scrapeTimeout: 10s
      bearerTokenSecret:
        name: dspace-prod-metrics-token
        key: token
      relabelings:
        - action: replace
          targetLabel: app
          replacement: dspace
        - action: replace
          targetLabel: environment
          replacement: prod
        - action: replace
          targetLabel: namespace
          replacement: dspace
        - action: replace
          targetLabel: release
          replacement: dspace
        - action: replace
          targetLabel: cluster
          replacement: sugarkube-prod
YAML
    fi
  fi
  exit 0
fi
if [[ "$*" == *" status "* ]]; then
  printf 'STATUS: deployed\n'
fi
exit 0
""",
    )
    _write_executable(
        bin_dir / "curl",
        f"""#!/usr/bin/env bash
set -euo pipefail
printf '%s\n' "$*" >> {str(tmp_path / "curl.log")!r}
body_file=""
header_file=""
url=""
method="GET"
origin=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    --connect-timeout|--max-time|-w) shift 2 ;;
    -o) body_file="$2"; shift 2 ;;
    -D) header_file="$2"; shift 2 ;;
    -X) method="$2"; shift 2 ;;
    -H)
      case "$2" in
        Origin:*) origin="${{2#Origin: }}" ;;
      esac
      shift 2
      ;;
    --data|--data-raw) shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
path="${{url#https://example.test}}"
path="${{path:-/}}"
status=200
body='{{"status":"ok"}}'
headers=$'HTTP/2 200\r\ncontent-type: application/json\r\n'
case "${{url}}" in
  https://api.github.com/orgs/futuroptimist/packages/container/charts%2Ftokenplace/versions*)
    status=404
    body='{{"message":"Not Found"}}'
    ;;
  https://api.github.com/users/futuroptimist/packages/container/charts%2Ftokenplace/versions*)
    status=200
    body='[{{"metadata":{{"container":{{"tags":["0.1.4","0.1.4-rc.1","0.1.4"]}}}}}}]'
    ;;
esac
if [ "${{method}}" = "OPTIONS" ]; then
  status="${{SUGARKUBE_STUB_CORS_PREFLIGHT_STATUS:-204}}"
  acao="${{SUGARKUBE_STUB_CORS_ACAO-*}}"
  methods="${{SUGARKUBE_STUB_CORS_METHODS:-POST, OPTIONS}}"
  allow_headers="${{SUGARKUBE_STUB_CORS_HEADERS:-content-type}}"
  credentials="${{SUGARKUBE_STUB_CORS_CREDENTIALS:-}}"
  if [ "${{acao}}" = "__origin__" ]; then acao="${{origin}}"; fi
  headers="HTTP/2 ${{status}}"$'\r\n'
  if [ "${{acao}}" != "__missing__" ]; then headers+="Access-Control-Allow-Origin: ${{acao}}"$'\r\n'; fi
  headers+="Access-Control-Allow-Methods: ${{methods}}"$'\r\n'
  headers+="Access-Control-Allow-Headers: ${{allow_headers}}"$'\r\n'
  if [ -n "${{credentials}}" ]; then headers+="Access-Control-Allow-Credentials: ${{credentials}}"$'\r\n'; fi
  body=''
fi
case "${{path}}" in
  /) body=$'<!doctype html>\n<html lang="en">\n<body>ok</body>\n</html>' ;;
  /config.json) body='{{"publicConfig":true}}' ;;
  /relay/diagnostics) body='{{"relay":"ok"}}' ;;
  /api/v1/meta) body='{{"label":"staging main-deadbee","version":"main-deadbee"}}' ;;
  /api/v1/chat/completions)
    if [ "${{method}}" != "OPTIONS" ]; then
      status="${{SUGARKUBE_STUB_CORS_ACTUAL_STATUS:-400}}"
      body='{{"error":{{"message":"invalid request"}}}}'
      acao="${{SUGARKUBE_STUB_CORS_ACTUAL_ACAO-${{SUGARKUBE_STUB_CORS_ACAO-*}}}}"
      credentials="${{SUGARKUBE_STUB_CORS_CREDENTIALS:-}}"
      if [ "${{acao}}" = "__origin__" ]; then acao="${{origin}}"; fi
      headers="HTTP/2 ${{status}}"$'\r\n'
      if [ "${{acao}}" != "__missing__" ]; then headers+="Access-Control-Allow-Origin: ${{acao}}"$'\r\n'; fi
      headers+=$'content-type: application/json\r\n'
      if [ -n "${{credentials}}" ]; then headers+="Access-Control-Allow-Credentials: ${{credentials}}"$'\r\n'; fi
    fi
    ;;
esac
if [ "${{SUGARKUBE_STUB_CURL_FAIL_PATH:-}}" = "${{path}}" ]; then
  status=503
  body='{{"status":"down"}}'
  echo 'curl: (22) The requested URL returned error: 503' >&2
fi
if [ "${{method}}" != "OPTIONS" ] && [ -n "${{SUGARKUBE_STUB_CORS_ACTUAL_CURL_EXIT:-}}" ]; then
  echo 'curl: (18) transfer closed with outstanding read data remaining' >&2
  curl_exit="${{SUGARKUBE_STUB_CORS_ACTUAL_CURL_EXIT}}"
else
  curl_exit="${{SUGARKUBE_STUB_CURL_EXIT:-0}}"
fi
if [ -n "${{header_file}}" ]; then
  printf '%s\r\n' "${{headers}}" > "${{header_file}}"
fi
if [ -n "${{body_file}}" ]; then
  printf '%s\n' "${{body}}" > "${{body_file}}"
else
  printf '%s\n' "${{body}}"
fi
printf '%s' "${{status}}"
exit "${{curl_exit}}"
""",
    )
    _write_executable(
        bin_dir / "oras",
        f"""#!/usr/bin/env python3
import json
import os
import sys
from pathlib import Path

image = "sha256:" + os.environ.get("SUGARKUBE_STUB_RESOLVED_IMAGE", "1" * 64)
chart = "sha256:" + os.environ.get("SUGARKUBE_STUB_RESOLVED_CHART", {CHART_DIGEST[7:]!r})
platform = "sha256:" + "3" * 64
image_config = "sha256:" + "4" * 64
chart_config = "sha256:" + "5" * 64
attestation = "sha256:" + "6" * 64
empty_config = "sha256:" + "7" * 64
attestation_case = os.environ.get("SUGARKUBE_STUB_ATTESTATION")
sha = "abcdef0123456789abcdef0123456789abcdef01"
args = sys.argv[1:]
with Path({str(tmp_path / "commands.log")!r}).open("a", encoding="utf-8") as log:
    log.write("oras " + " ".join(args) + "\\n")
ref = args[-1]
mutation_target = os.environ.get("SUGARKUBE_STUB_MUTATE_MANIFEST")
if mutation_target and "--descriptor" in args:
    source = Path(mutation_target)
    changed = json.loads(source.read_text())
    changed["imageDigest"] = "sha256:" + "9" * 64
    source.write_text(json.dumps(changed))
retag_marker = os.environ.get("SUGARKUBE_STUB_RETAG_MARKER")
if retag_marker and "--descriptor" in args and "charts/dspace" not in ref:
    marker = Path(retag_marker)
    if marker.exists():
        image = "sha256:" + "9" * 64
    marker.touch()
if "--descriptor" in args:
    value = {{"digest": chart if "charts/dspace" in ref else image}}
elif args[:2] == ["manifest", "fetch"] and (
    ref.endswith("@" + image)
    or ("charts/dspace" not in ref and ref.endswith("@sha256:" + "9" * 64))
):
    value = {{"manifests": [{{
        "digest": platform,
        "platform": {{"os": "linux", "architecture": "amd64"}},
    }}]}}
    if attestation_case:
        descriptor = {{
            "digest": attestation,
            "mediaType": "application/vnd.oci.image.manifest.v1+json",
            "platform": {{"os": "unknown", "architecture": "unknown"}},
            "annotations": {{
                "vnd.docker.reference.type": "attestation-manifest",
                "vnd.docker.reference.digest": platform,
            }},
        }}
        if attestation_case == "orphan":
            descriptor["annotations"]["vnd.docker.reference.digest"] = "sha256:" + "f" * 64
        elif attestation_case == "unmarked":
            descriptor.pop("annotations")
        value["manifests"].append(descriptor)
elif args[:2] == ["manifest", "fetch"] and ref.endswith("@" + attestation):
    value = {{
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {{
            "mediaType": "application/vnd.oci.empty.v1+json",
            "digest": empty_config,
        }},
        "layers": [{{"mediaType": "application/vnd.in-toto+json", "digest": "sha256:" + "8" * 64}}],
    }}
elif args[:2] == ["manifest", "fetch"] and ref.endswith("@" + platform):
    value = {{"config": {{"digest": image_config}}}}
elif args[:2] == ["manifest", "fetch"] and ref.endswith("@" + chart):
    if "--output" in args:
        data = {CHART_MANIFEST!r}
        if os.environ.get("SUGARKUBE_STUB_TAMPER_CHART") == "manifest":
            data += " "
        Path(args[args.index("--output") + 1]).write_text(data)
        raise SystemExit(0)
    value = json.loads({CHART_MANIFEST!r})
elif args[:2] == ["blob", "fetch"]:
    if ref.endswith("@" + {CHART_BLOB_DIGEST!r}):
        data = {CHART_BLOB!r}
        if os.environ.get("SUGARKUBE_STUB_TAMPER_CHART") == "layer":
            data = b"X" + data[1:]
        Path(args[args.index("--output") + 1]).write_bytes(data)
        raise SystemExit(0)
    value = {{
        "os": "linux", "architecture": "amd64",
        "config": {{"Labels": {{"org.opencontainers.image.revision": sha}}}},
    }}
    if ref.endswith("@" + empty_config) and attestation_case != "runnable-config":
        value = {{}}
else:
    raise SystemExit("unexpected oras command: " + " ".join(args))
print(json.dumps(value))
""",
    )

    env = os.environ.copy()
    env["HOME"] = str(tmp_path / "home")
    env["PATH"] = f"{bin_dir}{os.pathsep}{env.get('PATH', '')}"
    env["SUGARKUBE_HELM_ROLLOUT_TIMEOUT"] = "1s"
    env["DSPACE_SMOKE_RUNNER"] = str(smoke)
    env["HELM_LOG"] = str(log_path)
    env["RUNTIME_VERIFIER_LOG"] = str(runtime_verifier_log)
    env["KUBECTL_LOG"] = str(tmp_path / "kubectl.log")
    env["CURL_LOG"] = str(tmp_path / "curl.log")
    return env


def _run_just(args: list[str], env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["just", *args],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _assert_chart_pin_reminder(output: str, app: str) -> None:
    assert "NOTE: chart pins are explicit. `tag=...` changes only the image tag." in output
    assert f"Run `just app-chart-status app={app}`" in output
    assert f"Use `just app-chart-bump app={app} version=<version>`" in output


def test_app_chart_semver_prefers_final_release_over_matching_prerelease() -> None:
    assert sorted(["1.2.3", "1.2.3-rc.1"], key=app_chart.semver_key)[-1] == "1.2.3"


def test_app_chart_latest_version_prefers_production_safe_stable_over_prerelease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            args,
            0,
            '[{"metadata":{"container":{"tags":["1.0.0","1.0.1-alpha"]}}}]',
            "",
        )

    monkeypatch.delenv("SUGARKUBE_APP_CHART_LATEST_STUB", raising=False)
    monkeypatch.setattr(app_chart, "run", fake_run)

    latest, source = app_chart.latest_version("oci://ghcr.io/futuroptimist/charts/tokenplace")

    assert latest == "1.0.0"
    assert source == "GitHub/GHCR API"


def test_app_chart_read_pin_rejects_empty_version_file_path() -> None:
    with pytest.raises(SystemExit, match="--version-file must not be empty"):
        app_chart.read_pin("")


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (b"{}", "non-empty label"),
        (b"<html>ok</html>", "valid JSON"),
        (b'{"version":"dev"}', "non-empty label"),
        (b'{"label":"staging dev"}', "non-empty version"),
        (
            b'{"label":"staging main-deadbee","version":"dev"}',
            "staging metadata must include the immutable image tag",
        ),
        (
            b'{"label":"staging dev","version":"main-deadbee"}',
            "staging metadata must include the immutable image tag",
        ),
    ],
)
def test_tokenplace_meta_failure_rejects_invalid_or_missing_metadata(
    body: bytes, expected: str
) -> None:
    assert expected in tokenplace_meta_failure("staging", body)


def test_app_chart_parse_chart_yaml_strips_quotes_and_ignores_nested_lines() -> None:
    assert app_chart.parse_chart_yaml(
        "apiVersion: v2\nname: \"tokenplace\"\ndigest: 'sha256:abc'\n"
    ) == {
        "apiVersion": "v2",
        "name": "tokenplace",
        "digest": "sha256:abc",
    }
    with pytest.raises(ValueError):
        app_chart.parse_chart_yaml("name: tokenplace\n  malformed: nesting\n")


def test_app_chart_latest_version_reports_unsupported_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("SUGARKUBE_APP_CHART_LATEST_STUB", raising=False)

    latest, source = app_chart.latest_version("https://charts.example.test/tokenplace")

    assert latest == ""
    assert "unsupported chart registry" in source


def test_app_chart_latest_version_handles_bad_api_payload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fake_run(args: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, "not json", "")

    monkeypatch.delenv("SUGARKUBE_APP_CHART_LATEST_STUB", raising=False)
    monkeypatch.setattr(app_chart, "run", fake_run)

    latest, source = app_chart.latest_version("oci://ghcr.io/futuroptimist/charts/tokenplace")

    assert latest == ""
    assert "no semver tags found" in source


def test_app_chart_latest_version_uses_stub_without_api(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SUGARKUBE_APP_CHART_LATEST_STUB", "2.0.0")

    latest, source = app_chart.latest_version("oci://ghcr.io/futuroptimist/charts/tokenplace")

    assert latest == "2.0.0"
    assert source == "SUGARKUBE_APP_CHART_LATEST_STUB"


def test_app_chart_deployment_env_parser_accepts_quoted_release_container() -> None:
    manifest = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: custom-release
  labels:
    app.kubernetes.io/instance: custom-release
spec:
  template:
    spec:
      initContainers:
        - name: tokenplace
          env:
            - name: INIT_ONLY
      containers:
        - name: "custom-release"
          env:
            - name: "TOKENPLACE_IMAGE_TAG"
            - name: 'TOKENPLACE_RELEASE_VERSION'
        - name: metrics-sidecar
          env:
            - name: TOKENPLACE_CHART_VERSION
"""

    envs = app_chart.deployment_app_container_envs(manifest, "tokenplace", "custom-release")

    assert envs == {"TOKENPLACE_IMAGE_TAG", "TOKENPLACE_RELEASE_VERSION"}


def test_app_chart_cmd_status_reports_helm_show_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        app="tokenplace",
        chart="oci://ghcr.io/futuroptimist/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
    )
    monkeypatch.setattr(app_chart, "read_pin", lambda path: "0.1.4")
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 1, "", "missing chart"),
    )

    assert app_chart.cmd_status(args) == 1
    assert "missing chart" in capsys.readouterr().err


def test_app_chart_cmd_status_prints_metadata_without_stale_warning(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        app="tokenplace",
        chart="oci://ghcr.io/futuroptimist/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
    )
    monkeypatch.setattr(app_chart, "read_pin", lambda path: "0.1.4")
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess(
            [], 0, "apiVersion: v2\nappVersion: main-deadbee\ndigest: sha256:abc\n", ""
        ),
    )
    monkeypatch.setattr(app_chart, "latest_version", lambda chart: ("0.1.4", "test"))

    assert app_chart.cmd_status(args) == 0
    out = capsys.readouterr().out
    assert "chart appVersion: main-deadbee" in out
    assert "latest version: 0.1.4 (test)" in out
    assert "Pinned chart appears stale" not in out


def test_app_chart_cmd_bump_adds_pin_when_file_has_only_comments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pin = tmp_path / "empty.version"
    pin.write_text("# comment only\n", encoding="utf-8")
    args = argparse.Namespace(
        app="tokenplace",
        chart="oci://ghcr.io/futuroptimist/charts/tokenplace",
        version_file=str(pin),
        version="0.2.0",
    )
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 0, "apiVersion: v2\n", ""),
    )

    assert app_chart.cmd_bump(args) == 0
    assert pin.read_text(encoding="utf-8") == "# comment only\n0.2.0\n"
    assert "just app-deploy app=tokenplace env=staging tag=<APP_TAG>" in capsys.readouterr().out


def test_app_chart_cmd_preflight_renders_apps_without_specialized_metadata_checks(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        app="danielsmith",
        env="staging",
        tag="main-deadbee",
        chart="oci://ghcr.io/futuroptimist/charts/danielsmith",
        version_file="docs/apps/danielsmith.version",
        version="1.0.0",
        release="danielsmith",
        namespace="danielsmith",
        values="",
    )
    calls: list[str] = []
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 0, "apiVersion: v2\n", ""),
    )
    monkeypatch.setattr(
        app_chart,
        "run",
        lambda cmd: calls.append(" ".join(cmd))
        or subprocess.CompletedProcess(cmd, 0, _release_deployment("danielsmith"), ""),
    )

    assert app_chart.cmd_preflight(args) == 0
    assert calls == [
        "helm template danielsmith oci://ghcr.io/futuroptimist/charts/danielsmith "
        "--namespace danielsmith --version 1.0.0 --set image.tag=main-deadbee "
        "--set image.pullPolicy=Always"
    ]
    assert "app: danielsmith" in capsys.readouterr().out


def test_release_inputs_preserve_exact_versioned_and_digest_template_coordinates() -> None:
    common = dict(
        app="dspace",
        env="staging",
        release="dspace",
        namespace="dspace",
        version="3.1.0",
        values=("base.yaml", "staging.yaml"),
        tag="main-deadbee",
        host="staging.democratized.space",
        pull_policy="IfNotPresent",
    )
    versioned = app_chart.ReleaseInputs(chart="oci://example/charts/dspace", **common)
    digest = app_chart.ReleaseInputs(
        chart="oci://example/charts/dspace@sha256:" + "a" * 64, **common
    )

    assert versioned.helm_template_command() == [
        "helm",
        "template",
        "dspace",
        "oci://example/charts/dspace",
        "--namespace",
        "dspace",
        "--version",
        "3.1.0",
        "-f",
        "base.yaml",
        "-f",
        "staging.yaml",
        "--set",
        "ingress.host=staging.democratized.space",
        "--set",
        "image.tag=main-deadbee",
        "--set",
        "image.pullPolicy=IfNotPresent",
    ]
    assert "--version" not in digest.helm_template_command()
    assert digest.helm_template_command()[3] == digest.chart


def _generic_manifest(
    *,
    release: str = "sample",
    namespace: str = "",
    tag: str = "main-deadbee",
    image_container: str = "sample",
    labels: str = "    app.kubernetes.io/instance: sample",
    host: str = "",
) -> str:
    namespace_line = f"  namespace: {namespace}\n" if namespace else ""
    ingress = ""
    if host:
        ingress = f"""---
kind: Ingress
metadata:
  name: {release}
  labels:
    app.kubernetes.io/instance: {release}
spec:
  rules:
    - host: {host}
"""
    return f"""apiVersion: apps/v1
kind: Deployment
metadata:
  name: {release}
{namespace_line}  labels:
{labels}
spec:
  template:
    spec:
      initContainers:
        - name: sample
          image: example/sample:ignored-deadbee
      containers:
        - name: {image_container}
          image: example/sample:{tag}
{ingress}"""


@pytest.mark.parametrize(
    ("manifest", "message"),
    [
        ("kind: ConfigMap\ndata:\n  tag: main-deadbee\n", "no rollout-capable"),
        (_generic_manifest(tag="wrong-deadbee"), "exact requested image tag"),
        (_generic_manifest(image_container="sidecar"), "exact requested image tag"),
        (_generic_manifest(labels="    app.kubernetes.io/instance: other"), "supported label"),
        (_generic_manifest(namespace="wrong"), "has namespace 'wrong'"),
        (_generic_manifest(), "expected host"),
        (_generic_manifest(host="other.example.test"), "expected host"),
    ],
)
def test_generic_render_contract_rejects_structural_mismatches(manifest: str, message: str) -> None:
    inputs = app_chart.ReleaseInputs(
        "sample",
        "staging",
        "sample",
        "sample",
        "oci://example/charts/sample",
        "1.0.0",
        (),
        "main-deadbee",
        "sample.example.test",
    )
    assert any(message in error for error in app_chart.validate_rendered_manifest(manifest, inputs))


@pytest.mark.parametrize("wrong_first", [False, True])
def test_generic_render_contract_rejects_wrong_image_in_any_coherent_workload(
    wrong_first: bool,
) -> None:
    correct = _generic_manifest()
    wrong = _generic_manifest(release="sample-worker", tag="wrong-deadbee").replace(
        "app.kubernetes.io/instance: sample-worker",
        "app.kubernetes.io/instance: sample",
    )
    manifest = "\n---\n".join((wrong, correct) if wrong_first else (correct, wrong))
    inputs = app_chart.ReleaseInputs(
        "sample", "staging", "sample", "sample", "chart", "1.0.0", (), "main-deadbee", ""
    )

    errors = app_chart.validate_rendered_manifest(manifest, inputs)

    assert any("Deployment sample-worker container sample" in error for error in errors)
    assert any("exact requested image tag" in error for error in errors)


def test_generic_render_contract_ignores_wrong_image_in_unassociated_workload() -> None:
    associated = _generic_manifest().replace(
        "image: example/sample:main-deadbee",
        "image: example/sample:main-deadbee\n        - name: metrics\n          image: example/metrics:wrong",
    )
    unrelated = _generic_manifest(
        release="other", tag="wrong-deadbee", labels="    app.kubernetes.io/instance: other"
    )
    inputs = app_chart.ReleaseInputs(
        "sample", "staging", "sample", "sample", "chart", "1.0.0", (), "main-deadbee", ""
    )

    assert app_chart.validate_rendered_manifest(f"{associated}\n---\n{unrelated}", inputs) == []


def test_render_contract_normalizes_quoted_host_and_scopes_namespace_to_metadata() -> None:
    manifest = _generic_manifest(host='"sample.example.test"')
    manifest = manifest.replace("spec:\n  template:", "spec:\n  namespace: unrelated\n  template:")
    inputs = app_chart.ReleaseInputs(
        "sample",
        "staging",
        "sample",
        "sample",
        "oci://example/charts/sample",
        "1.0.0",
        (),
        "main-deadbee",
        "sample.example.test",
    )

    assert app_chart.validate_rendered_manifest(manifest, inputs) == []


def test_values_null_overlay_clears_inherited_scalars(tmp_path: Path) -> None:
    base = tmp_path / "base.yaml"
    overlay = tmp_path / "overlay.yaml"
    base.write_text(
        "ingress:\n  enabled: true\n  host: inherited.example.test\n"
        "metrics:\n  auth:\n    existingSecret: inherited\n",
        encoding="utf-8",
    )
    overlay.write_text(
        "ingress:\n  enabled: false\n  host: null\n"
        "metrics:\n  auth:\n    existingSecret: ~\n",
        encoding="utf-8",
    )
    values = (str(base), str(overlay))

    assert app_chart.expected_ingress_host(values, "") == ""
    assert app_chart.resolved_values_scalar(values, ("metrics", "auth", "existingSecret")) == ""


@pytest.mark.parametrize("null_value", ["null", "~"])
def test_parent_null_overlay_clears_inherited_ingress(tmp_path: Path, null_value: str) -> None:
    base = tmp_path / "base.yaml"
    overlay = tmp_path / "overlay.yaml"
    base.write_text(
        "ingress:\n  enabled: true\n  host: inherited.example.test\n", encoding="utf-8"
    )
    overlay.write_text(f"ingress: {null_value}\n", encoding="utf-8")

    assert app_chart.expected_ingress_host((str(base), str(overlay)), "") == ""


@pytest.mark.parametrize("null_value", ["null", "~"])
def test_parent_null_overlay_clears_inherited_metrics(tmp_path: Path, null_value: str) -> None:
    base = tmp_path / "base.yaml"
    overlay = tmp_path / "overlay.yaml"
    base.write_text(
        "metrics:\n  enabled: true\n  auth:\n"
        "    existingSecret: inherited\n    secretKey: token\n",
        encoding="utf-8",
    )
    overlay.write_text(f"metrics: {null_value}\n", encoding="utf-8")
    values = (str(base), str(overlay))

    assert app_chart.resolved_values_scalar(values, ("metrics", "enabled")) == ""
    assert app_chart.resolved_values_scalar(values, ("metrics", "auth", "existingSecret")) == ""
    assert app_chart.resolved_values_scalar(values, ("metrics", "auth", "secretKey")) == ""


def test_later_mapping_repopulates_null_overlay(tmp_path: Path) -> None:
    base = tmp_path / "base.yaml"
    cleared = tmp_path / "cleared.yaml"
    restored = tmp_path / "restored.yaml"
    base.write_text("ingress:\n  enabled: true\n  host: inherited.example.test\n", encoding="utf-8")
    cleared.write_text("ingress: null\n", encoding="utf-8")
    restored.write_text(
        "ingress:\n  enabled: true\n  host: restored.example.test\n", encoding="utf-8"
    )

    assert (
        app_chart.expected_ingress_host((str(base), str(cleared), str(restored)), "")
        == "restored.example.test"
    )


@pytest.mark.parametrize("null_value", ["null", "~"])
def test_dspace_null_overlay_metrics_is_render_safe(tmp_path: Path, null_value: str) -> None:
    base = tmp_path / "base.yaml"
    overlay = tmp_path / "overlay.yaml"
    base.write_text(
        "metrics:\n  enabled: true\n  auth:\n"
        "    existingSecret: inherited\n    secretKey: token\n"
        "serviceMonitor:\n  enabled: true\n",
        encoding="utf-8",
    )
    overlay.write_text(f"metrics: {null_value}\n", encoding="utf-8")
    inputs = app_chart.ReleaseInputs(
        "dspace", "staging", "dspace", "dspace", "chart", "1.0.0",
        (str(base), str(overlay)), "main-deadbee",
    )

    assert app_chart.validate_dspace_values("", inputs) == []


def test_enabled_ingress_requires_resolved_host(tmp_path: Path) -> None:
    values = tmp_path / "values.yaml"
    values.write_text("ingress:\n  enabled: true\n", encoding="utf-8")

    with pytest.raises(SystemExit, match="no nonempty ingress.host"):
        app_chart.expected_ingress_host((str(values),), "")


def test_resolve_host_reports_values_parsing_failure(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text("ingress: [invalid\n", encoding="utf-8")
    args = argparse.Namespace(values=str(values), host="")

    assert app_chart.cmd_resolve_host(args) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "ERROR: values parsing failed while resolving ingress host:" in captured.err
    assert "Traceback" not in captured.err


def test_resolve_host_reports_missing_enabled_ingress_host(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text("ingress:\n  enabled: true\n", encoding="utf-8")
    args = argparse.Namespace(values=str(values), host="")

    assert app_chart.cmd_resolve_host(args) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "no nonempty ingress.host was resolved" in captured.err
    assert "Traceback" not in captured.err


def test_resolve_host_prints_effective_host(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text("ingress:\n  host: values.example.test\n", encoding="utf-8")
    args = argparse.Namespace(values=f" , {values}, ", host="override.example.test")

    assert app_chart.cmd_resolve_host(args) == 0
    captured = capsys.readouterr()
    assert captured.out == "override.example.test\n"
    assert captured.err == ""


def test_dspace_render_contract_requires_resources_and_validates_metrics() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace",
        "staging",
        "dspace",
        "dspace",
        "oci://example/charts/dspace",
        "3.1.0",
        (),
        "main-deadbee",
        "staging.democratized.space",
    )
    deployment = _generic_manifest(
        release="dspace",
        image_container="dspace",
        host="staging.democratized.space",
        labels="    app.kubernetes.io/instance: dspace",
    )
    missing_service = app_chart.validate_rendered_manifest(deployment, inputs)
    assert "DSPACE intended Service did not render" in missing_service
    invalid_monitor = deployment + """---
kind: Service
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
---
kind: ServiceMonitor
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
spec:
  endpoints:
    - port: http
      bearerTokenSecret:
        name: ''
        key: ''
"""
    assert any(
        "bearerTokenSecret" in error
        for error in app_chart.validate_rendered_manifest(invalid_monitor, inputs)
    )


@pytest.mark.parametrize("payload", ["data:\n  example: eA==", "stringData:\n  example: synthetic"])
def test_dspace_render_contract_rejects_secret_resources_without_exposing_contents(
    payload: str,
) -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (), "main-deadbee", ""
    )
    rendered = f"kind: Secret\nmetadata:\n  name: rendered-credentials\n{payload}\n"
    errors = app_chart.validate_rendered_manifest(rendered, inputs)
    assert any("DSPACE rendered Secret rendered-credentials" in error for error in errors)
    assert "secret" not in " ".join(errors).replace("Secret", "")


def test_dspace_render_contract_allows_secret_references_in_deployment() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (), "main-deadbee", ""
    )
    rendered = _release_deployment(
        "dspace",
        """          env:
          - name: API_TOKEN
            valueFrom:
              secretKeyRef:
                name: dspace-production
                key: token
---
kind: Service
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
""",
    )
    assert app_chart.validate_rendered_manifest(rendered, inputs) == []


def test_dspace_resources_require_release_association() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "staging", "dspace", "dspace", "chart", "3.1.0", (),
        "main-deadbee", "staging.democratized.space",
    )
    manifest = _generic_manifest(
        release="dspace",
        image_container="dspace",
        labels="    app.kubernetes.io/instance: another-release",
    ) + """---
kind: Service
metadata:
  name: dspace
---
kind: Ingress
metadata:
  name: dspace
spec:
  rules:
    - host: staging.democratized.space
---
kind: ServiceMonitor
metadata:
  name: dspace
spec:
  endpoints:
    - bearerTokenSecret:
        name: dspace-staging-metrics-token
        key: token
"""

    errors = app_chart.validate_rendered_manifest(manifest, inputs)
    assert "DSPACE intended Service did not render" in errors
    assert "DSPACE intended Ingress did not render" in errors
    assert "no Ingress rule exactly matches expected host 'staging.democratized.space'" in errors


def test_dspace_servicemonitor_requires_every_endpoint_authentication() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "staging", "dspace", "dspace", "chart", "3.1.0", (),
        "main-deadbee",
    )
    manifest = """kind: ServiceMonitor
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
spec:
  endpoints:
    - bearerTokenSecret:
        name: dspace-staging-metrics-token
        key: token
    - bearerTokenSecret:
        name: dspace-staging-metrics-token
"""

    assert any(
        "bearerTokenSecret" in error
        for error in app_chart.validate_rendered_manifest(manifest, inputs)
    )


def test_dspace_servicemonitor_uses_rendered_default_token_key(tmp_path: Path) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(
        "metrics:\n  enabled: true\n  auth:\n"
        "    existingSecret: dspace-staging-metrics-token\n"
        "serviceMonitor:\n  enabled: true\n",
        encoding="utf-8",
    )
    inputs = app_chart.ReleaseInputs(
        "dspace", "staging", "dspace", "dspace", "chart", "3.1.0",
        (str(values),), "main-deadbee",
    )
    manifest = """kind: ServiceMonitor
metadata:
  labels:
    app.kubernetes.io/instance: dspace
spec:
  endpoints:
    - bearerTokenSecret:
        name: dspace-staging-metrics-token
        key: token
"""

    assert app_chart.validate_dspace_values(manifest, inputs) == []


def test_dspace_values_ignore_unrelated_servicemonitor(tmp_path: Path) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(
        "metrics:\n  enabled: true\n  auth:\n    existingSecret: expected\n"
        "serviceMonitor:\n  enabled: true\n",
        encoding="utf-8",
    )
    inputs = app_chart.ReleaseInputs(
        "dspace", "staging", "dspace", "dspace", "chart", "3.1.0",
        (str(values),), "main-deadbee",
    )
    unrelated = """kind: ServiceMonitor
metadata:
  labels:
    app.kubernetes.io/instance: unrelated
spec:
  endpoints: []
"""

    assert app_chart.validate_dspace_values(unrelated, inputs) == [
        "DSPACE configured ServiceMonitor did not render"
    ]


def test_dspace_production_rejects_staging_metrics_leaks() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace",
        "prod",
        "dspace",
        "dspace",
        "oci://example/charts/dspace",
        "3.0.2",
        (),
        "main-deadbee",
        "democratized.space",
    )
    manifest = (
        _generic_manifest(
            release="dspace",
            image_container="dspace",
            host="democratized.space",
            labels="    app.kubernetes.io/instance: dspace",
        )
        + """---
kind: Service
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
---
kind: ConfigMap
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
data:
  leaked-secret: dspace-staging-metrics-token
"""
    )
    assert "DSPACE production rendered staging-only metrics configuration" in (
        app_chart.validate_rendered_manifest(manifest, inputs)
    )


@pytest.mark.parametrize(
    "mutation",
    [
        lambda manifest: manifest.replace("path: /metrics", "path: /healthz"),
        lambda manifest: manifest.replace("matchNames:\n      - dspace", "matchNames:\n      - wrong"),
        lambda manifest: manifest.replace("name: dspace\n  labels:", "name: dspace\n  namespace:\n  labels:", 1),
        lambda manifest: manifest.replace('name: dspace\n  labels:', 'name: dspace\n  namespace: ""\n  labels:', 1),
        lambda manifest: manifest.replace("name: dspace\n  labels:", "name: dspace\n  namespace: wrong\n  labels:", 1),
        lambda manifest: manifest.replace(
            "kind: ServiceMonitor\nmetadata:\n  name: dspace\n",
            "kind: ServiceMonitor\nmetadata:\n  name: dspace\n  namespace: wrong\n",
        ),
        lambda manifest: manifest.replace(
            "        - action: replace\n          targetLabel: namespace\n          replacement: dspace\n",
            "",
            1,
        ),
        lambda manifest: manifest.replace("replacement: prod", "replacement: staging"),
        lambda manifest: manifest.replace("targetLabel: release", "targetLabel: namespace"),
        lambda manifest: manifest.replace(
            "        - action: replace\n          targetLabel: namespace\n          replacement: dspace\n",
            "",
        ),
        lambda manifest: manifest.replace(
            "        - action: replace\n          targetLabel: namespace\n          replacement: dspace\n",
            "        - action: replace\n          targetLabel: namespace\n          replacement: dspace\n"
            "        - action: replace\n          targetLabel: namespace\n          replacement: dspace\n",
        ),
        lambda manifest: manifest.replace(
            "          targetLabel: namespace\n          replacement: dspace\n"
            "        - action: replace\n          targetLabel: release",
            "          targetLabel: release\n          replacement: dspace\n"
            "        - action: replace\n          targetLabel: namespace",
        ),
        lambda manifest: manifest.replace(
            "        - action: replace\n          targetLabel: cluster\n          replacement: sugarkube-prod\n",
            "        - action: replace\n          targetLabel: cluster\n          replacement: sugarkube-prod\n"
            "        - action: replace\n          targetLabel: extra\n          replacement: value\n",
        ),
    ],
)
def test_dspace_production_requires_exact_metrics_path_and_relabelings(
    tmp_path: Path, mutation
) -> None:
    values = tmp_path / "prod.yaml"
    values.write_text(
        (REPO_ROOT / "docs/examples/dspace.values.prod.yaml").read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    inputs = app_chart.ReleaseInputs(
        "dspace",
        "prod",
        "dspace",
        "dspace",
        "chart",
        "3.0.3",
        (str(values),),
        "main-deadbee",
    )
    monitor = """kind: Deployment
metadata:
  name: dspace
  namespace: dspace
  labels:
    app.kubernetes.io/instance: dspace
spec:
  template:
    metadata:
      labels:
        app.kubernetes.io/instance: dspace
        app.kubernetes.io/name: dspace
    spec:
      containers:
        - name: dspace
          image: ghcr.io/democratizedspace/dspace:main-deadbee
          env:
            - name: METRICS_TOKEN
              valueFrom:
                secretKeyRef:
                  name: dspace-prod-metrics-token
                  key: token
---
kind: Service
metadata:
  name: dspace
  namespace: dspace
  labels:
    app.kubernetes.io/instance: dspace
spec:
  selector:
    app.kubernetes.io/instance: dspace
    app.kubernetes.io/name: dspace
---
kind: ServiceMonitor
metadata:
  name: dspace
  labels:
    app.kubernetes.io/instance: dspace
    release: kube-prometheus-stack
spec:
  namespaceSelector:
    matchNames:
      - dspace
  selector:
    matchLabels:
      app.kubernetes.io/instance: dspace
      app.kubernetes.io/name: dspace
  endpoints:
    - path: /metrics
      interval: 30s
      scrapeTimeout: 10s
      bearerTokenSecret:
        name: dspace-prod-metrics-token
        key: token
      relabelings:
        - action: replace
          targetLabel: app
          replacement: dspace
        - action: replace
          targetLabel: environment
          replacement: prod
        - action: replace
          targetLabel: namespace
          replacement: dspace
        - action: replace
          targetLabel: release
          replacement: dspace
        - action: replace
          targetLabel: cluster
          replacement: sugarkube-prod
"""

    assert app_chart.validate_rendered_manifest(monitor, inputs) == []
    mutated = mutation(monitor)
    assert mutated != monitor
    assert "DSPACE production ServiceMonitor contract mismatch" in (
        app_chart.validate_rendered_manifest(mutated, inputs)
    )


def test_dspace_production_allows_legacy_pod_uid_metrics_token() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (), "main-deadbee"
    )
    manifest = _release_deployment("dspace", """          env:
            - name: METRICS_TOKEN
              valueFrom:
                fieldRef:
                  fieldPath: metadata.uid
---
kind: Service
metadata:
  labels:
    app.kubernetes.io/instance: dspace
""")

    assert app_chart.validate_rendered_manifest(manifest, inputs) == []


def test_dspace_production_allows_legacy_token_with_unrelated_env_entries() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (), "main-deadbee"
    )
    manifest = _release_deployment("dspace", """          env:
            - malformed
            - name: UNRELATED
              value: METRICS_TOKEN_SUFFIX
            - name: METRICS_TOKEN
              valueFrom:
                fieldRef:
                  fieldPath: metadata.uid
---
kind: Service
metadata:
  labels:
    app.kubernetes.io/instance: dspace
""")

    assert app_chart.validate_rendered_manifest(manifest, inputs) == []


def test_dspace_production_rejects_token_in_workload_without_containers() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (), "main-deadbee"
    )
    document = {
        "kind": "Deployment",
        "metadata": {"name": "dspace", "labels": {"token": "METRICS_TOKEN"}},
        "spec": {"template": {"spec": {}}},
    }

    assert app_chart.dspace_production_metrics_token_is_unsafe(
        document, inputs, metrics_enabled=False
    )


@pytest.mark.parametrize("source", [
    "value: literal",
    "valueFrom:\n                secretKeyRef:\n                  name: staging\n                  key: token",
    "valueFrom:\n                configMapKeyRef:\n                  name: staging\n                  key: token",
    "valueFrom:\n                resourceFieldRef:\n                  resource: limits.cpu",
    "valueFrom:\n                fieldRef:\n                  fieldPath: metadata.name",
    "",
    "valueFrom: malformed",
])
def test_dspace_production_rejects_unsafe_metrics_token_sources(source: str) -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (), "main-deadbee"
    )
    suffix = f"\n              {source}" if source else ""
    manifest = _release_deployment("dspace", f"""          env:
            - name: METRICS_TOKEN{suffix}
---
kind: Service
metadata:
  labels:
    app.kubernetes.io/instance: dspace
""")

    assert "DSPACE production rendered staging-only metrics configuration" in (
        app_chart.validate_rendered_manifest(manifest, inputs)
    )


def test_dspace_production_rejects_pod_uid_token_outside_intended_container() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (), "main-deadbee"
    )
    manifest = _release_deployment("dspace", """        - name: sidecar
          image: example/sidecar:latest
          env:
            - name: METRICS_TOKEN
              valueFrom:
                fieldRef:
                  fieldPath: metadata.uid
---
kind: Service
metadata:
  labels:
    app.kubernetes.io/instance: dspace
""")

    assert "DSPACE production rendered staging-only metrics configuration" in (
        app_chart.validate_rendered_manifest(manifest, inputs)
    )


def test_dspace_production_rejects_pod_uid_token_when_metrics_enabled(tmp_path: Path) -> None:
    values = tmp_path / "values.yaml"
    values.write_text("metrics:\n  enabled: true\n", encoding="utf-8")
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (str(values),),
        "main-deadbee",
    )
    manifest = _release_deployment("dspace", """          env:
            - name: METRICS_TOKEN
              valueFrom:
                fieldRef:
                  fieldPath: metadata.uid
---
kind: Service
metadata:
  labels:
    app.kubernetes.io/instance: dspace
""")

    assert "DSPACE production rendered staging-only metrics configuration" in (
        app_chart.validate_rendered_manifest(manifest, inputs)
    )


def test_dspace_production_rejects_associated_service_monitor() -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.0.2", (), "main-deadbee"
    )
    manifest = _release_deployment("dspace", """---
kind: Service
metadata:
  labels:
    app.kubernetes.io/instance: dspace
---
kind: ServiceMonitor
metadata:
  labels:
    app.kubernetes.io/instance: dspace
spec:
  endpoints:
    - bearerTokenSecret:
        name: production
        key: token
""")

    assert "DSPACE production rendered staging-only metrics configuration" in (
        app_chart.validate_rendered_manifest(manifest, inputs)
    )


@pytest.mark.parametrize(
    "leak", ["METRICS_TOKEN", "dspace-staging-metrics-token", "sugarkube-int"]
)
def test_dspace_production_rejects_staging_scalars_anywhere(leak: str) -> None:
    inputs = app_chart.ReleaseInputs(
        "dspace", "prod", "dspace", "dspace", "chart", "3.1.0", (),
        "main-deadbee", "democratized.space",
    )
    base = _generic_manifest(
        release="dspace",
        image_container="dspace",
        host="democratized.space",
        labels="    app.kubernetes.io/instance: dspace",
    ) + """---
kind: Service
metadata:
  labels:
    app.kubernetes.io/instance: dspace
"""
    unrelated = base + f"""---
# {leak}
kind: ConfigMap
metadata:
  labels:
    app.kubernetes.io/instance: unrelated
data:
  value: {leak}
"""
    associated = base + f"""---
kind: ConfigMap
metadata:
  labels:
    app.kubernetes.io/instance: dspace
data:
  value: {leak}
"""

    assert "DSPACE production rendered staging-only metrics configuration" in (
        app_chart.validate_rendered_manifest(unrelated, inputs)
    )
    assert "DSPACE production rendered staging-only metrics configuration" in (
        app_chart.validate_rendered_manifest(associated, inputs)
    )


def test_app_chart_cmd_preflight_reports_helm_template_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        app="tokenplace",
        env="staging",
        tag="main-deadbee",
        chart="oci://ghcr.io/futuroptimist/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
        version="0.1.4",
        release="tokenplace",
        namespace="tokenplace",
        values="values-a.yaml, values-b.yaml",
        host="staging.example.test",
    )
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 0, "", ""),
    )
    monkeypatch.setattr(
        app_chart,
        "run",
        lambda cmd: subprocess.CompletedProcess(cmd, 2, "", "render failed"),
    )

    assert app_chart.cmd_preflight(args) == 2
    error = capsys.readouterr().err
    _assert_preflight_failure_context(error, "helm template")
    assert "render failed" in error


def test_app_chart_cmd_preflight_reports_helm_show_failure(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(
        "ingress:\n"
        "  enabled: true\n"
        "  host: staging.example.test\n"
        "unrelatedSecret: sentinel-super-secret\n",
        encoding="utf-8",
    )
    args = argparse.Namespace(
        app="tokenplace",
        env="staging",
        tag="main-deadbee",
        chart="oci://ghcr.io/futuroptimist/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
        version="0.1.4",
        release="tokenplace",
        namespace="tokenplace",
        values=str(values),
    )
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 3, "", "chart missing"),
    )

    assert app_chart.cmd_preflight(args) == 3
    error = capsys.readouterr().err
    _assert_preflight_failure_context(error, "helm show")
    assert "chart missing" in error
    assert "<from-values>" not in error


def test_app_chart_cmd_preflight_values_parsing_failure_stops_before_helm(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(
        "ingress: [invalid\nunrelatedSecret: sentinel-super-secret\n",
        encoding="utf-8",
    )
    args = _preflight_args()
    args.values = str(values)
    args.host = ""
    helm_called = False

    def unexpected_helm_show(chart: str, version: str) -> subprocess.CompletedProcess[str]:
        nonlocal helm_called
        helm_called = True
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(app_chart, "helm_show", unexpected_helm_show)

    assert app_chart.cmd_preflight(args) == 1
    error = capsys.readouterr().err
    assert "values parsing failed" in error
    assert "host=<unresolved>" in error
    assert "sentinel-super-secret" not in error
    assert "Traceback" not in error
    assert not helm_called


def _assert_preflight_failure_context(error: str, operation: str) -> None:
    for expected in (
        operation,
        "app=tokenplace",
        "env=staging",
        "release=tokenplace",
        "namespace=tokenplace",
        "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
        "version=0.1.4",
        "tag=main-deadbee",
        "host=staging.example.test",
    ):
        assert expected in error
    assert "sentinel-super-secret" not in error


def _preflight_args() -> argparse.Namespace:
    return argparse.Namespace(
        app="tokenplace",
        env="staging",
        tag="main-deadbee",
        chart="oci://ghcr.io/futuroptimist/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
        version="0.1.4",
        release="tokenplace",
        namespace="tokenplace",
        values="",
        host="staging.example.test",
    )


def test_app_chart_cmd_preflight_reports_helm_launch_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def missing_helm(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("helm executable missing")

    monkeypatch.setattr(subprocess, "run", missing_helm)

    assert app_chart.cmd_preflight(_preflight_args()) == 127
    error = capsys.readouterr().err
    _assert_preflight_failure_context(error, "helm show")
    assert "helm executable missing" in error
    assert "Traceback" not in error


def test_app_chart_cmd_preflight_reports_ruby_psych_launch_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 0, "apiVersion: v2\n", ""),
    )

    def missing_ruby(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError("ruby executable missing")

    monkeypatch.setattr(subprocess, "run", missing_ruby)

    assert app_chart.cmd_preflight(_preflight_args()) == 1
    error = capsys.readouterr().err
    _assert_preflight_failure_context(error, "chart metadata parsing")
    assert "YAML parser launch failed" in error
    assert "ruby executable missing" in error
    assert "Traceback" not in error


def test_app_chart_cmd_preflight_reports_missing_app_container_envs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(app_chart, "validate_rendered_manifest", lambda manifest, inputs: [])
    args = argparse.Namespace(
        app="tokenplace",
        env="staging",
        tag="main-deadbee",
        chart="oci://ghcr.io/futuroptimist/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
        version="0.1.4",
        release="tokenplace",
        namespace="tokenplace",
        values="values-a.yaml, values-b.yaml",
    )
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 0, "apiVersion: v2\n", ""),
    )
    monkeypatch.setattr(
        app_chart,
        "run",
        lambda cmd: subprocess.CompletedProcess(
            cmd,
            0,
            "apiVersion: apps/v1\nkind: Deployment\nspec:\n  template:\n    spec:\n      containers:\n        - name: relay\n          env:\n            - name: TOKENPLACE_IMAGE_TAG\n",
            "",
        ),
    )

    assert app_chart.cmd_preflight(args) == 1
    err = capsys.readouterr().err
    assert "missing required metadata env vars" in err
    assert "TOKENPLACE_RELEASE_VERSION" in err
    assert "just app-chart-bump app=tokenplace" in err


def test_app_chart_cmd_preflight_rejects_envs_split_across_candidate_containers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        app="tokenplace",
        env="staging",
        tag="main-deadbee",
        chart="oci://example/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
        version="0.1.4",
        release="tokenplace",
        namespace="tokenplace",
        values="",
    )
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 0, "apiVersion: v2\n", ""),
    )
    monkeypatch.setattr(
        app_chart,
        "run",
        lambda cmd: subprocess.CompletedProcess(
            cmd,
            0,
            "apiVersion: apps/v1\n"
            "kind: Deployment\n"
            "metadata:\n"
            "  name: tokenplace\n"
            "  labels:\n"
            "    app.kubernetes.io/instance: tokenplace\n"
            "spec:\n"
            "  template:\n"
            "    spec:\n"
            "      containers:\n"
            "        - name: relay\n"
            "          image: ghcr.io/example/tokenplace:main-deadbee\n"
            "          env:\n"
            "            - name: TOKENPLACE_IMAGE_TAG\n"
            "            - name: TOKENPLACE_RELEASE_VERSION\n"
            "        - name: tokenplace\n"
            "          image: ghcr.io/example/tokenplace:main-deadbee\n"
            "          env:\n"
            "            - name: TOKENPLACE_CHART_VERSION\n"
            "            - name: TOKENPLACE_DEPLOY_ENV\n",
            "",
        ),
    )

    assert app_chart.cmd_preflight(args) == 1
    err = capsys.readouterr().err
    assert "missing required metadata env vars" in err
    assert "TOKENPLACE_IMAGE_TAG" in err
    assert "TOKENPLACE_DEPLOY_ENV" in err


def test_deployment_app_container_env_sets_handles_container_name_after_image() -> None:
    manifest = """apiVersion: apps/v1
kind: Deployment
metadata:
  labels:
    app.kubernetes.io/instance: tokenplace
spec:
  template:
    spec:
      containers:
        - image: ghcr.io/example/tokenplace:main-deadbee
          name: relay
          env:
            - name: "TOKENPLACE_IMAGE_TAG"
            - name: TOKENPLACE_RELEASE_VERSION
            - name: TOKENPLACE_CHART_VERSION
            - name: TOKENPLACE_DEPLOY_ENV
"""

    assert app_chart.deployment_app_container_env_sets(manifest, "tokenplace", "tokenplace") == [
        (
            "relay",
            {
                "TOKENPLACE_IMAGE_TAG",
                "TOKENPLACE_RELEASE_VERSION",
                "TOKENPLACE_CHART_VERSION",
                "TOKENPLACE_DEPLOY_ENV",
            },
        )
    ]


def test_deployment_app_container_env_sets_ignores_nested_names_before_container_name() -> None:
    manifest = """apiVersion: apps/v1
kind: Deployment
metadata:
  labels:
    app.kubernetes.io/instance: tokenplace
spec:
  template:
    spec:
      containers:
        - image: ghcr.io/example/tokenplace:main-deadbee
          volumeMounts:
            - name: tmp
              mountPath: /tmp
          ports:
            - name: http
              containerPort: 8080
          env:
            - name: TOKENPLACE_IMAGE_TAG
            - name: TOKENPLACE_RELEASE_VERSION
            - name: TOKENPLACE_CHART_VERSION
            - name: TOKENPLACE_DEPLOY_ENV
          name: relay
"""

    assert app_chart.deployment_app_container_env_sets(manifest, "tokenplace", "tokenplace") == [
        (
            "relay",
            {
                "TOKENPLACE_IMAGE_TAG",
                "TOKENPLACE_RELEASE_VERSION",
                "TOKENPLACE_CHART_VERSION",
                "TOKENPLACE_DEPLOY_ENV",
            },
        )
    ]


def test_deployment_app_container_env_sets_handles_env_before_container_name() -> None:
    manifest = """apiVersion: apps/v1
kind: Deployment
metadata:
  labels:
    app.kubernetes.io/instance: tokenplace
spec:
  template:
    spec:
      containers:
        - env:
            - name: TOKENPLACE_IMAGE_TAG
            - name: TOKENPLACE_RELEASE_VERSION
            - name: TOKENPLACE_CHART_VERSION
            - name: TOKENPLACE_DEPLOY_ENV
          image: ghcr.io/example/tokenplace:main-deadbee
          name: relay
"""

    assert app_chart.deployment_app_container_env_sets(manifest, "tokenplace", "tokenplace") == [
        (
            "relay",
            {
                "TOKENPLACE_IMAGE_TAG",
                "TOKENPLACE_RELEASE_VERSION",
                "TOKENPLACE_CHART_VERSION",
                "TOKENPLACE_DEPLOY_ENV",
            },
        )
    ]


def test_deployment_app_container_env_sets_rejects_name_only_association() -> None:
    manifest = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: tokenplace
spec:
  template:
    spec:
      containers:
        - name: relay
          env:
            - name: TOKENPLACE_IMAGE_TAG
"""

    assert app_chart.deployment_app_container_env_sets(
        manifest, "tokenplace", "tokenplace"
    ) == []


def test_app_chart_cmd_preflight_rejects_metadata_from_unrelated_deployment(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        app="tokenplace",
        env="staging",
        tag="main-deadbee",
        chart="oci://example/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
        version="0.1.4",
        release="tokenplace",
        namespace="tokenplace",
        values="",
    )
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 0, "apiVersion: v2\n", ""),
    )
    manifest = """apiVersion: apps/v1
kind: Deployment
metadata:
  name: tokenplace
  labels:
    app.kubernetes.io/instance: tokenplace
spec:
  template:
    spec:
      containers:
        - name: relay
          image: ghcr.io/example/tokenplace:main-deadbee
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: unrelated
  labels:
    app.kubernetes.io/instance: unrelated
spec:
  template:
    spec:
      containers:
        - name: relay
          image: ghcr.io/example/tokenplace:main-deadbee
          env:
            - name: TOKENPLACE_IMAGE_TAG
            - name: TOKENPLACE_RELEASE_VERSION
            - name: TOKENPLACE_CHART_VERSION
            - name: TOKENPLACE_DEPLOY_ENV
"""
    monkeypatch.setattr(
        app_chart,
        "run",
        lambda cmd: subprocess.CompletedProcess(cmd, 0, manifest, ""),
    )

    assert app_chart.cmd_preflight(args) == 1
    assert "missing required metadata env vars" in capsys.readouterr().err


def test_app_chart_cmd_preflight_passes_when_relay_envs_present(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        app="tokenplace",
        env="staging",
        tag="main-deadbee",
        chart="oci://example/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
        version="0.1.4",
        release="tokenplace",
        namespace="tokenplace",
        values="",
    )
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 0, "apiVersion: v2\n", ""),
    )
    monkeypatch.setattr(
        app_chart,
        "run",
        lambda cmd: subprocess.CompletedProcess(
            cmd,
            0,
            "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  annotations:\n"
            "    meta.helm.sh/release-name: tokenplace\nspec:\n  template:\n    spec:\n"
            "      containers:\n        - name: relay\n"
            "          image: ghcr.io/example/tokenplace:main-deadbee\n          env:\n"
            "            - name: TOKENPLACE_IMAGE_TAG\n"
            "            - name: TOKENPLACE_RELEASE_VERSION\n"
            "            - name: TOKENPLACE_CHART_VERSION\n"
            "            - name: TOKENPLACE_DEPLOY_ENV\n",
            "",
        ),
    )

    assert app_chart.cmd_preflight(args) == 0
    assert "chart version: 0.1.4" in capsys.readouterr().out


def test_app_chart_cmd_bump_reports_empty_version_and_show_failure(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    args = argparse.Namespace(
        app="tokenplace",
        chart="oci://ghcr.io/futuroptimist/charts/tokenplace",
        version_file="docs/apps/tokenplace.version",
        version=" ",
    )
    assert app_chart.cmd_bump(args) == 2
    assert "version must not be empty" in capsys.readouterr().err

    args.version = "0.2.0"
    monkeypatch.setattr(
        app_chart,
        "helm_show",
        lambda chart, version: subprocess.CompletedProcess([], 4, "", "no such chart"),
    )
    assert app_chart.cmd_bump(args) == 4
    assert "no such chart" in capsys.readouterr().err


def test_app_chart_main_dispatches_status(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, str] = {}

    def fake_status(args: argparse.Namespace) -> int:
        seen["app"] = args.app
        return 7

    monkeypatch.setattr(app_chart, "cmd_status", fake_status)
    monkeypatch.setattr(
        "sys.argv",
        [
            "app_chart.py",
            "status",
            "--app",
            "tokenplace",
            "--chart",
            "oci://example",
            "--version-file",
            "docs/apps/tokenplace.version",
        ],
    )

    assert app_chart.main() == 7
    assert seen == {"app": "tokenplace"}


def test_app_verify_helpers_cover_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    assert app_verify.env_flag("MISSING_FLAG", default=True) is True
    monkeypatch.setenv("BOOL_FLAG", "off")
    assert app_verify.env_flag("BOOL_FLAG", default=True) is False
    assert app_verify.normalize_path(" livez ") == "/livez"
    assert app_verify.normalize_path("   ") == "/"
    assert app_verify.host_from_values("not json", "ingress.host") == ""
    assert app_verify.host_from_values('{"ingress":"bad"}', "ingress.host") == ""
    assert (
        app_verify.host_from_values('{"ingress":{"host":"example.test"}}', "ingress.host")
        == "example.test"
    )
    assert app_verify.base_url_from_host("") == ""
    assert app_verify.preview_text(b"one\ntwo\nthree", 7, 1) == (["one"], True)
    monkeypatch.setenv("INT_FLAG", "not-int")
    assert app_verify.int_env("INT_FLAG", 12) == 12
    monkeypatch.setenv("INT_FLAG", "-5")
    assert app_verify.int_env("INT_FLAG", 12) == 0


def test_app_verify_discover_host_uses_kubectl_after_helm_without_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SUGARKUBE_RELEASE", "tokenplace")
    monkeypatch.setenv("SUGARKUBE_NAMESPACE", "tokenplace")
    monkeypatch.setattr(app_verify, "shutil_which", lambda name: f"/bin/{name}")

    def fake_run_capture(args: list[str]) -> subprocess.CompletedProcess[str]:
        if args[0] == "helm":
            return subprocess.CompletedProcess(args, 0, '{"ingress":{}}', "")
        return subprocess.CompletedProcess(args, 0, "kubectl.example.test", "")

    monkeypatch.setattr(app_verify, "run_capture", fake_run_capture)

    assert app_verify.discover_host("sugar-staging") == ("kubectl.example.test", [])


def test_app_verify_run_curl_captures_body_and_stderr(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def fake_run(
        args: list[str], capture_output: bool, text: bool, check: bool
    ) -> subprocess.CompletedProcess[str]:
        body_path = Path(args[args.index("-o") + 1])
        body_path.write_text("payload", encoding="utf-8")
        return subprocess.CompletedProcess(args, 22, "503", "curl failed")

    monkeypatch.setattr(app_verify.subprocess, "run", fake_run)

    assert app_verify.run_curl("https://example.test/") == (22, "503", b"payload", "curl failed")


def test_app_verify_main_print_only_and_placeholder_paths(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SUGARKUBE_APP", "tokenplace")
    monkeypatch.setenv("SUGARKUBE_ENV", "staging")
    monkeypatch.setenv("SUGARKUBE_VERIFY_PATHS", " , livez")
    monkeypatch.setattr(app_verify, "discover_host", lambda context: ("", ["no ingress"]))

    assert app_verify.main(["--print-only"]) == 0
    captured = capsys.readouterr()
    assert "Could not derive a host for tokenplace" in captured.err
    assert "curl -fsS https://<host>/livez" in captured.out

    monkeypatch.setattr(app_verify, "discover_host", lambda context: ("example.test", []))
    assert app_verify.main(["--print-only"]) == 0
    assert "curl -fsS https://example.test/livez" in capsys.readouterr().out


def test_app_verify_main_reports_meta_and_http_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SUGARKUBE_APP", "tokenplace")
    monkeypatch.setenv("SUGARKUBE_ENV", "staging")
    monkeypatch.setenv("SUGARKUBE_VERIFY_PATHS", "/api/v1/meta,/down,/empty")
    monkeypatch.setenv("SUGARKUBE_APP_VERIFY_BODY_PREVIEW_BYTES", "12")
    monkeypatch.setenv("SUGARKUBE_APP_VERIFY_BODY_PREVIEW_LINES", "1")
    monkeypatch.setattr(app_verify, "discover_host", lambda context: ("example.test", []))

    def fake_run_curl(url: str) -> tuple[int, str, bytes, str]:
        if url.endswith("/api/v1/meta"):
            return 0, "200", b"{}", ""
        if url.endswith("/down"):
            return 0, "503", b"line1\nline2", "server said no"
        return 0, "200", b"", ""

    monkeypatch.setattr(app_verify, "run_curl", fake_run_curl)

    assert app_verify.main([]) == 1
    captured = capsys.readouterr()
    assert (
        "metadata error: token.place metadata endpoint must include a non-empty label"
        in captured.out
    )
    assert "Status: FAILED (HTTP 503)" in captured.out
    assert "Body preview:" in captured.out
    assert "Body: <empty>" in captured.out
    assert "Verification failed: 2/3 checks failed." in captured.err


def test_app_verify_main_success_without_body(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("SUGARKUBE_APP", "danielsmith")
    monkeypatch.setenv("SUGARKUBE_ENV", "staging")
    monkeypatch.setenv("SUGARKUBE_VERIFY_PATHS", "/")
    monkeypatch.setenv("SUGARKUBE_APP_VERIFY_SHOW_BODY", "false")
    monkeypatch.setattr(app_verify, "discover_host", lambda context: ("https://example.test", []))
    monkeypatch.setattr(app_verify, "run_curl", lambda url: (0, "200", b"ok", ""))

    assert app_verify.main([]) == 0
    out = capsys.readouterr().out
    assert "Status: OK (HTTP 200)" in out
    assert "Body:" not in out
    assert "Verification passed: 1/1 checks succeeded." in out


def test_chart_recipes_are_listed(generic_app_stub_env: dict[str, str]) -> None:
    result = _run_just(["--list"], generic_app_stub_env)

    assert result.returncode == 0
    assert "app-chart-status" in result.stdout
    assert "app-chart-bump" in result.stdout


def test_app_chart_status_reports_pin_and_stale_latest(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_CHART_LATEST_STUB"] = "9.9.9"

    result = _run_just(["app-chart-status", "app=tokenplace"], env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert "app: tokenplace" in result.stdout
    assert "chart ref: oci://ghcr.io/futuroptimist/charts/tokenplace" in result.stdout
    assert "pinned version: 0.1.7" in result.stdout
    assert "chart appVersion: main-deadbee" in result.stdout
    assert "Pinned chart appears stale: 0.1.7 < 9.9.9" in result.stdout
    assert "Run: just app-chart-bump app=tokenplace version=9.9.9" in result.stdout


def test_app_chart_latest_version_falls_back_to_user_owned_ghcr_packages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_run(args: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(args[-1])
        if "/orgs/" in args[-1]:
            return subprocess.CompletedProcess(args, 22, "", "not found")
        return subprocess.CompletedProcess(
            args,
            0,
            '[{"metadata":{"container":{"tags":["0.1.4","0.1.4-rc.1","0.1.4"]}}}]',
            "",
        )

    monkeypatch.delenv("SUGARKUBE_APP_CHART_LATEST_STUB", raising=False)
    monkeypatch.setattr(app_chart, "run", fake_run)

    latest, source = app_chart.latest_version("oci://ghcr.io/futuroptimist/charts/tokenplace")

    assert latest == "0.1.4"
    assert source == "GitHub/GHCR API"
    assert "/orgs/futuroptimist/packages/container/charts%2Ftokenplace/versions" in calls[0]
    assert "/users/futuroptimist/packages/container/charts%2Ftokenplace/versions" in calls[1]


def test_app_chart_bump_updates_only_pin_file_in_temp_config(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    pin = tmp_path / "tokenplace.version"
    pin.write_text("# Default tokenplace chart version.\n0.1.0\n", encoding="utf-8")
    config = tmp_path / "tokenplace.env"
    config.write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=tokenplace",
                "SUGARKUBE_RELEASE=tokenplace",
                "SUGARKUBE_NAMESPACE=tokenplace",
                "SUGARKUBE_CHART=oci://ghcr.io/futuroptimist/charts/tokenplace",
                f"SUGARKUBE_VERSION_FILE={pin}",
                "SUGARKUBE_PROD_TAG_FILE=docs/apps/tokenplace.prod.tag",
                "SUGARKUBE_VALUES_DEV=docs/examples/tokenplace.values.dev.yaml",
                "SUGARKUBE_VALUES_STAGING=docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.staging.yaml",
                "SUGARKUBE_VALUES_PROD=docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.prod.yaml",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_CONFIG_DIR"] = str(tmp_path)
    result = _run_just(
        ["app-chart-bump", "app=tokenplace", "version=0.1.4"],
        env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert pin.read_text(encoding="utf-8") == "# Default tokenplace chart version.\n0.1.4\n"
    assert "git add" in result.stdout
    helm_log = Path(env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "show chart oci://ghcr.io/futuroptimist/charts/tokenplace --version 0.1.4" in helm_log


def test_app_chart_bump_refuses_empty_version(generic_app_stub_env: dict[str, str]) -> None:
    result = _run_just(["app-chart-bump", "app=tokenplace", "version="], generic_app_stub_env)

    assert result.returncode != 0
    assert "version must not be empty" in result.stderr


@pytest.mark.usefixtures("ensure_just_available")
def test_app_deploy_danielsmith_passes_image_tag(generic_app_stub_env: dict[str, str]) -> None:
    result = _run_just(
        ["app-deploy", "app=danielsmith", "env=env=staging", "tag=tag=main-deadbee"],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "upgrade danielsmith oci://ghcr.io/futuroptimist/charts/danielsmith" in helm_log
    assert "--namespace danielsmith" in helm_log
    assert "-f docs/examples/danielsmith.values.dev.yaml" in helm_log
    assert "-f docs/examples/danielsmith.values.staging.yaml" in helm_log
    assert "--set image.tag=main-deadbee" in helm_log
    assert "--set image.tag=tag=main-deadbee" not in helm_log


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("app", "chart", "namespace", "values"),
    [
        (
            "tokenplace",
            "oci://ghcr.io/futuroptimist/charts/tokenplace",
            "tokenplace",
            [
                "docs/examples/tokenplace.values.dev.yaml",
                "docs/examples/tokenplace.values.staging.yaml",
            ],
        ),
        (
            "gitshelves",
            "oci://ghcr.io/futuroptimist/charts/gitshelves",
            "gitshelves",
            [
                "docs/examples/gitshelves.values.dev.yaml",
                "docs/examples/gitshelves.values.staging.yaml",
            ],
        ),
        (
            "jobbot3000",
            "oci://ghcr.io/futuroptimist/charts/jobbot3000",
            "jobbot3000",
            [
                "docs/examples/jobbot3000.values.dev.yaml",
                "docs/examples/jobbot3000.values.staging.yaml",
            ],
        ),
    ],
)
def test_app_deploy_uses_app_release_namespace_chart_values(
    app: str,
    chart: str,
    namespace: str,
    values: list[str],
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        ["app-deploy", f"app={app}", "env=staging", "tag=main-deadbee"],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert f"upgrade {app} {chart}" in helm_log
    assert f"--namespace {namespace}" in helm_log
    for value in values:
        assert f"-f {value}" in helm_log
    if app == "tokenplace":
        assert (
            "show chart oci://ghcr.io/futuroptimist/charts/tokenplace --version 0.1.7" in helm_log
        )
        assert "template tokenplace oci://ghcr.io/futuroptimist/charts/tokenplace" in helm_log
        assert "--version 0.1.7" in helm_log
        assert "--version 9.9.9" not in helm_log


@pytest.mark.usefixtures("ensure_just_available")
def test_gitshelves_staging_deploy_uses_pinned_chart_and_immutable_image(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        [
            "app-deploy",
            "app=gitshelves",
            "env=staging",
            "tag=main-2125943cca1c",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    deploy = next(line for line in helm_log.splitlines() if line.startswith("upgrade "))
    assert deploy.startswith(
        "upgrade gitshelves oci://ghcr.io/futuroptimist/charts/gitshelves "
    )
    assert "--namespace gitshelves" in deploy
    assert "-f docs/examples/gitshelves.values.dev.yaml" in deploy
    assert "-f docs/examples/gitshelves.values.staging.yaml" in deploy
    assert "--version 0.1.0" in deploy
    assert "--set image.tag=main-2125943cca1c" in deploy


def test_app_deploy_fails_tokenplace_when_manifest_metadata_env_missing(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_HELM_TEMPLATE_MISSING_META"] = "1"

    result = _run_just(["app-deploy", "app=tokenplace", "env=staging", "tag=main-deadbee"], env)

    assert result.returncode != 0
    assert "missing required metadata env vars" in result.stderr
    assert "TOKENPLACE_IMAGE_TAG" in result.stderr
    assert "just app-chart-status app=tokenplace" in result.stderr
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "upgrade tokenplace" not in helm_log


def test_app_deploy_fails_tokenplace_when_metadata_names_only_in_comments(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_HELM_TEMPLATE_COMMENT_META"] = "1"

    result = _run_just(["app-deploy", "app=tokenplace", "env=staging", "tag=main-deadbee"], env)

    assert result.returncode != 0
    assert "missing required metadata env vars" in result.stderr
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "upgrade tokenplace" not in helm_log


def test_app_deploy_passes_tokenplace_when_manifest_metadata_env_present(
    generic_app_stub_env: dict[str, str],
) -> None:
    pin_path = REPO_ROOT / "docs/apps/tokenplace.version"
    before_pin = pin_path.read_text(encoding="utf-8")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_CHART_LATEST_STUB"] = "9.9.9"

    result = _run_just(["app-deploy", "app=tokenplace", "env=staging", "tag=main-deadbee"], env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert "chart pin: docs/apps/tokenplace.version" in result.stdout
    _assert_chart_pin_reminder(result.stdout, "tokenplace")
    assert "9.9.9" not in result.stdout
    assert pin_path.read_text(encoding="utf-8") == before_pin
    helm_log = Path(env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "--version 0.1.7" in helm_log
    assert "--version 9.9.9" not in helm_log


def test_app_redeploy_prints_chart_pin_reminder_without_latest_lookup_or_pin_mutation(
    generic_app_stub_env: dict[str, str],
) -> None:
    pin_path = REPO_ROOT / "docs/apps/tokenplace.version"
    before_pin = pin_path.read_text(encoding="utf-8")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_CHART_LATEST_STUB"] = "9.9.9"

    result = _run_just(["app-redeploy", "app=tokenplace", "env=staging", "tag=main-deadbee"], env)

    assert result.returncode == 0, result.stderr + result.stdout
    _assert_chart_pin_reminder(result.stdout, "tokenplace")
    assert "9.9.9" not in result.stdout
    assert pin_path.read_text(encoding="utf-8") == before_pin
    helm_log = Path(env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "upgrade tokenplace oci://ghcr.io/futuroptimist/charts/tokenplace" in helm_log
    assert "--version 0.1.7" in helm_log
    assert "--version 9.9.9" not in helm_log


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("app", "staging_host"),
    [
        ("tokenplace", "staging.token.place"),
        ("danielsmith", "staging.danielsmith.io"),
        ("jobbot3000", "staging.jobbot3000.tech"),
    ],
)
def test_standard_app_redeploy_has_authoritative_values_and_render_mutation_parity(
    app: str, staging_host: str, generic_app_stub_env: dict[str, str]
) -> None:
    result = _run_just(
        ["app-redeploy", f"app={app}", "env=staging", "tag=main-deadbee"],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    lines = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8").splitlines()
    rendered = next(line.split() for line in lines if line.startswith("template "))
    mutated = next(line.split() for line in lines if line.startswith("upgrade "))
    assert "--reuse-values" not in mutated
    assert "--reset-values" not in mutated
    assert rendered[1:4] == mutated[1:4]

    def release_inputs(command: list[str]) -> list[str]:
        inputs: list[str] = []
        for flag in ("--namespace", "--version", "-f", "--set"):
            for index, argument in enumerate(command[:-1]):
                if argument == flag:
                    inputs.extend(command[index : index + 2])
        return inputs

    assert release_inputs(rendered) == release_inputs(mutated)
    host_override = f"ingress.host={staging_host}"
    assert host_override in rendered
    assert host_override in mutated
    base = f"docs/examples/{app}.values.dev.yaml"
    overlay = f"docs/examples/{app}.values.staging.yaml"
    assert mutated.index(base) < mutated.index(overlay)
    assert "image.tag=main-deadbee" in mutated
    assert "image.pullPolicy=Always" in mutated


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("values_contents", "diagnostic"),
    [
        ("ingress: [invalid\n", "values parsing failed while resolving ingress host"),
        ("ingress:\n  enabled: true\n", "no nonempty ingress.host was resolved"),
        (
            'ingress:\n  enabled: true\n  host: "$(printf K053_EXECUTED)"\n',
            "ingress.host must be a lowercase DNS",
        ),
    ],
)
def test_app_redeploy_host_resolution_failure_stops_before_release_activity(
    tmp_path: Path,
    values_contents: str,
    diagnostic: str,
    generic_app_stub_env: dict[str, str],
) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(values_contents, encoding="utf-8")
    config = tmp_path / "tokenplace.env"
    config.write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=tokenplace",
                "SUGARKUBE_RELEASE=tokenplace",
                "SUGARKUBE_NAMESPACE=tokenplace",
                "SUGARKUBE_CHART=oci://ghcr.io/futuroptimist/charts/tokenplace",
                "SUGARKUBE_VERSION=0.1.4",
                f"SUGARKUBE_VALUES_STAGING={values}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    evidence = tmp_path / "evidence.json"
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_CONFIG_DIR"] = str(tmp_path)

    result = _run_just(
        [
            "app-redeploy",
            "app=tokenplace",
            "env=staging",
            "tag=main-deadbee",
            f"evidence={evidence}",
        ],
        env,
    )

    assert result.returncode != 0
    assert diagnostic in result.stderr
    assert "Traceback" not in result.stderr
    helm_log = Path(generic_app_stub_env["HELM_LOG"])
    assert not helm_log.exists() or helm_log.read_text(encoding="utf-8") == ""
    commands = (tmp_path / "commands.log").read_text(encoding="utf-8")
    assert "helm template" not in commands
    assert "helm upgrade" not in commands
    assert "rollout" not in commands
    assert not evidence.exists()
    assert not Path(f"{evidence}.reservation").exists()


@pytest.mark.usefixtures("ensure_just_available")
def test_helm_oci_install_and_upgrade_keep_authoritative_inputs_identical(
    generic_app_stub_env: dict[str, str],
) -> None:
    common_args = [
        "release=tokenplace",
        "namespace=tokenplace",
        "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
        "values=docs/examples/tokenplace.values.dev.yaml,docs/examples/tokenplace.values.staging.yaml",
        "host=staging.token.place",
        "version=0.1.4",
        "tag=main-deadbee",
        "env=staging",
        "app=tokenplace",
    ]
    mutations: dict[str, list[str]] = {}
    helm_log_path = Path(generic_app_stub_env["HELM_LOG"])
    for recipe in ("helm-oci-install", "helm-oci-upgrade"):
        helm_log_path.unlink(missing_ok=True)
        result = _run_just([recipe, *common_args], generic_app_stub_env)
        assert result.returncode == 0, result.stderr + result.stdout
        lines = helm_log_path.read_text(encoding="utf-8").splitlines()
        mutations[recipe] = next(line.split() for line in lines if line.startswith("upgrade "))

    install = mutations["helm-oci-install"]
    upgrade = mutations["helm-oci-upgrade"]
    assert "--install" in install
    assert "--create-namespace" in install
    assert "--install" not in upgrade
    assert "--create-namespace" not in upgrade
    prohibited = {"--reuse-values", "--reset-values", "--reset-then-reuse-values"}
    assert prohibited.isdisjoint(install)
    assert prohibited.isdisjoint(upgrade)

    def release_inputs(command: list[str]) -> list[str]:
        inputs = command[1:3]
        for flag in ("--namespace", "--version", "-f", "--set"):
            for index, argument in enumerate(command[:-1]):
                if argument == flag:
                    inputs.extend(command[index : index + 2])
        return inputs

    assert release_inputs(install) == release_inputs(upgrade)
    for expected in (
        "docs/examples/tokenplace.values.dev.yaml",
        "docs/examples/tokenplace.values.staging.yaml",
        "ingress.host=staging.token.place",
        "image.tag=main-deadbee",
        "image.pullPolicy=Always",
    ):
        assert expected in install
        assert expected in upgrade
    assert install.index("docs/examples/tokenplace.values.dev.yaml") < install.index(
        "docs/examples/tokenplace.values.staging.yaml"
    )


def test_standard_helm_helper_source_cannot_reintroduce_historical_values() -> None:
    justfile = (REPO_ROOT / "justfile").read_text(encoding="utf-8")
    helper = justfile.split("_helm-oci-deploy ", 1)[1].split("\nhelm-oci-install ", 1)[0]

    assert "reuse_values" not in helper
    assert "--reuse-values" not in helper
    assert "reset-then-reuse-values" not in helper


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("app", "release", "namespace", "chart"),
    [
        (
            "tokenplace",
            "tokenplace",
            "tokenplace",
            "oci://ghcr.io/futuroptimist/charts/tokenplace",
        ),
        (
            "danielsmith",
            "danielsmith",
            "danielsmith",
            "oci://ghcr.io/futuroptimist/charts/danielsmith",
        ),
        (
            "jobbot3000",
            "jobbot3000",
            "jobbot3000",
            "oci://ghcr.io/futuroptimist/charts/jobbot3000",
        ),
    ],
)
def test_app_promote_prod_delegates_to_prod_deploy_coordinates(
    app: str,
    release: str,
    namespace: str,
    chart: str,
    generic_app_stub_env: dict[str, str],
) -> None:
    generic_app_stub_env["SUGARKUBE_STUB_NODE_ENV"] = "prod"
    result = _run_just(
        ["app-promote-prod", f"app={app}", "tag=main-deadbee"],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert f"upgrade {release} {chart}" in helm_log
    assert f"--namespace {namespace}" in helm_log
    assert f"-f docs/examples/{app}.values.dev.yaml" in helm_log
    assert f"-f docs/examples/{app}.values.prod.yaml" in helm_log
    assert "--set image.tag=main-deadbee" in helm_log


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("mutable_tag", ["latest", "main-latest"])
def test_app_deploy_rejects_mutable_tag_before_helm(
    mutable_tag: str, generic_app_stub_env: dict[str, str]
) -> None:
    result = _run_just(
        ["app-deploy", "app=jobbot3000", "env=staging", f"tag={mutable_tag}"],
        generic_app_stub_env,
    )

    assert result.returncode != 0
    assert "mutable tag" in result.stderr
    helm_log_path = Path(generic_app_stub_env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("recipe", "args"),
    [
        ("app-deploy", ["app=jobbot3000", "env=staging", "tag=v3.0.1"]),
        ("app-redeploy", ["app=jobbot3000", "env=int", "tag=v3.0.1"]),
        ("app-promote-prod", ["app=jobbot3000", "tag=v3.0.1"]),
        ("dspace-oci-deploy", ["env=staging", "tag=v3.0.1"]),
        ("dspace-oci-promote-prod", ["tag=v3.0.1"]),
        ("tokenplace-oci-deploy", ["env=staging", "tag=v3.0.1"]),
        ("tokenplace-oci-redeploy", ["env=staging", "tag=v3.0.1"]),
        ("tokenplace-oci-promote-prod", ["tag=v3.0.1"]),
        ("danielsmith-oci-promote-prod", ["tag=v3.0.1"]),
    ],
)
def test_deployment_entry_points_reject_semantic_tags_before_helm(
    recipe: str, args: list[str], generic_app_stub_env: dict[str, str]
) -> None:
    result = _run_just([recipe, *args], generic_app_stub_env)

    assert result.returncode != 0
    assert "branch-SHA" in result.stderr
    helm_log_path = Path(generic_app_stub_env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""
    command_log = helm_log_path.with_name("commands.log")
    assert not command_log.exists() or command_log.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_app_promote_prod_rejects_semantic_fallback_before_cluster_access(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    prod_tag = tmp_path / "jobbot3000.prod.tag"
    prod_tag.write_text("v3.0.1\n", encoding="utf-8")
    config = tmp_path / "jobbot3000.env"
    config.write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=jobbot3000",
                "SUGARKUBE_RELEASE=jobbot3000",
                "SUGARKUBE_NAMESPACE=jobbot3000",
                "SUGARKUBE_CHART=oci://ghcr.io/futuroptimist/charts/jobbot3000",
                "SUGARKUBE_VERSION=1.0.0",
                f"SUGARKUBE_PROD_TAG_FILE={prod_tag}",
                "SUGARKUBE_VALUES_DEV=docs/examples/jobbot3000.values.dev.yaml",
                "SUGARKUBE_VALUES_STAGING=docs/examples/jobbot3000.values.staging.yaml",
                "SUGARKUBE_VALUES_PROD=docs/examples/jobbot3000.values.prod.yaml",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = _run_just(
        ["app-promote-prod", "app=jobbot3000", f"config={config}"],
        generic_app_stub_env,
    )

    assert result.returncode != 0
    assert "branch-SHA" in result.stderr
    for name in ("helm.log", "kubectl.log", "commands.log"):
        log = tmp_path / name
        assert not log.exists() or log.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_oci_deploy_wrapper_propagates_inline_chart_pin(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    config_dir = tmp_path / "app-config"
    config_dir.mkdir()
    (config_dir / "dspace.env").write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=dspace",
                "SUGARKUBE_RELEASE=dspace",
                "SUGARKUBE_NAMESPACE=dspace",
                "SUGARKUBE_CHART=oci://ghcr.io/democratizedspace/charts/dspace",
                "SUGARKUBE_VERSION=3.1.0-rc.1+build.5",
                "SUGARKUBE_VALUES_DEV=docs/examples/dspace.values.dev.yaml",
                "SUGARKUBE_VALUES_STAGING="
                "docs/examples/dspace.values.dev.yaml,docs/examples/dspace.values.staging.yaml",
                "SUGARKUBE_VALUES_PROD="
                "docs/examples/dspace.values.dev.yaml,docs/examples/dspace.values.prod.yaml",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_CONFIG_DIR"] = str(config_dir)

    result = _run_just(["dspace-oci-deploy", "env=staging", "tag=main-deadbee"], env)

    assert result.returncode != 0
    assert "manifest=<approved-candidate.json> is required" in result.stderr
    assert not Path(env["HELM_LOG"]).exists()


def _write_dspace_candidate(
    path: Path, environment: str, *, image_digest: str | None = None, schema_version: int = 1
) -> None:
    record = {
        "schemaVersion": schema_version,
        "app": "dspace",
        "applicationVersion": "3.2.0",
        "sourceRevision": "abcdef0123456789abcdef0123456789abcdef01",
        "imageTag": "main-abcdef0",
        "imageDigest": image_digest or "sha256:" + "1" * 64,
        "chartVersion": "3.1.2" if environment == "staging" else "3.0.3",
        "chartDigest": CHART_DIGEST,
        "semanticTag": "v3.2.0",
        "recordType": "candidate",
        "environment": environment,
        "expectedDefaultChatProvider": "token-place",
        "approvedAt": "2026-07-26T12:00:00Z",
        "approvedBy": "synthetic-test-approver",
    }
    if schema_version == 2:
        record["chartSourceRevision"] = record["sourceRevision"]
    path.write_text(json.dumps(record) + "\n", encoding="utf-8")


def _run_dspace_manifest_rollback(
    tmp_path: Path, args: list[str]
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "rollback-bin"
    bin_dir.mkdir()
    log = tmp_path / "rollback-argv.log"
    _write_executable(
        bin_dir / "python3",
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {str(log)!r}\n",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    result = _run_just(["dspace-manifest-rollback", *args], env)
    return result, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


def _run_dspace_prod_metrics_reconcile(
    tmp_path: Path, args: list[str], env_overrides: dict[str, str] | None = None
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    bin_dir = tmp_path / "reconcile-bin"
    bin_dir.mkdir(parents=True)
    log = tmp_path / "reconcile-argv.log"
    _write_executable(
        bin_dir / "python3",
        f"#!/bin/sh\nprintf '%s\\n' \"$@\" > {str(log)!r}\n",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env.update(env_overrides or {})
    result = _run_just(["dspace-prod-metrics-reconcile", *args], env)
    return result, log.read_text(encoding="utf-8").splitlines() if log.exists() else []


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_prod_metrics_reconcile_normalizes_documented_and_positional_forms(
    tmp_path: Path,
) -> None:
    values = {
        "baseline_manifest": str(tmp_path / "finalized manifest=approved.json"),
        "maintenance_target": str(tmp_path / "reviewed chart target=3.0.3.json"),
        "evidence": str(tmp_path / "fresh evidence=run-42.json"),
        "smoke_runner": str(tmp_path / "smoke runner=production"),
        "kubeconfig": str(tmp_path / "production kubeconfig=primary"),
        "verifier": str(tmp_path / "runtime verifier=v2"),
        "confirm": "dspace:prod:revision=0123456789abcdef0123456789abcdef01234567",
        "config": str(tmp_path / "production config=final.env"),
    }
    credential_sentinel = "reconcile-test-credential-7eaf21c9"
    environment = {"DSPACE_TEST_CREDENTIAL": credential_sentinel}
    named_args = [f"{name}={value}" for name, value in values.items()]
    positional_args = list(values.values())

    named_result, named_argv = _run_dspace_prod_metrics_reconcile(
        tmp_path / "named", named_args, environment
    )
    positional_result, positional_argv = _run_dspace_prod_metrics_reconcile(
        tmp_path / "positional", positional_args, environment
    )

    assert named_result.returncode == 0, named_result.stderr
    assert positional_result.returncode == 0, positional_result.stderr
    assert named_argv == positional_argv
    for name, value in values.items():
        option = f"--{name.replace('_', '-')}"
        assert named_argv[named_argv.index(option) + 1] == value
    prefixes = tuple(f"{name}=" for name in values)
    assert not any(value.startswith(prefixes) for value in named_argv)
    for result in (named_result, positional_result):
        assert credential_sentinel not in result.stdout
        assert credential_sentinel not in result.stderr
    assert credential_sentinel not in named_argv


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_prod_metrics_reconcile_preserves_default_verifier_and_empty_config(
    tmp_path: Path,
) -> None:
    result, argv = _run_dspace_prod_metrics_reconcile(
        tmp_path,
        [
            "baseline_manifest=/tmp/manifest.json",
            "maintenance_target=/tmp/target.json",
            "evidence=/tmp/evidence.json",
            "smoke_runner=/tmp/smoke-runner",
            "kubeconfig=/tmp/kubeconfig",
            "confirm=dspace:prod:0123456789abcdef0123456789abcdef01234567",
        ],
    )

    assert result.returncode == 0, result.stderr
    assert argv[argv.index("--verifier") + 1] == str(
        REPO_ROOT / "scripts/dspace_runtime_verifier.py"
    )
    assert argv[argv.index("--config") + 1] == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_prod_metrics_reconcile_rejects_wrong_prefix_before_python(tmp_path: Path) -> None:
    result, argv = _run_dspace_prod_metrics_reconcile(
        tmp_path,
        [
            "evidence=/tmp/manifest.json",
            "/tmp/target.json",
            "/tmp/evidence.json",
            "/tmp/smoke-runner",
            "/tmp/kubeconfig",
        ],
    )

    assert result.returncode != 0
    assert "baseline_manifest must be positional or use the baseline_manifest= prefix" in result.stderr
    assert argv == []


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("optional", (False, True))
def test_dspace_prod_metrics_reconcile_rejects_legacy_manifest_prefix(
    tmp_path: Path, optional: bool
) -> None:
    required = [
        "/tmp/baseline.json",
        "/tmp/target.json",
        "/tmp/evidence.json",
        "/tmp/smoke-runner",
        "/tmp/kubeconfig",
    ]
    args = (
        [*required, "manifest=/tmp/legacy.json"]
        if optional
        else ["manifest=/tmp/legacy.json", *required[1:]]
    )

    result, argv = _run_dspace_prod_metrics_reconcile(tmp_path, args)

    assert result.returncode != 0
    expected = (
        "unexpected argument prefix in manifest="
        if optional
        else "baseline_manifest must be positional"
    )
    assert expected in result.stderr
    assert argv == []


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_recovery_staging_config_uses_production_chart_pin(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    source = (REPO_ROOT / "docs/examples/apps/dspace.env").read_text(encoding="utf-8")
    staging_pin = "SUGARKUBE_VERSION_FILE_STAGING=docs/apps/dspace.staging.version"
    assert source.count(staging_pin) == 1
    recovery_config = tmp_path / "recovery-staging.env"
    recovery_version = tmp_path / "recovery.version"
    recovery_version.write_text("3.0.3\n", encoding="utf-8")
    recovery_config.write_text(
        source.replace(
            staging_pin,
            f"SUGARKUBE_VERSION_FILE_STAGING={recovery_version}",
        ),
        encoding="utf-8",
    )
    manifest = tmp_path / "recovery-staging.json"
    evidence = tmp_path / "recovery-staging-evidence.json"
    _write_dspace_candidate(manifest, "staging")
    candidate = json.loads(manifest.read_text(encoding="utf-8"))
    candidate["chartVersion"] = "3.0.3"
    manifest.write_text(json.dumps(candidate) + "\n", encoding="utf-8")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_CHART_VERSION"] = "3.0.3"

    result = _run_just(
        [
            "app-deploy",
            "app=dspace",
            "env=staging",
            "tag=main-abcdef0",
            f"config={recovery_config}",
            f"manifest={manifest}",
            f"evidence={evidence}",
            f"smoke_runner={env['DSPACE_SMOKE_RUNNER']}",
        ],
        env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    commands = (tmp_path / "commands.log").read_text(encoding="utf-8")
    assert "release-manifest preflight" in commands
    assert "helm template " in commands
    assert "charts/dspace:3.0.3" in commands
    assert "docs/examples/dspace.values.staging.yaml" in commands
    assert "main-abcdef0" in commands


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_pull_policy_recovery_recipe_forwards_exact_guard_inputs(tmp_path: Path) -> None:
    inputs = {
        "failed_evidence": tmp_path / "failed=x.json",
        "maintenance_target": tmp_path / "reviewed-target.json",
        "recovery_evidence": tmp_path / "fresh-output.json",
        "smoke_runner": tmp_path / "remote-smoke",
        "kubeconfig": tmp_path / "prod-kubeconfig",
        "verifier": REPO_ROOT / "scripts/dspace_runtime_verifier.py",
    }
    confirmation = "dspace:prod:recover-revision-10-pull-policy"
    result = subprocess.run(
        [
            "just",
            "--dry-run",
            "dspace-prod-metrics-pull-policy-recover",
            *(f"{name}={path}" for name, path in inputs.items()),
            f"confirm={confirmation}",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    # `just --dry-run` writes recipe lines to stderr so their stdout remains
    # distinguishable from a command's output.
    rendered = result.stdout + result.stderr
    assert "--production-metrics-recovery --environment prod" in rendered
    assert str(inputs["failed_evidence"]) in rendered
    assert str(inputs["maintenance_target"]) in rendered
    assert str(inputs["recovery_evidence"]) in rendered
    assert str(inputs["smoke_runner"]) in rendered
    assert str(inputs["kubeconfig"]) in rendered
    assert str(inputs["verifier"]) in rendered
    assert confirmation in rendered
    assert "helm upgrade" not in rendered
    assert "kubectl" not in rendered


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_manifest_rollback_preserves_legacy_positional_verifier(
    tmp_path: Path,
) -> None:
    result, argv = _run_dspace_manifest_rollback(
        tmp_path,
        [
            "staging",
            "/tmp/manifest.json",
            "/tmp/evidence.json",
            "/tmp/legacy-verifier",
        ],
    )

    assert result.returncode == 0, result.stderr
    assert argv[argv.index("--verifier") + 1] == "/tmp/legacy-verifier"
    assert "--smoke-runner" not in argv


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_manifest_rollback_forwards_named_smoke_runner_once(
    tmp_path: Path,
) -> None:
    result, argv = _run_dspace_manifest_rollback(
        tmp_path,
        [
            "staging",
            "/tmp/manifest.json",
            "/tmp/evidence.json",
            "smoke_runner=/tmp/smoke-runner",
        ],
    )

    assert result.returncode == 0, result.stderr
    assert argv[argv.index("--verifier") + 1] == str(
        REPO_ROOT / "scripts/dspace_runtime_verifier.py"
    )
    assert argv.count("--smoke-runner") == 1
    assert argv[argv.index("--smoke-runner") + 1] == "/tmp/smoke-runner"


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_manifest_rollback_preserves_named_options(tmp_path: Path) -> None:
    result, argv = _run_dspace_manifest_rollback(
        tmp_path,
        [
            "prod",
            "/tmp/manifest.json",
            "/tmp/evidence.json",
            "verifier=/tmp/verifier",
            "confirm=prod",
            "config=/tmp/config",
            "kubeconfig=/tmp/kubeconfig",
        ],
    )

    assert result.returncode == 0, result.stderr
    for option, expected in (
        ("--verifier", "/tmp/verifier"),
        ("--confirm", "prod"),
        ("--config", "/tmp/config"),
        ("--kubeconfig", "/tmp/kubeconfig"),
    ):
        assert argv[argv.index(option) + 1] == expected


@pytest.mark.parametrize(
    ("environment", "optional_args", "expected_confirm"),
    [
        (
            "staging",
            ["smoke_runner=/tmp/smoke-runner", "verifier=/tmp/verifier"],
            "",
        ),
        (
            "prod",
            [
                "smoke_runner=/tmp/smoke-runner",
                "verifier=/tmp/verifier",
                "confirm=dspace:prod:0123456789abcdef0123456789abcdef01234567",
            ],
            "dspace:prod:0123456789abcdef0123456789abcdef01234567",
        ),
    ],
)
@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_manifest_rollback_normalizes_documented_named_form(
    tmp_path: Path,
    environment: str,
    optional_args: list[str],
    expected_confirm: str,
) -> None:
    result, argv = _run_dspace_manifest_rollback(
        tmp_path,
        [
            f"env={environment}",
            "manifest=/tmp/manifest.json",
            "evidence=/tmp/evidence.json",
            *optional_args,
        ],
    )

    assert result.returncode == 0, result.stderr
    expected = {
        "--environment": environment,
        "--manifest": "/tmp/manifest.json",
        "--evidence": "/tmp/evidence.json",
        "--smoke-runner": "/tmp/smoke-runner",
        "--verifier": "/tmp/verifier",
        "--confirm": expected_confirm,
    }
    for option, value in expected.items():
        assert argv.count(option) == 1
        assert argv[argv.index(option) + 1] == value
    prefixes = (
        "env=",
        "manifest=",
        "evidence=",
        "smoke_runner=",
        "verifier=",
        "confirm=",
    )
    assert not any(value.startswith(prefixes) for value in argv)


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_release_verify_ignores_runtime_verifier_override(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    manifest = tmp_path / "candidate.json"
    marker = tmp_path / "override-ran"
    override = tmp_path / "runtime-verifier-override"
    _write_dspace_candidate(manifest, "staging")
    _write_executable(override, f"#!/bin/sh\ntouch {str(marker)!r}\n")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_DSPACE_RUNTIME_VERIFIER"] = str(override)

    result = _run_just(
        [
            "dspace-release-verify",
            "staging",
            str(manifest),
            env["DSPACE_SMOKE_RUNNER"],
            "",
            str(tmp_path / "kubeconfig"),
        ],
        env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert not marker.exists()
    invocations = Path(env["RUNTIME_VERIFIER_LOG"]).read_text(encoding="utf-8").splitlines()
    assert len(invocations) == 2
    assert " capabilities " in f" {invocations[0]} "
    assert invocations[1].startswith(
        f"{REPO_ROOT / 'scripts/dspace_runtime_verifier.py'} verify "
    )


@pytest.mark.parametrize(
    ("named_arguments", "expected_options"),
    [
        (
            True,
            {},
        ),
        (
            True,
            {"--kubeconfig": "staging-kubeconfig"},
        ),
        (
            True,
            {
                "--config": "dspace.env",
                "--kubeconfig": "staging-kubeconfig",
                "--expected-helm-revision": "7",
            },
        ),
        (
            False,
            {
                "--config": "dspace.env",
                "--kubeconfig": "staging-kubeconfig",
                "--expected-helm-revision": "7",
            },
        ),
    ],
)
def test_dspace_release_verify_normalizes_public_arguments(
    tmp_path: Path,
    generic_app_stub_env: dict[str, str],
    named_arguments: bool,
    expected_options: dict[str, str],
) -> None:
    manifest = tmp_path / "candidate.json"
    _write_dspace_candidate(manifest, "staging")
    values = {
        "env": "staging",
        "manifest": str(manifest),
        "smoke_runner": generic_app_stub_env["DSPACE_SMOKE_RUNNER"],
        "config": str(tmp_path / "dspace.env"),
        "kubeconfig": str(tmp_path / "staging-kubeconfig"),
        "expected_helm_revision": "7",
    }
    arguments = [values["env"], values["manifest"], values["smoke_runner"]]
    for option in ("config", "kubeconfig", "expected_helm_revision"):
        cli_option = "--" + option.replace("_", "-")
        if cli_option in expected_options:
            expected_options[cli_option] = values[option]
            arguments.append(f"{option}={values[option]}" if named_arguments else values[option])
        elif named_arguments and option == "config" and expected_options:
            continue
    if named_arguments:
        arguments[:3] = [
            f"env={values['env']}",
            f"manifest={values['manifest']}",
            f"smoke_runner={values['smoke_runner']}",
        ]

    result = _run_just(["dspace-release-verify", *arguments], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    invocations = Path(generic_app_stub_env["RUNTIME_VERIFIER_LOG"]).read_text(
        encoding="utf-8"
    ).splitlines()
    assert len(invocations) == 2
    argv = invocations[1].split()
    required = {
        "--environment": values["env"],
        "--manifest": values["manifest"],
        "--smoke-runner": values["smoke_runner"],
        **expected_options,
    }
    for option, value in required.items():
        assert argv.count(option) == 1
        assert argv[argv.index(option) + 1] == value
    assert not any("=" in argument for argument in argv)
    if "--kubeconfig" in expected_options:
        kubeconfig = values["kubeconfig"]
        assert f"--kubeconfig {kubeconfig} get nodes" in Path(
            generic_app_stub_env["KUBECTL_LOG"]
        ).read_text(encoding="utf-8")
        if "--expected-helm-revision" in expected_options:
            assert f"--kubeconfig {kubeconfig} status dspace" in Path(
                generic_app_stub_env["HELM_LOG"]
            ).read_text(encoding="utf-8")


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("attestations", [False, True])
def test_dspace_guarded_deploy_orders_preflight_mutation_and_finalization(
    tmp_path: Path, generic_app_stub_env: dict[str, str], attestations: bool
) -> None:
    generic_app_stub_env["SUGARKUBE_STUB_HELM4_NOISE"] = "1"
    if attestations:
        generic_app_stub_env["SUGARKUBE_STUB_ATTESTATION"] = "valid"
    manifest = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    _write_dspace_candidate(manifest, "staging")

    result = _run_just(
        [
            "app-deploy",
            "dspace",
            "staging",
            "main-abcdef0",
            "",
            str(manifest),
            str(evidence),
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    final = json.loads(evidence.read_text(encoding="utf-8"))
    assert final["recordType"] == "final"
    assert final["helmRevision"] == 7
    assert "reservation" not in json.dumps(final).lower()
    assert not Path(str(evidence.resolve()) + ".reservation").exists()
    coordinate = f"oci://ghcr.io/democratizedspace/charts/dspace@{CHART_DIGEST}"
    installed = next(
        item for item in final["verificationResults"] if item["check"] == "installedChart"
    )
    assert coordinate in installed["details"]
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    render_line = next(line for line in helm_log.splitlines() if line.startswith("template "))
    mutation_line = next(line for line in helm_log.splitlines() if line.startswith("upgrade "))
    assert "/chart.tgz " in render_line
    assert coordinate not in render_line
    for expected in (
        "--namespace dspace",
        "-f docs/examples/dspace.values.dev.yaml",
        "-f docs/examples/dspace.values.staging.yaml",
        "--set ingress.host=staging.democratized.space",
        "--set image.tag=main-abcdef0",
        "--set image.pullPolicy=Always",
    ):
        assert expected in render_line
        assert expected in mutation_line
    assert coordinate in mutation_line
    assert "--reuse-values" not in mutation_line
    assert "--version" not in mutation_line
    assert "--version" not in render_line
    assert "--description sugarkube-release-manifest:" in mutation_line
    commands = (tmp_path / "commands.log").read_text(encoding="utf-8").splitlines()
    preflight = next(i for i, line in enumerate(commands) if line.startswith("oras "))
    mutation = next(i for i, line in enumerate(commands) if line.startswith("helm upgrade "))
    collection = next(i for i, line in enumerate(commands) if " status dspace" in line)
    pods = next(i for i, line in enumerate(commands) if " -n dspace get pods" in line)
    assert preflight < mutation < collection < pods


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("override", "diagnostic"),
    [
        ({"SUGARKUBE_STUB_TAMPER_CHART": "manifest"}, "manifest digest mismatch"),
        ({"SUGARKUBE_STUB_TAMPER_CHART": "layer"}, "archive digest mismatch"),
        ({"SUGARKUBE_STUB_KINDLESS_RENDER": "1"}, "unexpected resource kind None"),
    ],
)
def test_dspace_oci_chart_render_failures_stop_before_mutation(
    tmp_path: Path,
    generic_app_stub_env: dict[str, str],
    override: dict[str, str],
    diagnostic: str,
) -> None:
    generic_app_stub_env.update(override)
    generic_app_stub_env["SUGARKUBE_STUB_HELM4_NOISE"] = "1"
    manifest = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    _write_dspace_candidate(manifest, "staging")
    result = _run_just(
        ["app-deploy", "dspace", "staging", "main-abcdef0", "", str(manifest), str(evidence)],
        generic_app_stub_env,
    )
    assert result.returncode != 0
    assert diagnostic in result.stderr
    commands = (tmp_path / "commands.log").read_text(encoding="utf-8")
    assert "helm upgrade " not in commands
    assert not evidence.exists()
    if "SUGARKUBE_STUB_TAMPER_CHART" in override:
        assert "helm template " not in commands


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_schema_v2_stored_value_mismatch_preserves_post_mutation_reservation(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    candidate = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    _write_dspace_candidate(candidate, "staging", schema_version=2)
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_HELM_TAG"] = "v3.2.0"
    result = _run_just(
        ["app-deploy", "dspace", "staging", "main-abcdef0", "", str(candidate), str(evidence)],
        env,
    )
    assert result.returncode != 0
    assert "Helm stored image values do not match approved coordinates" in result.stderr
    assert "upgrade " in Path(env["HELM_LOG"]).read_text(encoding="utf-8")
    assert not evidence.exists()
    assert Path(str(evidence.resolve()) + ".reservation").exists()


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_deploy_routes_documented_sparse_named_arguments(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    manifest = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    _write_dspace_candidate(manifest, "staging")

    result = _run_just(
        [
            "app-deploy",
            "app=dspace",
            "env=staging",
            "tag=main-abcdef0",
            f"manifest={manifest}",
            f"smoke_runner={generic_app_stub_env['DSPACE_SMOKE_RUNNER']}",
            f"evidence={evidence}",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    verifier = Path(generic_app_stub_env["RUNTIME_VERIFIER_LOG"]).read_text(encoding="utf-8")
    assert "--manifest /" in verifier
    assert f"--manifest {manifest}" not in verifier
    assert f"--smoke-runner {generic_app_stub_env['DSPACE_SMOKE_RUNNER']}" in verifier
    assert "manifest=manifest=" not in verifier
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert helm_log.count("upgrade ") == 1


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("recipe", ["dspace-oci-deploy", "dspace-oci-redeploy"])
def test_dspace_staging_wrappers_route_sparse_named_arguments_once(
    recipe: str, tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    manifest = tmp_path / f"{recipe}.json"
    evidence = tmp_path / f"{recipe}-evidence.json"
    _write_dspace_candidate(manifest, "staging")

    result = _run_just(
        [
            recipe,
            "env=staging",
            "tag=main-abcdef0",
            f"manifest={manifest}",
            f"smoke_runner={generic_app_stub_env['DSPACE_SMOKE_RUNNER']}",
            f"evidence={evidence}",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    verifier_lines = (
        Path(generic_app_stub_env["RUNTIME_VERIFIER_LOG"]).read_text(encoding="utf-8").splitlines()
    )
    assert len(verifier_lines) == 2
    assert verifier_lines[1].count("--manifest ") == 1
    assert f"--manifest {manifest}" not in verifier_lines[1]
    assert (
        verifier_lines[1].count(f"--smoke-runner {generic_app_stub_env['DSPACE_SMOKE_RUNNER']}")
        == 1
    )


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_promote_prod_routes_sparse_named_arguments_through_both_gates(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    staging_manifest = tmp_path / "staging-candidate.json"
    staging_evidence = tmp_path / "staging-evidence.json"
    prod_manifest = tmp_path / "prod-candidate.json"
    prod_evidence = tmp_path / "prod-evidence.json"
    _write_dspace_candidate(staging_manifest, "staging")
    env = generic_app_stub_env.copy()
    staged = _run_just(
        [
            "app-deploy",
            "app=dspace",
            "env=staging",
            "tag=main-abcdef0",
            f"manifest={staging_manifest}",
            f"evidence={staging_evidence}",
            f"smoke_runner={env['DSPACE_SMOKE_RUNNER']}",
        ],
        env,
    )
    assert staged.returncode == 0, staged.stderr + staged.stdout

    _write_dspace_candidate(prod_manifest, "prod")
    prod_record = json.loads(prod_manifest.read_text(encoding="utf-8"))
    prod_record["chartVersion"] = "3.1.2"
    prod_manifest.write_text(json.dumps(prod_record) + "\n", encoding="utf-8")
    config = tmp_path / "dspace.env"
    config.write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=dspace",
                "SUGARKUBE_RELEASE=dspace",
                "SUGARKUBE_NAMESPACE=dspace",
                "SUGARKUBE_CHART=oci://ghcr.io/democratizedspace/charts/dspace",
                "SUGARKUBE_VERSION=3.1.2",
                "SUGARKUBE_PROD_TAG_FILE=docs/apps/dspace.prod.tag",
                "SUGARKUBE_VALUES_DEV=docs/examples/dspace.values.dev.yaml",
                "SUGARKUBE_VALUES_STAGING=docs/examples/dspace.values.dev.yaml,docs/examples/dspace.values.staging.yaml",
                "SUGARKUBE_VALUES_PROD=docs/examples/dspace.values.dev.yaml,docs/examples/dspace.values.prod.yaml",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env["SUGARKUBE_STUB_CHART_VERSION"] = "3.1.2"
    env["SUGARKUBE_STUB_NODE_ENV"] = "prod"
    runtime_log = Path(env["RUNTIME_VERIFIER_LOG"])
    runtime_log.write_text("", encoding="utf-8")
    Path(env["HELM_LOG"]).write_text("", encoding="utf-8")
    (tmp_path / "commands.log").write_text("", encoding="utf-8")
    result = _run_just(
        [
            "app-promote-prod",
            "app=dspace",
            "tag=main-abcdef0",
            f"config={config}",
            f"manifest={prod_manifest}",
            f"staging_evidence={staging_evidence}",
            f"smoke_runner={env['DSPACE_SMOKE_RUNNER']}",
            f"kubeconfig={tmp_path / 'prod-kubeconfig'}",
            f"staging_kubeconfig={tmp_path / 'staging-kubeconfig'}",
            f"evidence={prod_evidence}",
            "confirm=dspace:prod:abcdef0123456789abcdef0123456789abcdef01",
        ],
        env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    verifier_lines = runtime_log.read_text(encoding="utf-8").splitlines()
    assert len(verifier_lines) == 4
    assert "--environment staging" in verifier_lines[0]
    assert f"--manifest {staging_evidence}" in verifier_lines[0]
    assert "--environment prod" in verifier_lines[2]
    assert "--manifest /" in verifier_lines[2]
    assert f"--manifest {prod_manifest}" not in verifier_lines[2]
    assert json.loads(prod_evidence.read_text(encoding="utf-8"))["recordType"] == "final"
    helm_lines = Path(env["HELM_LOG"]).read_text(encoding="utf-8").splitlines()
    assert sum(line.startswith("upgrade ") for line in helm_lines) == 1
    commands = (tmp_path / "commands.log").read_text(encoding="utf-8").splitlines()
    ordered_events = [
        next(i for i, line in enumerate(commands) if line == "release-manifest staging-gate"),
        next(i for i, line in enumerate(commands) if line == "runtime-verifier staging"),
        next(
            i for i, line in enumerate(commands) if line == "release-manifest authorize-production"
        ),
        next(i for i, line in enumerate(commands) if line == "release-manifest preflight"),
        next(i for i, line in enumerate(commands) if line.startswith("helm template ")),
        next(i for i, line in enumerate(commands) if line == "release-manifest reserve"),
        next(i for i, line in enumerate(commands) if line.startswith("helm upgrade ")),
        next(i for i, line in enumerate(commands) if line == "runtime-verifier prod"),
        next(i for i, line in enumerate(commands) if line == "release-manifest finalize"),
    ]
    assert ordered_events == sorted(ordered_events)

    Path(env["HELM_LOG"]).write_text("", encoding="utf-8")
    unauthorized = _run_just(
        [
            "app-promote-prod",
            "app=dspace",
            "tag=main-abcdef0",
            f"config={config}",
            f"manifest={prod_manifest}",
            f"staging_evidence={staging_evidence}",
            f"smoke_runner={env['DSPACE_SMOKE_RUNNER']}",
            f"kubeconfig={tmp_path / 'prod-kubeconfig'}",
            f"staging_kubeconfig={tmp_path / 'staging-kubeconfig'}",
            f"evidence={tmp_path / 'unauthorized-evidence.json'}",
        ],
        env,
    )
    assert unauthorized.returncode != 0
    assert "production authorization must exactly equal" in unauthorized.stderr
    assert "upgrade " not in Path(env["HELM_LOG"]).read_text(encoding="utf-8")

    identical = tmp_path / "same-kubeconfig"
    rejected = _run_just(
        [
            "app-promote-prod",
            "app=dspace",
            "tag=main-abcdef0",
            f"config={config}",
            f"manifest={prod_manifest}",
            f"staging_evidence={staging_evidence}",
            f"smoke_runner={env['DSPACE_SMOKE_RUNNER']}",
            f"kubeconfig={identical}",
            f"staging_kubeconfig={identical}",
            f"evidence={tmp_path / 'rejected-evidence.json'}",
        ],
        env,
    )
    assert rejected.returncode != 0
    assert "kubeconfigs must be distinct" in rejected.stderr
    assert "upgrade " not in Path(env["HELM_LOG"]).read_text(encoding="utf-8")


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("staging_record_kind", ["candidate", "coordinate", "revision"])
def test_dspace_prod_staging_gate_failures_stop_before_production_work(
    staging_record_kind: str,
    tmp_path: Path,
    generic_app_stub_env: dict[str, str],
) -> None:
    staging_manifest = tmp_path / "staging-candidate.json"
    staging_evidence = tmp_path / "staging-evidence.json"
    prod_manifest = tmp_path / "prod-candidate.json"
    prod_evidence = tmp_path / "prod-evidence.json"
    _write_dspace_candidate(staging_manifest, "staging")
    if staging_record_kind == "candidate":
        staging_evidence.write_text(staging_manifest.read_text(encoding="utf-8"), encoding="utf-8")
    else:
        staged = _run_just(
            [
                "app-deploy",
                "dspace",
                "staging",
                "main-abcdef0",
                "",
                str(staging_manifest),
                str(staging_evidence),
            ],
            generic_app_stub_env,
        )
        assert staged.returncode == 0, staged.stderr + staged.stdout
        if staging_record_kind == "coordinate":
            record = json.loads(staging_evidence.read_text(encoding="utf-8"))
            record["chartDigest"] = "sha256:" + "9" * 64
            staging_evidence.write_text(json.dumps(record) + "\n", encoding="utf-8")

    _write_dspace_candidate(prod_manifest, "prod")
    prod_record = json.loads(prod_manifest.read_text(encoding="utf-8"))
    prod_record["chartVersion"] = "3.1.2"
    prod_manifest.write_text(json.dumps(prod_record) + "\n", encoding="utf-8")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "prod"
    env["SUGARKUBE_STUB_CHART_VERSION"] = "3.1.2"
    if staging_record_kind == "revision":
        env["SUGARKUBE_STUB_STAGING_HELM_REVISION"] = "8"
    for name in ("helm.log", "kubectl.log", "commands.log", "runtime-verifier.log"):
        (tmp_path / name).write_text("", encoding="utf-8")

    result = _run_just(
        [
            "app-deploy",
            "app=dspace",
            "env=prod",
            "tag=main-abcdef0",
            f"manifest={prod_manifest}",
            f"evidence={prod_evidence}",
            f"staging_evidence={staging_evidence}",
            f"smoke_runner={env['DSPACE_SMOKE_RUNNER']}",
            f"kubeconfig={tmp_path / 'prod-kubeconfig'}",
            f"staging_kubeconfig={tmp_path / 'staging-kubeconfig'}",
            "confirm=dspace:prod:abcdef0123456789abcdef0123456789abcdef01",
        ],
        env,
    )

    assert result.returncode != 0
    commands = (tmp_path / "commands.log").read_text(encoding="utf-8")
    if staging_record_kind == "revision":
        assert " status dspace --namespace dspace -o json" in commands
    assert "release-manifest preflight" not in commands
    assert "release-manifest reserve" not in commands
    assert "helm template " not in commands
    assert "helm upgrade " not in commands
    assert "kubectl apply " not in commands
    assert "kubectl patch " not in commands
    assert not prod_evidence.exists()
    assert not Path(str(prod_evidence.resolve()) + ".reservation").exists()


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_prod_verifier_failure_preserves_post_mutation_reservation(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    staging_manifest = tmp_path / "staging-candidate.json"
    staging_evidence = tmp_path / "staging-evidence.json"
    prod_manifest = tmp_path / "prod-candidate.json"
    prod_evidence = tmp_path / "prod-evidence.json"
    _write_dspace_candidate(staging_manifest, "staging")
    staged = _run_just(
        ["app-deploy", "dspace", "staging", "main-abcdef0", "", str(staging_manifest), str(staging_evidence)],
        generic_app_stub_env,
    )
    assert staged.returncode == 0, staged.stderr + staged.stdout
    staging_record = json.loads(staging_evidence.read_text(encoding="utf-8"))
    staging_record["chartVersion"] = "3.0.3"
    staging_evidence.write_text(json.dumps(staging_record) + "\n", encoding="utf-8")
    _write_dspace_candidate(prod_manifest, "prod")
    prod_candidate = json.loads(prod_manifest.read_text(encoding="utf-8"))
    prod_candidate["chartVersion"] = "3.0.3"
    prod_manifest.write_text(json.dumps(prod_candidate) + "\n", encoding="utf-8")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "prod"
    env["SUGARKUBE_STUB_CHART_VERSION"] = "3.0.3"
    env["SUGARKUBE_STUB_PROD_VERIFIER_FAIL"] = "1"
    for name in ("helm.log", "commands.log", "runtime-verifier.log"):
        (tmp_path / name).write_text("", encoding="utf-8")

    result = _run_just(
        [
            "app-promote-prod",
            "app=dspace",
            "tag=main-abcdef0",
            f"manifest={prod_manifest}",
            f"evidence={prod_evidence}",
            f"staging_evidence={staging_evidence}",
            f"smoke_runner={env['DSPACE_SMOKE_RUNNER']}",
            f"kubeconfig={tmp_path / 'prod-kubeconfig'}",
            f"staging_kubeconfig={tmp_path / 'staging-kubeconfig'}",
            "confirm=dspace:prod:abcdef0123456789abcdef0123456789abcdef01",
        ],
        env,
    )

    assert result.returncode != 0
    commands = (tmp_path / "commands.log").read_text(encoding="utf-8").splitlines()
    assert sum(line.startswith("helm upgrade ") for line in commands) == 1, (
        result.stderr + result.stdout + "\n" + "\n".join(commands)
    )
    assert "runtime-verifier prod" in commands
    assert "release-manifest finalize" not in commands
    assert not prod_evidence.exists()
    assert Path(str(prod_evidence.resolve()) + ".reservation").exists()
    assert not any(
        word in line.lower()
        for line in commands
        for word in ("rollback", "downgrade", "retry")
    )


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("recipe", "leading_arguments"),
    [
        ("app-deploy", ["app=dspace", "env=prod"]),
        ("app-redeploy", ["app=dspace", "env=prod"]),
        ("app-promote-prod", ["app=dspace"]),
        ("dspace-oci-deploy", ["env=prod"]),
        ("dspace-oci-redeploy", ["env=prod"]),
        ("dspace-oci-promote-prod", []),
        ("dspace-oci-deploy-prod-subdomain", []),
    ],
)
def test_dspace_production_wrappers_share_staging_evidence_guard(
    recipe: str,
    leading_arguments: list[str],
    tmp_path: Path,
    generic_app_stub_env: dict[str, str],
) -> None:
    manifest = tmp_path / f"{recipe}-candidate.json"
    evidence = tmp_path / f"{recipe}-evidence.json"
    _write_dspace_candidate(manifest, "prod")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "prod"

    result = _run_just(
        [
            recipe,
            *leading_arguments,
            "tag=main-abcdef0",
            f"manifest={manifest}",
            f"evidence={evidence}",
            f"smoke_runner={env['DSPACE_SMOKE_RUNNER']}",
            f"kubeconfig={tmp_path / 'prod-kubeconfig'}",
            f"staging_kubeconfig={tmp_path / 'staging-kubeconfig'}",
        ],
        env,
    )

    assert result.returncode != 0
    assert "staging_evidence=<finalized-staging.json> is required" in result.stderr
    commands_path = tmp_path / "commands.log"
    commands = commands_path.read_text(encoding="utf-8") if commands_path.exists() else ""
    assert "release-manifest preflight" not in commands
    assert "release-manifest reserve" not in commands
    assert "helm template " not in commands
    assert "helm upgrade " not in commands
    assert not evidence.exists()
    assert not Path(str(evidence.resolve()) + ".reservation").exists()


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_render_failure_stops_before_evidence_reservation_or_mutation(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    manifest = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    reservation = Path(str(evidence.resolve()) + ".reservation")
    _write_dspace_candidate(manifest, "staging")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_HELM_TEMPLATE_FAIL"] = "1"

    result = _run_just(
        [
            "app-deploy",
            "dspace",
            "staging",
            "main-abcdef0",
            "",
            str(manifest),
            str(evidence),
        ],
        env,
    )

    assert result.returncode != 0
    assert "synthetic helm template failure" in result.stderr
    assert not evidence.exists()
    assert not reservation.exists()
    helm_log = Path(env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "template dspace " in helm_log
    assert "upgrade " not in helm_log
    kubectl_log = tmp_path / "kubectl.log"
    kubectl_commands = kubectl_log.read_text(encoding="utf-8") if kubectl_log.exists() else ""
    assert " apply " not in kubectl_commands
    assert " patch " not in kubectl_commands
    assert " set image " not in kubectl_commands
    assert "rollout" not in kubectl_commands


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_guarded_redeploy_installs_approved_chart_digest(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    candidate_path = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    _write_dspace_candidate(candidate_path, "staging")

    result = _run_just(
        [
            "app-redeploy",
            "dspace",
            "staging",
            "main-abcdef0",
            "",
            str(candidate_path),
            str(evidence),
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    coordinate = f"oci://ghcr.io/democratizedspace/charts/dspace@{CHART_DIGEST}"
    mutation_line = next(
        line
        for line in Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8").splitlines()
        if line.startswith("upgrade ")
    )
    assert coordinate in mutation_line
    assert "--version" not in mutation_line
    assert "--description sugarkube-release-manifest:" in mutation_line


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("env_override", "manifest_digest", "expected_check"),
    [
        ({"SUGARKUBE_STUB_RESOLVED_IMAGE": "9" * 64}, None, "imageDigest"),
        ({"SUGARKUBE_STUB_RESOLVED_CHART": "9" * 64}, None, "chartDigest"),
    ],
)
def test_dspace_digest_mismatch_stops_before_helm(
    tmp_path: Path,
    generic_app_stub_env: dict[str, str],
    env_override: dict[str, str],
    manifest_digest: str | None,
    expected_check: str,
) -> None:
    manifest = tmp_path / "candidate.json"
    _write_dspace_candidate(manifest, "staging", image_digest=manifest_digest)
    env = generic_app_stub_env.copy()
    env.update(env_override)

    result = _run_just(
        ["app-deploy", "dspace", "staging", "main-abcdef0", "", str(manifest)],
        env,
    )

    assert result.returncode != 0
    assert expected_check in result.stderr
    helm_log = Path(env["HELM_LOG"])
    assert not helm_log.exists() or "upgrade " not in helm_log.read_text(encoding="utf-8")


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    "attestation_case,expected_check",
    [
        ("orphan", "reference a runnable"),
        ("unmarked", "non-runnable platform"),
        ("runnable-config", "attestation manifest or config"),
    ],
)
def test_dspace_invalid_attestation_stops_before_reservation_or_helm(
    tmp_path: Path,
    generic_app_stub_env: dict[str, str],
    attestation_case: str,
    expected_check: str,
) -> None:
    candidate_path = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    _write_dspace_candidate(candidate_path, "staging")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_ATTESTATION"] = attestation_case
    result = _run_just(
        ["app-deploy", "dspace", "staging", "main-abcdef0", "", str(candidate_path), str(evidence)],
        env,
    )
    assert result.returncode != 0
    assert expected_check in result.stderr
    commands = (tmp_path / "commands.log").read_text(encoding="utf-8")
    assert "release-manifest reserve" not in commands
    assert "helm template " not in commands
    assert "helm upgrade " not in commands
    assert "kubectl apply " not in commands
    assert "kubectl patch " not in commands
    assert not evidence.exists()
    assert not Path(str(evidence.resolve()) + ".reservation").exists()


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_reservation_collision_stops_before_helm(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    candidate_path = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    _write_dspace_candidate(candidate_path, "staging")
    candidate_record = json.loads(candidate_path.read_text(encoding="utf-8"))
    release_manifest.reserve(evidence, candidate_record, "staging", "dspace", "dspace")

    result = _run_just(
        [
            "app-deploy",
            "dspace",
            "staging",
            "main-abcdef0",
            "",
            str(candidate_path),
            str(evidence),
        ],
        generic_app_stub_env,
    )

    assert result.returncode != 0
    assert "already reserved" in result.stderr
    helm_log = Path(generic_app_stub_env["HELM_LOG"])
    assert not helm_log.exists() or "upgrade " not in helm_log.read_text(encoding="utf-8")


@pytest.mark.usefixtures("ensure_just_available")
def test_prod_subdomain_wrapper_preserves_canary_overlay_through_guarded_path(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    manifest = tmp_path / "candidate.json"
    evidence = tmp_path / "evidence.json"
    _write_dspace_candidate(manifest, "prod")
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "prod"

    result = _run_just(
        [
            "dspace-oci-deploy-prod-subdomain",
            "main-abcdef0",
            str(manifest),
            str(evidence),
        ],
        env,
    )

    assert result.returncode != 0
    assert "staging_evidence=<finalized-staging.json> is required" in result.stderr
    assert not evidence.exists()


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("recipe", "app"),
    [
        ("danielsmith-oci-deploy", "danielsmith"),
        ("tokenplace-oci-deploy", "tokenplace"),
    ],
)
def test_existing_app_specific_deploy_wrappers_still_work(
    recipe: str,
    app: str,
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just([recipe, "env=staging", "tag=main-deadbee"], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert f"--namespace {app}" in helm_log
    assert "--set image.tag=main-deadbee" in helm_log
    if recipe == "tokenplace-oci-deploy":
        _assert_chart_pin_reminder(result.stdout, "tokenplace")
        assert result.stdout.count("NOTE: chart pins are explicit") == 1


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("recipe", "arguments"),
    [
        ("tokenplace-oci-deploy", ["env=staging", "tag=main-deadbee"]),
        ("tokenplace-oci-redeploy", ["env=staging", "tag=main-deadbee"]),
        ("tokenplace-oci-promote-prod", ["tag=main-deadbee"]),
    ],
)
def test_tokenplace_oci_paths_render_once_before_single_mutation(
    recipe: str, arguments: list[str], generic_app_stub_env: dict[str, str]
) -> None:
    if recipe == "tokenplace-oci-promote-prod":
        generic_app_stub_env["SUGARKUBE_STUB_NODE_ENV"] = "prod"

    result = _run_just([recipe, *arguments], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    helm_lines = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8").splitlines()
    renders = [index for index, line in enumerate(helm_lines) if line.startswith("template ")]
    mutations = [index for index, line in enumerate(helm_lines) if line.startswith("upgrade ")]
    expected_renders = 2
    assert len(renders) == expected_renders
    assert len(mutations) == 1
    assert renders[-1] < mutations[0]


@pytest.mark.usefixtures("ensure_just_available")
def test_tokenplace_production_offline_render_enforces_production_metrics_contract(
    generic_app_stub_env: dict[str, str],
) -> None:
    generic_app_stub_env["SUGARKUBE_STUB_NODE_ENV"] = "prod"

    result = _run_just(
        ["tokenplace-oci-promote-prod", "tag=main-deadbee"], generic_app_stub_env
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "-f docs/examples/tokenplace.values.prod.yaml" in helm_log
    assert "--namespace tokenplace" in helm_log
    assert "credential" not in result.stdout.lower()
    assert "credential" not in result.stderr.lower()


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("recipe", "image_heading", "check_heading"),
    [
        (
            "tokenplace-oci-promote-prod",
            "Resolved images for deployment/tokenplace:",
            "Post-deploy checks:",
        ),
        (
            "danielsmith-oci-promote-prod",
            "Resolved images for danielsmith workloads:",
            "Post-deploy checks:",
        ),
    ],
)
def test_promote_wrappers_preserve_app_specific_output(
    recipe: str,
    image_heading: str,
    check_heading: str,
    generic_app_stub_env: dict[str, str],
) -> None:
    generic_app_stub_env["SUGARKUBE_STUB_NODE_ENV"] = "prod"
    result = _run_just([recipe, "tag=main-deadbee"], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert image_heading in result.stdout
    assert check_heading in result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "--set image.tag=main-deadbee" in helm_log
    assert "--set image.tag=tag=main-deadbee" not in helm_log


@pytest.mark.usefixtures("ensure_just_available")
def test_app_status_does_not_rewrite_kubeconfig_for_read_only_checks(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(["app-status", "app=tokenplace", "env=staging"], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert not (Path(generic_app_stub_env["HOME"]) / ".kube" / "config").exists()
    kubectl_log = Path(generic_app_stub_env["KUBECTL_LOG"]).read_text(encoding="utf-8")
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "--context sugar-staging" in kubectl_log
    assert "--kube-context sugar-staging" in helm_log


@pytest.mark.usefixtures("ensure_just_available")
def test_app_verify_does_not_rewrite_kubeconfig_for_read_only_checks(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(["app-verify", "app=tokenplace", "env=staging"], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert not (Path(generic_app_stub_env["HOME"]) / ".kube" / "config").exists()
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "--kube-context sugar-staging" in helm_log


@pytest.mark.usefixtures("ensure_just_available")
def test_app_verify_executes_curl_by_default_and_prints_summary(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(["app-verify", "app=danielsmith", "env=staging"], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    curl_log = Path(generic_app_stub_env["CURL_LOG"]).read_text(encoding="utf-8")
    assert "https://example.test/" in curl_log
    assert "https://example.test/livez" in curl_log
    assert "https://example.test/healthz" in curl_log
    assert "https://example.test/runtime/github-metrics.json" not in curl_log
    assert result.stdout.startswith(
        "Verifying danielsmith env=staging\nHost: https://example.test\n\n"
    )
    assert "\n[1/3] GET /\n" in result.stdout
    assert "\n[2/3] GET /livez\n" in result.stdout
    assert "\n[3/3] GET /healthz\n" in result.stdout
    assert "  URL: https://example.test/livez\n" in result.stdout
    assert "  Status: OK (HTTP 200)" in result.stdout
    assert '  Body:\n  {"status":"ok"}' in result.stdout
    assert "Verification passed: 3/3 checks succeeded." in result.stdout


def test_app_verify_adds_curl_timeouts(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(["app-verify", "app=danielsmith", "env=staging"], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    curl_log = Path(generic_app_stub_env["CURL_LOG"]).read_text(encoding="utf-8")
    assert "--connect-timeout 10 --max-time 30" in curl_log


@pytest.mark.parametrize(
    ("host", "expected_base_url"),
    [
        ("example.test", "https://example.test"),
        ("http://example.test", "https://example.test"),
        ("https://example.test", "https://example.test"),
    ],
)
def test_app_verify_normalizes_hosts_to_https(host: str, expected_base_url: str) -> None:
    assert base_url_from_host(host) == expected_base_url


def test_app_verify_normalizes_http_host_values_to_https(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_HELM_HOST"] = "http://example.test"

    result = _run_just(["app-verify", "app=danielsmith", "env=staging"], env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert "Host: https://example.test" in result.stdout
    curl_log = Path(env["CURL_LOG"]).read_text(encoding="utf-8")
    assert "https://example.test/livez" in curl_log
    assert "http://example.test" not in curl_log


@pytest.mark.usefixtures("ensure_just_available")
def test_app_verify_failure_checks_all_paths_and_exits_nonzero(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_CURL_FAIL_PATH"] = "/livez"

    result = _run_just(["app-verify", "app=danielsmith", "env=staging"], env)

    assert result.returncode != 0
    curl_log = Path(env["CURL_LOG"]).read_text(encoding="utf-8")
    assert "https://example.test/" in curl_log
    assert "https://example.test/livez" in curl_log
    assert "https://example.test/healthz" in curl_log
    assert "https://example.test/runtime/github-metrics.json" not in curl_log
    assert "[2/3] GET /livez" in result.stdout
    assert "Status: FAILED (HTTP 503)" in result.stdout
    assert "curl exit status: 22" in result.stdout
    assert '{"status":"down"}' in result.stdout
    assert "Verification failed: 1/3 checks failed." in result.stderr
    assert "/livez (https://example.test/livez)" in result.stderr


@pytest.mark.usefixtures("ensure_just_available")
def test_app_verify_print_only_prints_commands_without_curl(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        ["app-verify", "app=tokenplace", "env=staging", "print_only=1"],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.splitlines() == [
        "curl -fsS https://example.test/",
        "curl -fsS https://example.test/livez",
        "curl -fsS https://example.test/healthz",
        "curl -fsS https://example.test/relay/diagnostics",
        "curl -fsS https://example.test/api/v1/meta",
    ]
    assert not Path(generic_app_stub_env["CURL_LOG"]).exists()


@pytest.mark.parametrize("false_env_value", ["0", "false", ""])
def test_app_verify_print_only_argument_overrides_false_environment_value(
    generic_app_stub_env: dict[str, str], false_env_value: str
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_VERIFY_PRINT_ONLY"] = false_env_value

    result = _run_just(["app-verify", "app=danielsmith", "env=staging", "print_only=1"], env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.splitlines() == [
        "curl -fsS https://example.test/",
        "curl -fsS https://example.test/livez",
        "curl -fsS https://example.test/healthz",
    ]
    assert not Path(env["CURL_LOG"]).exists()


def test_app_verify_print_only_environment_prints_commands_without_curl(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_VERIFY_PRINT_ONLY"] = "1"

    result = _run_just(["app-verify", "app=danielsmith", "env=staging"], env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.splitlines() == [
        "curl -fsS https://example.test/",
        "curl -fsS https://example.test/livez",
        "curl -fsS https://example.test/healthz",
    ]
    assert not Path(env["CURL_LOG"]).exists()


@pytest.mark.usefixtures("ensure_just_available")
def test_app_verify_show_body_can_be_disabled(generic_app_stub_env: dict[str, str]) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_VERIFY_SHOW_BODY"] = "0"

    result = _run_just(["app-verify", "app=dspace", "env=staging"], env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert "Body:" not in result.stdout
    assert "https://example.test/config.json" in result.stdout
    assert "Verification passed: 3/3 checks succeeded." in result.stdout


@pytest.mark.parametrize(
    ("app", "expected_paths"),
    [
        ("danielsmith", "/,/livez,/healthz"),
        ("tokenplace", "/,/livez,/healthz,/relay/diagnostics,/api/v1/meta"),
        ("dspace", "/config.json,/healthz,/livez"),
        ("jobbot3000", "/,/healthz,/livez"),
        ("gitshelves", "/,/healthz,/livez"),
    ],
)
def test_example_app_configs_preserve_verify_paths(app: str, expected_paths: str) -> None:
    result = subprocess.run(
        [
            "python3",
            "scripts/app_config.py",
            "json",
            "--app",
            app,
            "--env",
            "staging",
            "--config",
            "",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert f'"SUGARKUBE_VERIFY_PATHS": "{expected_paths}"' in result.stdout


def test_jobbot3000_example_config_resolves_all_env_values() -> None:
    expected_values = {
        "dev": "docs/examples/jobbot3000.values.dev.yaml",
        "staging": (
            "docs/examples/jobbot3000.values.dev.yaml,"
            "docs/examples/jobbot3000.values.staging.yaml"
        ),
        "prod": (
            "docs/examples/jobbot3000.values.dev.yaml," "docs/examples/jobbot3000.values.prod.yaml"
        ),
    }

    for env, values in expected_values.items():
        result = subprocess.run(
            [
                "python3",
                "scripts/app_config.py",
                "json",
                "--app",
                "jobbot3000",
                "--env",
                env,
                "--config",
                "",
            ],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert '"SUGARKUBE_CHART": "oci://ghcr.io/futuroptimist/charts/jobbot3000"' in result.stdout
        assert f'"SUGARKUBE_VALUES": "{values}"' in result.stdout


def test_jobbot3000_staging_values_resolve_real_staging_host() -> None:
    staging_values = (REPO_ROOT / "docs/examples/jobbot3000.values.staging.yaml").read_text(
        encoding="utf-8"
    )
    app_env = (REPO_ROOT / "docs/examples/apps/jobbot3000.env").read_text(encoding="utf-8")

    assert (
        "SUGARKUBE_VALUES_STAGING="
        "docs/examples/jobbot3000.values.dev.yaml,docs/examples/jobbot3000.values.staging.yaml"
    ) in app_env
    assert "host: staging.jobbot3000.tech" in staging_values
    assert "- staging.jobbot3000.tech" in staging_values
    assert "staging.jobbot3000.example.test" not in staging_values


def test_jobbot3000_runbook_first_staging_deploy_is_concrete_and_blocks_prod() -> None:
    runbook = (REPO_ROOT / "docs/apps/jobbot3000.md").read_text(encoding="utf-8")

    assert "staging.jobbot3000.tech" in runbook
    assert "http://traefik.kube-system.svc.cluster.local:80" in runbook
    assert "just app-config app=jobbot3000 env=staging" in runbook
    assert "just app-chart-status app=jobbot3000" in runbook
    assert "just app-deploy app=jobbot3000 env=staging tag=main-b3e6df1a4f68" in runbook
    assert "just app-status app=jobbot3000 env=staging" in runbook
    assert "just app-verify app=jobbot3000 env=staging" in runbook
    assert "Production promotion is explicitly blocked until staging is verified" in runbook


def test_jobbot3000_runbook_troubleshooting_pins_staging_context() -> None:
    runbook = (REPO_ROOT / "docs/apps/jobbot3000.md").read_text(encoding="utf-8")

    assert "kubectl --context sugar-staging get ingress" in runbook
    assert "kubectl --context sugar-staging describe ingress" in runbook
    assert "kubectl --context sugar-staging get svc,endpoints" in runbook
    assert "kubectl --context sugar-staging logs -n kube-system" in runbook
    assert "kubectl --context sugar-staging get certificate,challenge,order" in runbook
    assert "kubectl --context sugar-staging describe certificate" in runbook
    assert "kubectl --context sugar-staging logs -n cert-manager" in runbook
    assert "helm --kube-context sugar-staging -n jobbot3000 get values jobbot3000" in runbook
    assert "helm --kube-context sugar-staging -n jobbot3000 status jobbot3000" in runbook
    assert "kubectl --context sugar-staging get deploy" in runbook
    assert "kubectl get ingress -n jobbot3000" not in runbook
    assert "kubectl describe ingress -n jobbot3000 jobbot3000" not in runbook
    assert "kubectl logs -n cert-manager deploy/cert-manager" not in runbook
    assert "helm get values -n jobbot3000 jobbot3000" not in runbook
    assert "helm get values -n jobbot3000" not in runbook


def test_jobbot3000_values_are_static_only_and_use_immutable_image_example() -> None:
    values_paths = [
        REPO_ROOT / "docs/examples/jobbot3000.values.dev.yaml",
        REPO_ROOT / "docs/examples/jobbot3000.values.staging.yaml",
        REPO_ROOT / "docs/examples/jobbot3000.values.prod.yaml",
    ]
    combined = "\n".join(path.read_text(encoding="utf-8") for path in values_paths)
    dev_values = values_paths[0].read_text(encoding="utf-8")

    assert "repository: ghcr.io/futuroptimist/jobbot3000" in dev_values
    assert "tag: main-REPLACE_SHORTSHA" in dev_values
    assert "tag: latest" not in dev_values
    assert "tag: main-latest" not in dev_values
    assert "containerPort: 8080" in dev_values
    assert "port: 80" in dev_values
    assert "persistentVolumeClaim" not in combined
    assert "persistence:" not in combined
    assert "kind: Secret" not in combined
    assert "secretKeyRef" not in combined
    assert "kind: ConfigMap" not in combined
    assert "configMapKeyRef" not in combined
    assert "applications:" not in combined
    assert "outreach" not in combined
    assert "interviews" not in combined
    assert "offers" not in combined


@pytest.mark.usefixtures("ensure_just_available")
def test_app_verify_print_only_jobbot3000_paths(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        ["app-verify", "app=jobbot3000", "env=staging", "print_only=1"],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.splitlines() == [
        "curl -fsS https://example.test/",
        "curl -fsS https://example.test/healthz",
        "curl -fsS https://example.test/livez",
    ]
    assert not Path(generic_app_stub_env["CURL_LOG"]).exists()


@pytest.mark.usefixtures("ensure_just_available")
def test_app_verify_fails_closed_when_context_host_discovery_fails(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_HELM_GET_VALUES_FAIL"] = "1"
    env["SUGARKUBE_STUB_KUBECTL_INGRESS_FAIL"] = "1"

    result = _run_just(["app-verify", "app=tokenplace", "env=staging"], env)

    assert result.returncode != 0
    assert "Could not derive a host for tokenplace using context sugar-staging" in result.stderr
    assert "helm get values failed for context sugar-staging" in result.stderr
    assert "kubectl ingress lookup failed for context sugar-staging" in result.stderr
    assert "Suggested next steps: just app-status app=tokenplace env=staging" in result.stderr
    assert "curl -fsS https://<host>/" in result.stdout


@pytest.mark.usefixtures("ensure_just_available")
def test_app_cors_verify_tokenplace_staging_options_and_actual_curl(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(["app-cors-verify", "app=tokenplace", "env=staging"], generic_app_stub_env)

    assert result.returncode == 0, result.stderr + result.stdout
    assert "CORS verification passed" in result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "--kube-context sugar-staging" in helm_log
    curl_log = Path(generic_app_stub_env["CURL_LOG"]).read_text(encoding="utf-8")
    assert "-X OPTIONS" in curl_log
    assert "Origin: https://cors-smoke.invalid" in curl_log
    assert "Access-Control-Request-Method: POST" in curl_log
    assert "Access-Control-Request-Headers: content-type" in curl_log
    assert "https://example.test/api/v1/chat/completions" in curl_log
    assert "--data-raw {}" in curl_log


def test_app_cors_verify_arbitrary_origin_propagates(generic_app_stub_env: dict[str, str]) -> None:
    result = _run_just(
        [
            "app-cors-verify",
            "app=tokenplace",
            "env=staging",
            "origin=https://unrelated-client.example",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    curl_log = Path(generic_app_stub_env["CURL_LOG"]).read_text(encoding="utf-8")
    assert "Origin: https://unrelated-client.example" in curl_log


@pytest.mark.parametrize(
    ("env_key", "env_value", "message"),
    [
        ("SUGARKUBE_STUB_CORS_ACAO", "__missing__", "missing Access-Control-Allow-Origin"),
        ("SUGARKUBE_STUB_CORS_ACAO", "__origin__", "echoed the test Origin"),
        ("SUGARKUBE_STUB_CORS_CREDENTIALS", "true", "Access-Control-Allow-Credentials"),
        (
            "SUGARKUBE_STUB_CORS_METHODS",
            "GET, OPTIONS",
            "Access-Control-Allow-Methods must contain POST",
        ),
        (
            "SUGARKUBE_STUB_CORS_HEADERS",
            "authorization",
            "Access-Control-Allow-Headers must contain content-type",
        ),
    ],
)
def test_app_cors_verify_preflight_failures(
    generic_app_stub_env: dict[str, str], env_key: str, env_value: str, message: str
) -> None:
    env = generic_app_stub_env.copy()
    env[env_key] = env_value

    result = _run_just(["app-cors-verify", "app=tokenplace", "env=staging"], env)

    assert result.returncode != 0
    assert message in result.stderr
    assert "just app-status app=tokenplace env=staging" in result.stderr
    assert "intended immutable image tag" in result.stderr


@pytest.mark.parametrize("status", ["403", "404", "405", "500", "503"])
def test_app_cors_verify_actual_rejects_forbidden_missing_method_and_5xx(
    generic_app_stub_env: dict[str, str], status: str
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_CORS_ACTUAL_STATUS"] = status

    result = _run_just(["app-cors-verify", "app=tokenplace", "env=staging"], env)

    assert result.returncode != 0
    assert f"status={status}" in result.stderr
    assert "actual status must be one of [400, 429]" in result.stderr


def test_app_cors_verify_actual_400_with_wildcard_succeeds(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_CORS_ACTUAL_STATUS"] = "400"
    env["SUGARKUBE_STUB_CORS_ACAO"] = "*"

    result = _run_just(["app-cors-verify", "app=tokenplace", "env=staging"], env)

    assert result.returncode == 0, result.stderr + result.stdout


def test_app_cors_verify_rejects_wildcard_methods_but_accepts_wildcard_headers(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_CORS_METHODS"] = "*"
    env["SUGARKUBE_STUB_CORS_HEADERS"] = "*"

    result = _run_just(["app-cors-verify", "app=tokenplace", "env=staging"], env)

    assert result.returncode != 0
    assert "Access-Control-Allow-Methods must contain POST" in result.stderr


def test_app_cors_verify_actual_sends_configured_request_headers(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    config = tmp_path / "tokenplace.env"
    config.write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=tokenplace",
                "SUGARKUBE_RELEASE=tokenplace",
                "SUGARKUBE_NAMESPACE=tokenplace",
                "SUGARKUBE_CHART=oci://ghcr.io/futuroptimist/charts/tokenplace",
                "SUGARKUBE_VERSION=0.1.4",
                "SUGARKUBE_VALUES_STAGING=deploy/helm/tokenplace/values.staging.yaml",
                "SUGARKUBE_CORS_VERIFY_PATH=/api/v1/chat/completions",
                "SUGARKUBE_CORS_VERIFY_METHOD=POST",
                "SUGARKUBE_CORS_VERIFY_REQUEST_HEADERS=x-custom-one,x-custom-two",
                "SUGARKUBE_CORS_VERIFY_BODY={}",
                "SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES=400,429",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_CORS_HEADERS"] = "x-custom-one,x-custom-two,content-type"

    result = _run_just(
        ["app-cors-verify", "app=tokenplace", "env=staging", f"config={config}"], env
    )

    assert result.returncode == 0, result.stderr + result.stdout
    curl_log = Path(generic_app_stub_env["CURL_LOG"]).read_text(encoding="utf-8")
    assert "Access-Control-Request-Headers: x-custom-one,x-custom-two,content-type" in curl_log
    assert "x-custom-one: cors-smoke" in curl_log
    assert "x-custom-two: cors-smoke" in curl_log
    assert "Content-Type: application/json" in curl_log


def test_app_cors_verify_rejects_any_curl_error(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_CURL_EXIT"] = "18"

    result = _run_just(["app-cors-verify", "app=tokenplace", "env=staging"], env)

    assert result.returncode != 0
    assert "CORS verification failed" in result.stderr


def test_app_cors_verify_actual_rejects_nonzero_curl_with_expected_response(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_CORS_ACTUAL_STATUS"] = "400"
    env["SUGARKUBE_STUB_CORS_ACTUAL_ACAO"] = "*"
    env["SUGARKUBE_STUB_CORS_ACTUAL_CURL_EXIT"] = "18"

    result = _run_just(["app-cors-verify", "app=tokenplace", "env=staging"], env)

    assert result.returncode != 0
    assert "CORS verification failed" in result.stderr
    assert "app=tokenplace env=staging host=https://example.test" in result.stderr
    assert "path=/api/v1/chat/completions" in result.stderr
    assert "origin=https://cors-smoke.invalid status=400" in result.stderr
    assert "transfer closed with outstanding read data remaining" in result.stderr


def test_app_cors_verify_bad_expected_statuses_is_operator_error(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    config = tmp_path / "tokenplace.env"
    config.write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=tokenplace",
                "SUGARKUBE_RELEASE=tokenplace",
                "SUGARKUBE_NAMESPACE=tokenplace",
                "SUGARKUBE_CHART=oci://ghcr.io/futuroptimist/charts/tokenplace",
                "SUGARKUBE_VERSION=0.1.4",
                "SUGARKUBE_VALUES_STAGING=deploy/helm/tokenplace/values.staging.yaml",
                "SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES=400,abc",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = _run_just(
        ["app-cors-verify", "app=tokenplace", "env=staging", f"config={config}"],
        generic_app_stub_env,
    )

    assert result.returncode != 0
    assert "must be comma-separated integers" in result.stderr
    assert "Traceback" not in result.stderr


def test_app_cors_verify_config_third_argument_remains_config(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    config = tmp_path / "tokenplace.env"
    config.write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=tokenplace",
                "SUGARKUBE_RELEASE=tokenplace",
                "SUGARKUBE_NAMESPACE=tokenplace",
                "SUGARKUBE_CHART=oci://ghcr.io/futuroptimist/charts/tokenplace",
                "SUGARKUBE_VERSION=0.1.4",
                "SUGARKUBE_VALUES_STAGING=deploy/helm/tokenplace/values.staging.yaml",
                "SUGARKUBE_CORS_VERIFY_PATH=/custom-cors",
                "SUGARKUBE_CORS_VERIFY_METHOD=POST",
                "SUGARKUBE_CORS_VERIFY_REQUEST_HEADERS=content-type",
                "SUGARKUBE_CORS_VERIFY_BODY={}",
                "SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES=200",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = _run_just(
        ["app-cors-verify", "app=tokenplace", "env=staging", f"config={config}", "print_only=1"],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert "https://example.test/custom-cors" in result.stdout
    assert "Origin: https://cors-smoke.invalid" in result.stdout


def test_app_cors_verify_print_only_performs_no_network_calls(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        ["app-cors-verify", "app=tokenplace", "env=staging", "print_only=1"],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    assert "curl -i -sS -X OPTIONS" in result.stdout
    assert "Access-Control-Request-Headers: content-type" in result.stdout
    assert "curl -i -sS -X POST" in result.stdout
    assert "--data-raw '{}'" in result.stdout
    assert not Path(generic_app_stub_env["CURL_LOG"]).exists()


def test_app_config_emits_generic_cors_fields_safely() -> None:
    result = subprocess.run(
        [
            "python3",
            "scripts/app_config.py",
            "shell",
            "--app",
            "tokenplace",
            "--env",
            "staging",
            "--config",
            "",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "export SUGARKUBE_CORS_VERIFY_PATH=/api/v1/chat/completions" in result.stdout
    assert "export SUGARKUBE_CORS_VERIFY_BODY='{}'" in result.stdout
    assert "export SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES=400,429" in result.stdout


def test_app_config_rejects_unknown_app_config_keys(tmp_path: Path) -> None:
    config = tmp_path / "bad.env"
    config.write_text(
        "SUGARKUBE_APP=bad\nSUGARKUBE_RELEASE=bad\nSUGARKUBE_NAMESPACE=bad\nSUGARKUBE_CHART=oci://example/bad\nSUGARKUBE_VERSION=0.1.0\nSUGARKUBE_VALUES_STAGING=values.yaml\nSUGARKUBE_UNKNOWN=1\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            "python3",
            "scripts/app_config.py",
            "json",
            "--app",
            "bad",
            "--env",
            "staging",
            "--config",
            str(config),
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 2
    assert "unknown app config key 'SUGARKUBE_UNKNOWN'" in result.stderr


def _cors_env(overrides: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        "SUGARKUBE_APP": "tokenplace",
        "SUGARKUBE_ENV": "staging",
        "SUGARKUBE_CORS_VERIFY_PATH": "/api/v1/chat/completions",
        "SUGARKUBE_CORS_VERIFY_METHOD": "POST",
        "SUGARKUBE_CORS_VERIFY_REQUEST_HEADERS": "content-type",
        "SUGARKUBE_CORS_VERIFY_BODY": "{}",
        "SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES": "400,429",
    }
    if overrides:
        env.update(overrides)
    return env


def _cors_headers(extra: dict[str, list[str]] | None = None) -> dict[str, list[str]]:
    headers = {
        "access-control-allow-origin": ["*"],
        "access-control-allow-methods": ["POST, OPTIONS"],
        "access-control-allow-headers": ["content-type"],
    }
    if extra:
        headers.update(extra)
    return headers


def _run_app_cors_main(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    *,
    env: dict[str, str] | None = None,
    responses: list[tuple[int, str, dict[str, list[str]], bytes, str]] | None = None,
    host: str = "example.test",
    errors: list[str] | None = None,
    argv: list[str] | None = None,
) -> tuple[int, str, str, list[list[str]]]:
    if str(REPO_ROOT / "scripts") not in sys.path:
        sys.path.insert(0, str(REPO_ROOT / "scripts"))
    from scripts import app_cors_verify

    for key in [
        "SUGARKUBE_APP",
        "SUGARKUBE_ENV",
        "SUGARKUBE_CORS_VERIFY_PATH",
        "SUGARKUBE_CORS_VERIFY_METHOD",
        "SUGARKUBE_CORS_VERIFY_REQUEST_HEADERS",
        "SUGARKUBE_CORS_VERIFY_BODY",
        "SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES",
        "SUGARKUBE_CORS_VERIFY_PRINT_ONLY",
    ]:
        monkeypatch.delenv(key, raising=False)
    for key, value in _cors_env(env).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(app_cors_verify, "discover_host", lambda kube_context: (host, errors or []))
    calls: list[list[str]] = []
    pending = list(
        responses
        or [
            (0, "204", _cors_headers(), b"", ""),
            (0, "400", _cors_headers(), b'{"error":{"message":"invalid request"}}', ""),
        ]
    )

    def fake_run_curl(args: list[str]) -> tuple[int, str, dict[str, list[str]], bytes, str]:
        calls.append(args)
        return pending.pop(0)

    monkeypatch.setattr(app_cors_verify, "run_curl", fake_run_curl)

    rc = app_cors_verify.main(argv or [])
    captured = capsys.readouterr()
    return rc, captured.out, captured.err, calls


def test_app_cors_verify_main_success_exercises_preflight_and_actual(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, out, err, calls = _run_app_cors_main(monkeypatch, capsys)

    assert rc == 0, err + out
    assert "Verifying CORS for tokenplace env=staging" in out
    assert "CORS verification passed" in out
    assert len(calls) == 2
    assert calls[0][:2] == ["-X", "OPTIONS"]
    assert calls[1][:2] == ["-X", "POST"]
    assert "--data-raw" in calls[1]


def test_app_cors_verify_main_rejects_wildcard_methods(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        responses=[
            (
                0,
                "204",
                _cors_headers({"access-control-allow-methods": ["*"]}),
                b"",
                "",
            ),
        ],
    )

    assert rc == 1
    assert "Access-Control-Allow-Methods must contain POST" in err


def test_app_cors_verify_main_requires_content_type_with_configured_headers(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _out, err, calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        env={"SUGARKUBE_CORS_VERIFY_REQUEST_HEADERS": "x-custom-token"},
        responses=[
            (
                0,
                "204",
                _cors_headers({"access-control-allow-headers": ["x-custom-token"]}),
                b"",
                "",
            ),
        ],
    )

    assert rc == 1
    assert "Access-Control-Allow-Headers must contain content-type" in err
    assert "Access-Control-Request-Headers: x-custom-token,content-type" in calls[0]


def test_app_cors_verify_main_rejects_authorization_wildcard(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        env={"SUGARKUBE_CORS_VERIFY_REQUEST_HEADERS": "authorization"},
        responses=[
            (
                0,
                "204",
                _cors_headers({"access-control-allow-headers": ["*"]}),
                b"",
                "",
            ),
        ],
    )

    assert rc == 1
    assert "Access-Control-Allow-Headers must contain authorization" in err
    assert "app=tokenplace env=staging host=https://example.test" in err


def test_app_cors_verify_main_accepts_non_authorization_wildcard(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        env={"SUGARKUBE_CORS_VERIFY_REQUEST_HEADERS": "x-custom-token"},
        responses=[
            (
                0,
                "204",
                _cors_headers({"access-control-allow-headers": ["*"]}),
                b"",
                "",
            ),
            (0, "400", _cors_headers(), b'{"error":{"message":"invalid request"}}', ""),
        ],
    )

    assert rc == 0, err + out


def test_app_cors_verify_main_reports_bad_actual_status(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        responses=[
            (0, "204", _cors_headers(), b"", ""),
            (0, "503", _cors_headers(), b'{"error":{"message":"unavailable"}}', ""),
        ],
    )

    assert rc == 1
    assert "status=503" in err
    assert "actual status must be one of [400, 429]" in err


def test_app_cors_verify_main_print_only_uses_placeholder_when_host_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, out, err, calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        host="",
        errors=["helm get values failed"],
        argv=["--print-only"],
    )

    assert rc == 0
    assert calls == []
    assert "helm get values failed" in err
    assert "https://<host>/api/v1/chat/completions" in out
    assert "curl -i -sS" in out


def test_app_cors_verify_main_reports_preflight_status_and_header_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        responses=[(0, "503", _cors_headers(), b"", "")],
    )

    assert rc == 1
    assert "status=503" in err
    assert "preflight HTTP status must be successful" in err

    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        responses=[
            (0, "204", {"access-control-allow-origin": ["https://cors-smoke.invalid"]}, b"", "")
        ],
    )

    assert rc == 1
    assert "Access-Control-Allow-Origin echoed the test Origin" in err


def test_app_cors_verify_main_reports_missing_host_and_preflight_curl_error(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _out, err, calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        host="",
        errors=["ingress lookup failed"],
    )

    assert rc == 1
    assert calls == []
    assert "ingress lookup failed" in err
    assert "status=000" in err
    assert "could not derive public host" in err

    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        responses=[(28, "000", {}, b"", "curl: timed out")],
    )

    assert rc == 1
    assert "status=000" in err
    assert "curl: timed out" in err


def test_app_cors_verify_main_reports_actual_cors_and_body_failures(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        responses=[
            (0, "204", _cors_headers(), b"", ""),
            (
                0,
                "400",
                _cors_headers({"access-control-allow-origin": ["https://evil.test"]}),
                b'{"error":{}}',
                "",
            ),
        ],
    )

    assert rc == 1
    assert "Access-Control-Allow-Origin must be literal *" in err

    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        responses=[
            (0, "204", _cors_headers(), b"", ""),
            (0, "400", _cors_headers(), b"not json", ""),
        ],
    )

    assert rc == 1
    assert "token.place API error response must be JSON" in err

    rc, _out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        responses=[
            (0, "204", _cors_headers(), b"", ""),
            (0, "400", _cors_headers(), b'{"message":"missing top-level error"}', ""),
        ],
    )

    assert rc == 1
    assert "top-level error object" in err


def test_app_cors_verify_main_allows_non_tokenplace_non_json_actual_body(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    rc, out, err, _calls = _run_app_cors_main(
        monkeypatch,
        capsys,
        env={"SUGARKUBE_APP": "otherapp"},
        responses=[
            (0, "204", _cors_headers(), b"", ""),
            (0, "400", _cors_headers(), b"plain text error", ""),
        ],
    )

    assert rc == 0, err + out


def test_app_cors_verify_main_rejects_bad_expected_status_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as excinfo:
        _run_app_cors_main(
            monkeypatch,
            capsys,
            env={"SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES": "400,nope"},
        )

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert (
        "SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES must be comma-separated integers" in captured.err
    )

    with pytest.raises(SystemExit) as excinfo:
        _run_app_cors_main(
            monkeypatch,
            capsys,
            env={"SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES": " , "},
        )

    assert excinfo.value.code == 2
    captured = capsys.readouterr()
    assert (
        "SUGARKUBE_CORS_VERIFY_EXPECTED_STATUSES must include at least one integer" in captured.err
    )


def test_app_cors_verify_header_parsing_helpers() -> None:
    from scripts import app_cors_verify

    headers = app_cors_verify.headers_from_bytes(
        b"HTTP/1.1 100 Continue\r\nIgnored: yes\r\n\r\n"
        b"HTTP/2 204\r\nAccess-Control-Allow-Origin: *\r\n"
        b"Access-Control-Allow-Headers: content-type, x-custom\r\n"
        b"Access-Control-Allow-Credentials: true\r\n\r\n"
    )

    assert headers["access-control-allow-origin"] == ["*"]
    assert app_cors_verify.single_header(headers, "Access-Control-Allow-Origin") == ("*", "")
    assert app_cors_verify.contains_header_value(
        headers, "Access-Control-Allow-Headers", "X-Custom"
    )
    assert app_cors_verify.credentials_enabled(headers)
    assert app_cors_verify.assert_wildcard(headers, "https://cors-smoke.invalid") == (
        "Access-Control-Allow-Credentials must be absent or not true"
    )
    assert app_cors_verify.curl_quote("two words") == "'two words'"
    assert app_cors_verify.csv(" a, ,b ") == ["a", "b"]


def test_app_cors_verify_run_curl_collects_status_headers_body_and_stderr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import app_cors_verify

    monkeypatch.setenv("SUGARKUBE_APP_VERIFY_CURL_CONNECT_TIMEOUT", "3")
    monkeypatch.setenv("SUGARKUBE_APP_VERIFY_CURL_MAX_TIME", "7")
    seen: dict[str, object] = {}

    class Completed:
        returncode = 18
        stdout = "400"
        stderr = "curl: transfer closed"

    def fake_run(
        cmd: list[str],
        *,
        capture_output: bool,
        text: bool,
        check: bool,
    ) -> Completed:
        seen["cmd"] = cmd
        seen["capture_output"] = capture_output
        seen["text"] = text
        seen["check"] = check
        header_path = Path(cmd[cmd.index("-D") + 1])
        body_path = Path(cmd[cmd.index("-o") + 1])
        header_path.write_bytes(
            b"HTTP/1.1 100 Continue\r\nIgnored: yes\r\n\r\n"
            b"HTTP/2 400\r\nAccess-Control-Allow-Origin: *\r\n"
            b"Access-Control-Allow-Headers: content-type\r\n\r\n"
        )
        body_path.write_bytes(b'{"error":{}}')
        return Completed()

    monkeypatch.setattr(app_cors_verify.subprocess, "run", fake_run)

    rc, status, headers, body, stderr = app_cors_verify.run_curl(
        ["-X", "POST", "https://example.test"]
    )

    assert rc == 18
    assert status == "400"
    assert headers["access-control-allow-origin"] == ["*"]
    assert headers["access-control-allow-headers"] == ["content-type"]
    assert body == b'{"error":{}}'
    assert stderr == "curl: transfer closed"
    cmd = seen["cmd"]
    assert isinstance(cmd, list)
    assert cmd[:6] == ["curl", "-sS", "--connect-timeout", "3", "--max-time", "7"]
    assert cmd[-3:] == ["-X", "POST", "https://example.test"]
    assert seen == {**seen, "capture_output": True, "text": True, "check": False}
    assert not Path(cmd[cmd.index("-D") + 1]).exists()
    assert not Path(cmd[cmd.index("-o") + 1]).exists()


def test_app_cors_verify_run_curl_defaults_blank_status_and_missing_files(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from scripts import app_cors_verify

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(
        cmd: list[str],
        *,
        capture_output: bool,
        text: bool,
        check: bool,
    ) -> Completed:
        Path(cmd[cmd.index("-D") + 1]).unlink()
        Path(cmd[cmd.index("-o") + 1]).unlink()
        return Completed()

    monkeypatch.setattr(app_cors_verify.subprocess, "run", fake_run)

    rc, status, headers, body, stderr = app_cors_verify.run_curl(["https://example.test"])

    assert rc == 0
    assert status == "000"
    assert headers == {}
    assert body == b""
    assert stderr == ""


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("recipe", ["helm-oci-install", "helm-oci-upgrade"])
def test_direct_helm_oci_helpers_require_requested_env_before_helm(
    recipe: str, generic_app_stub_env: dict[str, str]
) -> None:
    env = generic_app_stub_env.copy()
    env.pop("SUGARKUBE_ENV", None)
    result = _run_just(
        [
            recipe,
            "release=tokenplace",
            "namespace=tokenplace",
            "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
            "version_file=docs/apps/tokenplace.version",
        ],
        env,
    )

    assert result.returncode != 0
    assert "env is required for helm-oci-install/helm-oci-upgrade" in result.stderr
    helm_log_path = Path(env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_direct_helm_oci_helper_mismatch_fails_before_any_helm(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "staging"
    result = _run_just(
        [
            "helm-oci-install",
            "release=tokenplace",
            "namespace=tokenplace",
            "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
            "version_file=docs/apps/tokenplace.version",
            "env=prod",
        ],
        env,
    )

    assert result.returncode != 0
    assert "requested env=prod" in result.stderr
    helm_log_path = Path(env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_direct_helm_oci_helper_accepts_inline_semver_with_prerelease_and_build(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        [
            "helm-oci-install",
            "release=tokenplace",
            "namespace=tokenplace",
            "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
            "version=1.2.3-rc.1+build.5",
            "tag=main-deadbee",
            "env=staging",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert (
        "show chart oci://ghcr.io/futuroptimist/charts/tokenplace " "--version 1.2.3-rc.1+build.5"
    ) in helm_log
    assert "upgrade tokenplace oci://ghcr.io/futuroptimist/charts/tokenplace" in helm_log


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("recipe", ["helm-oci-install", "helm-oci-upgrade"])
@pytest.mark.parametrize("image_arg", ["tag=v3.0.1", "default_tag=v3.0.1"])
def test_direct_helm_oci_helpers_reject_semantic_image_tag_before_helm(
    recipe: str, image_arg: str, generic_app_stub_env: dict[str, str]
) -> None:
    result = _run_just(
        [
            recipe,
            "release=tokenplace",
            "namespace=tokenplace",
            "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
            "version=1.2.3",
            image_arg,
            "env=staging",
        ],
        generic_app_stub_env,
    )

    assert result.returncode != 0
    assert "branch-SHA" in result.stderr
    helm_log_path = Path(generic_app_stub_env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("filename", "contents", "message"),
    [
        ("missing.version", None, "does not exist"),
        ("empty.version", "# only comments\n", "is empty"),
        ("bad.version", "not-a-version\n", "malformed version"),
    ],
)
def test_direct_helm_oci_helper_rejects_selected_pin_file_before_helm(
    tmp_path: Path,
    filename: str,
    contents: str | None,
    message: str,
    generic_app_stub_env: dict[str, str],
) -> None:
    pin = tmp_path / filename
    if contents is not None:
        pin.write_text(contents, encoding="utf-8")

    result = _run_just(
        [
            "helm-oci-install",
            "release=tokenplace",
            "namespace=tokenplace",
            "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
            f"version_file={pin}",
            "env=staging",
        ],
        generic_app_stub_env,
    )

    assert result.returncode != 0
    assert message in result.stderr
    helm_log_path = Path(generic_app_stub_env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_oci_deploy_wrapper_propagates_env_specific_chart_pin(
    tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    config_dir = tmp_path / "app-config"
    config_dir.mkdir()
    shared = tmp_path / "shared.version"
    staging = tmp_path / "staging.version"
    shared.write_text("1.0.0\n", encoding="utf-8")
    staging.write_text("3.1.0-rc.1+build.5\n", encoding="utf-8")
    (config_dir / "dspace.env").write_text(
        "\n".join(
            [
                "SUGARKUBE_APP=dspace",
                "SUGARKUBE_RELEASE=dspace",
                "SUGARKUBE_NAMESPACE=dspace",
                "SUGARKUBE_CHART=oci://ghcr.io/democratizedspace/charts/dspace",
                "SUGARKUBE_VERSION=",
                f"SUGARKUBE_VERSION_FILE={shared}",
                f"SUGARKUBE_VERSION_FILE_STAGING={staging}",
                "SUGARKUBE_VALUES_DEV=docs/examples/dspace.values.dev.yaml",
                "SUGARKUBE_VALUES_STAGING="
                "docs/examples/dspace.values.dev.yaml,docs/examples/dspace.values.staging.yaml",
                "SUGARKUBE_VALUES_PROD="
                "docs/examples/dspace.values.dev.yaml,docs/examples/dspace.values.prod.yaml",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_APP_CONFIG_DIR"] = str(config_dir)

    result = _run_just(["dspace-oci-deploy", "env=staging", "tag=main-deadbee"], env)

    assert result.returncode != 0
    assert "manifest=<approved-candidate.json> is required" in result.stderr
    assert not Path(env["HELM_LOG"]).exists()


def test_direct_helm_oci_helper_matching_env_succeeds(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        [
            "helm-oci-install",
            "release=tokenplace",
            "namespace=tokenplace",
            "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
            "version_file=docs/apps/tokenplace.version",
            "tag=main-deadbee",
            "env=staging",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "show chart oci://ghcr.io/futuroptimist/charts/tokenplace --version 0.1.7" in helm_log
    assert "upgrade tokenplace oci://ghcr.io/futuroptimist/charts/tokenplace" in helm_log
    assert "--description" not in helm_log


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("recipe", ["helm-oci-install", "helm-oci-upgrade"])
def test_public_helm_helper_rejects_mutation_marker_without_altering_file(
    recipe: str, tmp_path: Path, generic_app_stub_env: dict[str, str]
) -> None:
    marker = tmp_path / "preexisting-marker"
    marker.write_text("do not alter\n", encoding="utf-8")

    public_args = [
        "release=tokenplace",
        "namespace=tokenplace",
        "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
        "values=docs/examples/tokenplace.values.staging.yaml",
        "host=staging.token.place",
        "version=0.1.4",
        "version_file=",
        "tag=main-deadbee",
        "default_tag=main-deadbee",
        "env=staging",
        "description=public helper boundary test",
        "app=tokenplace",
    ]
    result = _run_just(
        [recipe, *public_args, f"mutation_marker={marker}"], generic_app_stub_env
    )

    assert result.returncode != 0
    assert "justfile does not contain recipe" in result.stderr.casefold()
    assert marker.read_text(encoding="utf-8") == "do not alter\n"
    helm_log = Path(generic_app_stub_env["HELM_LOG"])
    assert not helm_log.exists() or helm_log.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_direct_helm_oci_helper_uses_digest_coordinate_without_version(
    generic_app_stub_env: dict[str, str],
) -> None:
    coordinate = "oci://ghcr.io/futuroptimist/charts/tokenplace@sha256:" + "a" * 64
    result = _run_just(
        [
            "helm-oci-install",
            "release=tokenplace",
            "namespace=tokenplace",
            f"chart={coordinate}",
            "version=0.1.4",
            "tag=main-deadbee",
            "env=staging",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    lines = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8").splitlines()
    assert f"show chart {coordinate}" in lines
    mutation = next(line for line in lines if line.startswith("upgrade "))
    assert coordinate in mutation
    assert "--version" not in mutation


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("recipe", ["tokenplace-deploy", "tokenplace-upgrade"])
def test_tokenplace_compat_wrappers_propagate_explicit_matching_env(
    recipe: str, generic_app_stub_env: dict[str, str]
) -> None:
    result = _run_just(
        [
            recipe,
            "tokenplace",
            "tokenplace",
            "oci://ghcr.io/futuroptimist/charts/tokenplace",
            "docs/examples/tokenplace.values.dev.yaml",
            "docs/apps/tokenplace.version",
            "",
            "main-deadbee",
            "",
            "env=staging",
            "host=example.test",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "upgrade tokenplace oci://ghcr.io/futuroptimist/charts/tokenplace" in helm_log


@pytest.mark.usefixtures("ensure_just_available")
def test_tokenplace_compat_wrapper_custom_release_rejects_unconfigured_metrics(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        [
            "tokenplace-deploy",
            "tokenplace-staging",
            "tokenplace",
            "oci://ghcr.io/futuroptimist/charts/tokenplace",
            "docs/examples/tokenplace.values.dev.yaml",
            "docs/apps/tokenplace.version",
            "",
            "main-deadbee",
            "",
            "env=staging",
            "host=example.test",
        ],
        generic_app_stub_env,
    )

    # The real chart uses the custom release in its selectors; the checked-in
    # metrics inventory is configured for tokenplace, so mutation must stop.
    assert result.returncode != 0
    assert "exactly one configured ServiceMonitor" in result.stderr
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "template tokenplace-staging " in helm_log
    assert "upgrade tokenplace-staging " not in helm_log


@pytest.mark.usefixtures("ensure_just_available")
def test_tokenplace_rollback_without_requested_env_fails_before_helm(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env.pop("SUGARKUBE_ENV", None)
    result = _run_just(
        ["tokenplace-rollback", "tokenplace", "tokenplace", "12"],
        env,
    )

    assert result.returncode != 0
    assert "tokenplace-rollback requires a requested environment" in result.stderr
    helm_log_path = Path(env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_tokenplace_rollback_mismatch_fails_before_helm(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "staging"
    result = _run_just(
        [
            "tokenplace-rollback",
            "tokenplace",
            "tokenplace",
            "12",
            "env=prod",
        ],
        env,
    )

    assert result.returncode != 0
    assert "requested env=prod" in result.stderr
    helm_log_path = Path(env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_tokenplace_rollback_matching_env_succeeds(
    generic_app_stub_env: dict[str, str],
) -> None:
    result = _run_just(
        [
            "tokenplace-rollback",
            "tokenplace",
            "tokenplace",
            "12",
            "env=staging",
        ],
        generic_app_stub_env,
    )

    assert result.returncode == 0, result.stderr + result.stdout
    helm_log = Path(generic_app_stub_env["HELM_LOG"]).read_text(encoding="utf-8")
    assert "-n tokenplace rollback tokenplace 12" in helm_log


@pytest.mark.usefixtures("ensure_just_available")
def test_tokenplace_rollback_sugarkube_env_invocation_remains_guarded(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_ENV"] = "prod"
    env["SUGARKUBE_STUB_NODE_ENV"] = "staging"
    result = _run_just(
        ["tokenplace-rollback", "tokenplace", "tokenplace", "12"],
        env,
    )

    assert result.returncode != 0
    assert "requested env=prod" in result.stderr
    helm_log_path = Path(env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_app_deploy_guard_mismatch_fails_before_helm(generic_app_stub_env: dict[str, str]) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "staging"
    result = _run_just(["app-deploy", "app=jobbot3000", "env=prod", "tag=main-deadbee"], env)
    assert result.returncode != 0
    assert "requested env=prod" in result.stderr
    helm_log_path = Path(env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_app_redeploy_guard_staging_requested_prod_detected_fails_before_helm(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "prod"
    result = _run_just(["app-redeploy", "app=jobbot3000", "env=staging", "tag=main-deadbee"], env)
    assert result.returncode != 0
    assert "requested env=staging" in result.stderr
    helm_log_path = Path(env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
def test_app_chart_bump_remains_cluster_independent(generic_app_stub_env: dict[str, str]) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "prod"
    result = _run_just(["app-chart-bump", "app=tokenplace", "version=0.1.4"], env)
    assert result.returncode == 0, result.stderr + result.stdout
    kubectl_log = Path(env["HOME"]).parent / "kubectl.log"
    assert not kubectl_log.exists() or "get nodes" not in kubectl_log.read_text(encoding="utf-8")


@pytest.mark.usefixtures("ensure_just_available")
def test_dspace_promote_prod_guard_mismatch_fails_before_helm(
    generic_app_stub_env: dict[str, str],
) -> None:
    env = generic_app_stub_env.copy()
    env["SUGARKUBE_STUB_NODE_ENV"] = "staging"
    result = _run_just(["dspace-oci-promote-prod", "tag=main-deadbee"], env)

    assert result.returncode != 0
    assert "manifest=<approved-candidate.json> is required" in result.stderr
    helm_log_path = Path(env["HELM_LOG"])
    assert not helm_log_path.exists() or helm_log_path.read_text(encoding="utf-8") == ""


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize(
    ("recipe", "mode"),
    [
        ("observability-app-metrics-secret-install", "secret-install"),
        ("observability-app-metrics-secret-check", "secret-check"),
        ("observability-app-metrics-verify", "verify"),
    ],
)
def test_observability_app_metrics_named_just_arguments_are_normalized_before_delegation(
    tmp_path: Path, recipe: str, mode: str
) -> None:
    log = tmp_path / "delegation.json"
    harness = tmp_path / "app_metrics_harness.py"
    harness.write_text(
        """import json
import os
import sys
from scripts import observability_app_metrics as subject

calls = []
subject.assert_context = lambda: calls.append(["context"])
subject.install_secret = lambda cfg: calls.append(["secret-install", cfg["namespace"]])
subject.check_secret = lambda cfg: calls.append(["secret-check", cfg["namespace"]])
subject.verify = lambda app, env: calls.append(["verify", app, env])
rc = subject.main(sys.argv[2:])
with open(os.environ["APP_METRICS_DELEGATION_LOG"], "w", encoding="utf-8") as stream:
    json.dump({"argv": sys.argv[2:], "calls": calls}, stream)
raise SystemExit(rc)
""",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "python3",
        f"#!/bin/sh\nexec {sys.executable!r} {str(harness)!r} \"$@\"\n",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["PYTHONPATH"] = str(REPO_ROOT)
    env["APP_METRICS_DELEGATION_LOG"] = str(log)

    result = _run_just([recipe, "app=tokenplace", "env=staging"], env)

    assert result.returncode == 0, result.stderr + result.stdout
    delegated = json.loads(log.read_text(encoding="utf-8"))
    assert delegated["argv"] == [mode, "--app", "app=tokenplace", "--env", "env=staging"]
    expected_operation = (
        ["verify", "tokenplace", "staging"]
        if mode == "verify"
        else [mode, "tokenplace"]
    )
    assert delegated["calls"] == [["context"], expected_operation]


# Focused declarative app-metrics verifier coverage; kept here with the just recipe
# tests so Phase 1 remains scoped to the generic app operator surface.
from scripts import observability_app_metrics as app_metrics

APP_METRICS_CONFIG = REPO_ROOT / "platform/observability/app-metrics.json"
APP_METRICS_SCRIPT = REPO_ROOT / "scripts/observability_app_metrics.py"
TOKENPLACE_PHASE1_METRIC_FAMILIES = {
    "tokenplace_compute_nodes_registered",
    "tokenplace_compute_nodes_healthy",
    "tokenplace_compute_node_lease_age_seconds",
    "tokenplace_compute_node_evictions_total",
    "tokenplace_relay_queue_depth",
    "tokenplace_relay_oldest_queued_request_age_seconds",
    "tokenplace_relay_in_flight_requests",
    "tokenplace_relay_oldest_in_flight_age_seconds",
    "tokenplace_relay_request_outcomes_total",
    "tokenplace_http_requests_total",
    "tokenplace_http_request_duration_seconds_bucket",
    "tokenplace_instrumentation_up",
    "tokenplace_build_info",
}


def test_observability_app_metrics_inventory_tokenplace_contract_is_strict_and_complete():
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    app_metrics.validate_inventory(doc)
    cfg = doc["applications"]["tokenplace"]["environments"]["staging"]
    assert cfg["namespace"] == "tokenplace"
    assert cfg["serviceMonitorName"] == "tokenplace"
    assert cfg["expectedTargetCount"] == 1
    assert cfg["secret"] == {"name": "tokenplace-staging-metrics-token", "key": "token"}
    assert cfg["serviceMonitor"]["path"] == "/metrics"
    assert cfg["serviceMonitor"]["authorization"]["credentials"] == cfg["secret"]
    assert len(cfg["serviceMonitor"]["relabelings"]) == 4
    assert cfg["targetLabels"]["namespace"] == "tokenplace"
    assert cfg["publicMetrics"]["expectedUnauthenticatedStatus"] == 401
    assert "tokenplace_build_info" in cfg["requiredMetricFamilies"]
    allowed = cfg["allowedApplicationLabels"]
    assert "status" not in allowed
    assert allowed["status_class"] == ["1xx", "2xx", "3xx", "4xx", "5xx", "unknown"]
    assert allowed["provider_mode"] == ["relay", "direct", "unknown"]
    assert "version" not in allowed
    assert "revision" not in allowed
    assert cfg["derivedApplicationLabels"] == {
        "version": {
            "workload": {"kind": "Deployment", "name": "tokenplace"},
            "container": "relay",
            "env": "TOKENPLACE_IMAGE_TAG",
            "normalizer": "public_token",
        },
        "revision": {
            "workload": {"kind": "Deployment", "name": "tokenplace"},
            "container": "relay",
            "env": "TOKENPLACE_IMAGE_TAG",
            "normalizer": "public_token",
        },
    }
    assert "token" in cfg["forbiddenApplicationLabels"]


def test_observability_app_metrics_inventory_tokenplace_contracts_are_environment_specific():
    environments = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))[
        "applications"
    ]["tokenplace"]["environments"]

    for environment in ("staging", "prod"):
        assert set(environments[environment]["requiredMetricFamilies"]) == (
            TOKENPLACE_PHASE1_METRIC_FAMILIES
        )


def test_observability_app_metrics_inventory_accepts_both_canonical_relabeling_forms():
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))

    app_metrics.validate_inventory(doc)

    tokenplace = doc["applications"]["tokenplace"]["environments"]["staging"]
    dspace = doc["applications"]["dspace"]["environments"]["prod"]
    assert [rule["targetLabel"] for rule in tokenplace["serviceMonitor"]["relabelings"]] == [
        "app", "environment", "release", "cluster"
    ]
    assert [rule["targetLabel"] for rule in dspace["serviceMonitor"]["relabelings"]] == [
        "app", "environment", "namespace", "release", "cluster"
    ]


def test_observability_app_metrics_inventory_dspace_staging_and_prod_are_canonical():
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    app_metrics.validate_inventory(doc)
    environments = doc["applications"]["dspace"]["environments"]

    assert list(environments) == ["staging", "prod"]
    staging = environments["staging"]
    prod = environments["prod"]
    assert staging["namespace"] == staging["serviceMonitorName"] == "dspace"
    assert staging["expectedTargetCount"] == 2
    assert staging["secret"] == {"name": "dspace-staging-metrics-token", "key": "token"}
    assert staging["serviceMonitor"]["authorization"] == {
        "type": "Bearer",
        "credentials": staging["secret"],
    }
    assert staging["serviceMonitor"]["path"] == "/metrics"
    assert staging["serviceMonitor"]["interval"] == "30s"
    assert staging["serviceMonitor"]["scrapeTimeout"] == "10s"
    assert staging["retries"] == {"attempts": 6, "delaySeconds": 10}
    assert staging["publicMetrics"] == {
        "url": "https://staging.democratized.space/metrics",
        "expectedUnauthenticatedStatus": 401,
    }
    assert staging["requiredMetricFamilies"] == app_metrics.DSPACE_REQUIRED_METRIC_FAMILIES
    assert prod["requiredMetricFamilies"] == app_metrics.DSPACE_REQUIRED_METRIC_FAMILIES
    for env, cluster in (("staging", "sugarkube-int"), ("prod", "sugarkube-prod")):
        cfg = environments[env]
        assert cfg["targetLabels"] == {
            "app": "dspace",
            "environment": env,
            "release": "dspace",
            "cluster": cluster,
            "namespace": "dspace",
        }
        assert [rule["targetLabel"] for rule in cfg["serviceMonitor"]["relabelings"]] == [
            "app", "environment", "namespace", "release", "cluster"
        ]
        assert cfg["allowedApplicationLabels"] == {
            "app": ["dspace"],
            "environment": [env],
            "release": ["dspace"],
            "cluster": [cluster],
            **app_metrics.DSPACE_SOURCE_LABELS,
        }


@pytest.mark.parametrize("env", ["staging", "prod"])
@pytest.mark.parametrize(
    ("section", "field", "bad"),
    [
        ("secret", "name", "dspace-other-metrics-token"),
        ("targetLabels", "cluster", "sugarkube-wrong"),
        ("targetLabels", "environment", "wrong"),
        ("publicMetrics", "url", "https://wrong.example/metrics"),
    ],
)
def test_observability_app_metrics_rejects_dspace_environment_cross_contamination(
    env, section, field, bad
):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"]["dspace"]["environments"][env][section][field] = bad
    with pytest.raises(app_metrics.Error):
        app_metrics.validate_inventory(doc)


@pytest.mark.parametrize(
    ("label", "bad"),
    [
        ("version", "3.1.2"),
        ("revision", "018687f588f727935b153857c7cc4bba52b97cae"),
        ("route", "*"),
        ("route", "/chat"),
        ("route", "other"),
        ("provider", "token-place"),
        ("outcome", "error"),
        ("dependency", "anything"),
    ],
)
@pytest.mark.parametrize("env", ["staging", "prod"])
def test_observability_app_metrics_rejects_source_incompatible_dspace_labels(env, label, bad):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"]["dspace"]["environments"][env]["allowedApplicationLabels"][
        label
    ].append(bad)
    with pytest.raises(app_metrics.Error, match="immutable source contract"):
        app_metrics.validate_inventory(doc)


@pytest.mark.parametrize(
    ("label", "bad"), [("provider", "[provider]"), ("outcome", "[outcome]")]
)
def test_observability_app_metrics_rejects_brackets_outside_routes(label, bad):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    allowed = doc["applications"]["dspace"]["environments"]["staging"][
        "allowedApplicationLabels"
    ]
    allowed[label].append(bad)

    with pytest.raises(app_metrics.Error, match="unsafe characters"):
        app_metrics.validate_inventory(doc)


@pytest.mark.parametrize(
    "mutation",
    [
        lambda rules: rules.pop(),
        lambda rules: rules.__setitem__(slice(1, 3), reversed(rules[1:3])),
        lambda rules: rules.insert(2, dict(rules[2])),
        lambda rules: rules[2].update(targetLabel="other"),
        lambda rules: rules[2].update(replacement="other"),
        lambda rules: rules[2].update(action="keep"),
        lambda rules: rules[2].update(extra="value"),
        lambda rules: rules.append(
            {"action": "replace", "targetLabel": "extra", "replacement": "value"}
        ),
    ],
)
def test_observability_app_metrics_inventory_rejects_noncanonical_relabelings(mutation):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    rules = doc["applications"]["dspace"]["environments"]["prod"]["serviceMonitor"][
        "relabelings"
    ]
    mutation(rules)

    with pytest.raises(SystemExit, match="canonical ordered contract"):
        app_metrics.validate_inventory(doc)


def test_observability_app_metrics_inventory_rejects_unknown_keys_duplicates_and_bad_status():
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"]["tokenplace"]["environments"]["staging"]["extra"] = True
    with pytest.raises(SystemExit):
        app_metrics.validate_inventory(doc)
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    metrics = doc["applications"]["tokenplace"]["environments"]["staging"]["requiredMetricFamilies"]
    metrics.append(metrics[0])
    with pytest.raises(SystemExit):
        app_metrics.validate_inventory(doc)
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"]["tokenplace"]["environments"]["staging"]["publicMetrics"]["expectedUnauthenticatedStatus"] = 99
    with pytest.raises(SystemExit):
        app_metrics.validate_inventory(doc)


def test_observability_app_metrics_inventory_rejects_non_object_selector_match_labels():
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"]["tokenplace"]["environments"]["staging"]["serviceMonitor"]["selectorMatchLabels"] = []
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.validate_inventory(doc)
    assert "selectorMatchLabels must be a nonempty object" in str(excinfo.value)


def test_observability_app_metrics_standard_scrape_labels_are_not_forbidden_application_labels():
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    app_metrics.validate_metric_labels(
        cfg,
        {
            "__name__": "tokenplace_build_info",
            "instance": "10.42.0.10:8080",
            "pod": "tokenplace-abc123",
            "app": "tokenplace",
            "environment": "staging",
            "version": "main-deadbee",
            "revision": "main-deadbee",
        },
        {"version": "main-deadbee", "revision": "main-deadbee"},
    )
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.validate_metric_labels(cfg, {"customer_email": "fixture@example.invalid"})
    assert "unbounded application metric label" in str(excinfo.value)


def test_observability_app_metrics_verifier_has_no_tokenplace_specific_branch():
    text = APP_METRICS_SCRIPT.read_text(encoding="utf-8")
    assert 'if app == "tokenplace"' not in text
    assert 'elif app == "tokenplace"' not in text
    assert 'app not in {"dspace", "tokenplace"}' not in text


def test_observability_app_metrics_auth_shape_is_declarative():
    applications = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]
    tokenplace = applications["tokenplace"]["environments"]["staging"]
    dspace = applications["dspace"]["environments"]["staging"]

    assert tokenplace["serviceMonitor"]["credentialsLocation"] == "authorization.credentials"
    assert dspace["serviceMonitor"]["credentialsLocation"] == "bearerTokenSecret"
    assert app_metrics.service_monitor_authorization(
        {"authorization": {"type": "Bearer", "credentials": tokenplace["secret"]}},
        tokenplace,
    ) == ({"type": "Bearer", "credentials": tokenplace["secret"]}, tokenplace["secret"])
    assert app_metrics.service_monitor_authorization(
        {"bearerTokenSecret": dspace["secret"]}, dspace
    ) == ({"type": "Bearer"}, dspace["secret"])


def test_observability_app_metrics_authorization_rejects_unsupported_location():
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    cfg["serviceMonitor"]["credentialsLocation"] = "secretRef"

    with pytest.raises(SystemExit) as excinfo:
        app_metrics.service_monitor_authorization(
            {"bearerTokenSecret": cfg["secret"]}, cfg
        )
    assert "serviceMonitor.credentialsLocation is unsupported" in str(excinfo.value)


@pytest.mark.parametrize("credentials_location", [[], {}])
def test_observability_app_metrics_inventory_rejects_non_string_credentials_location(
    credentials_location,
):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"]["tokenplace"]["environments"]["staging"]["serviceMonitor"][
        "credentialsLocation"
    ] = credentials_location

    with pytest.raises(SystemExit) as excinfo:
        app_metrics.validate_inventory(doc)
    assert "serviceMonitor.credentialsLocation is unsupported" in str(excinfo.value)


def test_observability_app_metrics_inventory_allows_declarative_production_application():
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    synthetic = json.loads(json.dumps(doc["applications"]["tokenplace"]))
    del synthetic["environments"]["staging"]
    cfg = synthetic["environments"]["prod"]
    cfg["namespace"] = "synthetic"
    cfg["serviceMonitorName"] = "synthetic"
    cfg["secret"]["name"] = "synthetic-prod-metrics-token"
    cfg["serviceMonitor"]["authorization"]["credentials"] = cfg["secret"]
    cfg["serviceMonitor"]["selectorMatchLabels"] = {"app.kubernetes.io/name": "synthetic"}
    cfg["targetLabels"].update(app="synthetic", release="synthetic", namespace="synthetic")
    cfg["allowedApplicationLabels"].update(app=["synthetic"], release=["synthetic"])
    for relabeling in cfg["serviceMonitor"]["relabelings"]:
        if relabeling["targetLabel"] in {"app", "release"}:
            relabeling["replacement"] = "synthetic"
    cfg["derivedApplicationLabels"] = {}
    doc["applications"] = {"synthetic": synthetic}

    app_metrics.validate_inventory(doc)


def _tokenplace_chart_like_service_monitor(namespace_line: str = "") -> str:
    namespace = f"  namespace: {namespace_line}\n" if namespace_line else ""
    return f"""apiVersion: apps/v1
kind: Deployment
metadata:
  name: tokenplace
{namespace}spec:
  template:
    spec:
      containers:
        - name: relay
          image: ghcr.io/futuroptimist/tokenplace:main-deadbee
          env:
            - name: TOKENPLACE_RELEASE_VERSION
              value: "0.1.1"
            - name: TOKENPLACE_IMAGE_TAG
              value: main-deadbee
---
apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: tokenplace
{namespace}  labels:
    release: kube-prometheus-stack
spec:
  namespaceSelector:
    matchNames:
      - tokenplace
  selector:
    matchLabels:
      app.kubernetes.io/instance: tokenplace
      app.kubernetes.io/name: tokenplace
  endpoints:
    - path: /metrics
      interval: 30s
      scrapeTimeout: 10s
      authorization:
        type: Bearer
        credentials:
          name: tokenplace-staging-metrics-token
          key: token
      relabelings:
        - action: replace
          targetLabel: app
          replacement: tokenplace
        - action: replace
          targetLabel: environment
          replacement: staging
        - action: replace
          targetLabel: release
          replacement: tokenplace
        - action: replace
          targetLabel: cluster
          replacement: sugarkube-int
"""


def _dspace_303_chart_like_service_monitor(namespace_entry: str = "") -> str:
    return f"""apiVersion: monitoring.coreos.com/v1
kind: ServiceMonitor
metadata:
  name: dspace
{namespace_entry}  labels:
    release: kube-prometheus-stack
spec:
  namespaceSelector:
    matchNames:
      - dspace
  selector:
    matchLabels:
      app.kubernetes.io/instance: dspace
      app.kubernetes.io/name: dspace
  endpoints:
    - path: /metrics
      interval: 30s
      scrapeTimeout: 10s
      bearerTokenSecret:
        name: dspace-prod-metrics-token
        key: token
      relabelings:
        - action: replace
          targetLabel: app
          replacement: dspace
        - action: replace
          targetLabel: environment
          replacement: prod
        - action: replace
          targetLabel: namespace
          replacement: dspace
        - action: replace
          targetLabel: release
          replacement: dspace
        - action: replace
          targetLabel: cluster
          replacement: sugarkube-prod
"""


def test_observability_app_metrics_validate_render_accepts_dspace_303_omitted_namespace(
    tmp_path: Path,
):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(_dspace_303_chart_like_service_monitor(), encoding="utf-8")

    app_metrics.validate_render("dspace", "prod", str(rendered), "dspace")


@pytest.mark.parametrize(
    "namespace_entry",
    ["  namespace:\n", '  namespace: ""\n', "  namespace: wrong\n"],
)
def test_observability_app_metrics_validate_render_rejects_present_invalid_namespace(
    tmp_path: Path, namespace_entry: str
):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(
        _dspace_303_chart_like_service_monitor(namespace_entry), encoding="utf-8"
    )

    with pytest.raises(SystemExit, match="exactly one configured ServiceMonitor"):
        app_metrics.validate_render("dspace", "prod", str(rendered), "dspace")


def test_observability_app_metrics_validate_render_accepts_explicit_configured_namespace(
    tmp_path: Path,
):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(
        _dspace_303_chart_like_service_monitor("  namespace: dspace\n"), encoding="utf-8"
    )

    app_metrics.validate_render("dspace", "prod", str(rendered), "wrong")


def test_observability_app_metrics_validate_render_accepts_chart_like_service_monitor(tmp_path: Path):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(_tokenplace_chart_like_service_monitor(), encoding="utf-8")

    app_metrics.validate_render("tokenplace", "staging", str(rendered), "tokenplace")


def test_observability_app_metrics_validate_render_uses_configured_workload_name_not_release_name(tmp_path: Path):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(_tokenplace_chart_like_service_monitor(), encoding="utf-8")

    app_metrics.validate_render("tokenplace", "staging", str(rendered), "tokenplace", "different-release")


def test_observability_app_metrics_validate_render_unconfigured_consumes_stdin(monkeypatch):
    class Input:
        consumed = False

        def read(self):
            self.consumed = True
            return "not: yaml: but: consumed\n"

    fake = Input()
    monkeypatch.setattr(app_metrics.sys, "stdin", fake)

    app_metrics.validate_render("jobbot3000", "staging", "-", "jobbot3000")

    assert fake.consumed is True


def test_observability_app_metrics_validate_render_derives_build_labels_from_deployment(tmp_path: Path):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(_tokenplace_chart_like_service_monitor(), encoding="utf-8")

    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    docs = app_metrics.load_rendered_docs(str(rendered))

    assert app_metrics.derive_build_labels_from_docs(cfg, docs) == {
        "version": "main-deadbee",
        "revision": "main-deadbee",
    }


@pytest.mark.parametrize("env", ["staging", "prod"])
@pytest.mark.parametrize(
    ("image_tag", "public_tag"),
    [
        (
            "sha256:5d761cefc0495926b63da1e0a4119155a005e165e469da90e7f19be0f7fdff8e",
            "sha256-5d761cefc0495926b63da1e0a4119155a005e165e469da90e7f19be0f7fdff8e",
        ),
        ("1.0.0-" + "a" * 73 + ".b", "1.0.0-" + "a" * 73 + "."),
    ],
)
def test_observability_app_metrics_tokenplace_digest_matches_public_build_labels(
    env, image_tag, public_tag
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"][env]
    docs = [{
        "kind": "Deployment",
        "metadata": {"name": "tokenplace", "namespace": "tokenplace"},
        "spec": {"template": {"spec": {"containers": [{
            "name": "relay",
            "env": [{"name": "TOKENPLACE_IMAGE_TAG", "value": image_tag}],
        }]}}},
    }]

    derived = app_metrics.derive_build_labels_from_docs(cfg, docs)

    assert derived == {"version": public_tag, "revision": public_tag}
    app_metrics.validate_metric_labels(
        cfg,
        {
            "__name__": "tokenplace_build_info",
            "version": public_tag,
            "revision": public_tag,
        },
        derived,
    )


def test_observability_app_metrics_derived_value_normalizers_fail_closed():
    assert app_metrics.normalize_derived_value("main-deadbee", "identity") == "main-deadbee"
    assert app_metrics.normalize_derived_value("a" * 81, "public_token") == "a" * 80
    boundary_separators = ((":", "-"), (".", "."), ("_", "_"), ("-", "-"))
    for separator, normalized_separator in boundary_separators:
        assert app_metrics.normalize_derived_value(
            "a" * 79 + separator + "b", "public_token"
        ) == "a" * 79 + normalized_separator

    with pytest.raises(app_metrics.Error, match="unsupported"):
        app_metrics.normalize_derived_value("main-deadbee", "regex")
    for unsafe in ("sha256:abc def", "sha256:@abc", "\tsha256:abc", ":"):
        with pytest.raises(app_metrics.Error, match="malformed"):
            app_metrics.normalize_derived_value(unsafe, "public_token")


@pytest.mark.parametrize(
    ("mutator", "message"),
    [
        (lambda y: y.replace("name: relay\n          image:", "name: other\n          image:"), "container source"),
        (lambda y: y.replace("            - name: TOKENPLACE_IMAGE_TAG\n              value: main-deadbee\n", ""), "environment source"),
        (lambda y: y.replace("            - name: TOKENPLACE_IMAGE_TAG\n              value: main-deadbee\n", "            - name: TOKENPLACE_IMAGE_TAG\n              value: main-deadbee\n            - name: TOKENPLACE_IMAGE_TAG\n              value: other\n"), "environment source"),
        (lambda y: y.replace("value: main-deadbee", "valueFrom:\n                fieldRef:\n                  fieldPath: metadata.name"), "literal value"),
        (lambda y: y.replace("value: main-deadbee", "value: ''"), "malformed"),
    ],
)
def test_observability_app_metrics_validate_render_rejects_bad_derived_sources(tmp_path: Path, mutator, message: str):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(mutator(_tokenplace_chart_like_service_monitor()), encoding="utf-8")

    with pytest.raises(SystemExit) as excinfo:
        app_metrics.validate_render("tokenplace", "staging", str(rendered), "tokenplace")

    assert message in str(excinfo.value)


def test_observability_app_metrics_rejects_stale_or_mismatched_derived_labels():
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    app_metrics.validate_metric_labels(
        cfg,
        {"version": "main-deadbee", "revision": "main-deadbee", "app": "tokenplace"},
        {"version": "main-deadbee", "revision": "main-deadbee"},
    )
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.validate_metric_labels(
            cfg,
            {"version": "main-deadbee", "revision": "main-stale", "app": "tokenplace"},
            {"version": "main-deadbee", "revision": "main-deadbee"},
        )
    assert "derived application metric label mismatch" in str(excinfo.value)


def test_observability_app_metrics_second_application_uses_declarative_sources_without_code_changes(tmp_path: Path):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    cfg = json.loads(json.dumps(cfg))
    cfg["namespace"] = "synthetic"
    cfg["derivedApplicationLabels"] = {
        "build": {
            "workload": {"kind": "Deployment", "name": "otherapp"},
            "container": "api",
            "env": "OTHER_BUILD",
            "normalizer": "identity",
        }
    }
    docs = [{
        "kind": "Deployment",
        "metadata": {"name": "otherapp", "namespace": "synthetic"},
        "spec": {"template": {"spec": {"containers": [{"name": "api", "env": [{"name": "OTHER_BUILD", "value": "sha-123"}]}]}}},
    }]

    assert app_metrics.derive_build_labels_from_docs(cfg, docs) == {"build": "sha-123"}


@pytest.mark.parametrize(
    ("mutator", "message"),
    [
        (lambda y: y.replace("matchNames:\n      - tokenplace", "matchNames:\n      - wrong"), "namespace selector"),
        (lambda y: y.replace("        - action: replace\n          targetLabel: cluster\n          replacement: sugarkube-int\n", ""), "endpoint/auth/relabeling"),
        (lambda y: y + "        - action: replace\n          targetLabel: extra\n          replacement: value\n", "endpoint/auth/relabeling"),
        (lambda y: y.replace("targetLabel: app", "targetLabel: namespace", 1), "endpoint/auth/relabeling"),
        (lambda y: y.replace("type: Bearer", "type: Basic"), "endpoint/auth"),
        (lambda y: y + "---\napiVersion: v1\nkind: Secret\nmetadata:\n  name: leaked\n", "Secret"),
    ],
)
def test_observability_app_metrics_validate_render_rejects_contract_mismatches(
    tmp_path: Path, mutator, message: str
):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(mutator(_tokenplace_chart_like_service_monitor()), encoding="utf-8")

    with pytest.raises(SystemExit) as excinfo:
        app_metrics.validate_render("tokenplace", "staging", str(rendered), "tokenplace")

    assert message in str(excinfo.value)


def test_observability_app_metrics_validate_render_rejects_wrong_release_namespace(tmp_path: Path):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(_tokenplace_chart_like_service_monitor(), encoding="utf-8")

    with pytest.raises(SystemExit) as excinfo:
        app_metrics.validate_render("tokenplace", "staging", str(rendered), "wrong")

    assert "exactly one configured ServiceMonitor" in str(excinfo.value)


def test_helm_oci_deploy_invokes_render_gate_before_mutation_marker_and_upgrade():
    justfile = (REPO_ROOT / "justfile").read_text(encoding="utf-8")
    helper = justfile.split("_helm-oci-deploy ", 1)[1].split("\nhelm-oci-install ", 1)[0]
    validate_index = helper.index("observability_app_metrics.py\" validate-render")
    marker_index = helper.index(": > \"${mutation_marker}\"")
    upgrade_index = helper.index("helm \"${helm_args[@]}\"")

    assert validate_index < marker_index < upgrade_index
    assert "helm \"${render_args[@]}\" |" in helper
    assert "--release-namespace \"${namespace}\"" in helper


def test_observability_app_metrics_inventory_relabelings_match_rendered_replace_shape():
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    relabelings = cfg["serviceMonitor"]["relabelings"]

    assert relabelings == [
        {"action": "replace", "targetLabel": "app", "replacement": "tokenplace"},
        {"action": "replace", "targetLabel": "environment", "replacement": "staging"},
        {"action": "replace", "targetLabel": "release", "replacement": "tokenplace"},
        {"action": "replace", "targetLabel": "cluster", "replacement": "sugarkube-int"},
    ]
    assert "namespace" not in {r["targetLabel"] for r in relabelings}


def test_observability_app_metrics_verify_exercises_targets_metrics_and_public_401(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    service_monitor = {
        "spec": {
            "selector": {"matchLabels": cfg["serviceMonitor"]["selectorMatchLabels"]},
            "endpoints": [{
                "path": cfg["serviceMonitor"]["path"],
                "interval": cfg["serviceMonitor"]["interval"],
                "scrapeTimeout": cfg["serviceMonitor"]["scrapeTimeout"],
                "authorization": {"type": "Bearer", "credentials": cfg["secret"]},
                "relabelings": cfg["serviceMonitor"]["relabelings"],
            }],
        }
    }
    queries: list[str] = []
    requests = []

    def fake_kjson(args):
        if args[:4] == ["kubectl", "-n", "tokenplace", "get"] and args[4] == "servicemonitor":
            return service_monitor
        raise AssertionError(args)

    def fake_prom(path):
        queries.append(path)
        if path == "/api/v1/targets":
            return {"activeTargets": [
                {"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"] | {"pod": "tokenplace-abc"}, "discoveredLabels": {}},
                {"health": "up", "scrapePool": "serviceMonitor/other/other/0", "labels": {"app": "other"}, "discoveredLabels": {}},
            ]}
        decoded_query = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1])
        for key, value in cfg["targetLabels"].items():
            assert f'{key}="{value}"' in decoded_query
        metric = decoded_query.split("{", 1)[0]
        series = metric
        sample_labels = {"__name__": series, "app": "tokenplace", "environment": "staging", "version": "main-deadbee", "revision": "main-deadbee"}
        if series.endswith("_bucket"):
            sample_labels["le"] = "0.5"
        return {"resultType": "vector", "result": [{"metric": sample_labels}]}

    class Opener:
        def open(self, request, timeout):
            requests.append((request, timeout))
            raise app_metrics.urllib.error.HTTPError(
                request.full_url, 401, "unauthorized", {}, None
            )

    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: cfg)
    monkeypatch.setattr(app_metrics, "assert_context", lambda: None)
    monkeypatch.setattr(app_metrics, "check_secret", lambda cfg: None)
    monkeypatch.setattr(app_metrics, "derive_build_labels_live", lambda cfg: {"version": "main-deadbee", "revision": "main-deadbee"})
    monkeypatch.setattr(app_metrics, "kjson", fake_kjson)
    monkeypatch.setattr(app_metrics, "prom", fake_prom)
    monkeypatch.setattr(app_metrics.urllib.request, "build_opener", lambda *args: Opener())

    app_metrics.verify("tokenplace", "staging")

    assert "/api/v1/targets" in queries
    assert any("tokenplace_build_info" in query for query in queries)
    assert len(requests) == 1
    request, timeout = requests[0]
    assert isinstance(request, app_metrics.urllib.request.Request)
    assert request.full_url == cfg["publicMetrics"]["url"]
    assert request.get_header("User-agent") == app_metrics.USER_AGENT
    assert app_metrics.USER_AGENT == "sugarkube-observability-verifier/1.0"
    assert timeout == 10


def test_observability_app_metrics_verify_dspace_staging_contract(monkeypatch, capsys):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "dspace"
    ]["environments"]["staging"]
    service_monitor = {
        "spec": {
            "selector": {"matchLabels": cfg["serviceMonitor"]["selectorMatchLabels"]},
            "targetLabels": cfg["serviceMonitor"]["targetLabels"],
            "endpoints": [
                {
                    "path": "/metrics",
                    "interval": "30s",
                    "scrapeTimeout": "10s",
                    "bearerTokenSecret": cfg["secret"],
                    "relabelings": cfg["serviceMonitor"]["relabelings"],
                }
            ],
        }
    }
    commands = []
    query_events = []

    def fake_kjson(args):
        commands.append(args)
        return service_monitor

    def fake_prom(path, expected_data_type=dict):
        if path == "/api/v1/targets":
            target = {
                "health": "up",
                "scrapePool": "serviceMonitor/dspace/dspace/0",
                "labels": cfg["targetLabels"],
                "discoveredLabels": {},
            }
            return {"activeTargets": [target, dict(target)]}
        if path.startswith("/api/v1/targets/metadata?"):
            assert expected_data_type is list
            metric = app_metrics.urllib.parse.parse_qs(path.split("?", 1)[1])["metric"][0]
            query_events.append(("metadata", metric))
            return [
                {"target": dict(cfg["targetLabels"]), "type": "counter"},
                {"target": dict(cfg["targetLabels"]), "type": "counter"},
            ]
        metric = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split(
            "{", 1
        )[0]
        query_events.append(("sample", metric))
        if metric not in cfg["requiredMetricFamilies"]:
            return {"resultType": "vector", "result": []}
        if metric in cfg["metadataOnlyMetricFamilies"]:
            return {"resultType": "vector", "result": []}
        labels = {"__name__": metric, **cfg["transferredTargetLabels"]}
        if metric == "dspace_build_info":
            labels.update(
                version="3.1.1",
                revision="22f506e07e0b5abfd0cf756e9c5827c0458fb4b2",
            )
        return {"resultType": "vector", "result": [{"metric": labels}]}

    class Opener:
        def open(self, request, timeout):
            assert request.full_url == cfg["publicMetrics"]["url"]
            assert timeout == 10
            raise app_metrics.urllib.error.HTTPError(
                request.full_url, 401, "unauthorized", {}, None
            )

    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: cfg)
    monkeypatch.setattr(app_metrics, "assert_context", lambda: None)
    monkeypatch.setattr(app_metrics, "check_secret", lambda cfg: None)
    monkeypatch.setattr(app_metrics, "derive_build_labels_live", lambda cfg: {})
    monkeypatch.setattr(app_metrics, "kjson", fake_kjson)
    monkeypatch.setattr(app_metrics, "prom", fake_prom)
    sleeps = []
    monkeypatch.setattr(app_metrics.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(
        app_metrics.urllib.request, "build_opener", lambda *args: Opener()
    )

    app_metrics.verify("dspace", "staging")

    metadata_events = [event for event in query_events if event[0] == "metadata"]
    assert metadata_events == [
        ("metadata", "dspace_dchat_requests_total"),
        ("metadata", "dspace_dependency_requests_total"),
    ]
    assert all(event[0] == "sample" for event in query_events[:-2])
    sampled = {metric for kind, metric in query_events if kind == "sample"}
    assert set(cfg["requiredMetricFamilies"]) <= sampled
    assert sleeps == [cfg["retries"]["delaySeconds"]] * (
        cfg["retries"]["attempts"] - 1
    )
    assert commands == [
        [
            "kubectl",
            "-n",
            "dspace",
            "get",
            "servicemonitor",
            "dspace",
            "-o",
            "json",
        ]
    ]
    assert capsys.readouterr().out == (
        "Application metrics verified for dspace env=staging.\n"
    )


def test_observability_app_metrics_public_403_remains_adverse_and_redacted(
    monkeypatch, capsys
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    sensitive = "response-body-sensitive-sentinel"

    def prom_func(path):
        if path == "/api/v1/targets":
            return {"activeTargets": [{
                "health": "up",
                "scrapePool": "serviceMonitor/tokenplace/tokenplace/0",
                "labels": cfg["targetLabels"],
                "discoveredLabels": {},
            }]}
        metric = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split("{", 1)[0]
        return {"resultType": "vector", "result": [{"metric": {
            "__name__": metric,
            "version": "main-deadbee",
            "revision": "main-deadbee",
        }}]}

    class SensitiveBody:
        def read(self, *args):
            raise AssertionError(sensitive)

        def close(self):
            pass

    class Opener:
        def open(self, request, timeout):
            raise app_metrics.urllib.error.HTTPError(
                request.full_url, 403, sensitive, {}, SensitiveBody()
            )

    _verify_base(monkeypatch, cfg, prom_func)
    monkeypatch.setattr(app_metrics.urllib.request, "build_opener", lambda *args: Opener())

    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.verify("tokenplace", "staging")

    captured = capsys.readouterr()
    assert str(excinfo.value) == (
        "ERROR: public /metrics unauthenticated status mismatch (body redacted)"
    )
    assert sensitive not in str(excinfo.value)
    assert sensitive not in captured.out
    assert sensitive not in captured.err


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        ("transport", "unauthenticated check failed (details redacted)"),
        ("malformed", "response status was malformed (details redacted)"),
    ],
)
def test_observability_app_metrics_public_failures_remain_redacted(
    monkeypatch, capsys, failure, message
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    sensitive = "transport-sensitive-sentinel"

    def prom_func(path):
        if path == "/api/v1/targets":
            return {"activeTargets": [{
                "health": "up",
                "scrapePool": "serviceMonitor/tokenplace/tokenplace/0",
                "labels": cfg["targetLabels"],
                "discoveredLabels": {},
            }]}
        metric = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split("{", 1)[0]
        return {"resultType": "vector", "result": [{"metric": {
            "__name__": metric,
            "version": "main-deadbee",
            "revision": "main-deadbee",
        }}]}

    class Response:
        status = sensitive

        def close(self):
            pass

    class Opener:
        def open(self, request, timeout):
            if failure == "transport":
                raise OSError(sensitive)
            return Response()

    _verify_base(monkeypatch, cfg, prom_func)
    monkeypatch.setattr(app_metrics.urllib.request, "build_opener", lambda *args: Opener())

    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.verify("tokenplace", "staging")

    captured = capsys.readouterr()
    assert message in str(excinfo.value)
    assert sensitive not in str(excinfo.value)
    assert sensitive not in captured.out
    assert sensitive not in captured.err


def test_observability_app_metrics_verify_fails_on_public_200(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    sm = {"spec": {"selector": {"matchLabels": cfg["serviceMonitor"]["selectorMatchLabels"]}, "endpoints": [{"path": "/metrics", "interval": cfg["serviceMonitor"]["interval"], "scrapeTimeout": cfg["serviceMonitor"]["scrapeTimeout"], "authorization": {"type": "Bearer", "credentials": cfg["secret"]}, "relabelings": cfg["serviceMonitor"]["relabelings"]}]}}
    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: cfg)
    monkeypatch.setattr(app_metrics, "assert_context", lambda: None)
    monkeypatch.setattr(app_metrics, "check_secret", lambda cfg: None)
    monkeypatch.setattr(app_metrics, "derive_build_labels_live", lambda cfg: {"version": "main-deadbee", "revision": "main-deadbee"})
    monkeypatch.setattr(app_metrics, "kjson", lambda args: sm)
    monkeypatch.setattr(app_metrics, "prom", lambda path: {"activeTargets": [{"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}}]} if path == "/api/v1/targets" else {"resultType": "vector", "result": [{"metric": {"__name__": app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split("{", 1)[0], "version": "main-deadbee", "revision": "main-deadbee"}}]})

    class Response:
        status = 200

        def read(self, size):
            raise AssertionError("response body must not be read")

        def close(self):
            pass

    class Opener:
        def open(self, url, timeout):
            return Response()

    monkeypatch.setattr(app_metrics.urllib.request, "build_opener", lambda *args: Opener())
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.verify("tokenplace", "staging")
    assert "status mismatch" in str(excinfo.value)


def test_observability_app_metrics_public_uses_actual_success_status_without_body(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    cfg = json.loads(json.dumps(cfg))
    cfg["publicMetrics"]["expectedUnauthenticatedStatus"] = 204

    def prom_func(path):
        if path == "/api/v1/targets":
            return {"activeTargets": [{"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}}]}
        metric = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split("{", 1)[0]
        return {"resultType": "vector", "result": [{"metric": {"__name__": metric, "version": "main-deadbee", "revision": "main-deadbee"}}]}

    class Response:
        status = 204
        closed = False

        def read(self, *args):
            raise AssertionError("response body must not be read")

        def close(self):
            self.closed = True

    response = Response()
    _verify_base(monkeypatch, cfg, prom_func)
    monkeypatch.setattr(app_metrics.urllib.request, "build_opener", lambda *args: type("Opener", (), {"open": lambda self, url, timeout: response})())

    app_metrics.verify("tokenplace", "staging")
    assert response.closed


def _verify_base(monkeypatch, cfg, prom_func):
    sm = {
        "metadata": {
            "name": cfg["serviceMonitorName"],
            "namespace": cfg["namespace"],
            "labels": {"release": "kube-prometheus-stack"},
        },
        "spec": {
            "selector": {"matchLabels": cfg["serviceMonitor"]["selectorMatchLabels"]},
            "endpoints": [
                {
                    "path": "/metrics",
                    "interval": cfg["serviceMonitor"]["interval"],
                    "scrapeTimeout": cfg["serviceMonitor"]["scrapeTimeout"],
                    "authorization": {
                        "type": "Bearer",
                        "credentials": cfg["secret"],
                    },
                    "relabelings": cfg["serviceMonitor"]["relabelings"],
                }
            ],
        },
    }

    class Opener:
        def open(self, url, timeout):
            raise app_metrics.urllib.error.HTTPError(url, 401, "unauthorized", {}, None)
    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: cfg)
    monkeypatch.setattr(app_metrics, "assert_context", lambda: None)
    monkeypatch.setattr(app_metrics, "assert_production_context", lambda: None)
    monkeypatch.setattr(app_metrics, "check_secret", lambda cfg: None)
    monkeypatch.setattr(
        app_metrics,
        "derive_build_labels_live",
        lambda cfg: {"version": "main-deadbee", "revision": "main-deadbee"},
    )
    monkeypatch.setattr(app_metrics, "kjson", lambda args: sm)
    monkeypatch.setattr(app_metrics, "prom", prom_func)
    monkeypatch.setattr(app_metrics.urllib.request, "build_opener", lambda *args: Opener())


def _tokenplace_metric_fixture(cfg, present, extra_labels=None):
    def prom_func(path):
        if path == "/api/v1/targets":
            return {
                "activeTargets": [
                    {
                        "health": "up",
                        "scrapePool": "serviceMonitor/tokenplace/tokenplace/0",
                        "labels": cfg["targetLabels"],
                        "discoveredLabels": {},
                    }
                ]
            }
        metric = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split(
            "{", 1
        )[0]
        if metric not in present:
            return {"resultType": "vector", "result": []}
        labels = {
            "__name__": metric,
            **cfg["targetLabels"],
            "version": "main-deadbee",
            "revision": "main-deadbee",
        }
        labels.update(extra_labels or {})
        return {"resultType": "vector", "result": [{"metric": labels}]}

    return prom_func


def test_observability_app_metrics_verify_tokenplace_prod_phase1_fixture_passes(
    monkeypatch, capsys
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["prod"]
    cfg = {**cfg, "retries": {"attempts": 1, "delaySeconds": 0}}
    _verify_base(
        monkeypatch,
        cfg,
        _tokenplace_metric_fixture(cfg, set(TOKENPLACE_PHASE1_METRIC_FAMILIES)),
    )

    app_metrics.verify("tokenplace", "prod")

    captured = capsys.readouterr()
    assert captured.out == "Application metrics verified for tokenplace env=prod.\n"
    assert captured.err == ""


@pytest.mark.parametrize("missing", TOKENPLACE_PHASE1_METRIC_FAMILIES)
def test_observability_app_metrics_verify_tokenplace_prod_requires_each_phase1_family(
    monkeypatch, missing
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["prod"]
    cfg = {**cfg, "retries": {"attempts": 1, "delaySeconds": 0}}
    present = set(TOKENPLACE_PHASE1_METRIC_FAMILIES) - {missing}
    _verify_base(monkeypatch, cfg, _tokenplace_metric_fixture(cfg, present))

    with pytest.raises(app_metrics.Error, match=f"required metric family missing: {missing}"):
        app_metrics.verify("tokenplace", "prod")


def test_observability_app_metrics_verify_tokenplace_prod_rejects_unbounded_label(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["prod"]
    cfg = {**cfg, "retries": {"attempts": 1, "delaySeconds": 0}}
    _verify_base(
        monkeypatch,
        cfg,
        _tokenplace_metric_fixture(
            cfg,
            set(TOKENPLACE_PHASE1_METRIC_FAMILIES),
            {"request_id": "fixture-id"},
        ),
    )

    with pytest.raises(app_metrics.Error, match="unbounded application metric label"):
        app_metrics.verify("tokenplace", "prod")


def test_observability_app_metrics_verify_target_failures_and_retries(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    cfg = json.loads(json.dumps(cfg))
    cfg["retries"] = {"attempts": 2, "delaySeconds": 0}
    states = [
        {"activeTargets": []},
        {"activeTargets": [{"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}}]},
    ]
    def prom_func(path):
        if path == "/api/v1/targets":
            return states.pop(0)
        metric = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split("{", 1)[0]
        return {"resultType": "vector", "result": [{"metric": {"__name__": metric, "app": "tokenplace", "environment": "staging", "version": "main-deadbee", "revision": "main-deadbee"}}]}
    _verify_base(monkeypatch, cfg, prom_func)
    app_metrics.verify("tokenplace", "staging")

    for bad in [
        {"health": "down", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}},
        {"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"] | {"app": "wrong"}, "discoveredLabels": {}},
    ]:
        _verify_base(monkeypatch, cfg, lambda path, bad=bad: {"activeTargets": [bad]} if path == "/api/v1/targets" else {"resultType": "vector", "result": []})
        with pytest.raises(SystemExit):
            app_metrics.verify("tokenplace", "staging")


def test_observability_app_metrics_verify_rejects_extra_relevant_target_and_retries_metrics(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    cfg = json.loads(json.dumps(cfg))
    cfg["retries"] = {"attempts": 2, "delaySeconds": 0}
    targets = {"activeTargets": [
        {"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}},
        {"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}},
    ]}
    _verify_base(monkeypatch, cfg, lambda path: targets if path == "/api/v1/targets" else {"resultType": "vector", "result": []})
    with pytest.raises(SystemExit):
        app_metrics.verify("tokenplace", "staging")

    seen = {}
    def prom_func(path):
        if path == "/api/v1/targets":
            return {"activeTargets": [{"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}}]}
        seen[path] = seen.get(path, 0) + 1
        if seen[path] == 1:
            return {"resultType": "vector", "result": []}
        metric = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split("{", 1)[0]
        return {"resultType": "vector", "result": [{"metric": {"__name__": metric, "app": "tokenplace", "environment": "staging", "version": "main-deadbee", "revision": "main-deadbee"}}]}
    _verify_base(monkeypatch, cfg, prom_func)
    app_metrics.verify("tokenplace", "staging")
    assert all(count == 2 for count in seen.values())


def test_observability_app_metrics_verify_retries_then_reports_missing_family_without_public_check(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    cfg = json.loads(json.dumps(cfg))
    cfg["retries"] = {"attempts": 2, "delaySeconds": 0}
    missing_family = cfg["requiredMetricFamilies"][-1]
    seen_queries: list[str] = []
    public_checked = False

    def prom_func(path):
        if path == "/api/v1/targets":
            return {"activeTargets": [{"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}}]}
        seen_queries.append(path)
        decoded_query = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1])
        metric = decoded_query.split("{", 1)[0]
        if app_metrics.metric_family_from_series(metric) == missing_family:
            return {"resultType": "vector", "result": []}
        return {"resultType": "vector", "result": [{"metric": {"__name__": metric, "app": "tokenplace", "environment": "staging", "version": "main-deadbee", "revision": "main-deadbee"}}]}

    class Opener:
        def open(self, url, timeout):
            nonlocal public_checked
            public_checked = True
            raise AssertionError("public status check should not be reached")

    _verify_base(monkeypatch, cfg, prom_func)
    monkeypatch.setattr(app_metrics.urllib.request, "build_opener", lambda *args: Opener())

    with pytest.raises(SystemExit) as excinfo:
        app_metrics.verify("tokenplace", "staging")

    assert f"required metric family missing: {missing_family}" in str(excinfo.value)
    assert not public_checked
    attempts_for_missing = [
        path for path in seen_queries
        if app_metrics.metric_family_from_series(app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split("{", 1)[0]) == missing_family
    ]
    assert len(attempts_for_missing) == cfg["retries"]["attempts"] * 4


def test_observability_app_metrics_verify_fails_malformed_prometheus_without_sleep(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    slept = []
    monkeypatch.setattr(app_metrics.time, "sleep", lambda seconds: slept.append(seconds))
    _verify_base(monkeypatch, cfg, lambda path: {"activeTargets": {}} if path == "/api/v1/targets" else {"resultType": "vector", "result": []})
    with pytest.raises(SystemExit):
        app_metrics.verify("tokenplace", "staging")
    assert slept == []


@pytest.mark.parametrize(
    "sample",
    [
        [],
        {},
        {"metric": []},
        {"metric": {"__name__": 1}},
        {"metric": {"__name__": "valid_metric", "label": 1}},
        {"metric": {"__name__": "bad-metric"}},
    ],
)
def test_observability_app_metrics_malformed_samples_fail_immediately(monkeypatch, sample):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    monkeypatch.setattr(app_metrics, "prom", lambda path: {"resultType": "vector", "result": [sample]})
    slept = []
    monkeypatch.setattr(app_metrics.time, "sleep", lambda seconds: slept.append(seconds))
    with pytest.raises(app_metrics.Error):
        app_metrics.query_required_families(cfg, {"version": "main-deadbee", "revision": "main-deadbee"})
    assert slept == []


def test_observability_app_metrics_accepts_exact_bucket_family(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["dspace"]["environments"]["prod"]
    cfg = {**cfg, "requiredMetricFamilies": ["dspace_http_request_duration_seconds_bucket"]}
    monkeypatch.setattr(app_metrics, "prom", lambda path: {
        "resultType": "vector",
        "result": [{"metric": {"__name__": "dspace_http_request_duration_seconds_bucket", **cfg["targetLabels"]}}],
    })

    assert app_metrics.query_required_families(cfg, {}) == {
        "dspace_http_request_duration_seconds_bucket"
    }


@pytest.mark.parametrize(
    ("present", "result_type"),
    [
        pytest.param(False, None, id="missing"),
        pytest.param(True, None, id="null"),
        pytest.param(True, 1, id="number"),
        pytest.param(True, {}, id="object"),
        pytest.param(True, [], id="list"),
        pytest.param(True, "matrix", id="non-vector"),
    ],
)
def test_observability_app_metrics_invalid_result_type_fails_immediately(
    monkeypatch, present, result_type
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    slept = []
    public_checked = []

    def prom_func(path):
        if path == "/api/v1/targets":
            return {"activeTargets": [{"health": "up", "scrapePool": "serviceMonitor/tokenplace/tokenplace/0", "labels": cfg["targetLabels"], "discoveredLabels": {}}]}
        response = {"result": []}
        if present:
            response["resultType"] = result_type
        return response

    _verify_base(monkeypatch, cfg, prom_func)
    monkeypatch.setattr(app_metrics.time, "sleep", lambda seconds: slept.append(seconds))
    monkeypatch.setattr(
        app_metrics.urllib.request,
        "build_opener",
        lambda *args: public_checked.append(True),
    )

    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.verify("tokenplace", "staging")

    assert "structurally invalid" in str(excinfo.value)
    assert slept == []
    assert public_checked == []


@pytest.mark.parametrize(
    "service_monitor",
    [
        {},
        {"spec": []},
        {"spec": {"endpoints": [{}], "selector": []}},
        {"spec": {"endpoints": [[]], "selector": {}}},
        {"spec": {"endpoints": [{"authorization": []}], "selector": {}}},
    ],
)
def test_observability_app_metrics_malformed_kubernetes_nested_objects_fail_controlled(
    monkeypatch, service_monitor
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: cfg)
    monkeypatch.setattr(app_metrics, "assert_context", lambda: None)
    monkeypatch.setattr(app_metrics, "check_secret", lambda cfg: None)
    monkeypatch.setattr(app_metrics, "derive_build_labels_live", lambda cfg: {})
    monkeypatch.setattr(app_metrics, "kjson", lambda args: service_monitor)
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.verify("tokenplace", "staging")
    assert "structurally invalid" in str(excinfo.value) or "exactly one endpoint" in str(excinfo.value)


@pytest.mark.parametrize(
    ("env", "secret_name"),
    [
        ("staging", "tokenplace-staging-metrics-token"),
        ("prod", "tokenplace-prod-metrics-token"),
    ],
)
def test_observability_app_metrics_check_secret_uses_redacted_contract(
    monkeypatch, capsys, env, secret_name
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"][env]
    seen = []
    monkeypatch.setattr(
        app_metrics,
        "run",
        lambda args: seen.append(args) or f"tokenplace\t{secret_name}\tnonempty",
    )

    app_metrics.check_secret(cfg)

    command = seen[0]
    assert command[:7] == [
        "kubectl",
        "-n",
        "tokenplace",
        "get",
        "secret",
        secret_name,
        "-o",
    ]
    assert command[7:] == ["go-template", "--template", command[-1]]
    assert 'index .data "token"' in command[-1]
    assert "nonempty" in command[-1] and "missing" in command[-1]
    assert "json" not in command
    captured = capsys.readouterr()
    assert "was not returned to the verifier" in captured.out
    assert not captured.err


def test_observability_app_metrics_dspace_staging_secret_check_never_returns_value(
    monkeypatch, capsys
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "dspace"
    ]["environments"]["staging"]
    seen = []
    monkeypatch.setattr(
        app_metrics,
        "run",
        lambda args: seen.append(args) or "dspace\tdspace-staging-metrics-token\tnonempty",
    )

    app_metrics.check_secret(cfg)

    command = seen[0]
    assert command[:5] == ["kubectl", "-n", "dspace", "get", "secret"]
    assert command[5] == "dspace-staging-metrics-token"
    assert command[-2] == "--template"
    assert 'index .data "token"' in command[-1]
    assert "{{index .data" not in command[-1]
    captured = capsys.readouterr()
    assert "value was not returned" in captured.out
    assert captured.err == ""


@pytest.mark.parametrize(
    "output",
    [
        "other\ttokenplace-staging-metrics-token\tnonempty",
        "tokenplace\tother\tnonempty",
        "tokenplace\ttokenplace-staging-metrics-token\tmissing",
        "tokenplace\ttokenplace-staging-metrics-token\t",
        "malformed",
        "tokenplace\ttokenplace-staging-metrics-token\tnonempty\textra",
        "tokenplace\ttokenplace-staging-metrics-token\tnonempty\nraw-credential-looking-output",
    ],
)
def test_observability_app_metrics_check_secret_rejects_invalid_status_redacted(
    monkeypatch, capsys, output
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    monkeypatch.setattr(app_metrics, "run", lambda args: output)

    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.check_secret(cfg)

    captured = capsys.readouterr()
    combined = captured.out + captured.err + str(excinfo.value)
    assert "validation failed" in combined
    assert output not in combined
    assert "raw-credential-looking-output" not in combined


def test_observability_app_metrics_main_rejects_extra_args_without_echo(capsys):
    rc = app_metrics.main(["validate", "--surprise", "credential-looking-value"])

    captured = capsys.readouterr()
    assert rc == 2
    assert "unexpected arguments" in captured.err
    assert "credential-looking-value" not in captured.err


def test_observability_app_metrics_install_secret_refuses_env_and_plain_stdin(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    monkeypatch.setenv("SUGARKUBE_APP_METRICS_TOKEN", "redacted")
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.install_secret(cfg)
    assert "environment variables are refused" in str(excinfo.value)

    monkeypatch.delenv("SUGARKUBE_APP_METRICS_TOKEN")
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: False)
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.install_secret(cfg)
    assert "ordinary stdin is refused" in str(excinfo.value)


def test_observability_app_metrics_prom_and_kjson_fail_closed(monkeypatch):
    monkeypatch.setattr(app_metrics, "run", lambda args: "not-json")
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.kjson(["kubectl"])
    assert "malformed JSON" in str(excinfo.value)

    monkeypatch.setattr(app_metrics, "kjson", lambda args: {"status": "error", "data": {}})
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.prom("/api/v1/query?query=up")
    assert "status was not success" in str(excinfo.value)


@pytest.mark.parametrize("payload", ["[]", "null", "42", '"text"'])
def test_observability_app_metrics_kjson_rejects_non_object_json(monkeypatch, payload):
    monkeypatch.setattr(app_metrics, "run", lambda args: payload)
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.kjson(["kubectl"])
    assert "structurally invalid" in str(excinfo.value)
    assert payload not in str(excinfo.value)


def test_observability_app_metrics_inventory_invalid_utf8_is_redacted(tmp_path):
    inventory = tmp_path / "inventory.json"
    inventory.write_bytes(b"\xffprivate-location")
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.load_config(inventory)
    assert "cannot read" in str(excinfo.value)
    assert "private-location" not in str(excinfo.value)


@pytest.mark.parametrize(
    "error",
    [
        OSError("private executable path"),
        subprocess.TimeoutExpired("private command", 30),
        subprocess.CalledProcessError(1, "private command", stderr="private stderr"),
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "private bytes"),
    ],
)
def test_observability_app_metrics_kubectl_transport_failures_are_redacted(monkeypatch, error):
    def fail_run(*args, **kwargs):
        assert kwargs["timeout"] == app_metrics.KUBECTL_TIMEOUT_SECONDS
        raise error

    monkeypatch.setattr(app_metrics.subprocess, "run", fail_run)
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.run(["kubectl", "private-argument"])
    message = str(excinfo.value)
    assert "details redacted" in message
    assert "private" not in message


@pytest.mark.parametrize("data", [None, [], "bad", 1])
def test_observability_app_metrics_prom_rejects_non_object_data(monkeypatch, data):
    monkeypatch.setattr(app_metrics, "kjson", lambda args: {"status": "success", "data": data})
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.prom("/api/v1/query?query=up")
    assert "structurally invalid" in str(excinfo.value)


def test_observability_app_metrics_verify_all_uses_every_configured_app(monkeypatch):
    doc = {"schemaVersion": 1, "applications": {"first": {}, "second": {}}}
    called = []
    monkeypatch.setattr(app_metrics, "load_config", lambda: doc)
    monkeypatch.setattr(app_metrics, "verify", lambda app, env: called.append((app, env)))

    assert app_metrics.main(["verify-all"]) == 0
    assert called == [("first", "staging"), ("second", "staging")]


def test_observability_app_metrics_staging_verify_all_discovers_tokenplace_and_dspace(monkeypatch):
    called = []
    monkeypatch.setattr(app_metrics, "verify", lambda app, env: called.append((app, env)))

    assert app_metrics.main(["verify-all", "--env", "staging"]) == 0
    assert set(called) == {("tokenplace", "staging"), ("dspace", "staging")}


@pytest.mark.parametrize("env", ["staging", "prod"])
def test_observability_app_metrics_dspace_build_info_labels_are_bounded(env):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    cfg = doc["applications"]["dspace"]["environments"][env]

    app_metrics.validate_metric_labels(
        cfg,
        {
            "__name__": "dspace_build_info",
            "version": "3.1.1",
            "revision": "22f506e07e0b5abfd0cf756e9c5827c0458fb4b2",
            **cfg["transferredTargetLabels"],
        },
    )


@pytest.mark.parametrize(
    "labels",
    [
        {
            "__name__": "dspace_build_info",
            "revision": "22f506e07e0b5abfd0cf756e9c5827c0458fb4b2",
        },
        {"__name__": "dspace_build_info", "version": "3.1.1"},
        {
            "__name__": "dspace_build_info",
            "version": "3.1.2",
            "revision": "22f506e07e0b5abfd0cf756e9c5827c0458fb4b2",
        },
        {
            "__name__": "dspace_build_info",
            "version": "3.1.1",
            "revision": "wrong",
        },
    ],
)
def test_observability_app_metrics_dspace_build_info_rejects_wrong_or_missing_identity(
    labels,
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "dspace"
    ]["environments"]["staging"]

    with pytest.raises(app_metrics.Error, match="build identity label mismatch"):
        app_metrics.validate_metric_labels(cfg, labels)


def test_observability_app_metrics_live_environment_normalization_and_rejection(monkeypatch):
    forbidden = ["production", "", "dev", "qa"]
    for env in forbidden:
        def fail_load_config(env=env):
            raise AssertionError(f"loaded config for {env!r}")

        monkeypatch.setattr(app_metrics, "load_config", fail_load_config)
        with pytest.raises(SystemExit) as excinfo:
            app_metrics.appcfg("tokenplace", env)
        assert "unsupported" in str(excinfo.value)
        assert app_metrics.main(["verify-all", "--env", env]) == 2

    assert app_metrics.normalize_live_env("env=env=int") == "staging"
    assert app_metrics.normalize_live_env("env=staging") == "staging"
    assert app_metrics.normalize_live_env("env=prod") == "prod"
    monkeypatch.setattr(
        app_metrics,
        "load_config",
        lambda: {"applications": {"dspace": {"environments": {"prod": "prod-cfg"}}}},
    )
    assert app_metrics.appcfg("dspace", "prod") == "prod-cfg"


@pytest.mark.parametrize("app", ["app=", "app=foo=bar", "app=Bad_Name", "-bad"])
def test_observability_app_metrics_rejects_malformed_app_before_live_operations(
    monkeypatch, capsys, app
):
    monkeypatch.setattr(
        app_metrics, "load_config", lambda: pytest.fail("inventory lookup must not run")
    )
    monkeypatch.setattr(
        app_metrics, "assert_context", lambda: pytest.fail("context check must not run")
    )
    monkeypatch.setattr(
        app_metrics, "install_secret", lambda cfg: pytest.fail("credential handling must not run")
    )

    assert app_metrics.main(["secret-install", f"--app={app}", "--env", "staging"]) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.strip() == "ERROR: application must be a non-empty safe Kubernetes name"
    assert app not in captured.err


@pytest.mark.parametrize("app", ["", None])
def test_observability_app_metrics_rejects_empty_application_argument(app):
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.normalize_application_argument(app)
    assert str(excinfo.value) == "ERROR: application must be a non-empty safe Kubernetes name"


def test_observability_app_metrics_positional_values_remain_compatible(monkeypatch):
    calls = []
    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: {"namespace": app})
    monkeypatch.setattr(app_metrics, "assert_context", lambda: calls.append("context"))
    monkeypatch.setattr(
        app_metrics, "check_secret", lambda cfg: calls.append((cfg["namespace"], "staging"))
    )

    assert app_metrics.main(["secret-check", "--app", "tokenplace", "--env", "staging"]) == 0
    assert calls == ["context", ("tokenplace", "staging")]


def test_observability_app_metrics_verify_all_uses_normalized_requested_env(monkeypatch):
    doc = {"schemaVersion": 1, "applications": {"first": {}, "second": {}}}
    called = []
    monkeypatch.setattr(app_metrics, "load_config", lambda: doc)
    monkeypatch.setattr(app_metrics, "verify", lambda app, env: called.append((app, env)))

    assert app_metrics.main(["verify-all", "--env", "env=env=int"]) == 0
    assert called == [("first", "staging"), ("second", "staging")]


def test_observability_app_metrics_public_redirect_is_not_followed_and_redacted(monkeypatch):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"]["tokenplace"]["environments"]["staging"]
    cfg = json.loads(json.dumps(cfg))
    cfg["retries"] = {"attempts": 1, "delaySeconds": 0}
    sm = {
        "spec": {
            "selector": {"matchLabels": cfg["serviceMonitor"]["selectorMatchLabels"]},
            "endpoints": [{
                "path": "/metrics",
                "interval": cfg["serviceMonitor"]["interval"],
                "scrapeTimeout": cfg["serviceMonitor"]["scrapeTimeout"],
                "authorization": {"type": "Bearer", "credentials": cfg["secret"]},
                "relabelings": cfg["serviceMonitor"]["relabelings"],
            }],
        }
    }

    def prom_func(path):
        if path == "/api/v1/targets":
            return {"activeTargets": [{
                "health": "up",
                "scrapePool": "serviceMonitor/tokenplace/tokenplace/0",
                "labels": cfg["targetLabels"],
                "discoveredLabels": {},
            }]}
        metric = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split("{", 1)[0]
        return {"resultType": "vector", "result": [{"metric": {
            "__name__": metric,
            "app": "tokenplace",
            "environment": "staging",
            "version": "main-deadbee",
            "revision": "main-deadbee",
        }}]}

    class RedirectingOpener:
        def open(self, url, timeout):
            raise app_metrics.urllib.error.HTTPError(
                url,
                302,
                "Found",
                {"Location": "https://example.invalid/secret-path"},
                None,
            )

    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: cfg)
    monkeypatch.setattr(app_metrics, "assert_context", lambda: None)
    monkeypatch.setattr(app_metrics, "check_secret", lambda cfg: None)
    monkeypatch.setattr(
        app_metrics,
        "derive_build_labels_live",
        lambda cfg: {"version": "main-deadbee", "revision": "main-deadbee"},
    )
    monkeypatch.setattr(app_metrics, "kjson", lambda args: sm)
    monkeypatch.setattr(app_metrics, "prom", prom_func)
    seen_handlers = []

    def fake_build_opener(*handlers):
        seen_handlers.extend(handlers)
        return RedirectingOpener()

    monkeypatch.setattr(app_metrics.urllib.request, "build_opener", fake_build_opener)

    with pytest.raises(SystemExit) as excinfo:
        app_metrics.verify("tokenplace", "staging")
    message = str(excinfo.value)
    assert "status mismatch" in message
    assert "secret-path" not in message
    assert "Found" not in message
    redirect_handlers = [
        handler for handler in seen_handlers
        if isinstance(handler, type)
        and issubclass(handler, app_metrics.urllib.request.HTTPRedirectHandler)
    ]
    assert redirect_handlers
    assert redirect_handlers[0]().redirect_request(
        None, None, 302, "Found", {}, "https://example.invalid/next"
    ) is None


def test_observability_app_metrics_secret_and_context_failures_are_redacted(
    monkeypatch, capsys
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]

    monkeypatch.setattr(app_metrics, "run", lambda args: "other-context\n")
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.assert_context()
    assert "context mismatch" in str(excinfo.value)

    monkeypatch.setattr(
        app_metrics,
        "run",
        lambda args: "tokenplace\ttokenplace-staging-metrics-token\tmissing",
    )
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.check_secret(cfg)
    assert "validation failed" in str(excinfo.value)
    assert "tokenplace-staging" not in capsys.readouterr().out


def test_observability_app_metrics_install_secret_success_uses_stdin_pipe(
    monkeypatch, tmp_path, capsys
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    tty = tmp_path / "tty"
    tty.write_text("", encoding="utf-8")
    monkeypatch.setenv("SUGARKUBE_APP_METRICS_TTY", str(tty))
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: True)
    import getpass

    def fake_getpass(prompt, stream):
        stream.write(prompt)
        stream.flush()
        return "rotated-value"

    monkeypatch.setattr(getpass, "getpass", fake_getpass)

    class TtyWrapper:
        def __init__(self, handle):
            self._handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()

        def isatty(self):
            return True

        def readable(self):
            return self._handle.readable()

        def writable(self):
            return self._handle.writable()

        def write(self, value):
            return self._handle.write(value)

        def flush(self):
            return self._handle.flush()

    real_open = open
    open_calls = []

    def fake_open(path, mode):
        open_calls.append((path, mode))
        return TtyWrapper(real_open(path, mode))

    monkeypatch.setattr(
        app_metrics,
        "open",
        fake_open,
        raising=False,
    )
    popen_calls = []

    class FakePopen:
        returncode = 0

        def __init__(self, args, **kwargs):
            popen_calls.append((args, kwargs))

        def communicate(self, data):
            assert data == b"rotated-value"
            return (b"apiVersion: v1\nkind: Secret\n", b"")

    applied = []
    monkeypatch.setattr(app_metrics.subprocess, "Popen", FakePopen)
    monkeypatch.setattr(
        app_metrics.subprocess,
        "run",
        lambda args, **kwargs: applied.append((args, kwargs))
        or argparse.Namespace(returncode=0),
    )

    app_metrics.install_secret(cfg)

    assert open_calls == [(str(tty), "r+")]
    assert popen_calls[0][0] == [
        "kubectl",
        "-n",
        "tokenplace",
        "create",
        "secret",
        "generic",
        cfg["secret"]["name"],
        f"--from-file={cfg['secret']['key']}=/dev/stdin",
        "--dry-run=client",
        "-o",
        "yaml",
    ]
    assert applied[0][0] == ["kubectl", "apply", "-f", "-"]
    assert applied[0][1]["input"] == b"apiVersion: v1\nkind: Secret\n"
    assert "rotated-value" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("argv", "delegate", "expected"),
    [
        (["validate"], "load_config", ()),
        (
            [
                "validate-render",
                "--app",
                "example",
                "--env",
                "preview",
                "--input",
                "candidate.yaml",
                "--release-namespace",
                "example-ns",
                "--release-name",
                "example-release",
            ],
            "validate_render",
            ("example", "preview", "candidate.yaml", "example-ns", "example-release"),
        ),
        (["secret-check", "--app", "example"], "check_secret", ("cfg",)),
        (["secret-install", "--app", "example"], "install_secret", ("cfg",)),
        (["verify", "--app", "example", "--env", "int"], "verify", ("example", "staging")),
    ],
)
def test_observability_app_metrics_main_dispatches_exactly(
    monkeypatch, argv, delegate, expected
):
    calls = []
    monkeypatch.setattr(app_metrics, "load_config", lambda: calls.append(()) or {})
    monkeypatch.setattr(
        app_metrics, "validate_render", lambda *args: calls.append(args)
    )
    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: "cfg")
    monkeypatch.setattr(app_metrics, "assert_context", lambda: None)
    monkeypatch.setattr(app_metrics, "check_secret", lambda cfg: calls.append((cfg,)))
    monkeypatch.setattr(app_metrics, "install_secret", lambda cfg: calls.append((cfg,)))
    monkeypatch.setattr(app_metrics, "verify", lambda app, env: calls.append((app, env)))

    assert app_metrics.main(argv) == 0
    assert calls == [expected], delegate


@pytest.mark.parametrize(
    "mode", ["validate-render", "secret-check", "secret-install", "verify"]
)
def test_observability_app_metrics_main_requires_app(mode, capsys):
    assert app_metrics.main([mode]) == 2
    assert "--app is required" in capsys.readouterr().err


def test_observability_app_metrics_main_reports_delegated_error(monkeypatch, capsys):
    monkeypatch.setattr(
        app_metrics,
        "load_config",
        lambda: app_metrics.fail("controlled validation failure", 7),
    )

    assert app_metrics.main(["validate"]) == 7
    assert capsys.readouterr().err.strip() == "ERROR: controlled validation failure"


def test_observability_app_metrics_derive_build_labels_live_deduplicates_workloads(
    monkeypatch,
):
    cfg = {
        "namespace": "example-ns",
        "derivedApplicationLabels": {
            "version": {"workload": {"kind": "Deployment", "name": "example"}},
            "revision": {"workload": {"kind": "Deployment", "name": "example"}},
        },
    }
    document = {"kind": "Deployment", "metadata": {"name": "example"}}
    kubectl_calls = []
    derived_calls = []
    monkeypatch.setattr(
        app_metrics,
        "kjson",
        lambda args: kubectl_calls.append(args) or document,
    )
    monkeypatch.setattr(
        app_metrics,
        "derive_build_labels_from_docs",
        lambda actual_cfg, docs: derived_calls.append((actual_cfg, docs)) or {"version": "v1"},
    )

    assert app_metrics.derive_build_labels_live(cfg) == {"version": "v1"}
    assert kubectl_calls == [
        ["kubectl", "-n", "example-ns", "get", "deployment", "example", "-o", "json"]
    ]
    assert derived_calls == [(cfg, [document])]


def test_observability_app_metrics_appcfg_missing_contract_is_controlled(monkeypatch):
    monkeypatch.setattr(app_metrics, "load_config", lambda: {"applications": {}})
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.appcfg("missing-app", "staging")
    assert "missing-app/staging" in str(excinfo.value)


def test_observability_app_metrics_runtime_helpers_fail_closed(monkeypatch):
    with pytest.raises(app_metrics.Error):
        app_metrics.normalize_live_env(None)
    with pytest.raises(app_metrics.Error):
        app_metrics.normalize_derived_value("safe", "unsupported")
    with pytest.raises(app_metrics.Error):
        app_metrics.promql_selector({"bad-label": "value"})

    monkeypatch.setattr(app_metrics, "run", lambda args: '{"kind":"Deployment"}')
    assert app_metrics.kjson(["kubectl"]) == {"kind": "Deployment"}
    monkeypatch.setattr(
        app_metrics,
        "kjson",
        lambda args: {"status": "success", "data": {"result": []}},
    )
    assert app_metrics.prom("/api/v1/query?query=up") == {"result": []}


def test_observability_app_metrics_load_rendered_docs_malformed_is_redacted(
    monkeypatch, tmp_path
):
    candidate = tmp_path / "candidate.yaml"
    candidate.write_text("credential-looking-render", encoding="utf-8")
    monkeypatch.setattr(
        app_metrics.subprocess,
        "run",
        lambda *args, **kwargs: argparse.Namespace(stdout="not-json"),
    )
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.load_rendered_docs(str(candidate))
    assert "rendered manifests are malformed" in str(excinfo.value)
    assert "credential-looking-render" not in str(excinfo.value)


def test_observability_app_metrics_load_rendered_docs_rejects_aliases(tmp_path):
    candidate = tmp_path / "candidate.yaml"
    candidate.write_text("first: &value secret\nsecond: *value\n", encoding="utf-8")

    with pytest.raises(app_metrics.Error, match="rendered manifests are malformed"):
        app_metrics.load_rendered_docs(str(candidate))


def test_observability_app_metrics_production_identity_uses_selected_kubeconfig(
    monkeypatch, tmp_path
):
    kubeconfig = str((tmp_path / "prod-kubeconfig").resolve())
    calls = []
    monkeypatch.setenv("KUBECONFIG", kubeconfig)
    monkeypatch.setattr(
        app_metrics,
        "run",
        lambda command: calls.append(command) or (
            "sugar-prod\n" if command[:3] == ["kubectl", "config", "current-context"] else ""
        ),
    )

    app_metrics.assert_production_context()

    assert calls[-1] == [
        app_metrics.sys.executable,
        str(app_metrics.ROOT / "scripts" / "cluster_identity.py"),
        "assert",
        "--kubeconfig",
        kubeconfig,
        "--env",
        "prod",
    ]


class _AppMetricsFakeTty:
    def __init__(self, is_tty=True):
        self.is_tty = is_tty

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def isatty(self):
        return self.is_tty

    def readable(self):
        return True

    def writable(self):
        return True


@pytest.mark.parametrize("tty_result", [_AppMetricsFakeTty(False)])
def test_observability_app_metrics_install_secret_rejects_bad_controlling_terminal(
    monkeypatch, capsys, tty_result
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: True)

    def fake_open(*args):
        if isinstance(tty_result, BaseException):
            raise tty_result
        return tty_result

    monkeypatch.setattr(app_metrics, "open", fake_open, raising=False)
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.install_secret(cfg)
    combined = capsys.readouterr().out + capsys.readouterr().err + str(excinfo.value)
    assert "controlling terminal is required" in combined
    assert "private tty" not in combined


def test_observability_app_metrics_install_secret_falls_back_to_tty_stdin(
    monkeypatch, tmp_path, ensure_just_available
):
    credential = "pty-fallback-sentinel"
    command_log = tmp_path / "kubectl.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    _write_executable(
        bin_dir / "kubectl",
        f"""#!/usr/bin/env python3
import json
import sys

args = sys.argv[1:]
with open({str(command_log)!r}, "a", encoding="utf-8") as stream:
    stream.write(json.dumps(args) + "\\n")
if args == ["config", "current-context"]:
    print("sugar-staging")
elif "create" in args:
    value = sys.stdin.buffer.read()
    if not value:
        raise SystemExit(1)
    sys.stdout.buffer.write(b"apiVersion: v1\\nkind: Secret\\n")
elif args == ["apply", "-f", "-"]:
    if b"kind: Secret" not in sys.stdin.buffer.read():
        raise SystemExit(1)
else:
    raise SystemExit(1)
""",
    )
    env = os.environ.copy()
    env["PATH"] = f"{bin_dir}{os.pathsep}{env['PATH']}"
    env["SUGARKUBE_APP_METRICS_TTY"] = str(tmp_path / "unavailable-tty")
    master, slave = pty.openpty()
    process = subprocess.Popen(
        [
            str(ensure_just_available),
            "observability-app-metrics-secret-install",
            "app=tokenplace",
            "env=staging",
        ],
        cwd=REPO_ROOT,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        start_new_session=True,
    )
    os.close(slave)
    output = bytearray()
    prompt_seen = False
    try:
        deadline = time.monotonic() + 10
        while process.poll() is None and time.monotonic() < deadline:
            readable, _, _ = select.select([master], [], [], 0.1)
            if readable:
                try:
                    output.extend(os.read(master, 4096))
                except OSError:
                    break
                if b"input hidden" in output:
                    os.write(master, credential.encode() + b"\n")
                    prompt_seen = True
                    break
        if not prompt_seen:
            pytest.fail(
                "credential prompt was not observed before timeout: "
                + output.decode(errors="replace")
            )
        process.wait(timeout=10)
        while select.select([master], [], [], 0)[0]:
            try:
                output.extend(os.read(master, 4096))
            except OSError:
                break
    finally:
        os.close(master)
        if process.poll() is None:
            process.kill()
            process.wait()

    assert process.returncode == 0, output.decode(errors="replace")
    assert command_log.exists(), output.decode(errors="replace")
    commands = command_log.read_text(encoding="utf-8")
    assert "create" in commands and '["apply", "-f", "-"]' in commands
    assert credential not in output.decode(errors="replace")
    assert credential not in commands


def test_observability_app_metrics_install_secret_rejects_getpass_echo_fallback(
    monkeypatch, capsys
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    credential = "credential-looking-value"
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(app_metrics.sys.stdin, "readable", lambda: True)
    monkeypatch.setattr(
        app_metrics,
        "open",
        lambda *args: (_ for _ in ()).throw(OSError("no controlling terminal")),
        raising=False,
    )

    def insecure_getpass(*args, **kwargs):
        warnings.warn("input may be echoed", getpass.GetPassWarning)
        return credential

    import getpass

    monkeypatch.setattr(getpass, "getpass", insecure_getpass)
    monkeypatch.setattr(
        app_metrics.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("Secret rendering must not be attempted"),
    )

    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.install_secret(cfg)

    captured = capsys.readouterr()
    combined = captured.out + captured.err + str(excinfo.value)
    assert "credential prompt failed (details redacted)" in combined
    assert credential not in combined


@pytest.mark.parametrize(
    "prompt_failure", [OSError, EOFError, io.UnsupportedOperation]
)
def test_observability_app_metrics_install_secret_stdin_prompt_failures_are_redacted(
    monkeypatch, capsys, prompt_failure
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    private_tty = "/private/controlling-terminal"
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(app_metrics.sys.stdin, "readable", lambda: True)
    monkeypatch.setattr(
        app_metrics,
        "open",
        lambda *args: (_ for _ in ()).throw(OSError("no controlling terminal")),
        raising=False,
    )
    monkeypatch.setattr(
        "getpass.getpass",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            prompt_failure(f"cannot read {private_tty}")
        ),
    )
    monkeypatch.setattr(
        app_metrics.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("Secret rendering must not be attempted"),
    )
    monkeypatch.setattr(
        app_metrics.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("kubectl apply must not be attempted"),
    )

    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.install_secret(cfg)

    captured = capsys.readouterr()
    combined = captured.out + captured.err + str(excinfo.value)
    assert str(excinfo.value) == "ERROR: credential prompt failed (details redacted)"
    assert "Traceback" not in combined
    assert private_tty not in combined


def test_observability_app_metrics_install_secret_stdin_prompt_preserves_ctrl_c(
    monkeypatch
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    interrupt = KeyboardInterrupt()
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(app_metrics.sys.stdin, "readable", lambda: True)
    monkeypatch.setattr(
        app_metrics,
        "open",
        lambda *args: (_ for _ in ()).throw(OSError("no controlling terminal")),
        raising=False,
    )
    monkeypatch.setattr(
        "getpass.getpass",
        lambda *args, **kwargs: (_ for _ in ()).throw(interrupt),
    )
    monkeypatch.setattr(
        app_metrics.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("Secret rendering must not be attempted"),
    )
    monkeypatch.setattr(
        app_metrics.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("kubectl apply must not be attempted"),
    )

    with pytest.raises(KeyboardInterrupt) as excinfo:
        app_metrics.install_secret(cfg)

    assert excinfo.value is interrupt


def test_observability_app_metrics_install_secret_prompt_write_failure_is_redacted(
    monkeypatch, capsys
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    credential = "credential-looking-value"
    private_tty = "/private/controlling-terminal"
    monkeypatch.setenv("SUGARKUBE_APP_METRICS_TTY", private_tty)
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: True)

    class PromptWriteFailure(_AppMetricsFakeTty):
        def write(self, value):
            raise io.UnsupportedOperation(f"cannot write {private_tty} {credential}")

        def flush(self):
            raise AssertionError("flush must not follow a failed write")

    def fake_getpass(prompt, stream):
        stream.write(prompt)
        stream.flush()
        return credential

    monkeypatch.setattr(app_metrics, "open", lambda *args: PromptWriteFailure(), raising=False)
    monkeypatch.setattr("getpass.getpass", fake_getpass)
    monkeypatch.setattr(
        app_metrics.subprocess,
        "Popen",
        lambda *args, **kwargs: pytest.fail("Secret rendering must not be attempted"),
    )
    monkeypatch.setattr(
        app_metrics.subprocess,
        "run",
        lambda *args, **kwargs: pytest.fail("kubectl apply must not be attempted"),
    )

    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.install_secret(cfg)

    captured = capsys.readouterr()
    combined = captured.out + captured.err + str(excinfo.value)
    assert "credential prompt failed (details redacted)" in combined
    assert "Traceback" not in combined
    assert private_tty not in combined
    assert credential not in combined


@pytest.mark.parametrize("credential", ["", "credential-looking-value\n", "credential-looking-value\0"])
def test_observability_app_metrics_install_secret_rejects_invalid_hidden_input(
    monkeypatch, capsys, credential
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(app_metrics, "open", lambda *args: _AppMetricsFakeTty(), raising=False)
    monkeypatch.setattr("getpass.getpass", lambda *args, **kwargs: credential)
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.install_secret(cfg)
    combined = capsys.readouterr().out + capsys.readouterr().err + str(excinfo.value)
    assert "credential is invalid" in combined
    if credential:
        assert credential not in combined


@pytest.mark.parametrize("failure", ["render", "apply"])
def test_observability_app_metrics_install_secret_subprocess_failures_are_redacted(
    monkeypatch, capsys, failure
):
    cfg = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))["applications"][
        "tokenplace"
    ]["environments"]["staging"]
    credential = "credential-looking-value"
    monkeypatch.setattr(app_metrics.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(app_metrics, "open", lambda *args: _AppMetricsFakeTty(), raising=False)
    monkeypatch.setattr("getpass.getpass", lambda *args, **kwargs: credential)

    class FailedRender:
        returncode = int(failure == "render")

        def __init__(self, args, **kwargs):
            assert args[0:4] == ["kubectl", "-n", cfg["namespace"], "create"]

        def communicate(self, value):
            assert value == credential.encode()
            return b"credential-looking-rendered-secret", b""

    monkeypatch.setattr(app_metrics.subprocess, "Popen", FailedRender)
    monkeypatch.setattr(
        app_metrics.subprocess,
        "run",
        lambda args, **kwargs: argparse.Namespace(returncode=int(failure == "apply")),
    )
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.install_secret(cfg)
    combined = capsys.readouterr().out + capsys.readouterr().err + str(excinfo.value)
    assert "failed" in combined
    assert credential not in combined
    assert "credential-looking-rendered-secret" not in combined


@pytest.mark.parametrize(
    ("mutator", "message"),
    [
        (lambda d: d.update({"schemaVersion": 2}), "schemaVersion"),
        (lambda d: d.update({"applications": []}), "applications"),
        (
            lambda d: d["applications"]["tokenplace"]["environments"].update(
                {"development": {}}
            ),
            "environment is unsupported",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"][
                "staging"
            ].update({"expectedTargetCount": 0}),
            "positive integer",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "serviceMonitor"
            ].update({"interval": "0s"}),
            "malformed",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "retries"
            ].update({"attempts": 0}),
            "bounded integers",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "allowedApplicationLabels"
            ].update({"bad": []}),
            "nonempty unique",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "derivedApplicationLabels"
            ]["version"].update({"normalizer": "regex"}),
            "unsupported",
        ),
    ],
)
def test_observability_app_metrics_inventory_validation_failures_are_controlled(
    mutator, message
):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    mutator(doc)
    with pytest.raises(SystemExit) as excinfo:
        app_metrics.validate_inventory(doc)
    assert message in str(excinfo.value)


@pytest.mark.parametrize("normalizer", [[], {}])
def test_observability_app_metrics_inventory_rejects_non_string_normalizers(
    normalizer,
):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"]["tokenplace"]["environments"]["staging"][
        "derivedApplicationLabels"
    ]["version"]["normalizer"] = normalizer

    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.validate_inventory(doc)

    assert excinfo.value.code == 2
    assert str(excinfo.value) == "ERROR: derived normalizer is unsupported"
    assert str(normalizer) not in str(excinfo.value)


def test_observability_app_metrics_inventory_accepts_colon_metric_family():
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"]["tokenplace"]["environments"]["staging"][
        "requiredMetricFamilies"
    ].append("namespace:metric_total")
    app_metrics.validate_inventory(doc)


def test_observability_app_metrics_url_and_k8s_label_valid_helpers_accept_safe_values():
    for url in (
        "https://example.com/metrics",
        "https://127.0.0.1:8443/metrics",
        "https://[2001:db8::1]:443/metrics",
    ):
        app_metrics.public_metrics_url(url)
    app_metrics.k8s_label_key("example.com/component", "label key")
    app_metrics.k8s_label_key("a." * 125 + "a/name", "label key")


@pytest.mark.parametrize(
    ("mutator", "message"),
    [
        (lambda d: d.pop("applications"), "missing required keys"),
        (
            lambda d: d["applications"]["tokenplace"].pop("environments"),
            "missing required keys",
        ),
        (
            lambda d: d["applications"]["tokenplace"].update({"environments": []}),
            "nonempty object",
        ),
        (
            lambda d: d["applications"]["tokenplace"].update({"environments": {}}),
            "nonempty object",
        ),
        (lambda d: d.update({"schemaVersion": True}), "schemaVersion"),
        (lambda d: d.update({"schemaVersion": 1.0}), "schemaVersion"),
        (
            lambda d: d["applications"]["tokenplace"]["environments"][
                "staging"
            ].update({"expectedTargetCount": True}),
            "positive integer",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"expectedUnauthenticatedStatus": True}),
            "public status",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "retries"
            ].update({"attempts": True}),
            "bounded integer",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "serviceMonitor"
            ]["authorization"].update({"type": "Basic"}),
            "Bearer",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "serviceMonitor"
            ]["authorization"]["credentials"].update({"name": "other-secret"}),
            "match the declared credential reference",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "targetLabels"
            ].pop("namespace"),
            "targetLabels must contain exactly",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "targetLabels"
            ].update({"app": "wrong"}),
            "targetLabels must match application",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "targetLabels"
            ].update({"namespace": "wrong"}),
            "targetLabels must match ServiceMonitor",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "allowedApplicationLabels"
            ].update({"app": ["other"]}),
            "targetLabels and allowed label enums",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"url": "https://user@example.com/metrics"}),
            "https /metrics URL",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"url": "https:///metrics"}),
            "https /metrics URL",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"url": "https://example.com:bad/metrics"}),
            "https /metrics URL",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"url": "https://example.com/metrics?debug=true"}),
            "https /metrics URL",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"url": "https://bad host.example/metrics"}),
            "https /metrics URL",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"url": "https://-bad.example/metrics"}),
            "https /metrics URL",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"url": "https://" + "a" * 64 + ".example/metrics"}),
            "https /metrics URL",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "publicMetrics"
            ].update({"url": "https://example.com:0/metrics"}),
            "https /metrics URL",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "serviceMonitor"
            ]["selectorMatchLabels"].update({"bad/key/extra": "tokenplace"}),
            "Kubernetes label key",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "serviceMonitor"
            ]["selectorMatchLabels"].update(
                {("a" * 64) + ".example/name": "tokenplace"}
            ),
            "Kubernetes label key",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "allowedApplicationLabels"
            ].update({"bad-label": ["ok"]}),
            "Prometheus label name",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"].update(
                {"requiredMetricFamilies": [["unhashable"]]}
            ),
            "requiredMetricFamilies",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"].update(
                {"requiredMetricFamilies": ["bad-metric"]}
            ),
            "Prometheus metric name",
        ),
        (
            lambda d: d["applications"]["tokenplace"]["environments"]["staging"][
                "forbiddenApplicationLabels"
            ].append("app"),
            "forbidden labels conflict",
        ),
    ],
)
def test_observability_app_metrics_strict_inventory_boundaries_are_controlled(
    mutator, message
):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    mutator(doc)
    with pytest.raises(app_metrics.Error) as excinfo:
        app_metrics.validate_inventory(doc)
    assert message in str(excinfo.value)


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda cfg: cfg["serviceMonitor"].update(targetLabels={}), "must be an array"),
        (
            lambda cfg: cfg["serviceMonitor"].update(
                targetLabels=[*cfg["serviceMonitor"]["targetLabels"], cfg["serviceMonitor"]["targetLabels"][0]]
            ),
            "nonempty unique",
        ),
        (lambda cfg: cfg.update(transferredTargetLabels=[]), "must be an object"),
        (
            lambda cfg: cfg.update(transferredTargetLabels={"bad-label": "value"}),
            "Prometheus label name",
        ),
        (
            lambda cfg: cfg.update(transferredTargetLabels={"valid_label": ""}),
            "nonempty string",
        ),
        (
            lambda cfg: cfg["transferredTargetLabels"].update(dspace_dev_cluster="wrong"),
            "contracts must be exact",
        ),
        (lambda cfg: cfg.update(metadataOnlyMetricFamilies=[]), "must be an object"),
        (
            lambda cfg: cfg.update(metadataOnlyMetricFamilies={"bad-metric": "counter"}),
            "Prometheus metric name",
        ),
        (
            lambda cfg: cfg.update(metadataOnlyMetricFamilies={"not_required_total": "counter"}),
            "contract is invalid",
        ),
        (
            lambda cfg: cfg.update(
                metadataOnlyMetricFamilies={"dspace_dchat_requests_total": "info"}
            ),
            "contract is invalid",
        ),
    ],
    ids=[
        "target-labels-not-array",
        "target-labels-duplicate",
        "transferred-not-object",
        "transferred-malformed-name",
        "transferred-malformed-value",
        "transferred-drift",
        "metadata-not-object",
        "metadata-malformed-family",
        "metadata-non-required-family",
        "metadata-unsupported-type",
    ],
)
def test_dspace_staging_new_inventory_contract_branches(mutation, message):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    mutation(doc["applications"]["dspace"]["environments"]["staging"])
    with pytest.raises(app_metrics.Error, match=message):
        app_metrics.validate_inventory(doc)


@pytest.mark.parametrize(
    ("app", "env", "field", "value"),
    [
        ("tokenplace", "staging", "transferredTargetLabels", {"label": "value"}),
        ("tokenplace", "staging", "metadataOnlyMetricFamilies", {"tokenplace_build_info": "gauge"}),
        ("dspace", "prod", "transferredTargetLabels", {"label": "value"}),
        ("dspace", "prod", "metadataOnlyMetricFamilies", {"dspace_build_info": "gauge"}),
    ],
)
def test_inventory_rejects_transfer_or_metadata_contract_outside_dspace_staging(
    app, env, field, value
):
    doc = json.loads(APP_METRICS_CONFIG.read_text(encoding="utf-8"))
    doc["applications"][app]["environments"][env][field] = value
    with pytest.raises(app_metrics.Error, match="contracts"):
        app_metrics.validate_inventory(doc)


def _dspace_staging_chart_like_service_monitor() -> str:
    target_labels = "\n".join(
        f"    - {label}" for label in app_metrics.DSPACE_STAGING_TARGET_LABELS
    )
    return (
        _dspace_303_chart_like_service_monitor()
        .replace("  endpoints:\n", f"  targetLabels:\n{target_labels}\n  endpoints:\n")
        .replace("dspace-prod-metrics-token", "dspace-staging-metrics-token")
        .replace("replacement: prod", "replacement: staging")
        .replace("replacement: sugarkube-prod", "replacement: sugarkube-int")
    )


def test_dspace_staging_render_accepts_exact_ordered_transferred_target_labels(tmp_path: Path):
    rendered = tmp_path / "rendered.yaml"
    rendered.write_text(_dspace_staging_chart_like_service_monitor(), encoding="utf-8")
    app_metrics.validate_render("dspace", "staging", str(rendered), "dspace")


@pytest.mark.parametrize(
    "mutation",
    [
        lambda labels: [labels[1], labels[0], *labels[2:]],
        lambda labels: labels[:-1],
        lambda labels: [*labels, labels[-1]],
        lambda labels: [*labels, "example.dev/unexpected"],
    ],
    ids=["reordered", "missing", "duplicate", "extra"],
)
def test_dspace_staging_render_rejects_inexact_target_labels(tmp_path: Path, mutation):
    rendered = tmp_path / "rendered.yaml"
    manifest = _dspace_staging_chart_like_service_monitor()
    original = "\n".join(
        f"    - {label}" for label in app_metrics.DSPACE_STAGING_TARGET_LABELS
    )
    replacement = "\n".join(
        f"    - {label}" for label in mutation(app_metrics.DSPACE_STAGING_TARGET_LABELS)
    )
    rendered.write_text(manifest.replace(original, replacement), encoding="utf-8")
    with pytest.raises(app_metrics.Error, match="targetLabels mismatch"):
        app_metrics.validate_render("dspace", "staging", str(rendered), "dspace")


def test_dspace_transferred_labels_require_all_exact_values_and_reject_unlisted_labels():
    cfg = app_metrics.appcfg("dspace", "staging")
    labels = {"__name__": "dspace_instrumentation_up", **cfg["transferredTargetLabels"]}
    app_metrics.validate_metric_labels(cfg, labels)
    for label in cfg["transferredTargetLabels"]:
        missing = dict(labels)
        del missing[label]
        with pytest.raises(app_metrics.Error, match="transferred target metric label mismatch"):
            app_metrics.validate_metric_labels(cfg, missing)
    wrong = dict(labels)
    wrong["dspace_dev_cluster"] = "wrong"
    with pytest.raises(app_metrics.Error, match="transferred target metric label mismatch"):
        app_metrics.validate_metric_labels(cfg, wrong)
    with pytest.raises(app_metrics.Error, match="unbounded application metric label"):
        app_metrics.validate_metric_labels(cfg, labels | {"dspace_dev_unlisted": "value"})
    with pytest.raises(app_metrics.Error, match="label enum mismatch"):
        app_metrics.validate_metric_labels(cfg, labels | {"method": "TRACE"})
    forbidden_cfg = json.loads(json.dumps(cfg))
    forbidden_cfg["allowedApplicationLabels"]["authorization"] = ["redacted"]
    with pytest.raises(app_metrics.Error, match="forbidden application metric label"):
        app_metrics.validate_metric_labels(
            forbidden_cfg, labels | {"authorization": "redacted"}
        )


@pytest.mark.parametrize(
    "metric",
    ["dspace_dchat_requests_total", "dspace_dependency_requests_total"],
)
def test_dspace_zero_series_capable_families_prefer_samples(monkeypatch, metric):
    cfg = app_metrics.appcfg("dspace", "staging")
    labels = {"__name__": metric, **cfg["transferredTargetLabels"]}
    paths = []

    def fake_prom(path):
        paths.append(path)
        queried = app_metrics.urllib.parse.unquote(path.rsplit("query=", 1)[-1]).split(
            "{", 1
        )[0]
        result = [{"metric": labels}] if queried == metric else []
        return {"resultType": "vector", "result": result}

    monkeypatch.setattr(app_metrics, "prom", fake_prom)
    assert metric in app_metrics.query_required_families(cfg, {})
    assert not any("metadata" in path for path in paths)

    for changed in (next(iter(cfg["transferredTargetLabels"])), "dspace_dev_cluster"):
        invalid = dict(labels)
        if changed == "dspace_dev_cluster":
            invalid[changed] = "wrong"
        else:
            del invalid[changed]
        monkeypatch.setattr(
            app_metrics,
            "prom",
            lambda path, invalid=invalid: {
                "resultType": "vector",
                "result": [{"metric": invalid}],
            },
        )
        with pytest.raises(app_metrics.Error, match="transferred target metric label mismatch"):
            app_metrics.query_required_families(cfg, {})


@pytest.mark.parametrize(
    "mutation",
    [
        lambda labels: [labels[1], labels[0], *labels[2:]],
        lambda labels: labels[:-1],
        lambda labels: [*labels, labels[-1]],
        lambda labels: [*labels, "example.dev/unexpected"],
    ],
    ids=["reordered", "missing", "duplicate", "extra"],
)
def test_dspace_live_verifier_rejects_inexact_target_labels_before_queries(
    monkeypatch, mutation
):
    cfg = app_metrics.appcfg("dspace", "staging")
    spec = {
        "selector": {"matchLabels": cfg["serviceMonitor"]["selectorMatchLabels"]},
        "targetLabels": mutation(cfg["serviceMonitor"]["targetLabels"]),
        "endpoints": [{
            "path": cfg["serviceMonitor"]["path"],
            "interval": cfg["serviceMonitor"]["interval"],
            "scrapeTimeout": cfg["serviceMonitor"]["scrapeTimeout"],
            "bearerTokenSecret": cfg["secret"],
            "relabelings": cfg["serviceMonitor"]["relabelings"],
        }],
    }
    monkeypatch.setattr(app_metrics, "appcfg", lambda app, env: cfg)
    monkeypatch.setattr(app_metrics, "assert_context", lambda: None)
    monkeypatch.setattr(app_metrics, "check_secret", lambda cfg: None)
    monkeypatch.setattr(app_metrics, "derive_build_labels_live", lambda cfg: {})
    monkeypatch.setattr(app_metrics, "kjson", lambda args: {"spec": spec})
    monkeypatch.setattr(
        app_metrics, "prom", lambda path: pytest.fail(f"unexpected metric query: {path}")
    )
    with pytest.raises(app_metrics.Error, match="ServiceMonitor targetLabels mismatch"):
        app_metrics.verify("dspace", "staging")


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([], "exact scrape targets"),
        ("wrong-family", "exact metric family"),
        ("wrong-type", "metric type mismatch"),
        ("malformed-label", "exact scrape targets"),
        ("non-dict-entry", "structurally invalid"),
        ("wrong-target-set", "exact scrape targets"),
        ("conflicting-types", "metric type mismatch"),
    ],
)
def test_metadata_only_family_validation_fails_closed(monkeypatch, entries, message):
    cfg = app_metrics.appcfg("dspace", "staging")
    target_labels = [
        cfg["targetLabels"] | {"instance": "10.0.0.1:8080"},
        cfg["targetLabels"] | {"instance": "10.0.0.2:8080"},
    ]
    targets = [{"labels": labels} for labels in target_labels]
    response = [
        {
            "target": dict(labels),
            "type": "counter",
        }
        for labels in target_labels
    ]
    if entries == "wrong-family":
        for entry in response:
            entry["metric"] = "other_total"
    elif entries == "wrong-type":
        for entry in response:
            entry["type"] = "gauge"
    elif entries == "malformed-label":
        response[0]["target"]["instance"] = ["unhashable"]
    elif entries == "non-dict-entry":
        response[0] = "malformed"
    elif entries == "wrong-target-set":
        response[1]["target"] = dict(response[0]["target"])
    elif entries == "conflicting-types":
        response[1]["type"] = "gauge"
    else:
        response = entries
    monkeypatch.setattr(app_metrics, "prom", lambda path, expected_data_type=dict: response)
    with pytest.raises(app_metrics.Error, match=message):
        app_metrics.metadata_declares_family(
            cfg, targets, "dspace_dchat_requests_total", "counter"
        )


def test_metadata_only_family_uses_verified_target_scoped_metadata(monkeypatch):
    cfg = app_metrics.appcfg("dspace", "staging")
    target_labels = [
        cfg["targetLabels"] | {"instance": "10.0.0.1:8080"},
        cfg["targetLabels"] | {"instance": "10.0.0.2:8080"},
    ]
    targets = [{"labels": labels} for labels in target_labels]
    paths = []

    def fake_prom(path, expected_data_type=dict):
        paths.append(path)
        assert expected_data_type is list
        return [
            {
                "target": dict(labels),
                "type": "counter",
            }
            for labels in target_labels
        ]

    monkeypatch.setattr(app_metrics, "prom", fake_prom)
    assert app_metrics.metadata_declares_family(
        cfg, targets, "dspace_dchat_requests_total", "counter"
    )
    assert paths[0].startswith("/api/v1/targets/metadata?")
    query = app_metrics.urllib.parse.parse_qs(paths[0].split("?", 1)[1])
    assert query == {
        "match_target": [app_metrics.promql_selector(cfg["targetLabels"])],
        "metric": ["dspace_dchat_requests_total"],
    }


def test_metadata_only_family_accepts_list_at_real_prom_boundary(monkeypatch):
    cfg = app_metrics.appcfg("dspace", "staging")
    target_labels = [
        cfg["targetLabels"] | {"instance": "10.0.0.1:8080"},
        cfg["targetLabels"] | {"instance": "10.0.0.2:8080"},
    ]
    entries = [
        {
            "target": dict(labels),
            "type": "counter",
        }
        for labels in target_labels
    ]
    monkeypatch.setattr(
        app_metrics,
        "kjson",
        lambda args: {"status": "success", "data": entries},
    )

    assert app_metrics.metadata_declares_family(
        cfg,
        [{"labels": labels} for labels in target_labels],
        "dspace_dchat_requests_total",
        "counter",
    )


@pytest.mark.parametrize("path", ["/api/v1/query?query=up", "/api/v1/targets"])
def test_prom_dict_endpoints_reject_list_data(monkeypatch, path):
    monkeypatch.setattr(
        app_metrics, "kjson", lambda args: {"status": "success", "data": []}
    )

    with pytest.raises(app_metrics.Error, match="structurally invalid"):
        app_metrics.prom(path)


def test_non_opted_in_missing_family_remains_missing(monkeypatch):
    cfg = app_metrics.appcfg("tokenplace", "staging")
    cfg = json.loads(json.dumps(cfg))
    cfg["retries"] = {"attempts": 1, "delaySeconds": 1}
    metadata_queries = []

    def fake_prom(path):
        if path == "/api/v1/targets":
            return {"activeTargets": [{
                "health": "up",
                "scrapePool": "serviceMonitor/tokenplace/tokenplace/0",
                "labels": cfg["targetLabels"],
                "discoveredLabels": {},
            }]}
        if "metadata" in path:
            metadata_queries.append(path)
        return {"resultType": "vector", "result": []}

    _verify_base(monkeypatch, cfg, fake_prom)
    with pytest.raises(app_metrics.Error, match="required metric family missing"):
        app_metrics.verify("tokenplace", "staging")
    assert metadata_queries == []


@pytest.mark.parametrize("env", ["dev", "staging", "prod"])
def test_gitshelves_example_config_resolves_all_environments(env: str) -> None:
    result = subprocess.run(
        ["python3", "scripts/app_config.py", "json", "--app", "gitshelves", "--env", env],
        cwd=REPO_ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert '"SUGARKUBE_CHART": "oci://ghcr.io/futuroptimist/charts/gitshelves"' in result.stdout
    assert f'"SUGARKUBE_ENV": "{env}"' in result.stdout


def test_gitshelves_values_and_pins_are_safe_and_exact() -> None:
    paths = [REPO_ROOT / f"docs/examples/gitshelves.values.{env}.yaml" for env in ("dev", "staging", "prod")]
    dev, staging, prod = [path.read_text(encoding="utf-8") for path in paths]
    combined = "\n".join((dev, staging, prod)).lower()
    assert "repository: ghcr.io/futuroptimist/gitshelves" in dev
    assert "tag: main-REPLACE_SHORTSHA" in dev
    assert "host: staging.gitshelves.com" in staging
    assert "secretName: gitshelves-staging-tls" in staging
    assert "- staging.gitshelves.com" in staging
    assert "host: gitshelves.com" in prod
    assert "secretName: gitshelves-prod-tls" in prod
    assert "- gitshelves.com" in prod
    assert "letsencrypt-production" in staging and "letsencrypt-production" in prod
    assert (REPO_ROOT / "docs/apps/gitshelves.version").read_text().splitlines()[-1] == "0.1.0"
    assert not [line for line in (REPO_ROOT / "docs/apps/gitshelves.prod.tag").read_text().splitlines() if line.strip() and not line.lstrip().startswith("#")]
    for forbidden in ("secretkeyref", "kind: secret", "persistence:", "persistentvolumeclaim", "database", "queue:"):
        assert forbidden not in combined


@pytest.mark.usefixtures("ensure_just_available")
def test_app_verify_print_only_gitshelves_paths(generic_app_stub_env: dict[str, str]) -> None:
    result = _run_just(["app-verify", "app=gitshelves", "env=staging", "print_only=1"], generic_app_stub_env)
    assert result.returncode == 0, result.stderr + result.stdout
    assert result.stdout.splitlines() == [
        "curl -fsS https://example.test/",
        "curl -fsS https://example.test/healthz",
        "curl -fsS https://example.test/livez",
    ]


@pytest.mark.parametrize("tag", ["latest", "main", "main-latest", "staging", "v1.2.3"])
def test_gitshelves_generic_deploy_rejects_moving_tags(tag: str, generic_app_stub_env: dict[str, str]) -> None:
    result = _run_just(["app-deploy", "app=gitshelves", "env=staging", f"tag={tag}"], generic_app_stub_env)
    assert result.returncode != 0
    assert "mutable tag" in (result.stderr + result.stdout).lower()


@pytest.mark.parametrize(
    "host",
    [
        "example.test",
        "localhost",
        "staging.token.place",
        "xn--bcher-kva.test",
        "*.example.test",
        "a" * 63 + ".test",
        ".".join(["a" * 63] * 3 + ["a" * 61]),
        "",
    ],
)
def test_ingress_host_supported_dns_names(host: str, tmp_path: Path) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(json.dumps({"ingress": {"host": host}}))
    assert app_chart.expected_ingress_host((str(values),), "") == host
    assert app_chart.expected_ingress_host((), host) == host


@pytest.mark.parametrize(
    "host",
    [
        "$(printf K053)",
        "`printf K053`",
        "example.test;true",
        "a\nb.test",
        "example.test,other=value",
        "https://example.test",
        "example.test:443",
        "[::1]",
        "127.0.0.1",
        "Example.test",
        "example.test.",
        "-a.test",
        "a-.test",
        "a..test",
        "a_b.test",
        "*.*.test",
        "a" * 64 + ".test",
        ".".join(["a" * 63] * 4),
    ],
)
def test_ingress_host_rejected_from_values_and_override(host: str, tmp_path: Path) -> None:
    values = tmp_path / "values.yaml"
    values.write_text(json.dumps({"ingress": {"enabled": True, "host": host}}))
    for paths, explicit in [((str(values),), ""), ((), host)]:
        with pytest.raises(ValueError, match="ingress.host must be a lowercase DNS"):
            app_chart.expected_ingress_host(paths, explicit)


@pytest.mark.parametrize("recipe", ["_helm-oci-deploy", "helm-oci-install", "helm-oci-upgrade"])
@pytest.mark.parametrize(
    "payload",
    [
        "$(printf K053_EXECUTED >&2)",
        "`printf K053_EXECUTED >&2`",
        '"; printf K053_EXECUTED >&2; #',
        "'; printf K053_EXECUTED >&2; #",
        "literal 'quote' and \\\nbackslash $HOME ; & | ( )",
    ],
)
def test_helm_transport_preserves_description_as_data(
    recipe: str, payload: str, generic_app_stub_env: dict[str, str], tmp_path: Path
) -> None:
    env = generic_app_stub_env.copy()
    helm = tmp_path / "bin" / "helm"
    original = helm.with_name("helm-stub")
    helm.rename(original)
    argv_log = tmp_path / "argv.jsonl"
    values_path = tmp_path / "values 'quoted' $(printf K053_EXECUTED).yaml"
    values_path.write_text("{}\n")
    version_path = tmp_path / "version 'quoted' $(printf K053_EXECUTED).txt"
    version_path.write_text("1.2.3\n")
    _write_executable(
        helm,
        f"""#!{sys.executable}
import json, os, sys
with open({str(argv_log)!r}, "a") as log:
    log.write(json.dumps(sys.argv[1:]) + "\\n")
os.execv({str(original)!r}, [{str(original)!r}, *sys.argv[1:]])
""",
    )
    result = _run_just(
        [
            recipe,
            "tokenplace",
            "tokenplace",
            "oci://ghcr.io/futuroptimist/charts/tokenplace",
            str(values_path),
            "",
            "",
            str(version_path),
            "main-deadbee",
            "",
            "int",
            payload,
            "tokenplace",
        ],
        env,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    calls = [json.loads(line) for line in argv_log.read_text().splitlines()]
    upgrade = next(call for call in calls if call[0] == "upgrade")
    assert upgrade[upgrade.index("--description") + 1] == payload
    assert upgrade[upgrade.index("-f") + 1] == str(values_path)
    assert upgrade[upgrade.index("--version") + 1] == "1.2.3"
    assert "K053_EXECUTED\n" not in result.stderr


@pytest.mark.parametrize("recipe", ["_helm-oci-deploy", "helm-oci-install", "helm-oci-upgrade"])
def test_helm_transport_rejects_host_before_external_commands(
    recipe: str, generic_app_stub_env: dict[str, str]
) -> None:
    env = generic_app_stub_env
    result = _run_just(
        [
            recipe,
            "release=tokenplace",
            "namespace=tokenplace",
            "chart=oci://ghcr.io/futuroptimist/charts/tokenplace",
            "host=$(printf K053_EXECUTED >&2)",
            "env=staging",
            "tag=main-deadbee",
        ],
        env,
    )
    assert result.returncode != 0
    assert "ingress.host must be a lowercase DNS" in result.stderr
    assert "K053_EXECUTED\n" not in result.stderr
    assert not Path(env["HELM_LOG"]).exists()
    assert not Path(env["HELM_LOG"]).with_name("kubectl.log").exists()


def test_dotenv_shlex_decoding_is_not_a_transport_security_boundary(tmp_path: Path) -> None:
    from scripts.app_config import parse_dotenv, shell_emit

    config = tmp_path / "app.env"
    # No raw '$(' sequence; shlex concatenates adjacent quoted segments into one.
    config.write_text("SUGARKUBE_RELEASE=\"$\"'(printf K053_EXECUTED)'\n")
    resolved = parse_dotenv(config)
    assert resolved["SUGARKUBE_RELEASE"] == "$(printf K053_EXECUTED)"
    result = subprocess.run(
        ["bash", "-c", shell_emit(resolved) + '\nprintf "%s" "$SUGARKUBE_RELEASE"'],
        text=True,
        capture_output=True,
        check=True,
    )
    assert result.stdout == resolved["SUGARKUBE_RELEASE"]


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("recipe", ["app-deploy", "app-redeploy"])
def test_reviewed_image_survives_source_manifest_mutation(
    tmp_path: Path, generic_app_stub_env: dict[str, str], recipe: str
) -> None:
    candidate = tmp_path / "candidate.json"
    evidence = tmp_path / "final.json"
    _write_dspace_candidate(candidate, "staging")
    env = {**generic_app_stub_env, "SUGARKUBE_STUB_MUTATE_MANIFEST": str(candidate)}
    result = _run_just(
        [recipe, "dspace", "staging", "main-abcdef0", "", str(candidate), str(evidence)], env
    )
    assert result.returncode == 0, result.stderr + result.stdout
    assert json.loads(candidate.read_text())["imageDigest"] == "sha256:" + "9" * 64
    assert json.loads(evidence.read_text())["imageDigest"] == "sha256:" + "1" * 64
    commands = Path(env["HELM_LOG"]).read_text().splitlines()
    for command in commands:
        if command.startswith(("template ", "upgrade ")):
            assert "image.tag=main-abcdef0@sha256:" + "1" * 64 in command


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("recipe", ["app-deploy", "app-redeploy"])
def test_registry_retag_after_validation_cannot_change_applied_image(
    tmp_path: Path, generic_app_stub_env: dict[str, str], recipe: str
) -> None:
    candidate = tmp_path / "candidate.json"
    evidence = tmp_path / "final.json"
    _write_dspace_candidate(candidate, "staging")
    env = {**generic_app_stub_env, "SUGARKUBE_STUB_RETAG_MARKER": str(tmp_path / "retag")}
    result = _run_just(
        [recipe, "dspace", "staging", "main-abcdef0", "", str(candidate), str(evidence)], env
    )
    # Final provenance detects the registry change, while the sole mutation remains pinned.
    assert result.returncode != 0
    assert "imageDigest" in result.stderr
    commands = Path(env["HELM_LOG"]).read_text().splitlines()
    upgrades = [line for line in commands if line.startswith("upgrade ")]
    assert len(upgrades) == 1
    assert "image.tag=main-abcdef0@sha256:" + "1" * 64 in upgrades[0]
    assert not evidence.exists()
    assert Path(str(evidence) + ".reservation").exists()


@pytest.mark.usefixtures("ensure_just_available")
@pytest.mark.parametrize("recipe", ["app-deploy", "app-redeploy"])
def test_manifest_snapshot_cleanup_cannot_remove_inherited_path(
    tmp_path: Path, generic_app_stub_env: dict[str, str], recipe: str
) -> None:
    sentinel = tmp_path / "retain"
    sentinel.write_text("untouched")
    invalid = tmp_path / "invalid.json"
    invalid.write_text("{}")
    env = {**generic_app_stub_env, "runtime_proof": str(sentinel)}
    result = _run_just([recipe, "dspace", "staging", "main-abcdef0", "", str(invalid)], env)
    assert result.returncode != 0
    assert sentinel.read_text() == "untouched"
    assert not Path(env["HELM_LOG"]).exists()
