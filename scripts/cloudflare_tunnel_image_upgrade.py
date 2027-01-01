#!/usr/bin/env python3
"""Owner-run, plan-bound image-only Cloudflare Tunnel maintenance."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import math
import os
import re
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NS = "cloudflare"
NAME = "cloudflare-tunnel"
LABELS = {"app.kubernetes.io/name": NAME, "app.kubernetes.io/instance": NAME}
SELECTOR = ",".join(f"{k}={v}" for k, v in LABELS.items())
PIN = (
    "cloudflare/cloudflared:2026.12.2@sha256:"
    "1984c699f48667554b8249e4f4953bf3d217ec20a9f6974a3770fb79712087e4"
)
OLD = {
    "staging": (
        "cloudflare/cloudflared:2026.7.3@sha256:"
        "e39ee8da81ad5e05d77f38d2f51c60ca51bf2a8450ac3abab50c17fdb91d91bf",
        "sha256:00f96f93af72339696087594e9cc78a93518ce90e72248781e69d8c72235a7ae",
    ),
    "prod": (
        "cloudflare/cloudflared:2024.8.3@sha256:"
        "14d9c6b01b29d556569446b0cc5c9162dc129a92ce127afe27c3aae4534f8af1",
        "sha256:742132eedd3af6ade870585314bcc30bd4a85967d5f7fbcdfdf6b28088defa36",
    ),
}
NEW_ARM = "sha256:e159df716ebed6bb27ebd57165c16744c034756bd1b28fff63390367bc9197a3"
HOSTS = {
    "staging": [
        "staging.democratized.space",
        "staging.token.place",
        "staging.danielsmith.io",
        "staging.gitshelves.com",
        "staging.jobbot3000.tech",
        "v3-3-staging.democratized.space",
    ],
    "prod": ["democratized.space", "token.place", "danielsmith.io"],
}
METRICS = "/api/v1/namespaces/monitoring/services/http:kube-prometheus-stack-prometheus:9090/proxy"
RULES = {
    "CloudflareTunnelNoHealthyConnections",
    "CloudflareTunnelConnectionsDegraded",
    "CloudflareTunnelMetricsTargetsDown",
}
MAX_PLAN_AGE = 600


class Stop(RuntimeError):
    pass


class PendingMetrics(Stop):
    """The current pods have not yet appeared in a fresh scrape."""


class PendingTermination(Stop):
    """Owned, expected old pods are still terminating after the rollout settles."""


def require(condition, message):
    if not condition:
        raise Stop(message)


def approved_host_inventory(env, inventory):
    hosts = inventory.split(",")
    require(
        len(hosts) == len(set(hosts)) and set(hosts) == set(HOSTS[env]),
        "owner-confirmed tunnel host inventory differs from supported routes",
    )
    return sorted(hosts)


def digest(obj):
    return hashlib.sha256(
        json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def config_binding(config):
    """Bind only the explicitly selected local file; retain no raw contents."""
    path = Path(os.path.abspath(config))
    require(path.resolve(strict=True) == path, "kubeconfig path changed or is not canonical")
    limit = 1024 * 1024
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        original = os.fstat(fd)
        require(stat.S_ISREG(original.st_mode), "kubeconfig must be a regular file")
        require(0 <= original.st_size <= limit, "kubeconfig exceeds fingerprint size limit")
        chunks = []
        remaining = limit + 1
        while remaining:
            chunk = os.read(fd, min(remaining, 65536))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        final = os.fstat(fd)
        current = path.stat(follow_symlinks=False)

        def identity(record):
            return (
                record.st_dev,
                record.st_ino,
                record.st_size,
                record.st_mtime_ns,
                record.st_ctime_ns,
            )

        require(
            len(raw) == original.st_size
            and identity(original) == identity(final) == identity(current)
            and path.resolve(strict=True) == path,
            "kubeconfig changed during fingerprint",
        )
    finally:
        os.close(fd)
    return digest({"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()})


def now():
    return dt.datetime.now(dt.timezone.utc)


def instant(s):
    # Python 3.10 accepts neither RFC3339 Z nor arbitrary fractional precision.
    # Normalize valid RFC3339 timestamps to datetime's microsecond precision.
    match = re.fullmatch(
        r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
        r"(?:\.([0-9]{1,9}))?(Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
        s,
    )
    require(match is not None, "timestamp must be timezone-qualified RFC3339")
    base, fraction, offset = match.groups()
    normalized = base + ("." + fraction[:6].ljust(6, "0") if fraction else "")
    result = dt.datetime.fromisoformat(normalized + ("+00:00" if offset == "Z" else offset))
    require(result.tzinfo is not None, "window must include timezone")
    return result


def write_new(path, obj):
    # Private, non-overwriting evidence. Never persist full deployment or raw tool output.
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        json.dump(obj, handle, sort_keys=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())


def command(argv):
    result = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
    require(result.returncode == 0, f"command failed: {argv[0]} (no raw output retained)")
    return result.stdout


def ready(obj):
    return any(
        item.get("type") == "Ready" and item.get("status") == "True"
        for item in obj["status"].get("conditions", [])
    )


def metric_value(value, minimum):
    number = float(value)
    return math.isfinite(number) and (
        number == 1 if minimum == 1 else number.is_integer() and number >= minimum
    )


def watch_healthy(rows, ages, names, minimum, checked_at):
    """Qualify only fresh named scrapes; an observed failure is not pending."""
    values = [r for r in rows if r["metric"]["pod"] in names]
    stamps = [r for r in ages if r["metric"]["pod"] in names]
    require(
        len({r["metric"]["pod"] for r in values}) == len(values)
        and len({r["metric"]["pod"] for r in stamps}) == len(stamps),
        "duplicate Ready-connector metric series",
    )
    scraped = {}
    for row in stamps:
        stamp = float(row["value"][1])
        require(math.isfinite(stamp), "invalid Ready-connector scrape timestamp")
        require(stamp <= checked_at, "future Ready-connector scrape timestamp")
        require(
            0 <= checked_at - float(row["value"][0]) <= 90,
            "invalid Ready-connector scrape query timestamp",
        )
        scraped[row["metric"]["pod"]] = stamp
    healthy = set()
    for row in values:
        pod = row["metric"]["pod"]
        require(
            0 <= checked_at - float(row["value"][0]) <= 90
            and metric_value(row["value"][1], minimum),
            "Ready-connector metric reports invalid or unhealthy state",
        )
        stamp = scraped.get(pod)
        if stamp is not None and checked_at - stamp <= 90:
            healthy.add(pod)
    return healthy


def final_receipt_guard(before, after, deadline, checked_at):
    """Do not accept a fresh-looking replacement or out-of-window completion."""
    require(checked_at < deadline, "rollout receipt arrived outside approved window")
    old, new = before["deployment"], after["deployment"]
    require(
        new["uid"] == old["uid"]
        and new["generation"] == old["generation"] + 1
        and new["templateHash"] == old["templateHash"]
        and after["release"] == before["release"]
        and after["nodeUIDs"] == before["nodeUIDs"],
        "unexpected release, deployment, generation, template, or node identity change",
    )


def verified_runtime_kind(actual, arm):
    """Only accept representations backed by the reviewed registry index."""
    pinned_by_arm = {NEW_ARM: PIN, **{child: pin for pin, child in OLD.values()}}
    require(arm in pinned_by_arm, "unqualified runtime image manifest")
    if actual == arm:
        return "arm64-manifest"
    index = pinned_by_arm[arm].split("@")[1]
    require(actual == index, "runtime image digest is neither verified index nor ARM manifest")
    return "verified-index"


def validate_terminating(pods, rs_ids, previous_image, expected_nodes):
    """Accept only expected previous-image connectors on the qualified nodes."""
    for pod in pods:
        owners = pod["metadata"].get("ownerReferences", [])
        require(
            len(owners) == 1
            and owners[0].get("uid") in rs_ids
            and owners[0].get("controller") is True
            and len(pod["spec"]["containers"]) == 1
            and previous_image is not None
            and pod["spec"]["containers"][0]["image"] == previous_image
            and pod["spec"].get("nodeName") in expected_nodes,
            "unexpected terminating connector ownership, node, or image",
        )
    require(len(pods) <= 2, "unexpected excess terminating connectors")


def pod_digest(pod):
    statuses = pod["status"].get("containerStatuses", [])
    require(len(statuses) == 1 and statuses[0].get("ready") is True, "container not ready")
    match = re.search(r"(sha256:[a-f0-9]{64})$", statuses[0].get("imageID", ""))
    require(match is not None, "missing exact runtime image ID")
    return match.group(1)


def helm_identity(releases, history):
    matches = [r for r in releases if r["name"] == NAME and r["namespace"] == NS]
    require(len(matches) == 1, "unexpected Helm release identity")
    release = matches[0]
    revision = str(release["revision"])
    deployed = [h for h in history if h["status"] == "deployed"]
    require(
        release["status"] == "deployed"
        and release["chart"] == "cloudflare-tunnel-0.3.2"
        and len(deployed) == 1
        and not any(h["status"].startswith("pending") for h in history)
        and str(max(int(h["revision"]) for h in history)) == revision
        and str(deployed[0]["revision"]) == revision
        and deployed[0]["chart"] == release["chart"],
        "Helm revision not qualified; separate prerequisite review required",
    )
    return {"revision": revision, "chart": release["chart"]}


def deployment_guard(dep, expected_images):
    meta, spec = dep["metadata"], dep["spec"]
    require(
        all(isinstance(meta.get(k), str) and meta[k] for k in ("uid", "resourceVersion"))
        and isinstance(meta.get("generation"), int)
        and meta["generation"] > 0,
        "missing exact deployment UID/resourceVersion/generation",
    )
    require(
        meta["namespace"] == NS
        and meta["name"] == NAME
        and meta["labels"]["app.kubernetes.io/managed-by"] == "Helm"
        and meta["annotations"]["meta.helm.sh/release-name"] == NAME
        and meta["annotations"]["meta.helm.sh/release-namespace"] == NS
        and spec["selector"] == {"matchLabels": LABELS},
        "deployment ownership or selector changed",
    )
    require(
        spec["replicas"] == 2
        and spec["strategy"]
        == {
            "type": "RollingUpdate",
            "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1},
        }
        and not spec.get("paused"),
        "pre-existing safe rollout strategy required; never change strategy here",
    )
    template = spec["template"]
    podspec = template["spec"]
    require(
        podspec.get("affinity")
        == {
            "podAntiAffinity": {
                "requiredDuringSchedulingIgnoredDuringExecution": [
                    {
                        "topologyKey": "kubernetes.io/hostname",
                        "labelSelector": {"matchLabels": LABELS},
                    }
                ]
            }
        }
        and all(template["metadata"]["labels"].get(k) == v for k, v in LABELS.items())
        and not any(
            podspec.get(k)
            for k in (
                "nodeSelector",
                "nodeName",
                "initContainers",
                "volumes",
                "hostNetwork",
                "runtimeClassName",
                "topologySpreadConstraints",
                "schedulingGates",
            )
        )
        and podspec.get("schedulerName", "default-scheduler") == "default-scheduler",
        "unexpected scheduling or volume constraint",
    )
    containers = podspec["containers"]
    require(len(containers) == 1, "unexpected sidecar")
    c = containers[0]
    require(
        c["image"] in expected_images
        and c.get("command")
        == ["cloudflared", "tunnel", "--no-autoupdate", "--metrics", "0.0.0.0:2000", "run"]
        and not c.get("args")
        and not c.get("livenessProbe")
        and not c.get("startupProbe")
        and c["readinessProbe"]["httpGet"]["path"] == "/ready"
        and c["readinessProbe"]["httpGet"]["port"] == 2000
        and c.get("env")
        == [
            {
                "name": "TUNNEL_TOKEN",
                "valueFrom": {"secretKeyRef": {"name": "tunnel-token", "key": "token"}},
            }
        ]
        and not c.get("envFrom")
        and not c.get("volumeMounts")
        and not any(p.get("hostPort") for p in c.get("ports", [])),
        "connector image, readiness, or token reference does not match contract",
    )
    # Only the existing zero-request chart is supported; nonzero requests require an
    # independently reviewed resource-fit preflight, not a claim of scheduler capacity.
    require(
        not any(v not in ("0", "0m") for v in c.get("resources", {}).get("requests", {}).values()),
        "nonzero resource requests need separate scheduler-fit evidence",
    )
    other = json.loads(json.dumps(template))
    other["spec"]["containers"][0]["image"] = "<image>"
    return {
        "uid": meta["uid"],
        "resourceVersion": meta["resourceVersion"],
        "generation": meta["generation"],
        "templateHash": digest(other),
        "image": c["image"],
        "container": c["name"],
    }


def settled(dep):
    status = dep["status"]
    return (
        status.get("observedGeneration") == dep["metadata"]["generation"]
        and all(
            status.get(k) == 2
            for k in ("replicas", "updatedReplicas", "readyReplicas", "availableReplicas")
        )
        and not status.get("unavailableReplicas")
    )


def verify_pods(pods, rs, deployment, image_id, expected_nodes, previous_image=None):
    rs_ids = {
        item["metadata"]["uid"]
        for item in rs
        if item["metadata"].get("ownerReferences")
        == [
            {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "name": NAME,
                "uid": deployment["uid"],
                "controller": True,
                "blockOwnerDeletion": True,
            }
        ]
    }
    terminating = [p for p in pods if p["metadata"].get("deletionTimestamp")]
    current = [p for p in pods if not p["metadata"].get("deletionTimestamp")]
    require(len(current) == 2, "exactly two nonterminating settled pods required")
    result = []
    for p in current:
        meta = p["metadata"]
        owners = meta.get("ownerReferences", [])
        require(
            not meta.get("deletionTimestamp")
            and ready(p)
            and p["status"]["phase"] == "Running"
            and len(owners) == 1
            and owners[0].get("uid") in rs_ids
            and owners[0].get("controller") is True
            and len(p["spec"]["containers"]) == 1
            and p["spec"]["containers"][0]["image"] == deployment["image"],
            "pod ownership, readiness, or exact image spec mismatch",
        )
        actual = pod_digest(p)
        representation = verified_runtime_kind(actual, image_id)
        result.append(
            {
                "name": meta["name"],
                "uid": meta["uid"],
                "node": p["spec"]["nodeName"],
                "imageID": actual,
                "imageIDKind": representation,
            }
        )
    require(len({p["node"] for p in result}) == 2, "connectors not node-separated")
    require({p["node"] for p in result} <= expected_nodes, "pod outside expected nodes")
    validate_terminating(terminating, rs_ids, previous_image, expected_nodes)
    if terminating:
        raise PendingTermination("owned previous connector deletion is still pending")
    return sorted(result, key=lambda p: p["uid"])


def operation_id(env, before, target):
    deployment = before["deployment"]
    # Resource versions can change with status churn. Do not let an unchanged
    # logical operation acquire another attempt merely because status changed.
    return digest(
        {
            "env": env,
            "uid": deployment["uid"],
            "generation": deployment["generation"],
            "image": deployment["image"],
            "template": deployment["templateHash"],
            "release": before["release"],
            "target": target,
        }
    )


def attempt_directory():
    directory = Path.home() / ".local" / "state" / "sugarkube" / "cloudflare-image-attempts"
    require(directory.resolve() == directory, "attempt registry must not use symbolic aliases")
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    identity = directory.stat()
    require(
        identity.st_uid == os.getuid() and stat.S_IMODE(identity.st_mode) == 0o700,
        "attempt registry is not owner-private",
    )
    return directory


def attempt_path(plan):
    expected = operation_id(plan["env"], plan["before"], plan["target"])
    require(plan["operationID"] == expected, "approved operation identity mismatch")
    return attempt_directory() / (expected + ".json")


def sync_attempt_registry(marker):
    """Commit the marker directory entry and every registry ancestor entry."""
    directory = marker.parent
    home = Path.home()
    require(
        directory.is_relative_to(home) and directory.resolve(strict=True) == directory,
        "attempt registry path changed before durable sync",
    )
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    for path in (directory, *directory.parents):
        fd = os.open(path, flags)
        try:
            require(
                stat.S_ISDIR(os.fstat(fd).st_mode), "attempt registry ancestor is not a directory"
            )
            os.fsync(fd)
        finally:
            os.close(fd)
        if path == home:
            break


def owner_window(plan, confirmation, end, current):
    require(confirmation == digest(plan), "approval checksum mismatch")
    deadline = instant(end)
    captured = instant(plan["captured"])
    require(
        0 <= (current - captured).total_seconds() <= MAX_PLAN_AGE
        and 360 <= (deadline - current).total_seconds() <= 3600,
        "expired plan or insufficient/beyond-one-hour owner maintenance window",
    )


def patch_operations(snapshot, target):
    return [
        {"op": "test", "path": "/metadata/uid", "value": snapshot["uid"]},
        {"op": "test", "path": "/metadata/resourceVersion", "value": snapshot["resourceVersion"]},
        {
            "op": "test",
            "path": "/spec/template/spec/containers/0/name",
            "value": snapshot["container"],
        },
        {
            "op": "test",
            "path": "/spec/template/spec/containers/0/image",
            "value": snapshot["image"],
        },
        {"op": "replace", "path": "/spec/template/spec/containers/0/image", "value": target},
    ]


class Cluster:
    def __init__(self, env, config):
        self.env, self.config = env, str(Path(config).resolve(strict=True))
        self.context = f"sugar-{env}"

    def kube(self, *args):
        return command(
            [
                "kubectl",
                "--kubeconfig",
                self.config,
                "--context",
                self.context,
                "--request-timeout=20s",
                *args,
            ]
        )

    def get(self, *args):
        return json.loads(self.kube("get", *args, "-o", "json"))

    def helm(self, *args):
        return json.loads(
            command(
                [
                    "helm",
                    "--kubeconfig",
                    self.config,
                    "--kube-context",
                    self.context,
                    *args,
                    "-o",
                    "json",
                ]
            )
        )

    def metric(self, query):
        path = METRICS + "/api/v1/query?" + urllib.parse.urlencode({"query": query})
        result = json.loads(self.kube("get", "--raw", path))
        require(result["status"] == "success", "Prometheus query failed")
        return result["data"]["result"]

    def edge(self, pods):
        names = {p["name"] for p in pods}
        selector = 'namespace="cloudflare",service="cloudflare-tunnel-metrics"'
        for query, minimum in (
            ("up{" + selector + "}", 1),
            ("cloudflared_tunnel_ha_connections{" + selector + "}", 4),
        ):
            rows = self.metric(query)
            ages = self.metric("timestamp(" + query + ")")
            if not (
                len(ages) == 2
                and {r["metric"]["pod"] for r in ages} == names
                and all(0 <= now().timestamp() - float(r["value"][1]) <= 90 for r in ages)
                and len(rows) == 2
                and {r["metric"]["pod"] for r in rows} == names
                and all(0 <= now().timestamp() - float(r["value"][0]) <= 90 for r in rows)
            ):
                raise PendingMetrics("current pods missing a fresh edge scrape")
            require(
                all(metric_value(r["value"][1], minimum) for r in rows),
                "fresh per-pod edge metrics report unhealthy connectors",
            )
        rules = json.loads(self.kube("get", "--raw", METRICS + "/api/v1/rules?type=alert"))
        require(rules["status"] == "success", "Prometheus rules query failed")
        matches = [r for g in rules["data"]["groups"] for r in g["rules"] if r.get("name") in RULES]
        require(
            len(matches) == 3
            and {r["name"] for r in matches} == RULES
            and all(
                r["health"] == "ok"
                and r["state"] == "inactive"
                and 0 <= (now() - instant(r["lastEvaluation"])).total_seconds() <= 90
                for r in matches
            ),
            "tunnel alert rules not healthy/inactive",
        )

    def endpoints(self):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(NoRedirect)
        results = []
        for host in HOSTS[self.env]:
            paths = (
                ("/healthz", "/config.json", "/play")
                if host.startswith("v3-3-")
                else ("/", "/healthz", "/livez")
            )
            for path in paths:
                with opener.open("https://" + host + path, timeout=8) as response:
                    require(response.status == 200, "approved route unhealthy")
                    results.append({"host": host, "path": path, "status": response.status})
        return results

    def snapshot(self, allowed, image_id, previous_image=None):
        require(
            command(["kubectl", "--kubeconfig", self.config, "config", "current-context"]).strip()
            == self.context,
            "wrong selected context",
        )
        routes = self.endpoints()  # Slow public checks first; cluster state is re-read afterwards.
        nodes = self.get("nodes")["items"]
        expected = {f"sugarkube{i}" for i in (range(3, 6) if self.env == "staging" else range(3))}
        require({n["metadata"]["name"] for n in nodes} == expected, "wrong node identities")
        for n in nodes:
            labels = n["metadata"]["labels"]
            require(
                ready(n)
                and labels.get("sugarkube.cluster") == "sugar"
                and labels.get("sugarkube.env")
                in ({"staging", "int"} if self.env == "staging" else {"prod"})
                and labels.get("kubernetes.io/arch") == "arm64"
                and labels.get("kubernetes.io/hostname") == n["metadata"]["name"],
                "node identity, health, or architecture mismatch",
            )
        deps = self.get("deployment", "-A", "-l", "app.kubernetes.io/name=" + NAME)["items"]
        require(len(deps) == 1, "ambiguous tunnel deployment")
        dep = deps[0]
        state = deployment_guard(dep, allowed)
        require(settled(dep), "deployment not settled")
        release = helm_identity(self.helm("list", "-A"), self.helm("-n", NS, "history", NAME))
        pods = verify_pods(
            self.get("pods", "-n", NS, "-l", SELECTOR)["items"],
            self.get("rs", "-n", NS, "-l", SELECTOR)["items"],
            state,
            image_id,
            expected,
            previous_image,
        )
        third = next(n for n in nodes if n["metadata"]["name"] not in {p["node"] for p in pods})
        node = third["metadata"]["name"]
        require(
            not third["spec"].get("unschedulable")
            and not any(
                t["effect"] in ("NoSchedule", "NoExecute") for t in third["spec"].get("taints", [])
            ),
            "third surge node not eligible",
        )
        # Only pod names are read from other workloads; count all conservatively.
        assigned = self.kube(
            "get",
            "pods",
            "-A",
            "--field-selector",
            "spec.nodeName=" + node,
            "-o",
            "jsonpath={.items[*].metadata.name}",
        ).split()
        require(
            len(assigned) < int(third["status"]["allocatable"]["pods"]),
            "third surge node has no pod slot",
        )
        pdb = self.get("pdb", "-n", NS, NAME)
        require(
            pdb["spec"] == {"minAvailable": 1, "selector": {"matchLabels": LABELS}}
            and pdb["status"]["observedGeneration"] == pdb["metadata"]["generation"]
            and pdb["status"]["currentHealthy"] == 2
            and pdb["status"]["expectedPods"] == 2
            and pdb["status"]["desiredHealthy"] == 1
            and pdb["status"]["disruptionsAllowed"] >= 1,
            "PDB not qualified",
        )
        svc = self.get("service", "-n", NS, NAME + "-metrics")
        monitor = self.get("servicemonitor", "-n", NS, NAME)
        require(
            svc["spec"]["type"] == "ClusterIP"
            and svc["spec"]["selector"] == LABELS
            and svc["spec"]["ports"]
            == [{"name": "metrics", "port": 2000, "protocol": "TCP", "targetPort": 2000}]
            and monitor["metadata"]["labels"]["release"] == "kube-prometheus-stack"
            and monitor["spec"]["selector"] == {"matchLabels": LABELS}
            and monitor["spec"]["namespaceSelector"] == {"matchNames": [NS]}
            and monitor["spec"]["endpoints"]
            == [{"port": "metrics", "path": "/metrics", "interval": "30s", "scrapeTimeout": "10s"}],
            "private metrics discovery contract mismatch",
        )
        self.edge(pods)
        node_ids = sorted((n["metadata"]["name"], n["metadata"]["uid"]) for n in nodes)
        return {
            "nodeUIDs": [list(n) for n in node_ids],
            "deployment": state,
            "release": release,
            "pods": pods,
            "surgeNode": node,
            "routes": routes,
        }

    def watch(self, state, old_image, old_arm, target, target_arm):
        pods = self.get("pods", "-n", NS, "-l", SELECTOR)["items"]
        rs = self.get("rs", "-n", NS, "-l", SELECTOR)["items"]
        owned = {
            r["metadata"]["uid"]
            for r in rs
            if any(
                o.get("uid") == state["uid"]
                and o.get("controller") is True
                and o.get("kind") == "Deployment"
                and o.get("name") == NAME
                for o in r["metadata"].get("ownerReferences", [])
            )
        }
        expected_nodes = {
            f"sugarkube{i}" for i in (range(3, 6) if self.env == "staging" else range(3))
        }
        terminating = [p for p in pods if p["metadata"].get("deletionTimestamp")]
        validate_terminating(terminating, owned, old_image, expected_nodes)
        require(len(pods) - len(terminating) <= 3, "unexpected excess active connectors")
        eligible = []
        for pod in pods:
            meta = pod["metadata"]
            if meta.get("deletionTimestamp"):
                continue
            owners = meta.get("ownerReferences", [])
            require(
                len(owners) == 1
                and owners[0].get("uid") in owned
                and owners[0].get("controller") is True,
                "unexpected connector owner",
            )
            assigned = pod["spec"].get("nodeName")
            require(not assigned or assigned in expected_nodes, "unexpected connector node")
            require(len(pod["spec"]["containers"]) == 1, "unexpected pod container count")
            image = pod["spec"]["containers"][0]["image"]
            require(image in (old_image, target), "unexpected connector image during rollout")
            if ready(pod):
                require(
                    pod["status"]["phase"] == "Running",
                    "unexpected running connector state",
                )
                verified_runtime_kind(
                    pod_digest(pod), old_arm if image == old_image else target_arm
                )
                eligible.append(pod)
        require(
            2 <= len(eligible) <= 3
            and len({p["spec"]["nodeName"] for p in eligible}) == len(eligible),
            "observed connector Ready count or node separation fell below contract",
        )
        names = {p["metadata"]["name"] for p in eligible}
        require(
            {p["spec"]["nodeName"] for p in eligible} <= expected_nodes,
            "connector scheduled outside expected nodes",
        )
        selector = 'namespace="cloudflare",service="cloudflare-tunnel-metrics"'
        healthy = []
        for query, minimum in (
            ("up{" + selector + "}", 1),
            ("cloudflared_tunnel_ha_connections{" + selector + "}", 4),
        ):
            rows = self.metric(query)
            ages = self.metric("timestamp(" + query + ")")
            healthy.append(watch_healthy(rows, ages, names, minimum, now().timestamp()))
        healthy_names = healthy[0] & healthy[1]
        if not healthy_names:
            # A settled pair may precede its first scrape. Never treat this
            # narrowly qualified, route-checked observation as healthy edge proof.
            require(
                len(pods) - len(terminating) == len(eligible) == 2
                and all(p["spec"]["containers"][0]["image"] == target for p in eligible),
                "no freshly observed healthy edge connector",
            )
        routes = self.endpoints()
        return {
            "pods": [
                {
                    "name": p["metadata"]["name"],
                    "uid": p["metadata"]["uid"],
                    "node": p["spec"]["nodeName"],
                    "imageID": pod_digest(p),
                    "imageIDKind": verified_runtime_kind(
                        pod_digest(p),
                        old_arm if p["spec"]["containers"][0]["image"] == old_image else target_arm,
                    ),
                }
                for p in eligible
            ],
            "healthyEdgePods": sorted(healthy_names),
            "pendingEdgePods": sorted(names - healthy_names),
            "edgeQualification": "observed-healthy" if healthy_names else "pending-target-scrapes",
            "routes": routes,
        }

    def patch(self, operations):
        # One invocation only; API tests atomically prevent a stale image/template write.
        self.kube(
            "-n",
            NS,
            "patch",
            "deployment",
            NAME,
            "--type=json",
            "--patch",
            json.dumps(operations),
            "-o",
            "name",
        )


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("plan", "apply"))
    p.add_argument("--env", required=True, choices=tuple(OLD))
    p.add_argument("--kubeconfig", required=True)
    p.add_argument("--plan", required=True, type=Path)
    p.add_argument("--confirm")
    p.add_argument("--prerequisite-sha256", required=True)
    p.add_argument("--approved-hosts", required=True)
    p.add_argument("--window-end")
    p.add_argument("--rollback-from", type=Path)
    p.add_argument("--emergency-rollback", action="store_true")
    args = p.parse_args()
    hosts = approved_host_inventory(args.env, args.approved_hosts)
    absolute = Path(os.path.abspath(args.plan))
    require(absolute.resolve() == absolute, "plan path must not use symbolic aliases")
    args.plan = absolute
    require(
        re.fullmatch(r"[a-f0-9]{64}", args.prerequisite_sha256),
        "owner-reviewed prerequisite evidence SHA256 required",
    )
    c = Cluster(args.env, args.kubeconfig)
    previous, previous_arm = OLD[args.env]
    allowed = (previous, previous.split("@")[0]) if args.env == "prod" else (previous,)
    target, target_arm = PIN, NEW_ARM
    source_arm = previous_arm
    rollback = args.rollback_from is not None
    if rollback:
        require(
            args.mode == "plan" and args.emergency_rollback,
            "rollback must have a new independently approved emergency plan",
        )
        prior = json.loads(args.rollback_from.read_text())
        attempted = json.loads(attempt_path(prior).read_text())
        require(attempted["planHash"] == digest(prior), "prior owner-authorized attempt missing")
        require(
            prior["env"] == args.env
            and prior["target"] == PIN
            and prior["before"]["deployment"]["image"] in allowed,
            "rollback provenance mismatch",
        )
        allowed, source_arm = (PIN,), NEW_ARM
        target, target_arm = previous, previous_arm
    if args.mode == "plan":
        config_hash = config_binding(c.config)
        state = c.snapshot(allowed, source_arm)
        require(config_binding(c.config) == config_hash, "kubeconfig changed during planning")
        if rollback:
            require(
                state["deployment"]["uid"] == prior["before"]["deployment"]["uid"]
                and state["deployment"]["templateHash"]
                == prior["before"]["deployment"]["templateHash"]
                and state["release"] == prior["before"]["release"],
                "rollback source was replaced or modified",
            )
        plan = {
            "env": args.env,
            "context": c.context,
            "kubeconfigHash": config_hash,
            "scriptHash": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
            "captured": now().isoformat(),
            "before": state,
            "operationID": operation_id(args.env, state, target),
            "target": target,
            "prerequisiteSHA256": args.prerequisite_sha256,
            "planPath": str(args.plan),
            "approvedHosts": hosts,
            "targetARM": target_arm,
            "sourceARM": source_arm,
            "emergencyRollback": rollback,
        }
        write_new(args.plan, plan)
        print("PLAN_SHA256=" + digest(plan))
        return
    plan = json.loads(args.plan.read_text())
    require(
        plan["env"] == args.env
        and plan["context"] == c.context
        and plan["kubeconfigHash"] == config_binding(c.config)
        and plan["prerequisiteSHA256"] == args.prerequisite_sha256
        and plan["planPath"] == str(args.plan)
        and plan["approvedHosts"] == hosts
        and plan["scriptHash"] == hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "plan identity mismatch",
    )
    require(args.confirm and args.window_end, "explicit approval and window required")
    require(
        args.emergency_rollback == plan["emergencyRollback"],
        "rollback requires explicit emergency confirmation on apply",
    )
    owner_window(plan, args.confirm, args.window_end, now())
    expected_target = previous if plan["emergencyRollback"] else PIN
    require(
        plan["target"] == expected_target
        and plan["targetARM"] == (previous_arm if plan["emergencyRollback"] else NEW_ARM)
        and plan["sourceARM"] == (NEW_ARM if plan["emergencyRollback"] else previous_arm)
        and plan["before"]["deployment"]["image"]
        in ((PIN,) if plan["emergencyRollback"] else allowed),
        "unsupported source/target pin",
    )
    before = c.snapshot((plan["before"]["deployment"]["image"],), plan["sourceARM"])
    require(before == plan["before"], "plan became stale")
    require(
        config_binding(c.config) == plan["kubeconfigHash"], "kubeconfig changed during preflight"
    )
    owner_window(plan, args.confirm, args.window_end, now())
    marker = attempt_path(plan)
    write_new(
        marker,
        {
            "planHash": args.confirm,
            "attempt": now().isoformat(),
            "status": "ATTEMPT_ONLY",
            "operationID": plan["operationID"],
            "windowEnd": args.window_end,
            "before": before,
            "target": plan["target"],
        },
    )
    sync_attempt_registry(marker)
    require(config_binding(c.config) == plan["kubeconfigHash"], "kubeconfig changed before patch")
    owner_window(plan, args.confirm, args.window_end, now())
    c.patch(patch_operations(before["deployment"], plan["target"]))
    deadline = min(now() + dt.timedelta(minutes=5), instant(args.window_end))
    observation = 0
    while now() < deadline:
        require(
            config_binding(c.config) == plan["kubeconfigHash"], "kubeconfig changed during rollout"
        )
        dep = c.get("deployment", "-n", NS, NAME)
        state = deployment_guard(dep, (plan["target"],))
        require(
            state["uid"] == before["deployment"]["uid"]
            and state["templateHash"] == before["deployment"]["templateHash"]
            and state["generation"] == before["deployment"]["generation"] + 1
            and dep["status"].get("availableReplicas", 0) >= 2,
            "rollout changed unexpectedly; owner must inspect, no retry/rollback",
        )
        observed = c.watch(
            state,
            before["deployment"]["image"],
            plan["sourceARM"],
            plan["target"],
            plan["targetARM"],
        )
        observation += 1
        write_new(
            marker.with_name(f"{marker.stem}.observation-{observation:03d}.json"),
            {
                "operationID": plan["operationID"],
                "observedAt": now().isoformat(),
                "deployment": state,
                "watch": observed,
            },
        )
        require(now() < deadline, "rollout observations exceeded approved window")
        if settled(dep):
            try:
                after = c.snapshot(
                    (plan["target"],),
                    plan["targetARM"],
                    previous_image=before["deployment"]["image"],
                )
            except (PendingMetrics, PendingTermination):
                time.sleep(5)
                continue
            require(
                config_binding(c.config) == plan["kubeconfigHash"],
                "kubeconfig changed before receipt",
            )
            final_receipt_guard(before, after, deadline, now())
            write_new(
                Path(str(args.plan) + ".complete"), {"planHash": args.confirm, "after": after}
            )
            print(
                "PASS_EXACT_IMAGE_ROLLOUT; "
                "long-lived connection reconnect checks remain owner acceptance"
            )
            return
        time.sleep(5)
    raise Stop("rollout incomplete; inspect before any further action; no automatic rollback")


if __name__ == "__main__":
    try:
        main()
    except (Stop, KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        # Raw external exception messages can expose endpoint/credential data.
        print(
            "STOP: " + (str(exc) if isinstance(exc, Stop) else type(exc).__name__), file=sys.stderr
        )
        sys.exit(2)
