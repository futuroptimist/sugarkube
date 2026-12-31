#!/usr/bin/env python3
"""Owner-run preview planner, read-only preflight, and guarded manual operations."""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import selectors
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import dspace_v33_preview as contract  # noqa: E402

LANE, HOST = contract.LANE, contract.HOST
# Kubernetes node labels identify the physical cluster; Prometheus uses a separate
# cluster metric label ("sugarkube-int") that is not a node identity.
CONTEXT, CLUSTER = "sugar-staging", "sugar"
MAX_ARCHIVE = 1024 * 1024
BASE_LABELS = {
    "sugarkube.dev/lane": LANE,
    "pod-security.kubernetes.io/enforce": "restricted",
    "pod-security.kubernetes.io/audit": "restricted",
    "pod-security.kubernetes.io/warn": "restricted",
}


# This optional host is the existing, owner-managed staging node. No arbitrary
# SSH destination or caller-supplied remote shell command is accepted.
CONTROL_NODE = "sugarkube3"
SSH_POSITIVE_CONTROL = r"""
import ipaddress, json, socket, subprocess, sys

try:
    raw = sys.stdin.buffer.read(16385)
    if not 0 < len(raw) <= 16384:
        raise ValueError
    args = json.loads(raw)
    if set(args) != {"host", "ip", "targets"} or args["host"] != "sugarkube3":
        raise ValueError
    if socket.gethostname().split(".")[0] != args["host"]:
        raise ValueError
    ip = str(ipaddress.IPv4Address(args["ip"]))
    a = subprocess.run(["ip", "-j", "address", "show"], capture_output=True, timeout=5)
    if a.returncode or not 0 < len(a.stdout) <= 1048576:
        raise ValueError
    actual = {
        v["local"]
        for i in json.loads(a.stdout)
        for v in i.get("addr_info", [])
        if v.get("family") == "inet"
    }
    if ip not in actual:
        raise ValueError
    t = args["targets"]
    expected = {
        "kube-api",
        "canonical-staging",
        "staging-relay",
        "cluster-dns",
        "node-api",
        "private-lan",
        "production",
        "production-relay",
        "public-egress",
    }
    if set(t) != expected or len({tuple(v) for v in t.values()}) != 9:
        raise ValueError
    for label, (addr, port) in t.items():
        a = ipaddress.IPv4Address(addr)
        if (
            type(port) is not int
            or not 1 <= port <= 65535
            or a.is_loopback
            or a.is_multicast
            or a.is_unspecified
            or a.is_link_local
        ):
            raise ValueError
        if label in {"production", "production-relay", "public-egress"} and (
            not a.is_global or port != 443
        ):
            raise ValueError
    if (
        t["cluster-dns"][1] != 53
        or t["kube-api"][1] != 443
        or t["node-api"][1] != 6443
        or t["private-lan"][1] != 22
        or t["private-lan"][0] == ip
    ):
        raise ValueError
    result = {}
    for label, (addr, port) in sorted(t.items()):
        try:
            with socket.create_connection((addr, port), timeout=3):
                pass
            result[label] = True
        except OSError:
            result[label] = False
    try:
        q = subprocess.run(
            [
                "dig",
                "@" + t["cluster-dns"][0],
                "+time=2",
                "+tries=1",
                "+short",
                "A",
                "kubernetes.default.svc.cluster.local",
            ],
            capture_output=True,
            timeout=8,
        )
        result["cluster-dns-udp"] = (
            q.returncode == 0 and q.stdout.decode().strip().splitlines() == [t["kube-api"][0]]
        )
    except (OSError, subprocess.TimeoutExpired, UnicodeError):
        result["cluster-dns-udp"] = False
    print(
        json.dumps(
            {"host": "sugarkube3", "identityVerified": True, "positive": result}, sort_keys=True
        )
    )
except (ValueError, KeyError, TypeError, OSError, subprocess.TimeoutExpired):
    sys.exit(2)
"""


def bounded_ssh_control(argv, *, input, stdout, stderr, timeout, check):
    """Bound remote output without losing the owner's existing SSH terminal."""
    deadline = time.monotonic() + timeout
    data = bytearray()
    with subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=stdout, stderr=stderr) as proc:
        try:
            proc.stdin.write(input)
            proc.stdin.close()
            with selectors.DefaultSelector() as selector:
                selector.register(proc.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - time.monotonic()
                    contract.require(
                        remaining > 0 and selector.select(remaining),
                        "SSH staging positive control timed out",
                    )
                    chunk = os.read(proc.stdout.fileno(), 8193)
                    if not chunk:
                        break
                    data.extend(chunk)
                    contract.require(len(data) <= 8192, "SSH staging control output exceeded bound")
            rc = proc.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            proc.kill()
            proc.wait()
            raise
    return subprocess.CompletedProcess(argv, rc, bytes(data))


def ssh_positive_controls(nodes, targets, preview_node, run=None):
    """Repeat all positive controls from the exact existing staging host."""
    run = run or bounded_ssh_control
    names = {n["metadata"]["name"]: n for n in nodes}
    contract.require(
        set(names) == {"sugarkube3", "sugarkube4", "sugarkube5"}
        and len(nodes) == len(names)
        and preview_node in names
        and all(
            n["metadata"]["labels"].get("sugarkube.cluster") == CLUSTER
            and n["metadata"]["labels"].get("sugarkube.env") in ("staging", "int")
            for n in nodes
        ),
        "SSH control host is not the exact staging cluster",
    )

    def ready(n):
        return any(
            x.get("type") == "Ready" and x.get("status") == "True"
            for x in n["status"].get("conditions", [])
        )

    def node_ip(n):
        ips = [
            a["address"]
            for a in n["status"]["addresses"]
            if a["type"] == "InternalIP"
            and ipaddress.ip_address(a["address"]).version == 4
            and ipaddress.ip_address(a["address"]).is_private
        ]
        contract.require(len(ips) == 1, "ambiguous staging-node IPv4 identity")
        return ips[0]

    host = names[CONTROL_NODE]
    contract.require(ready(host), "SSH positive-control host is not Ready")
    host_ip = node_ip(host)
    lan_nodes = [
        node_ip(n)
        for name, n in names.items()
        if name not in {CONTROL_NODE, preview_node} and ready(n)
    ]
    contract.require(
        targets["private-lan"][0] in lan_nodes
        and targets["private-lan"][0] != host_ip
        and targets["private-lan"][1] == 22,
        "SSH LAN positive control must be a distinct Ready staging node",
    )
    addresses = {v[4][0] for v in socket.getaddrinfo("github.com", 443, type=socket.SOCK_STREAM)}
    contract.require(
        targets["public-egress"][0] in addresses and targets["public-egress"][1] == 443,
        "SSH public egress control must be current github.com:443",
    )
    payload = json.dumps({"host": CONTROL_NODE, "ip": host_ip, "targets": targets}).encode()
    contract.require(len(payload) <= 16384, "SSH network control input too large")
    try:
        result = run(
            [
                "ssh",
                "-T",
                "-o",
                "StrictHostKeyChecking=yes",
                "-o",
                "ClearAllForwardings=yes",
                "-o",
                "ForwardAgent=no",
                "-o",
                "ForwardX11=no",
                "-o",
                "PermitLocalCommand=no",
                "-o",
                "ConnectTimeout=10",
                "pi@" + CONTROL_NODE,
                "python3 -I -B -c " + shlex.quote(SSH_POSITIVE_CONTROL),
            ],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=90,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        raise contract.PreviewError("SSH staging positive control unavailable") from None
    contract.require(
        result.returncode == 0 and 0 < len(result.stdout) <= 8192,
        "SSH staging positive-control identity or command failed",
    )
    actual = contract.unique_json(result.stdout)
    contract.require(
        isinstance(actual, dict)
        and set(actual) == {"host", "identityVerified", "positive"}
        and actual["host"] == CONTROL_NODE
        and actual["identityVerified"] is True
        and isinstance(actual["positive"], dict)
        and set(actual["positive"]) == set(targets) | {"cluster-dns-udp"}
        and all(v is True for v in actual["positive"].values()),
        "SSH staging positive control failed; no isolation proof",
    )


def boundary_objects(boundary):
    doc = yaml.safe_load(boundary)
    contract.require(
        isinstance(doc, dict)
        and set(doc) == {"apiVersion", "kind", "items"}
        and doc["apiVersion"] == "v1"
        and doc["kind"] == "List"
        and len(doc["items"]) == 4,
        "invalid namespace boundary manifest",
    )
    return doc["items"]


def quantity(value, cpu=False):
    m = re.fullmatch(r"(\d+(?:\.\d+)?)(m|Ki|Mi|Gi|Ti|k|M|G|T)?", str(value))
    contract.require(m is not None, "unrecognized resource quantity")
    units = (
        {None: 1000, "m": 1}
        if cpu
        else {
            None: 1,
            "Ki": 1024,
            "Mi": 1024**2,
            "Gi": 1024**3,
            "Ti": 1024**4,
            "k": 1000,
            "M": 1000**2,
            "G": 1000**3,
            "T": 1000**4,
        }
    )
    contract.require(m[2] in units, "unexpected resource quantity unit")
    return float(m[1]) * units[m[2]]


class Staging:
    def __init__(self, kubeconfig, read=contract.command):
        expected = Path.home() / ".kube" / "config-sugarkube-staging"
        contract.require(
            kubeconfig is not None
            and Path(kubeconfig).absolute() == expected.absolute()
            and expected.is_file()
            and not expected.is_symlink(),
            "explicit trusted staging kubeconfig required",
        )
        self.read = read
        self.kube = [
            "kubectl",
            "--kubeconfig",
            str(expected),
            "--context",
            CONTEXT,
            "--request-timeout=15s",
        ]
        self.helm = [
            "helm",
            "--kubeconfig",
            str(expected),
            "--kube-context",
            CONTEXT,
            "--namespace",
            LANE,
        ]
        context = read(
            ["kubectl", "--kubeconfig", str(expected), "config", "current-context"], limit=128
        )
        contract.require(context.decode().strip() == CONTEXT, "wrong staging context")
        self.nodes = self.kjson("get", "nodes")["items"]
        contract.require(
            bool(self.nodes)
            and all(
                n["metadata"]["labels"].get("sugarkube.cluster") == CLUSTER
                and n["metadata"]["labels"].get("sugarkube.env") in ("staging", "int")
                for n in self.nodes
            ),
            "wrong or mixed cluster identity",
        )
        contract.require(
            self.read(self.kube + ["get", "--raw=/readyz"], limit=128).strip() == b"ok",
            "staging API unready",
        )

    def kjson(self, *args):
        return contract.unique_json(self.read(self.kube + list(args) + ["-o", "json"]))

    def capacity(self):
        eligible = []
        for node in self.nodes:
            labels, spec, status = node["metadata"]["labels"], node["spec"], node["status"]
            if (
                labels.get("kubernetes.io/arch") != "arm64"
                or labels.get("kubernetes.io/os") != "linux"
                or spec.get("unschedulable")
                or any(t["effect"] in ("NoSchedule", "NoExecute") for t in spec.get("taints", []))
                or not any(
                    c["type"] == "Ready" and c["status"] == "True" for c in status["conditions"]
                )
            ):
                continue
            # Describe reports allocated requests, including init overhead.
            # Do not return node names, addresses or unrelated workload details.
            raw = self.read(self.kube + ["describe", "node", node["metadata"]["name"]]).decode()
            contract.require(
                raw.count("Allocated resources:") == 1, "node allocated requests unavailable"
            )
            block = raw.split("Allocated resources:", 1)[1].split("Events:", 1)[0]
            free = {}
            for name in ("cpu", "memory", "ephemeral-storage"):
                rows = re.findall(rf"^\s*{name}\s+(\S+)\s+\(\d+%\)", block, re.M)
                contract.require(len(rows) == 1, "node request accounting unavailable")
                free[name] = quantity(status["allocatable"][name], name == "cpu") - quantity(
                    rows[0], name == "cpu"
                )
            if (
                free["cpu"] >= 1000
                and free["memory"] >= 1280 * 1024**2
                and free["ephemeral-storage"] >= 256 * 1024**2
            ):
                eligible.append(node["metadata"]["name"])
        return len(eligible)

    def hostname_collisions(self):
        data = self.read(
            self.kube
            + [
                "get",
                "ingress",
                "-A",
                "--no-headers",
                "-o",
                "custom-columns=NAMESPACE:.metadata.namespace,NAME:.metadata.name,"
                "HOSTS:.spec.rules[*].host",
            ]
        ).decode()
        matches = []
        for row in data.splitlines():
            ns, name, hosts = row.split(maxsplit=2)
            if HOST in hosts.split(",") or "*.democratized.space" in hosts.split(","):
                matches.append((ns, name))
        contract.require(
            all(pair == (LANE, LANE) for pair in matches) and len(matches) <= 1,
            "preview hostname already claimed",
        )
        return len(matches)

    def namespace(self):
        raw = self.read(self.kube + ["get", "namespace", LANE, "--ignore-not-found", "-o", "json"])
        return contract.unique_json(raw) if raw.strip() else None

    def verify_boundary(self, boundary):
        docs = boundary_objects(boundary)
        ns = self.namespace()
        if ns is None:
            return False
        contract.require(
            ns["metadata"]["name"] == LANE
            and ns["status"]["phase"] == "Active"
            and all(ns["metadata"]["labels"].get(k) == v for k, v in BASE_LABELS.items()),
            "namespace boundary drift",
        )
        for resource, kind in (
            ("networkpolicy", "NetworkPolicy"),
            ("resourcequota", "ResourceQuota"),
        ):
            expected = {o["metadata"]["name"]: o["spec"] for o in docs if o["kind"] == kind}
            actual = self.kjson("-n", LANE, "get", resource)["items"]
            observed = {o["metadata"]["name"]: o["spec"] for o in actual}
            if kind == "NetworkPolicy":
                # API may omit empty lists; policyTypes still supplies deny semantics.
                for policies in (expected, observed):
                    for policy in policies.values():
                        for key in ("ingress", "egress"):
                            if key.capitalize() in policy["policyTypes"]:
                                policy.setdefault(key, [])
            contract.require(observed == expected, "namespace policies or quota drifted")
        return True

    def release_revision(self, expected):
        raw = self.read(self.helm + ["list", "--all", "--filter", "^" + LANE + "$", "-o", "json"])
        rows = contract.unique_json(raw)
        contract.require(isinstance(rows, list), "invalid Helm release inventory")
        if expected == 0:
            contract.require(not rows, "preview release already exists")
        else:
            contract.require(
                len(rows) == 1
                and rows[0]["name"] == LANE
                and rows[0]["namespace"] == LANE
                and rows[0]["status"] == "deployed"
                and str(rows[0]["revision"]) == str(expected)
                and rows[0]["chart"].startswith(LANE + "-"),
                "preview Helm baseline changed",
            )

    def inventory(self, expected):
        data = self.kjson(
            "-n",
            LANE,
            "get",
            "deployment,statefulset,daemonset,job,cronjob,service,ingress,pvc,role,rolebinding",
        )["items"]
        allowed = (
            {("Deployment", LANE), ("Service", LANE), ("Ingress", LANE)} if expected else set()
        )
        prefix = LANE + "-pub-"
        public_services = [
            item["metadata"]["name"]
            for item in data
            if item["kind"] == "Service" and item["metadata"]["name"].startswith(prefix)
        ]
        contract.require(
            not public_services
            or (
                expected
                and len(public_services) == 1
                and contract.match(public_services[0][len(prefix) :], contract.POD_UID)
            ),
            "unexpected public Service inventory",
        )
        allowed.update(("Service", name) for name in public_services)
        contract.require(
            all((item["kind"], item["metadata"]["name"]) in allowed for item in data),
            "unexpected preview namespace workload or permission",
        )
        if expected:
            contract.require(
                {("Deployment", LANE), ("Service", LANE)}
                <= {(item["kind"], item["metadata"]["name"]) for item in data},
                "missing existing preview workload",
            )

    def verify_live_ingress(self, public, uid=None):
        rows = self.kjson("-n", LANE, "get", "ingress")["items"]
        if not public:
            contract.require(not rows, "private candidate unexpectedly has ingress")
            return
        expected = {
            "ingressClassName": "traefik",
            "rules": [
                {
                    "host": HOST,
                    "http": {
                        "paths": [
                            {
                                "path": "/",
                                "pathType": "Prefix",
                                "backend": {
                                    "service": {
                                        "name": contract.public_service_name(uid),
                                        "port": {"number": 8080},
                                    }
                                },
                            }
                        ]
                    },
                }
            ],
        }
        contract.require(
            len(rows) == 1 and rows[0]["metadata"]["name"] == LANE and rows[0]["spec"] == expected,
            "live public ingress escaped reviewed target",
        )

    def verify_live_service(self, public, uid=None):
        rows = self.kjson("-n", LANE, "get", "service")["items"]
        name = contract.public_service_name(uid) if public else None
        expected = {LANE} | ({name} if public else set())
        services = {row["metadata"]["name"]: row for row in rows}
        contract.require(
            len(rows) == len(services) and set(services) == expected,
            "unexpected private/public Service inventory",
        )
        for key, service in services.items():
            spec = service["spec"]
            contract.require(
                service["metadata"]["namespace"] == LANE
                and spec["type"] == "ClusterIP"
                and spec["selector"]
                == contract.service_selector(key == name, uid if key == name else None)
                and not any(spec.get(k) for k in ("externalIPs", "externalName", "loadBalancerIP"))
                and spec["ports"]
                == [{"name": "http", "port": 8080, "targetPort": "http", "protocol": "TCP"}],
                "live Service escaped qualified pod binding",
            )
        if public:
            service_uid = services[name]["metadata"]["uid"]
            contract.require(
                contract.match(service_uid, contract.POD_UID), "public Service UID unavailable"
            )
            return service_uid
        return None

    def verify_public_endpoints(self, service_uid, pod):
        name = contract.public_service_name(pod[1])
        # Endpoint controller convergence can lag Service creation. A new UID-
        # named service cannot inherit private Service endpoints during that lag.
        for attempt in range(5):
            current = self.kjson("-n", LANE, "get", "pod", pod[0])
            contract.require(
                current["metadata"]["uid"] == pod[1] and current["spec"]["nodeName"] == pod[2],
                "qualified pod moved during public endpoint verification",
            )
            ips = {v["ip"] for v in current["status"].get("podIPs", [])} or {
                current["status"]["podIP"]
            }
            ready = set()
            slices = self.kjson(
                "-n", LANE, "get", "endpointslices", "-l", "kubernetes.io/service-name=" + name
            )["items"]
            for item in slices:
                meta = item["metadata"]
                contract.require(
                    meta["namespace"] == LANE
                    and meta["labels"]["kubernetes.io/service-name"] == name
                    and any(
                        ref["kind"] == "Service"
                        and ref["name"] == name
                        and ref["uid"] == service_uid
                        for ref in meta["ownerReferences"]
                    ),
                    "stale or foreign public EndpointSlice",
                )
                contract.require(
                    item["ports"] == [{"name": "http", "protocol": "TCP", "port": 8080}],
                    "public EndpointSlice port drift",
                )
                for endpoint in item["endpoints"]:
                    ref = endpoint["targetRef"]
                    contract.require(
                        ref["kind"] == "Pod"
                        and ref["uid"] == pod[1]
                        and ref["name"] == pod[0]
                        and ref.get("namespace") == LANE
                        and endpoint.get("nodeName") == pod[2]
                        and bool(endpoint["addresses"])
                        and set(endpoint["addresses"]) <= ips,
                        "unqualified public endpoint",
                    )
                    conditions = endpoint["conditions"]
                    if (
                        conditions.get("ready") is True
                        and conditions.get("terminating") is not True
                    ):
                        ready.update(endpoint["addresses"])
            if ready:
                return
            if attempt < 4:
                time.sleep(1)
        raise contract.PreviewError("no ready network-qualified public endpoint")

    def verify_qualified_label(self, pod):
        actual = self.kjson("-n", LANE, "get", "pod", pod[0])
        contract.require(
            actual["metadata"]["uid"] == pod[1]
            and actual["spec"]["nodeName"] == pod[2]
            and actual["metadata"]["labels"].get(contract.ACTIVATION_LABEL) == pod[1],
            "network-qualified pod label changed",
        )

    def bind_qualified_pod(self, pod):
        # The public Service selects this exact admitted pod only. The label is
        # deliberately absent from the Deployment template, so replacements
        # cannot become endpoints without a fresh, explicit qualification.
        contract.require(
            contract.match(pod[1], contract.POD_UID) and pod[1] != contract.PLAN_POD_UID,
            "actual qualified pod UID required",
        )
        patch = [
            {"op": "test", "path": "/metadata/uid", "value": pod[1]},
            {"op": "test", "path": "/spec/nodeName", "value": pod[2]},
            {
                "op": "add",
                "path": "/metadata/labels/dspace.dev~1qualified-pod-uid",
                "value": pod[1],
            },
        ]
        self.read(
            self.kube
            + ["-n", LANE, "patch", "pod", pod[0], "--type=json", "-p", json.dumps(patch)],
            timeout=30,
        )
        self.verify_qualified_label(pod)

    def withdraw_live_ingress(self, uid):
        # Approved activation includes withdrawing only its own reviewed route
        # if the post-activation proof fails. Do not touch DNS or any other lane.
        rows = self.kjson("-n", LANE, "get", "ingress")["items"]
        if not rows:
            return
        self.verify_live_ingress(True, uid)
        self.read(
            self.kube + ["-n", LANE, "delete", "ingress", LANE, "--wait=true", "--timeout=30s"],
            timeout=45,
        )
        self.verify_live_ingress(False)

    def verify_helm_artifact(self, receipt, public, uid=None):
        values = contract.unique_json(self.read(self.helm + ["get", "values", LANE, "-o", "json"]))
        contract.require(
            values == contract.chart_values(receipt, public, uid), "stored preview values drifted"
        )
        contract.validate_render(
            self.read(self.helm + ["get", "manifest", LANE]), receipt, public, uid
        )

    def runtime_pod(self, receipt, config_digest):
        dep = self.kjson("-n", LANE, "get", "deployment", LANE)
        contract.require(
            dep["spec"]["replicas"] == 1
            and dep["status"].get("readyReplicas") == 1
            and dep["status"].get("observedGeneration", 0) >= dep["metadata"]["generation"]
            and len(dep["spec"]["template"]["spec"]["containers"]) == 1
            and dep["spec"]["template"]["spec"]["containers"][0]["image"]
            == contract.image_spec(receipt),
            "preview deployment not ready or wrong image",
        )
        pods = self.kjson("-n", LANE, "get", "pods")["items"]
        contract.require(
            len(pods) == 1 and not pods[0]["metadata"].get("deletionTimestamp"),
            "expected exactly one live preview pod",
        )
        pod = pods[0]
        ps = pod["spec"]
        contract.require(
            ps.get("serviceAccountName") == LANE
            and ps.get("automountServiceAccountToken") is False
            and ps.get("enableServiceLinks") is False
            and not any(
                ps.get(k)
                for k in (
                    "hostNetwork",
                    "hostPID",
                    "hostIPC",
                    "initContainers",
                    "ephemeralContainers",
                    "imagePullSecrets",
                )
            )
            and ps["volumes"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "32Mi"}}],
            "live preview pod isolation drift",
        )
        containers, statuses = pod["spec"]["containers"], pod["status"]["containerStatuses"]
        contract.require(
            len(containers) == len(statuses) == 1
            and containers[0]["image"] == contract.image_spec(receipt)
            and statuses[0]["ready"] is True
            and pod["spec"]["nodeSelector"]["kubernetes.io/arch"] == "arm64"
            and any(
                n["metadata"]["name"] == pod["spec"]["nodeName"]
                and n["metadata"]["labels"].get("kubernetes.io/arch") == "arm64"
                for n in self.nodes
            ),
            "preview pod image/platform mismatch",
        )
        actual = containers[0]
        exact_env = [
            {"name": "PORT", "value": "8080"},
            {"name": "DSPACE_ENV", "value": "preview"},
            {"name": "DSPACE_VERSION", "value": receipt["buildVersion"]},
            {"name": "METRICS_ENABLED", "value": "false"},
        ]
        contract.require(
            actual.get("env") == exact_env
            and not any(actual.get(k) for k in ("envFrom", "command", "args"))
            and actual["volumeMounts"] == [{"name": "tmp", "mountPath": "/tmp"}]
            and actual["securityContext"]
            == {
                "allowPrivilegeEscalation": False,
                "readOnlyRootFilesystem": True,
                "capabilities": {"drop": ["ALL"]},
            },
            "live preview container credential or security drift",
        )
        reported = re.search(r"sha256:[0-9a-f]{64}$", statuses[0]["imageID"])
        contract.require(
            reported is not None and reported[0] in (receipt["imageArm64Digest"], config_digest),
            "pod digest not verified ARM64 artifact",
        )
        return pod["metadata"]["name"], pod["metadata"]["uid"], pod["spec"]["nodeName"]

    def probe_runtime(self, pod, receipt):
        # Project only known booleans and identifiers; never print payloads, cookies or headers.
        js = """
const origin='http://127.0.0.1:8080';
const get=async(path)=>{
  const res=await fetch(origin+path,{signal:AbortSignal.timeout(5000)});
  if(!res.ok)throw Error('route');return res;
};
(async()=>{
  const h=await (await get('/healthz')).json();
  const b=await (await get('/build-info.json')).json();
  const c=await (await get('/config.json')).json();
  const html=await (await get('/')).text();await get('/livez');
  const chat=await fetch(origin+'/api/chat',{method:'POST',
    headers:{'content-type':'application/json'},body:'{}',signal:AbortSignal.timeout(5000)});
  console.log(JSON.stringify({env:h.env,version:h.version,revision:b.revision,
    applicationVersion:b.version,buildTimestamp:b.buildTimestamp,ready:h.status==='ready',
    qaDisabled:/data-cheats-available=["']false["']/.test(html),
    proxyDisabled:c.tokenPlace?.relayProxyAvailable===false,
    relayDisabled:c.tokenPlace?.url==='https://chat-disabled.invalid',
    telemetryDisabled:c.telemetry?.enabled===false,chatStatus:chat.status}));
})().catch(()=>process.exit(2));"""
        result = contract.unique_json(
            self.read(
                self.kube
                + ["-n", LANE, "exec", pod[0], "-c", "dspace-preview", "--", "node", "-e", js],
                limit=16384,
            )
        )
        contract.require(
            result
            == {
                "env": "preview",
                "version": receipt["buildVersion"],
                "revision": receipt["sourceRevision"],
                "applicationVersion": receipt["applicationVersion"],
                "buildTimestamp": receipt["buildTimestamp"],
                "ready": True,
                "qaDisabled": True,
                "proxyDisabled": True,
                "relayDisabled": True,
                "telemetryDisabled": True,
                "chatStatus": 403,
            },
            "runtime identity or public chat/QA safety check failed",
        )
        return result

    def prove_egress(self, pod, targets, *, staging_node_controls=False):
        """Explicit activation-only TCP differential checks against owner-selected live targets."""
        required = {
            "kube-api",
            "canonical-staging",
            "staging-relay",
            "production",
            "production-relay",
            "private-lan",
            "public-egress",
            "cluster-dns",
            "node-api",
        }
        contract.require(
            isinstance(targets, dict) and set(targets) == required,
            "exact network probe classes required",
        )
        normalized = []
        for label, target in targets.items():
            contract.require(
                isinstance(target, list)
                and len(target) == 2
                and type(target[1]) is int
                and 1 <= target[1] <= 65535,
                "invalid isolation target",
            )
            ip = ipaddress.ip_address(target[0])
            port = target[1]
            contract.require(
                not (ip.is_loopback or ip.is_multicast or ip.is_unspecified or ip.is_link_local),
                "invalid isolation target address",
            )
            normalized.append([label, str(ip), port])
        contract.require(
            len({(ip, port) for _, ip, port in normalized}) == len(required),
            "duplicate network probe targets",
        )
        for label, ns, svc in (
            ("kube-api", "default", "kubernetes"),
            ("canonical-staging", "dspace", "dspace"),
            ("staging-relay", "tokenplace", "tokenplace"),
            ("cluster-dns", "kube-system", "kube-dns"),
        ):
            spec = self.kjson("-n", ns, "get", "service", svc)["spec"]
            contract.require(
                targets[label][0] == spec["clusterIP"]
                and any(
                    p["port"] == targets[label][1] and p.get("protocol", "TCP") == "TCP"
                    for p in spec["ports"]
                ),
                "isolation target not the actual service coordinate",
            )
        node = next(n for n in self.nodes if n["metadata"]["name"] == pod[2])
        node_ips = {a["address"] for a in node["status"]["addresses"] if a["type"] == "InternalIP"}
        contract.require(
            targets["node-api"][0] in node_ips and targets["node-api"][1] == 6443,
            "node-local API probe not bound to actual preview node",
        )
        for label, name in (
            ("production", "democratized.space"),
            ("production-relay", "token.place"),
        ):
            resolved = {v[4][0] for v in socket.getaddrinfo(name, 443, type=socket.SOCK_STREAM)}
            contract.require(
                targets[label][0] in resolved and targets[label][1] == 443,
                "production network probe coordinate unverified",
            )
        contract.require(
            ipaddress.ip_address(targets["private-lan"][0]).is_private
            and ipaddress.ip_address(targets["public-egress"][0]).is_global,
            "LAN or public probe address classification mismatch",
        )
        # Require live positive reachability before any preview-pod egress check.
        # Default stays local. The explicit SSH mode also verifies cluster UDP DNS.
        if staging_node_controls:
            ssh_positive_controls(self.nodes, targets, pod[2])
        else:
            for _, host, port in normalized:
                try:
                    with socket.create_connection((host, port), timeout=3):
                        pass
                except OSError:
                    raise contract.PreviewError(
                        "network positive control not reachable; no isolation proof"
                    ) from None
        js = """
const net=require('node:net'); const targets=JSON.parse(process.argv[1]);
const test=([label,host,port])=>new Promise(resolve=>{
  const s=net.createConnection({host,port});let done=false;
  const finish=ok=>{if(done)return;done=true;s.destroy();resolve([label,ok]);};
  s.setTimeout(1800);s.once('connect',()=>finish(true));
  s.once('error',()=>finish(false));s.once('timeout',()=>finish(false));
});
Promise.all(targets.map(test)).then(results=>
  console.log(JSON.stringify(Object.fromEntries(results))));"""
        actual = contract.unique_json(
            self.read(
                self.kube
                + [
                    "-n",
                    LANE,
                    "exec",
                    pod[0],
                    "-c",
                    "dspace-preview",
                    "--",
                    "node",
                    "-e",
                    js,
                    json.dumps(normalized),
                ],
                limit=16384,
            )
        )
        contract.require(
            actual == {label: False for label in required},
            "preview egress is not blocked on all sampled reachable targets",
        )
        dns_host, dns_port = targets["cluster-dns"]
        contract.require(dns_port == 53, "cluster DNS service must use port 53")
        if not staging_node_controls:
            positive = (
                self.read(
                    [
                        "dig",
                        "@" + dns_host,
                        "+time=2",
                        "+tries=1",
                        "+short",
                        "A",
                        "kubernetes.default.svc.cluster.local",
                    ],
                    limit=4096,
                )
                .decode()
                .strip()
            )
            contract.require(
                positive.splitlines() == [targets["kube-api"][0]],
                "cluster UDP DNS positive control failed",
            )
        dns_probe = """
const dns=require('node:dns');const r=new dns.Resolver({timeout:1200,tries:1});
r.setServers([process.argv[1]]);
r.resolve4('kubernetes.default.svc.cluster.local',(e,a)=>
  console.log(JSON.stringify({resolved:!e&&Array.isArray(a)&&a.length>0})));"""
        actual_dns = contract.unique_json(
            self.read(
                self.kube
                + [
                    "-n",
                    LANE,
                    "exec",
                    pod[0],
                    "-c",
                    "dspace-preview",
                    "--",
                    "node",
                    "-e",
                    dns_probe,
                    dns_host,
                ],
                limit=4096,
            )
        )
        contract.require(
            actual_dns == {"resolved": False}, "preview UDP DNS egress reached cluster DNS"
        )
        return sorted(required | {"cluster-dns-udp"})

    def preflight(self, boundary, expected):
        count = self.capacity()
        contract.require(count >= 1, "no safe ARM64 capacity above requested pod budget")
        claims = self.hostname_collisions()
        exists = self.verify_boundary(boundary)
        if exists:
            self.release_revision(expected)
            self.inventory(expected)
        else:
            contract.require(expected == 0 and claims == 0, "preview baseline missing")
        return {
            "cluster": CLUSTER,
            "context": CONTEXT,
            "eligibleNodes": count,
            "namespacePrepared": exists,
            "existingPreviewIngress": bool(claims),
            "networkPolicyEnforcement": "not-established-by-read-only-preflight",
            "mutationPerformed": False,
        }


def verify_operator_identity(read=contract.command):
    # Check only the active CLI identity; do not read or print credentials.
    login = read(["gh", "api", "user", "--jq", ".login"], limit=128).decode().strip()
    contract.require(login == "futuroptimist", "live preview operations require the owner account")


def dns_state():
    try:
        socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)
        return "resolves-owner-must-verify-ownership"
    except socket.gaierror as error:
        return "not-resolved" if error.errno == socket.EAI_NONAME else "unverified"


def arguments(argv=None):
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    p.add_argument("mode", choices=("plan", "preflight", "capacity", "apply"))
    p.add_argument(
        "--action", choices=("install", "upgrade", "rollback", "activate"), default="install"
    )
    p.add_argument("--expected-revision", type=int, default=0)
    p.add_argument("--kubeconfig", type=Path)
    p.add_argument("--image-receipt", type=Path)
    p.add_argument("--chart-archive", type=Path)
    p.add_argument("--chart-source")
    p.add_argument("--chart-digest")
    p.add_argument("--confirm")
    p.add_argument("--maintenance-approved", choices=("after-soak", "separate-owner-window"))
    p.add_argument("--network-targets", type=Path)
    p.add_argument("--staging-node-positive-controls", action="store_true")
    p.add_argument("--rollback-proof", type=Path)
    return p.parse_args(argv)


def main(argv=None):
    a = arguments(argv)
    mutation_started = False
    try:
        contract.require(
            (a.action == "install" and a.expected_revision == 0)
            or (a.action != "install" and a.expected_revision > 0),
            "expected revision incompatible with action",
        )
        contract.require(
            not a.staging_node_positive_controls or (a.mode == "apply" and a.action == "activate"),
            "SSH staging positive controls require explicitly approved public activation",
        )
        boundary = contract.bounded_file(contract.BOUNDARY, 32 * 1024)
        if a.mode == "capacity":
            contract.require(
                not any(
                    (
                        a.confirm,
                        a.maintenance_approved,
                        a.network_targets,
                        a.rollback_proof,
                        a.image_receipt,
                        a.chart_archive,
                    )
                ),
                "capacity mode is read-only",
            )
            result = Staging(a.kubeconfig).preflight(boundary, a.expected_revision)
            result["dns"] = dns_state()
            print(json.dumps(result, sort_keys=True))
            return 0
        contract.require(
            a.image_receipt and a.chart_archive and a.chart_source and a.chart_digest,
            "exact image and chart receipts required",
        )
        raw = contract.bounded_file(a.image_receipt, 32 * 1024)
        receipt = contract.validate_receipt(raw)
        chart = contract.bounded_file(a.chart_archive, MAX_ARCHIVE)
        version = contract.verify_chart_archive(
            chart, a.chart_digest, a.chart_source, boundary_raw=boundary
        )
        confirm = contract.confirmation(receipt, a.action, a.expected_revision, a.chart_digest)
        public = a.action == "activate"
        plan = {
            "environment": "preview",
            "namespace": LANE,
            "release": LANE,
            "hostname": HOST,
            "sourceRevision": receipt["sourceRevision"],
            "image": contract.image_spec(receipt),
            "chartVersion": version,
            "chartSourceRevision": a.chart_source,
            "chartArchiveDigest": a.chart_digest,
            "publicIngress": public,
            "activationBinding": "pending-actual-qualified-pod" if public else "none",
            "confirmation": confirm,
            "mutationPerformed": False,
        }
        if a.mode != "apply":
            contract.require(
                not any((a.confirm, a.maintenance_approved, a.network_targets, a.rollback_proof)),
                "read-only mode does not accept mutation authorization",
            )
        else:
            contract.require(
                a.confirm == confirm and a.maintenance_approved is not None,
                "exact owner confirmation and separate authorized maintenance window required",
            )
            contract.require(
                (public and a.network_targets is not None)
                or (not public and a.network_targets is None),
                "network activation proof required only for activate",
            )
            contract.require(
                (a.action == "rollback") == (a.rollback_proof is not None),
                "rollback requires the previous qualified private receipt",
            )
            if a.action == "rollback":
                prior = contract.unique_json(contract.bounded_file(a.rollback_proof, 32 * 1024))
                contract.require(
                    prior.get("namespace") == LANE
                    and prior.get("release") == LANE
                    and prior.get("environment") == "preview"
                    and prior.get("mutationPerformed") is True
                    and prior.get("artifactRegistryVerified") is True
                    and prior.get("publicIngress") is False
                    and prior.get("sourceRevision") == receipt["sourceRevision"]
                    and prior.get("image") == contract.image_spec(receipt)
                    and prior.get("chartArchiveDigest") == a.chart_digest
                    and prior.get("chartSourceRevision") == a.chart_source
                    and type(prior.get("helmRevision")) is int
                    and 0 < prior["helmRevision"] < a.expected_revision
                    and prior.get("runtime", {}).get("revision") == receipt["sourceRevision"]
                    and all(
                        prior.get("runtime", {}).get(k) is True
                        for k in ("ready", "qaDisabled", "proxyDisabled", "relayDisabled")
                    ),
                    "rollback receipt is not the retained qualified private artifact",
                )
        with tempfile.TemporaryDirectory(prefix="dspace-preview-plan-") as td:
            work = Path(td)
            archive = work / (LANE + ".tgz")
            archive.write_bytes(chart)
            boundary_path = work / "boundary.yaml"
            boundary_path.write_bytes(boundary)
            values = work / "values.json"
            values.write_text(json.dumps(contract.chart_values(receipt, public)))
            contract.render(archive, values, receipt, public)
            if a.mode == "plan":
                plan["artifactRegistryVerified"] = False
                plan["clusterReadPerformed"] = False
                print(json.dumps(plan, sort_keys=True))
                return 0
            if a.mode == "apply":
                verify_operator_identity()
            contract.verify_workflow(receipt, raw)
            configs = contract.verify_registry(receipt)
            target = Staging(a.kubeconfig)
            plan.update(target.preflight(boundary, a.expected_revision))
            plan["artifactRegistryVerified"] = True
            plan["dns"] = dns_state()
            if a.mode == "preflight":
                print(json.dumps(plan, sort_keys=True))
                return 0
            # No apply reaches this point without explicit action/source/chart/revision approval.
            if public:
                contract.require(
                    plan["namespacePrepared"] and not plan["existingPreviewIngress"],
                    "activate requires the private qualified preview",
                )
                target.verify_helm_artifact(receipt, False)
                target.verify_live_ingress(False)
                target.verify_live_service(False)
                current = target.runtime_pod(receipt, configs["arm64"])
                target.probe_runtime(current, receipt)
                targets = contract.unique_json(contract.bounded_file(a.network_targets, 16 * 1024))
                if a.staging_node_positive_controls:
                    plan["egressSampleDenied"] = target.prove_egress(
                        current, targets, staging_node_controls=True
                    )
                    plan["networkPositiveControlHost"] = CONTROL_NODE
                else:
                    plan["egressSampleDenied"] = target.prove_egress(current, targets)
                contract.require(
                    target.runtime_pod(receipt, configs["arm64"]) == current,
                    "preview pod changed during probe",
                )
            if not plan["namespacePrepared"]:
                contract.require(
                    a.action == "install", "only an initial install may create the namespace"
                )
                mutation_started = True
                target.read(target.kube + ["create", "-f", str(boundary_path)], timeout=90)
            contract.require(
                target.verify_boundary(boundary), "preview namespace boundary not verified"
            )
            target.release_revision(a.expected_revision)
            target.inventory(a.expected_revision)
            target.hostname_collisions()
            uid = None
            if public:
                uid = current[1]
                # Offline plans use only a visibly synthetic UID. Render and
                # verify the exact qualified UID before any public mutation.
                contract.require(uid != contract.PLAN_POD_UID, "placeholder cannot be activated")
                values.write_text(json.dumps(contract.chart_values(receipt, True, uid)))
                contract.render(archive, values, receipt, True, uid=uid)
                mutation_started = True
                target.bind_qualified_pod(current)
                contract.require(
                    target.runtime_pod(receipt, configs["arm64"]) == current,
                    "preview pod changed before activation",
                )
                plan["activationBinding"] = "qualified-pod-uid"
            operation = "install" if a.action == "install" else "upgrade"
            # Rollback creates a revision from the reviewed artifact, not blind Helm history.
            mutation_started = True
            try:
                target.read(
                    target.helm
                    + [
                        operation,
                        LANE,
                        str(archive),
                        "-f",
                        str(values),
                        "--atomic",
                        "--wait",
                        "--timeout",
                        "5m",
                    ],
                    timeout=380,
                )
                target.release_revision(a.expected_revision + 1)
                contract.require(target.verify_boundary(boundary), "boundary drift after Helm")
                target.verify_helm_artifact(receipt, public, uid)
                target.verify_live_ingress(public, uid)
                service_uid = target.verify_live_service(public, uid)
                pod = target.runtime_pod(receipt, configs["arm64"])
                if public:
                    contract.require(
                        pod == current, "network-qualified pod changed after activation"
                    )
                    target.verify_qualified_label(current)
                    target.verify_public_endpoints(service_uid, current)
                plan["runtime"] = target.probe_runtime(pod, receipt)
                if public:
                    contract.require(
                        target.runtime_pod(receipt, configs["arm64"]) == current,
                        "network-qualified pod changed during final runtime verification",
                    )
                    target.verify_qualified_label(current)
                    target.verify_public_endpoints(service_uid, current)
            except Exception:
                if public:
                    try:
                        target.withdraw_live_ingress(uid)
                        print(
                            "Activation withdrawn: preview Ingress absent; "
                            "inspect Helm state before retry",
                            file=sys.stderr,
                        )
                    except Exception:
                        print(
                            "STOP: could not verify preview Ingress withdrawal; "
                            "inspect the isolated lane before retry",
                            file=sys.stderr,
                        )
                raise
            plan["helmRevision"] = a.expected_revision + 1
            plan["mutationPerformed"] = True
            plan["publicHTTPSVerified"] = False
            print(json.dumps(plan, sort_keys=True))
            return 0
    except (
        contract.PreviewError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        IndexError,
        yaml.YAMLError,
        contract.tarfile.TarError,
    ) as exc:
        print(
            "STOP: "
            + (
                str(exc)
                if isinstance(exc, contract.PreviewError)
                else "invalid preview input or response"
            ),
            file=sys.stderr,
        )
        print(
            (
                "Mutation may have begun; inspect preview only before retry"
                if mutation_started
                else "No mutation attempted"
            ),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
