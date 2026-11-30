#!/usr/bin/env python3
"""Manage Sugarkube app Helm chart pins and deploy guardrails."""

from __future__ import annotations

import argparse
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
APP_CONTAINER_NAMES = {"tokenplace": {"tokenplace", "relay"}}
REQUIRED_ENVS = {
    "tokenplace": [
        "TOKENPLACE_IMAGE_TAG",
        "TOKENPLACE_RELEASE_VERSION",
        "TOKENPLACE_CHART_VERSION",
        "TOKENPLACE_DEPLOY_ENV",
    ]
}
OCI_CHART_DIGEST = re.compile(r"oci://([a-z0-9][a-z0-9./:_-]*[a-z0-9])@(sha256:[0-9a-f]{64})")
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
HELM_CHART_LAYER = "application/vnd.cncf.helm.chart.content.v1.tar+gzip"
MAX_OCI_MANIFEST_BYTES = 1024 * 1024
MAX_CHART_ARCHIVE_BYTES = 32 * 1024 * 1024
SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)(?:-([^+]+))?(?:\+.*)?$")


def version_file_path(path: str) -> Path:
    if not path or not path.strip():
        raise SystemExit("ERROR: --version-file must not be empty.")
    p = Path(path)
    return p if p.is_absolute() else REPO_ROOT / p


def read_pin(path: str) -> str:
    p = version_file_path(path)
    for line in p.read_text(encoding="utf-8").splitlines():
        value = line.split("#", 1)[0].strip()
        if value:
            return value
    raise SystemExit(f"ERROR: chart pin file {path} does not contain a version.")


def run(args: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(args, cwd=REPO_ROOT, capture_output=True, text=True, check=False)
    except OSError as error:
        return subprocess.CompletedProcess(args, 127, "", f"failed to launch {args[0]}: {error}")


def helm_show(chart: str, version: str) -> subprocess.CompletedProcess[str]:
    command = ["helm", "show", "chart", chart]
    if version and "@sha256:" not in chart:
        command += ["--version", version]
    return run(command)


@dataclass(frozen=True)
class ReleaseInputs:
    app: str
    env: str
    release: str
    namespace: str
    chart: str
    version: str
    values: tuple[str, ...]
    tag: str
    host: str = ""
    pull_policy: str = "Always"
    chart_origin: str = ""
    chart_archive_digest: str = ""

    def helm_template_command(self) -> list[str]:
        command = ["helm", "template", self.release, self.chart, "--namespace", self.namespace]
        if not self.chart_origin and "@sha256:" not in self.chart:
            command += ["--version", self.version]
        for value_file in self.values:
            command += ["-f", value_file]
        if self.host:
            command += ["--set", f"ingress.host={self.host}"]
        command += ["--set", f"image.tag={self.tag}"]
        if self.pull_policy:
            command += ["--set", f"image.pullPolicy={self.pull_policy}"]
        return command


def safe_yaml_documents(text: str) -> list[object]:
    """Parse JSON-compatible YAML via Psych's AST, rejecting tags and aliases."""
    ruby = r"""
require "psych"
require "json"
scanner = Psych::ScalarScanner.new(Psych::ClassLoader::Restricted.new([], []))
def convert(node, scanner)
  case node
  when Psych::Nodes::Stream then node.children.map { |child| convert(child, scanner) }
  when Psych::Nodes::Document then convert(node.root, scanner)
  when Psych::Nodes::Mapping
    pairs = node.children.each_slice(2).map do |key, value|
      [convert(key, scanner), convert(value, scanner)]
    end
    raise "duplicate YAML mapping key" if pairs.map(&:first).uniq.length != pairs.length
    pairs.to_h
  when Psych::Nodes::Sequence then node.children.map { |child| convert(child, scanner) }
  when Psych::Nodes::Scalar
    raise "unsafe YAML tag #{node.tag}" if node.tag && !node.tag.start_with?("tag:yaml.org,2002:")
    node.quoted ? node.value : scanner.tokenize(node.value)
  when Psych::Nodes::Alias then raise "YAML aliases are not allowed"
  else raise "unsupported YAML node #{node.class}"
  end
end
puts JSON.generate(convert(Psych.parse_stream(STDIN.read), scanner))
"""
    try:
        parsed = subprocess.run(
            ["ruby", "-e", ruby], input=text, capture_output=True, text=True, check=False
        )
    except OSError as error:
        raise ValueError(f"YAML parser launch failed: {error}") from error
    if parsed.returncode != 0:
        raise ValueError((parsed.stderr or "invalid YAML").strip())

    def unique_mapping(pairs: list[tuple[str, object]]) -> dict[str, object]:
        result: dict[str, object] = {}
        for key, item in pairs:
            if key in result:
                raise ValueError("duplicate YAML mapping key after JSON conversion")
            result[key] = item
        return result

    value = json.loads(parsed.stdout, object_pairs_hook=unique_mapping)
    return value if isinstance(value, list) else []


def nested_value(document: object, path: tuple[str, ...]) -> tuple[bool, object]:
    current = document
    for component in path:
        if not isinstance(current, dict) or component not in current:
            return False, None
        current = current[component]
    return True, current


def scalar(value: object) -> str:
    return "" if value is None else str(value)


def merged_values_document(values: tuple[str, ...]) -> object:
    """Resolve Helm values files in order using recursive mapping merges."""

    def merge(earlier: object, later: object) -> object:
        if not isinstance(earlier, dict) or not isinstance(later, dict):
            return later
        result = dict(earlier)
        for key, value in later.items():
            result[key] = merge(result[key], value) if key in result else value
        return result

    resolved: object = {}
    for value_file in values:
        path = Path(value_file)
        if not path.is_absolute():
            path = REPO_ROOT / path
        try:
            documents = safe_yaml_documents(path.read_text(encoding="utf-8"))
        except OSError:
            continue  # Helm reports missing/unreadable values files with the authoritative error.
        resolved = merge(resolved, documents[0] if documents else {})
    return resolved


def release_associated(
    document: dict[str, object], release: str, *, allow_name: bool = True
) -> bool:
    metadata = document.get("metadata") if isinstance(document.get("metadata"), dict) else {}
    labels = metadata.get("labels") if isinstance(metadata.get("labels"), dict) else {}
    annotations = (
        metadata.get("annotations") if isinstance(metadata.get("annotations"), dict) else {}
    )
    return (
        scalar(labels.get("app.kubernetes.io/instance")) == release
        or scalar(labels.get("release")) == release
        or scalar(annotations.get("meta.helm.sh/release-name")) == release
        or (allow_name and scalar(metadata.get("name")) == release)
    )


def contains_exact_scalar(value: object, expected: set[str]) -> bool:
    if isinstance(value, dict):
        return any(
            contains_exact_scalar(key, expected) or contains_exact_scalar(item, expected)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(contains_exact_scalar(item, expected) for item in value)
    return isinstance(value, str) and value in expected


def dspace_production_metrics_token_is_unsafe(
    document: dict[str, object], inputs: ReleaseInputs, *, metrics_enabled: bool
) -> bool:
    """Return whether an associated resource has a non-legacy METRICS_TOKEN form."""
    if not contains_exact_scalar(document, {"METRICS_TOKEN"}):
        return False
    if scalar(document.get("kind")) not in {"Deployment", "StatefulSet", "DaemonSet"}:
        return True
    found, containers = nested_value(document, ("spec", "template", "spec", "containers"))
    if not found or not isinstance(containers, list):
        return True
    candidates = {inputs.app, inputs.release, *APP_CONTAINER_NAMES.get(inputs.app, set())}
    safe_entries: set[int] = set()
    for container in containers:
        if not isinstance(container, dict) or scalar(container.get("name")) not in candidates:
            continue
        env = container.get("env")
        for entry in env if isinstance(env, list) else []:
            if not isinstance(entry, dict) or scalar(entry.get("name")) != "METRICS_TOKEN":
                continue
            value_from = entry.get("valueFrom")
            field_ref = value_from.get("fieldRef") if isinstance(value_from, dict) else None
            secret_ref = value_from.get("secretKeyRef") if isinstance(value_from, dict) else None
            if (
                metrics_enabled
                and set(entry) == {"name", "valueFrom"}
                and isinstance(value_from, dict)
                and set(value_from) == {"secretKeyRef"}
                and isinstance(secret_ref, dict)
                and set(secret_ref) == {"name", "key"}
                and secret_ref == {"name": "dspace-prod-metrics-token", "key": "token"}
            ):
                safe_entries.add(id(entry))
            # Recovery charts use the pod UID as a safe, unpredictable token when metrics are off.
            if (
                not metrics_enabled
                and set(entry) == {"name", "valueFrom"}
                and isinstance(value_from, dict)
                and set(value_from) == {"fieldRef"}
                and isinstance(field_ref, dict)
                and set(field_ref) == {"fieldPath"}
                and field_ref.get("fieldPath") == "metadata.uid"
            ):
                safe_entries.add(id(entry))

    def has_unsafe_token(value: object) -> bool:
        if isinstance(value, dict):
            return id(value) not in safe_entries and any(
                has_unsafe_token(key) or has_unsafe_token(item) for key, item in value.items()
            )
        if isinstance(value, list):
            return any(has_unsafe_token(item) for item in value)
        return value == "METRICS_TOKEN"

    return has_unsafe_token(document)


def validate_workload_inventory(documents: list[object], inputs: ReleaseInputs) -> list[str]:
    """Enforce reviewed inventories only for bound application chart coordinates.

    Archive callers supply the published origin after verifying their provenance
    report; the archive digest is checked again here to bind that report to bytes.
    Unrelated external charts retain the generic render contract.
    """
    profiles = json.loads(
        (REPO_ROOT / "config/workload-inventory/profiles.json").read_text(encoding="utf-8")
    )
    chart = inputs.chart_origin or inputs.chart
    coordinate = chart.split("@", 1)[0]
    profile = None
    path = Path(inputs.chart)
    if not path.is_absolute():
        path = REPO_ROOT / path
    for candidate in profiles.values():
        local = candidate.get("localPath")
        if candidate.get("chart") == coordinate or (
            local and not inputs.chart_origin and path.resolve() == (REPO_ROOT / local).resolve()
        ):
            profile = candidate
            break
    if profile is None:
        return ["inventory: unsupported chart origin"] if inputs.chart_origin else []
    errors: list[str] = []
    if inputs.app != profile["app"]:
        errors.append("inventory: chart application identity mismatch")
    if inputs.chart_origin:
        try:
            actual = "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError:
            actual = ""
        if not actual or actual != inputs.chart_archive_digest:
            errors.append("inventory: chart archive digest mismatch")
    versions = {
        "Deployment": "apps/v1",
        "Service": "v1",
        "ServiceAccount": "v1",
        "ConfigMap": "v1",
        "Ingress": "networking.k8s.io/v1",
        "PodDisruptionBudget": "policy/v1",
        "ServiceMonitor": "monitoring.coreos.com/v1",
    }
    allowed = {"Deployment", "Service", *profile["optionalKinds"]}

    def string_mapping(value: object) -> bool:
        return isinstance(value, dict) and all(
            isinstance(key, str) and isinstance(item, str) for key, item in value.items()
        )

    resources: dict[str, list[dict]] = {}
    for document in documents:
        if document is None:
            continue
        if not isinstance(document, dict):
            errors.append("inventory: resource must be a mapping")
            continue
        kind = document.get("kind")
        if not isinstance(kind, str) or kind not in allowed:
            errors.append(f"inventory: unexpected resource kind {kind!r}")
            continue
        resources.setdefault(kind, []).append(document)
        if document.get("apiVersion") != versions[kind]:
            errors.append(f"inventory: unexpected apiVersion for {kind}")
        metadata = document.get("metadata")
        if not isinstance(metadata, dict):
            errors.append(f"inventory: missing metadata for {kind}")
            continue
        if not isinstance(metadata.get("name"), str) or not metadata["name"]:
            errors.append(f"inventory: missing name for {kind}")
        if "namespace" in metadata and metadata["namespace"] != inputs.namespace:
            errors.append(f"inventory: namespace conflict for {kind}")
        annotations = metadata.get("annotations", {})
        if not string_mapping(annotations) or "helm.sh/hook" in annotations:
            errors.append(f"inventory: unexpected hook for {kind}")
        if isinstance(annotations, dict):
            for key, expected in (
                ("meta.helm.sh/release-name", inputs.release),
                ("meta.helm.sh/release-namespace", inputs.namespace),
            ):
                if key in annotations and annotations[key] != expected:
                    errors.append(f"inventory: conflicting {key} for {kind}")
        labels = metadata.get("labels") or {}
        if not string_mapping(labels) or labels.get("app.kubernetes.io/instance") != inputs.release:
            errors.append(f"inventory: release label mismatch for {kind}")
    for kind in allowed:
        count = len(resources.get(kind, []))
        if count > 1 or (kind in {"Deployment", "Service"} and count != 1):
            quantifier = "exactly" if kind in {"Deployment", "Service"} else "at most"
            errors.append(f"inventory: expected {quantifier} one {kind}")
    deployments = resources.get("Deployment", [])
    if len(deployments) != 1:
        return errors
    deployment = deployments[0]
    values = merged_values_document(inputs.values)
    values = values if isinstance(values, dict) else {}
    chart_name = scalar(values.get("nameOverride") or profile["chartName"])
    fullname = scalar(
        values.get("fullnameOverride")
        or (inputs.release if chart_name in inputs.release else f"{inputs.release}-{chart_name}")
    )[:63].removesuffix("-")
    for resource in [deployment, *resources.get("Service", [])]:
        _, name = nested_value(resource, ("metadata", "name"))
        if name != fullname:
            errors.append("inventory: primary workload or Service name mismatch")
    _, selector = nested_value(deployment, ("spec", "selector"))
    _, labels = nested_value(deployment, ("spec", "template", "metadata", "labels"))
    matches = selector.get("matchLabels") if isinstance(selector, dict) else None
    if (
        not isinstance(selector, dict)
        or set(selector) != {"matchLabels"}
        or not string_mapping(matches)
        or not matches
        or matches.get("app.kubernetes.io/instance") != inputs.release
        or not string_mapping(labels)
        or any(labels.get(key) != value for key, value in (matches or {}).items())
    ):
        errors.append("inventory: Deployment selector and pod labels are inconsistent")
    _, pod_metadata = nested_value(deployment, ("spec", "template", "metadata"))
    if isinstance(pod_metadata, dict) and not string_mapping(pod_metadata.get("annotations", {})):
        errors.append("inventory: invalid pod annotations")
    if isinstance(pod_metadata, dict) and "namespace" in pod_metadata:
        if pod_metadata["namespace"] != inputs.namespace:
            errors.append("inventory: pod namespace conflict")
    _, pod_spec = nested_value(deployment, ("spec", "template", "spec"))
    pod_spec = pod_spec if isinstance(pod_spec, dict) else {}
    for field in ("initContainers", "ephemeralContainers"):
        if field in pod_spec and pod_spec[field] != []:
            errors.append(f"inventory: unexpected {field}")
    containers = pod_spec.get("containers")
    if not isinstance(containers, list) or len(containers) != 1:
        errors.append("inventory: expected exactly one primary container")
    else:
        container = containers[0]
        if not isinstance(container, dict) or (
            container.get("name") != profile["container"]
            or container.get("image") != f"{profile['imageRepository']}:{inputs.tag}"
        ):
            errors.append("inventory: primary container or image identity mismatch")
    for service in resources.get("Service", []):
        _, service_selector = nested_value(service, ("spec", "selector"))
        if not matches or service_selector != matches:
            errors.append("inventory: Service selector differs from Deployment selector")
    for budget in resources.get("PodDisruptionBudget", []):
        _, budget_selector = nested_value(budget, ("spec", "selector"))
        if not selector or budget_selector != selector:
            errors.append(
                "inventory: PodDisruptionBudget selector differs from Deployment selector"
            )
    for monitor in resources.get("ServiceMonitor", []):
        _, namespace_selector = nested_value(monitor, ("spec", "namespaceSelector"))
        if namespace_selector not in (None, {}, {"matchNames": [inputs.namespace]}):
            errors.append("inventory: ServiceMonitor namespace selector conflict")
        _, monitor_selector = nested_value(monitor, ("spec", "selector"))
        services = resources.get("Service", [])
        service_labels = {}
        if len(services) == 1:
            _, service_labels = nested_value(services[0], ("metadata", "labels"))
        monitor_matches = (
            monitor_selector.get("matchLabels") if isinstance(monitor_selector, dict) else None
        )
        if (
            not isinstance(monitor_selector, dict)
            or set(monitor_selector) != {"matchLabels"}
            or not string_mapping(monitor_matches)
            or not monitor_matches
            or not isinstance(service_labels, dict)
            or not isinstance(matches, dict)
            or any(monitor_matches.get(key) != value for key, value in matches.items())
            or any(service_labels.get(key) != value for key, value in monitor_matches.items())
        ):
            errors.append("inventory: ServiceMonitor selector does not match the primary Service")
    return errors


def validate_rendered_manifest(manifest: str, inputs: ReleaseInputs) -> list[str]:
    try:
        documents = safe_yaml_documents(manifest)
    except (ValueError, json.JSONDecodeError) as error:
        return [f"rendered output is not safe structural YAML: {error}"]
    workloads: list[tuple[str, str]] = []
    ingress_hosts: set[str] = set()
    service_monitors: list[dict[str, object]] = []
    candidates = {inputs.app, inputs.release, *APP_CONTAINER_NAMES.get(inputs.app, set())}
    expected_suffix = f":{inputs.tag}"
    errors = validate_workload_inventory(documents, inputs)
    coherent_workload = False
    intended_container_found = False
    for document in documents:
        if not isinstance(document, dict):
            continue
        kind = scalar(document.get("kind"))
        metadata = document.get("metadata") if isinstance(document.get("metadata"), dict) else {}
        name = scalar(metadata.get("name"))
        namespace = scalar(metadata.get("namespace"))
        associated = release_associated(
            document,
            inputs.release,
            allow_name=(
                inputs.app != "dspace" and kind not in {"Deployment", "StatefulSet", "DaemonSet"}
            ),
        )
        if inputs.app == "dspace" and kind == "Secret":
            errors.append(
                f"DSPACE rendered Secret {name or '<unnamed>'}; "
                "literal Secret resources are forbidden"
            )
        if namespace and namespace != inputs.namespace:
            errors.append(
                f"rendered {kind or 'resource'} {name or '<unnamed>'} has namespace {namespace!r}"
            )
        if kind in {"Deployment", "StatefulSet", "DaemonSet"}:
            workloads.append((kind, name))
            coherent = associated
            coherent_workload = coherent_workload or coherent
            if coherent:
                found, containers = nested_value(
                    document, ("spec", "template", "spec", "containers")
                )
                intended = (
                    [
                        item
                        for item in containers
                        if isinstance(item, dict) and scalar(item.get("name")) in candidates
                    ]
                    if found and isinstance(containers, list)
                    else []
                )
                intended_container_found = intended_container_found or bool(intended)
                for item in intended:
                    if not scalar(item.get("image")).endswith(expected_suffix):
                        errors.append(
                            f"rendered {kind} {name or '<unnamed>'} container "
                            f"{scalar(item.get('name')) or '<unnamed>'} does not use the exact "
                            "requested image tag"
                        )
        if kind == "Ingress" and associated:
            found, rules = nested_value(document, ("spec", "rules"))
            if found and isinstance(rules, list):
                ingress_hosts.update(
                    scalar(rule.get("host")) for rule in rules if isinstance(rule, dict)
                )
        if kind == "ServiceMonitor" and associated:
            service_monitors.append(document)
    if not workloads:
        errors.append("no rollout-capable application workload rendered")
    elif not coherent_workload:
        errors.append("no workload has a supported label or annotation for the requested release")
    if workloads and not intended_container_found:
        errors.append("intended application container does not use the exact requested image tag")
    if inputs.host and inputs.host not in ingress_hosts:
        errors.append(f"no Ingress rule exactly matches expected host {inputs.host!r}")
    if inputs.app == "dspace":
        for required in ("Deployment", "Service"):
            if not any(
                isinstance(doc, dict)
                and scalar(doc.get("kind")) == required
                and release_associated(doc, inputs.release, allow_name=False)
                for doc in documents
            ):
                errors.append(f"DSPACE intended {required} did not render")
        if inputs.host and not ingress_hosts:
            errors.append("DSPACE intended Ingress did not render")
        for monitor in service_monitors:
            spec = monitor.get("spec") if isinstance(monitor.get("spec"), dict) else {}
            endpoints = spec.get("endpoints")
            authenticated = bool(endpoints) and isinstance(endpoints, list)
            if authenticated:
                authenticated = all(
                    isinstance(endpoint, dict)
                    and isinstance(endpoint.get("bearerTokenSecret"), dict)
                    and scalar(endpoint["bearerTokenSecret"].get("name"))
                    and scalar(endpoint["bearerTokenSecret"].get("key"))
                    for endpoint in endpoints
                )
            if not authenticated:
                errors.append(
                    "DSPACE ServiceMonitor bearerTokenSecret name and key must be nonempty"
                )
        production_leaks = {
            "dspace-staging-metrics-token",
            "sugarkube-int",
            "staging.democratized.space",
        }
        metrics_enabled = (
            resolved_values_scalar(inputs.values, ("metrics", "enabled")).lower() == "true"
        )
        if inputs.env == "prod":
            unsafe = any(
                isinstance(doc, dict)
                and (
                    contains_exact_scalar(doc, production_leaks)
                    or (
                        contains_exact_scalar(doc, {"METRICS_TOKEN"})
                        and not release_associated(doc, inputs.release, allow_name=False)
                    )
                    or (
                        release_associated(doc, inputs.release, allow_name=False)
                        and dspace_production_metrics_token_is_unsafe(
                            doc, inputs, metrics_enabled=metrics_enabled
                        )
                    )
                )
                for doc in documents
            )
            if metrics_enabled:
                token_entries: list[object] = []
                for document in documents:
                    if not isinstance(document, dict):
                        continue
                    if scalar(document.get("kind")) == "Secret":
                        unsafe = True
                    found, containers = nested_value(
                        document, ("spec", "template", "spec", "containers")
                    )
                    if not found or not isinstance(containers, list):
                        continue
                    for container in containers:
                        env = container.get("env") if isinstance(container, dict) else None
                        token_entries.extend(
                            entry
                            for entry in env
                            if isinstance(env, list)
                            if isinstance(entry, dict)
                            and scalar(entry.get("name")) == "METRICS_TOKEN"
                        )
                if len(token_entries) != 1:
                    unsafe = True
            if unsafe or (service_monitors and not metrics_enabled):
                errors.append("DSPACE production rendered staging-only metrics configuration")
            if metrics_enabled:
                if len(service_monitors) != 1:
                    errors.append("DSPACE production requires exactly one ServiceMonitor")
                for monitor in service_monitors:
                    metadata = (
                        monitor.get("metadata") if isinstance(monitor.get("metadata"), dict) else {}
                    )
                    spec = monitor.get("spec") if isinstance(monitor.get("spec"), dict) else {}
                    endpoints = spec.get("endpoints")
                    endpoint = (
                        endpoints[0]
                        if isinstance(endpoints, list)
                        and len(endpoints) == 1
                        and isinstance(endpoints[0], dict)
                        else {}
                    )
                    auth = endpoint.get("bearerTokenSecret")
                    relabelings = endpoint.get("relabelings")
                    effective_namespace = (
                        metadata.get("namespace") if "namespace" in metadata else inputs.namespace
                    )
                    expected_relabelings = [
                        {"action": "replace", "targetLabel": "app", "replacement": "dspace"},
                        {
                            "action": "replace",
                            "targetLabel": "environment",
                            "replacement": "prod",
                        },
                        {
                            "action": "replace",
                            "targetLabel": "namespace",
                            "replacement": "dspace",
                        },
                        {
                            "action": "replace",
                            "targetLabel": "release",
                            "replacement": "dspace",
                        },
                        {
                            "action": "replace",
                            "targetLabel": "cluster",
                            "replacement": "sugarkube-prod",
                        },
                    ]
                    if (
                        metadata.get("name") != "dspace"
                        or effective_namespace != "dspace"
                        or metadata.get("labels", {}).get("release") != "kube-prometheus-stack"
                        or spec.get("selector")
                        != {
                            "matchLabels": {
                                "app.kubernetes.io/instance": "dspace",
                                "app.kubernetes.io/name": "dspace",
                            }
                        }
                        or spec.get("namespaceSelector") != {"matchNames": ["dspace"]}
                        or auth != {"name": "dspace-prod-metrics-token", "key": "token"}
                        or endpoint.get("path") != "/metrics"
                        or endpoint.get("interval") != "30s"
                        or endpoint.get("scrapeTimeout") != "10s"
                        or relabelings != expected_relabelings
                    ):
                        errors.append("DSPACE production ServiceMonitor contract mismatch")
    return errors


def parse_chart_yaml(text: str) -> dict[str, str]:
    documents = safe_yaml_documents(text)
    document = documents[0] if documents else {}
    return (
        {str(key): scalar(value) for key, value in document.items()}
        if isinstance(document, dict)
        else {}
    )


def semver_key(v: str) -> tuple[int, int, int, int, tuple[object, ...]]:
    """Return a SemVer precedence key where prereleases sort below final releases."""
    m = SEMVER_RE.match(v)
    if not m:
        return (-1, -1, -1, 0, (v,))
    prerelease = m.group(4)
    if not prerelease:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 1, ())
    parts: list[object] = []
    for part in prerelease.split("."):
        parts.append((0, int(part)) if part.isdigit() else (1, part))
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), 0, tuple(parts))


def ghcr_versions_from_api(owner: str, name: str, owner_type: str) -> tuple[list[str], str]:
    url = (
        f"https://api.github.com/{owner_type}/{owner}/packages/container/"
        f"charts%2F{name}/versions?per_page=100"
    )
    curl = run(["curl", "-fsS", url])
    if curl.returncode != 0:
        return [], curl.stderr or curl.stdout
    try:
        payload = json.loads(curl.stdout)
    except json.JSONDecodeError:
        return [], "could not parse GitHub/GHCR API response"
    versions: list[str] = []
    for item in payload if isinstance(payload, list) else []:
        meta = item.get("metadata", {}) if isinstance(item, dict) else {}
        tags = meta.get("container", {}).get("tags", []) if isinstance(meta, dict) else []
        versions.extend(t for t in tags if SEMVER_RE.match(str(t)))
    return versions, ""


def is_prerelease(v: str) -> bool:
    m = SEMVER_RE.match(v)
    return bool(m and m.group(4))


def deployment_app_container_env_sets(
    manifest: str, app: str, release: str
) -> list[tuple[str, set[str]]]:
    """Return env var names for each candidate Deployment application container."""
    candidates = {app, release, *APP_CONTAINER_NAMES.get(app, set())}
    found: list[tuple[str, set[str]]] = []
    for document in safe_yaml_documents(manifest):
        if (
            not isinstance(document, dict)
            or scalar(document.get("kind")) != "Deployment"
            or not release_associated(document, release, allow_name=False)
        ):
            continue
        has_containers, containers = nested_value(
            document, ("spec", "template", "spec", "containers")
        )
        if not has_containers or not isinstance(containers, list):
            continue
        for container in containers:
            if not isinstance(container, dict):
                continue
            container_name = scalar(container.get("name"))
            if container_name not in candidates:
                continue
            envs = container.get("env")
            found.append(
                (
                    container_name,
                    (
                        {
                            scalar(item.get("name"))
                            for item in envs
                            if isinstance(item, dict) and scalar(item.get("name"))
                        }
                        if isinstance(envs, list)
                        else set()
                    ),
                )
            )
    return found


def deployment_app_container_envs(manifest: str, app: str, release: str) -> set[str]:
    """Return the union of env var names rendered on candidate app containers."""
    merged: set[str] = set()
    for _container_name, envs in deployment_app_container_env_sets(manifest, app, release):
        merged.update(envs)
    return merged


def latest_version(chart: str) -> tuple[str, str]:
    forced = os.environ.get("SUGARKUBE_APP_CHART_LATEST_STUB", "").strip()
    if forced:
        return forced, "SUGARKUBE_APP_CHART_LATEST_STUB"
    # Best-effort GHCR OCI discovery via GitHub API for oci://ghcr.io/owner/charts/name.
    m = re.match(r"^oci://ghcr\.io/([^/]+)/charts/([^/]+)$", chart)
    if not m:
        return "", "latest unknown: unsupported chart registry; inspect the chart registry manually"
    owner, name = m.groups()
    versions: list[str] = []
    for owner_type in ("orgs", "users"):
        found, error = ghcr_versions_from_api(owner, name, owner_type)
        versions.extend(found)
        if found:
            break
    unique_versions = sorted(set(versions), key=semver_key)
    stable_versions = [version for version in unique_versions if not is_prerelease(version)]
    production_safe_versions = stable_versions or unique_versions
    return (
        (production_safe_versions[-1], "GitHub/GHCR API")
        if production_safe_versions
        else (
            "",
            "latest unknown: no semver tags found; run: "
            f"helm show chart {chart} --version <version>",
        )
    )


def print_summary(app: str, env: str, tag: str, chart: str, version: str, pin: str) -> None:
    print(f"app: {app}")
    print(f"env: {env}")
    print(f"image tag: {tag}")
    print(f"chart ref: {chart}")
    print(f"chart version: {version}")
    print(f"chart pin: {pin}")


def validate_ingress_host(host: str) -> str:
    """Accept Kubernetes Ingress DNS names, including a single wildcard label."""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        is_ip = False
    else:
        is_ip = True
    name = host[2:] if host.startswith("*.") else host
    label = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
    if host and (len(host) > 253 or not re.fullmatch(rf"{label}(?:\.{label})*", name) or is_ip):
        raise ValueError(
            "ingress.host must be a lowercase DNS hostname (optionally prefixed with '*.'), "
            "at most 253 characters with labels of at most 63 characters; "
            "IP addresses, ports, and URLs are not supported"
        )
    return host


def expected_ingress_host(values: tuple[str, ...], explicit: str) -> str:
    if explicit:
        return validate_ingress_host(explicit)
    document = merged_values_document(values)
    _, resolved_host = nested_value(document, ("ingress", "host"))
    _, resolved_enabled = nested_value(document, ("ingress", "enabled"))
    host = scalar(resolved_host)
    enabled = scalar(resolved_enabled).lower()
    if enabled == "true" and not host:
        raise SystemExit(
            "ERROR: ingress.enabled is true but no nonempty ingress.host was resolved."
        )
    return validate_ingress_host(host) if enabled != "false" else ""


def resolved_values_scalar(values: tuple[str, ...], path_parts: tuple[str, ...]) -> str:
    _, resolved = nested_value(merged_values_document(values), path_parts)
    return scalar(resolved)


def validate_dspace_values(manifest: str, inputs: ReleaseInputs) -> list[str]:
    metrics_enabled = (
        resolved_values_scalar(inputs.values, ("metrics", "enabled")).lower() == "true"
    )
    monitor_enabled = (
        resolved_values_scalar(inputs.values, ("serviceMonitor", "enabled")).lower() == "true"
    )
    secret = resolved_values_scalar(inputs.values, ("metrics", "auth", "existingSecret"))
    secret_key = resolved_values_scalar(inputs.values, ("metrics", "auth", "secretKey")) or "token"
    rendered_monitor = any(
        isinstance(document, dict)
        and scalar(document.get("kind")) == "ServiceMonitor"
        and release_associated(document, inputs.release, allow_name=False)
        for document in safe_yaml_documents(manifest)
    )
    errors: list[str] = []
    if inputs.env == "prod" and metrics_enabled:
        expected = {
            ("metrics", "auth", "existingSecret"): "dspace-prod-metrics-token",
            ("metrics", "auth", "secretKey"): "token",
            ("serviceMonitor", "interval"): "30s",
            ("serviceMonitor", "scrapeTimeout"): "10s",
            ("serviceMonitor", "additionalLabels", "release"): "kube-prometheus-stack",
            ("serviceMonitor", "cluster"): "sugarkube-prod",
        }
        if not monitor_enabled or any(
            resolved_values_scalar(inputs.values, path) != value for path, value in expected.items()
        ):
            errors.append(
                "DSPACE production values do not match the authenticated metrics contract"
            )
    if rendered_monitor and not metrics_enabled:
        errors.append("DSPACE ServiceMonitor rendered while metrics.enabled is not true")
    if rendered_monitor and (not secret or not secret_key):
        errors.append(
            "DSPACE ServiceMonitor rendered without complete configured metrics authentication"
        )
    if monitor_enabled and metrics_enabled and secret and secret_key and not rendered_monitor:
        errors.append("DSPACE configured ServiceMonitor did not render")
    return errors


def preflight_context(args: argparse.Namespace, version: str, host: str) -> str:
    """Format non-secret release identity for terminal preflight diagnostics."""
    return (
        f"app={args.app} env={args.env} release={args.release} "
        f"namespace={args.namespace} chart={args.chart} version={version} "
        f"tag={args.tag} host={host}"
    )


def cmd_status(args: argparse.Namespace) -> int:
    version = read_pin(args.version_file)
    show = helm_show(args.chart, version)
    if show.returncode != 0:
        print(show.stderr or show.stdout, file=sys.stderr)
        return show.returncode or 1
    meta = parse_chart_yaml(show.stdout)
    print(f"app: {args.app}")
    print(f"chart ref: {args.chart}")
    print(f"pinned version: {version}")
    print(f"chart appVersion: {meta.get('appVersion', 'unknown')}")
    print(f"chart digest: {meta.get('digest', 'unknown')}")
    print(f"pin file: {args.version_file}")
    latest, source = latest_version(args.chart)
    if latest:
        print(f"latest version: {latest} ({source})")
        if semver_key(version) < semver_key(latest):
            print(f"WARNING: Pinned chart appears stale: {version} < {latest}")
            print(f"Run: just app-chart-bump app={args.app} version={latest}")
    else:
        print(source)
    return 0


def cmd_bump(args: argparse.Namespace) -> int:
    if not args.version.strip():
        print("ERROR: version must not be empty.", file=sys.stderr)
        return 2
    show = helm_show(args.chart, args.version)
    if show.returncode != 0:
        print(show.stderr or show.stdout, file=sys.stderr)
        return show.returncode or 1
    path = version_file_path(args.version_file)
    lines = path.read_text(encoding="utf-8").splitlines()
    replaced = False
    new = []
    for line in lines:
        if not replaced and line.split("#", 1)[0].strip():
            suffix = ""
            if "#" in line:
                suffix = "  #" + line.split("#", 1)[1]
            new.append(args.version + suffix)
            replaced = True
        else:
            new.append(line)
    if not replaced:
        new.append(args.version)
    path.write_text("\n".join(new) + "\n", encoding="utf-8")
    subprocess.run(["git", "diff", "--", str(path)], cwd=REPO_ROOT, check=False)
    print("Next steps:")
    print(f"git add {args.version_file}")
    print(f'git commit -m "Bump {args.app} chart pin to {args.version}"')
    print("git push")
    print(f"just app-deploy app={args.app} env=staging tag=<APP_TAG>")
    return 0


def verified_oci_chart(chart: str, directory: Path) -> tuple[Path, str]:
    """Fetch the exact manifest and chart layer; never render remote CLI output."""
    match = OCI_CHART_DIGEST.fullmatch(chart)
    if not match:
        raise ValueError("expected canonical digest-qualified OCI chart")
    repository, manifest_digest = match.groups()
    oras = os.environ.get("SUGARKUBE_ORAS_COMMAND", "oras")

    def fetch(kind: str, digest: str, path: Path) -> None:
        result = subprocess.run(
            [oras, kind, "fetch", "--output", str(path), f"{repository}@{digest}"],
            capture_output=True,
            check=False,
            timeout=120,
        )
        if result.returncode:
            # Registry errors can contain signed URLs and authentication details.
            # Match common failures but never interpolate the process output.
            diagnostic = result.stderr[:8192].lower()
            if re.search(
                rb"unauthorized|forbidden|authentication required|denied|\b40[13]\b", diagnostic
            ):
                reason = "registry access denied; check ORAS login and package access"
            elif re.search(rb"manifest unknown|blob unknown|not found|\b404\b", diagnostic):
                reason = "registry object not found; check the pinned chart or layer"
            elif re.search(
                rb"timeout|timed out|no such host|connection refused|"
                rb"network is unreachable|tls handshake",
                diagnostic,
            ):
                reason = "registry connection failed; check connectivity"
            else:
                reason = "registry request failed"
            raise ValueError(f"ORAS {kind} fetch failed (exit {result.returncode}): {reason}")

    manifest_path = directory / "manifest.json"
    fetch("manifest", manifest_digest, manifest_path)
    if manifest_path.stat().st_size > MAX_OCI_MANIFEST_BYTES:
        raise ValueError("OCI chart manifest is too large")
    raw = manifest_path.read_bytes()
    if "sha256:" + hashlib.sha256(raw).hexdigest() != manifest_digest:
        raise ValueError("OCI chart manifest digest mismatch")
    manifest = json.loads(raw)
    if (
        not isinstance(manifest, dict)
        or manifest.get("schemaVersion") != 2
        or manifest.get("mediaType", OCI_MANIFEST) != OCI_MANIFEST
        or not isinstance(manifest.get("layers"), list)
    ):
        raise ValueError("invalid OCI chart manifest")
    layers = [
        layer
        for layer in manifest["layers"]
        if isinstance(layer, dict) and layer.get("mediaType") == HELM_CHART_LAYER
    ]
    if len(layers) != 1:
        raise ValueError("OCI chart must have exactly one Helm content layer")
    layer = layers[0]
    digest, size = layer.get("digest"), layer.get("size")
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest)
        or type(size) is not int
        or not 0 < size <= MAX_CHART_ARCHIVE_BYTES
    ):
        raise ValueError("invalid OCI chart content descriptor")

    archive = directory / "chart.tgz"
    fetch("blob", digest, archive)
    if archive.stat().st_size != size:
        raise ValueError("OCI chart archive size mismatch")
    if "sha256:" + hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        raise ValueError("OCI chart archive digest mismatch")
    return archive, digest


def cmd_preflight(args: argparse.Namespace) -> int:
    version = args.version or read_pin(args.version_file)
    values = tuple(filter(None, (value.strip() for value in args.values.split(","))))
    try:
        host = expected_ingress_host(values, getattr(args, "host", ""))
    except (ValueError, json.JSONDecodeError) as error:
        context = preflight_context(args, version, "<unresolved>")
        print(f"ERROR: values parsing failed; {context}: {error}", file=sys.stderr)
        return 1
    context = preflight_context(args, version, host or "<disabled>")
    print_summary(args.app, args.env, args.tag, args.chart, version, args.version_file)
    if args.chart.startswith("oci://ghcr.io/democratizedspace/charts/dspace@"):
        try:
            with tempfile.TemporaryDirectory(prefix="sugarkube-chart-") as directory:
                archive, digest = verified_oci_chart(args.chart, Path(directory))
                return check_preflight(args, version, values, host, context, str(archive), digest)
        except (ValueError, OSError, subprocess.TimeoutExpired) as error:
            print(f"ERROR: verified chart preflight failed; {context}: {error}", file=sys.stderr)
            return 1
    return check_preflight(args, version, values, host, context, args.chart)


def check_preflight(
    args: argparse.Namespace,
    version: str,
    values: tuple[str, ...],
    host: str,
    context: str,
    render_chart: str,
    archive_digest: str = "",
) -> int:
    show = helm_show(render_chart, "" if archive_digest else version)
    if show.returncode != 0:
        print(
            f"ERROR: helm show failed; {context}: {(show.stderr or show.stdout).strip()}",
            file=sys.stderr,
        )
        return show.returncode or 1
    try:
        chart_metadata = parse_chart_yaml(show.stdout)
    except (ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: chart metadata parsing failed; {context}: {error}", file=sys.stderr)
        return 1
    if "@sha256:" in args.chart and chart_metadata.get("version") != version:
        print(
            "ERROR: digest-qualified chart metadata version "
            f"{chart_metadata.get('version', '<missing>')!r} does not match approved version "
            f"{version!r}; {context}.",
            file=sys.stderr,
        )
        return 1
    inputs = ReleaseInputs(
        app=args.app,
        env=args.env,
        release=args.release,
        namespace=args.namespace,
        chart=render_chart,
        chart_origin=args.chart if archive_digest else "",
        chart_archive_digest=archive_digest,
        version=version,
        values=values,
        tag=args.tag,
        host=host,
        pull_policy=getattr(args, "pull_policy", "Always"),
    )
    tmpl = run(inputs.helm_template_command())
    if tmpl.returncode != 0:
        print(
            f"ERROR: helm template failed; {context}: {(tmpl.stderr or tmpl.stdout).strip()}",
            file=sys.stderr,
        )
        return tmpl.returncode or 1
    try:
        errors = validate_rendered_manifest(tmpl.stdout, inputs)
        if inputs.app == "dspace":
            errors += validate_dspace_values(tmpl.stdout, inputs)
    except (ValueError, json.JSONDecodeError) as error:
        print(f"ERROR: rendered-YAML parsing failed; {context}: {error}", file=sys.stderr)
        return 1
    if errors:
        for error in errors:
            print(f"ERROR: render contract failed: {error}; {context}", file=sys.stderr)
        return 1
    req = REQUIRED_ENVS.get(args.app, [])
    if not req:
        return 0
    app_container_env_sets = deployment_app_container_env_sets(tmpl.stdout, args.app, args.release)
    complete_envs = next(
        (
            envs
            for _container_name, envs in app_container_env_sets
            if all(name in envs for name in req)
        ),
        None,
    )
    merged_envs: set[str] = set()
    for _container_name, envs in app_container_env_sets:
        merged_envs.update(envs)
    missing = [name for name in req if name not in (complete_envs or merged_envs)]
    if complete_envs is None:
        print(
            "ERROR: rendered token.place manifest is missing required metadata env vars: "
            + ", ".join(missing or req)
            + f"; {context}",
            file=sys.stderr,
        )
        print(f"Pinned chart version: {version} ({args.version_file})", file=sys.stderr)
        print(f"Run: just app-chart-status app={args.app}", file=sys.stderr)
        print(
            f"Run: just app-chart-bump app={args.app} version=<published-version>", file=sys.stderr
        )
        return 1
    return 0


def cmd_resolve_host(args: argparse.Namespace) -> int:
    """Print the effective ingress host used as an explicit Helm override."""
    values = tuple(filter(None, (value.strip() for value in args.values.split(","))))
    try:
        host = expected_ingress_host(values, args.host)
    except (ValueError, json.JSONDecodeError, SystemExit) as error:
        print(
            f"ERROR: values parsing failed while resolving ingress host: {error}", file=sys.stderr
        )
        return 1
    print(host)
    return 0


def main() -> int:
    p = argparse.ArgumentParser()
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("status", "bump", "preflight", "resolve-host"):
        s = sub.add_parser(name)
        if name == "resolve-host":
            s.add_argument("--values", required=True)
            s.add_argument("--host", default="")
            continue
        s.add_argument("--app", required=True)
        s.add_argument("--chart", required=True)
        s.add_argument("--version-file", required=True)
        if name == "bump":
            s.add_argument("--version", required=True)
        if name == "preflight":
            s.add_argument("--env", required=True)
            s.add_argument("--tag", required=True)
            s.add_argument("--values", required=True)
            s.add_argument("--release", required=True)
            s.add_argument("--namespace", required=True)
            s.add_argument("--version", default="")
            s.add_argument("--host", default="")
            s.add_argument("--pull-policy", default="Always")
    a = p.parse_args()
    return {
        "status": cmd_status,
        "bump": cmd_bump,
        "preflight": cmd_preflight,
        "resolve-host": cmd_resolve_host,
    }[a.cmd](a)


if __name__ == "__main__":
    raise SystemExit(main())
