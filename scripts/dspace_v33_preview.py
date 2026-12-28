#!/usr/bin/env python3
"""Plan an immutable, isolated DSPACE v3.3 preview; no live action by default."""

from __future__ import annotations

import datetime as dt
import gzip
import hashlib
import io
import json
import os
import re
import selectors
import signal
import stat
import subprocess
import tarfile
import time
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
LANE = "dspace-v33-preview"
HOST = "v3-3-staging.democratized.space"
REPO = "democratizedspace/dspace"
SOURCE = "https://github.com/" + REPO
IMAGE = "ghcr.io/" + REPO + "-preview"
CHART = ROOT / "apps" / LANE
CHART_FILES = {"Chart.yaml", "values.yaml", "values.schema.json", "templates/workload.tpl"}
BOUNDARY = ROOT / "apps" / (LANE + "-boundary.yaml")
SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"sha256:[0-9a-f]{64}")
SEMVER = re.compile(r"(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)")
POD_UID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
ACTIVATION_LABEL = "dspace.dev/qualified-pod-uid"
# Offline render only. A live apply replaces this with a verified actual pod UID.
PLAN_POD_UID = "00000000-0000-0000-0000-000000000000"
NUMBER = re.compile(r"[1-9]\d{0,19}")
STAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
INDEX_TYPES = {
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
}
MANIFEST_TYPES = {
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
}
CONFIG_TYPES = {
    "application/vnd.oci.image.config.v1+json",
    "application/vnd.docker.container.image.v1+json",
}
RECEIPT_KEYS = {
    "schemaVersion",
    "recordType",
    "environment",
    "sourceRef",
    "sourceRepository",
    "sourceRevision",
    "runtimeSourceRevision",
    "applicationVersion",
    "buildVersion",
    "buildTimestamp",
    "imageRepository",
    "imageTag",
    "imageDigest",
    "imageAmd64Digest",
    "imageArm64Digest",
    "workflowRunId",
    "workflowRunAttempt",
    "verifiedNativeArchitectures",
}
SELECTOR = {
    "app.kubernetes.io/name": LANE,
    "app.kubernetes.io/instance": LANE,
    "dspace.dev/environment": "preview",
}


class PreviewError(ValueError):
    """A bounded, nonsecret failure reason safe to report to the operator."""


def require(condition, message):
    if not condition:
        raise PreviewError(message)


def match(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def unique_json(raw):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "duplicate JSON key")
            result[key] = value
        return result

    return json.loads(raw, object_pairs_hook=pairs)


def bounded_file(path, limit):
    path = Path(path)
    require(path.is_file() and not path.is_symlink(), "regular local file required")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW), "rb") as handle:
        before = os.fstat(handle.fileno())
        require(
            stat.S_ISREG(before.st_mode) and 0 < before.st_size <= limit, "local file size invalid"
        )
        data = handle.read(limit + 1)
        after = os.fstat(handle.fileno())
    require(
        len(data) == before.st_size == after.st_size and before.st_mtime_ns == after.st_mtime_ns,
        "local file changed during read",
    )
    return data


def digest(raw):
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def command(argv, *, limit=2 * 1024 * 1024, timeout=60):
    # Bound tool output as it arrives; never expose command stderr or credentials.
    deadline = time.monotonic() + timeout
    chunks = bytearray()
    try:
        with subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as proc:
            try:
                with selectors.DefaultSelector() as selector:
                    selector.register(proc.stdout, selectors.EVENT_READ)
                    while True:
                        remaining = deadline - time.monotonic()
                        require(
                            remaining > 0 and selector.select(remaining), f"{argv[0]} timed out"
                        )
                        chunk = os.read(proc.stdout.fileno(), 65536)
                        if not chunk:
                            break
                        chunks.extend(chunk)
                        require(len(chunks) <= limit, f"{argv[0]} output exceeded bound")
                require(
                    proc.wait(timeout=max(0, deadline - time.monotonic())) == 0,
                    f"{argv[0]} command failed",
                )
            except BaseException:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
                raise
    except (OSError, subprocess.TimeoutExpired):
        raise PreviewError(f"{argv[0]} unavailable or timed out") from None
    return bytes(chunks)


def validate_receipt(raw):
    require(len(raw) <= 32 * 1024, "image receipt too large")
    r = unique_json(raw)
    require(isinstance(r, dict) and set(r) == RECEIPT_KEYS, "unexpected image receipt fields")
    require(type(r["schemaVersion"]) is int and r["schemaVersion"] == 1, "receipt schema mismatch")
    require(
        (
            r["recordType"],
            r["environment"],
            r["sourceRef"],
            r["sourceRepository"],
            r["imageRepository"],
        )
        == ("v33-preview-image", "preview", "refs/heads/v3.3", SOURCE, IMAGE),
        "not the dedicated v3.3 preview artifact",
    )
    revision = r["sourceRevision"]
    require(
        match(revision, SHA) and r["runtimeSourceRevision"] == revision, "source/runtime mismatch"
    )
    require(r["imageTag"] == "v3.3-" + revision, "preview tag must bind full source")
    require(match(r["applicationVersion"], SEMVER), "application version is not a release semver")
    require(
        r["buildVersion"] == f"v{r['applicationVersion']}+{revision[:7]}",
        "build version does not bind exact source",
    )
    require(match(r["buildTimestamp"], STAMP), "invalid build timestamp")
    dt.datetime.fromisoformat(r["buildTimestamp"].replace("Z", "+00:00"))
    fields = [r[k] for k in ("imageDigest", "imageAmd64Digest", "imageArm64Digest")]
    require(
        all(match(x, DIGEST) for x in fields) and len(set(fields)) == 3, "invalid platform digests"
    )
    require(
        match(r["workflowRunId"], NUMBER) and match(r["workflowRunAttempt"], NUMBER),
        "invalid workflow identity",
    )
    require(r["verifiedNativeArchitectures"] == ["amd64", "arm64"], "native qualification missing")
    return r


def git_bytes(source, path):
    relative = path.relative_to(ROOT).as_posix()
    return command(["git", "-C", str(ROOT), "show", f"{source}:{relative}"], limit=1024 * 1024)


def verify_chart_archive(
    raw, archive_digest, source, *, read_source=git_bytes, head=None, boundary_raw=None
):
    require(
        match(archive_digest, DIGEST) and digest(raw) == archive_digest,
        "chart archive digest mismatch",
    )
    require(match(source, SHA), "chart source revision must be exact")
    if head is None:
        head = command(["git", "-C", str(ROOT), "rev-parse", "HEAD"], limit=128).decode().strip()
    require(head == source, "chart source must match checked-out revision")
    expected = {f"{LANE}/{f}": read_source(source, CHART / f) for f in CHART_FILES}
    require(
        (boundary_raw if boundary_raw is not None else bounded_file(BOUNDARY, 32 * 1024))
        == read_source(source, BOUNDARY),
        "namespace boundary drift",
    )
    found = set()
    with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as compressed:
        tar = compressed.read(1024 * 1024 + 1)
    require(0 < len(tar) <= 1024 * 1024, "decompressed chart archive too large")
    with tarfile.open(fileobj=io.BytesIO(tar), mode="r:") as archive:
        for item in archive:
            require(item.name in expected and item.isfile(), "unexpected chart archive member")
            require(item.name not in found, "duplicate chart archive member")
            wanted = expected[item.name]
            require(item.size == len(wanted), "chart member size mismatch")
            handle = archive.extractfile(item)
            require(
                handle is not None and handle.read(len(wanted) + 1) == wanted, "chart source drift"
            )
            found.add(item.name)
    require(found == set(expected), "incomplete chart archive")
    chart = yaml.safe_load(expected[f"{LANE}/Chart.yaml"])
    require(
        (chart.get("name"), chart.get("version"), chart.get("appVersion"))
        == (LANE, "0.1.0", "branch-v3.3-preview"),
        "not the separate preview chart coordinate",
    )
    return chart["version"]


def image_spec(r):
    return f"{IMAGE}:{r['imageTag']}@{r['imageArm64Digest']}"


def activation_uid(public, uid=None):
    require(type(public) is bool, "invalid ingress state")
    if public:
        uid = PLAN_POD_UID if uid is None else uid
        require(match(uid, POD_UID), "invalid qualified pod UID")
        return uid
    require(uid in (None, ""), "private preview cannot bind a public pod")
    return ""


def public_service_name(uid=None):
    return LANE + "-pub-" + activation_uid(True, uid)


def service_selector(public, uid=None):
    selector = dict(SELECTOR)
    uid = activation_uid(public, uid)
    if public:
        selector[ACTIVATION_LABEL] = uid
    return selector


def chart_values(r, public=False, uid=None):
    return {
        "sourceRevision": r["sourceRevision"],
        "imageTag": r["imageTag"],
        "imageIndexDigest": r["imageDigest"],
        "imageArm64Digest": r["imageArm64Digest"],
        "buildVersion": r["buildVersion"],
        "publicIngress": public,
        "activationPodUID": activation_uid(public, uid),
    }


def validate_render(raw, r, public=False, uid=None):
    docs = list(yaml.safe_load_all(raw))
    services = [o for o in docs if o["kind"] == "Service"]
    objects = {o["kind"]: o for o in docs if o["kind"] != "Service"}
    expected = {"ServiceAccount", "Deployment"} | ({"Ingress"} if public else set())
    names = {LANE} | ({public_service_name(uid)} if public else set())
    require(
        len(docs) == len(objects) + len(services)
        and set(objects) == expected
        and len(services) == len(names)
        and {o["metadata"]["name"] for o in services} == names,
        "unexpected chart resource kind or Service identity",
    )
    require(
        all(o["metadata"]["name"] == LANE for o in objects.values())
        and all(o["metadata"]["namespace"] == LANE for o in docs),
        "render escaped preview namespace or release",
    )
    objects["Service"] = next(o for o in services if o["metadata"]["name"] == LANE)
    if public:
        objects["PublicService"] = next(
            o for o in services if o["metadata"]["name"] == public_service_name(uid)
        )
    account = objects["ServiceAccount"]
    require(
        account["automountServiceAccountToken"] is False and "secrets" not in account,
        "service account credential exposure",
    )
    dep = objects["Deployment"]
    require(
        dep["metadata"]["annotations"]
        == {
            "sugarkube.dev/source-revision": r["sourceRevision"],
            "sugarkube.dev/image-index-digest": r["imageDigest"],
        },
        "deployment provenance mismatch",
    )
    spec = dep["spec"]
    require(
        spec["replicas"] == 1 and spec["strategy"] == {"type": "Recreate"},
        "replica budget mismatch",
    )
    require(
        spec["selector"]["matchLabels"] == SELECTOR
        and spec["template"]["metadata"]["labels"] == SELECTOR,
        "deployment selector isolation mismatch",
    )
    pod = spec["template"]["spec"]
    require(
        set(pod)
        == {
            "serviceAccountName",
            "automountServiceAccountToken",
            "enableServiceLinks",
            "nodeSelector",
            "securityContext",
            "containers",
            "volumes",
        },
        "unapproved pod capability",
    )
    require(
        pod["serviceAccountName"] == LANE
        and pod["automountServiceAccountToken"] is False
        and pod["enableServiceLinks"] is False
        and pod["nodeSelector"] == {"kubernetes.io/arch": "arm64", "kubernetes.io/os": "linux"},
        "pod scope mismatch",
    )
    require(
        pod["securityContext"]
        == {
            "runAsNonRoot": True,
            "runAsUser": 1000,
            "runAsGroup": 1000,
            "fsGroup": 1000,
            "seccompProfile": {"type": "RuntimeDefault"},
        },
        "pod security mismatch",
    )
    require(pod["volumes"] == [{"name": "tmp", "emptyDir": {"sizeLimit": "32Mi"}}], "storage drift")
    require(len(pod["containers"]) == 1, "sidecars are not allowed")
    container = pod["containers"][0]
    require(
        set(container)
        == {
            "name",
            "image",
            "imagePullPolicy",
            "ports",
            "env",
            "securityContext",
            "resources",
            "readinessProbe",
            "livenessProbe",
            "volumeMounts",
        },
        "unapproved container field",
    )
    require(
        container["name"] == "dspace-preview"
        and container["image"] == image_spec(r)
        and container["imagePullPolicy"] == "Always",
        "image is not exact ARM64 preview pin",
    )
    require(
        container["env"]
        == [
            {"name": "PORT", "value": "8080"},
            {"name": "DSPACE_ENV", "value": "preview"},
            {"name": "DSPACE_VERSION", "value": r["buildVersion"]},
            {"name": "METRICS_ENABLED", "value": "false"},
        ],
        "runtime environment or credentials drift",
    )
    require(
        container["securityContext"]
        == {
            "allowPrivilegeEscalation": False,
            "readOnlyRootFilesystem": True,
            "capabilities": {"drop": ["ALL"]},
        },
        "container security drift",
    )
    require(
        container["resources"]
        == {
            "requests": {"cpu": "500m", "memory": "768Mi", "ephemeral-storage": "32Mi"},
            "limits": {"cpu": "1", "memory": "1536Mi", "ephemeral-storage": "128Mi"},
        },
        "resource budget drift",
    )
    require(
        container["ports"] == [{"name": "http", "containerPort": 8080, "protocol": "TCP"}]
        and container["volumeMounts"] == [{"name": "tmp", "mountPath": "/tmp"}],
        "port or storage drift",
    )
    require(
        container["readinessProbe"]["httpGet"] == {"path": "/healthz", "port": "http"}
        and container["livenessProbe"]["httpGet"] == {"path": "/livez", "port": "http"},
        "probe drift",
    )
    require(
        objects["Service"]["spec"]
        == {
            "type": "ClusterIP",
            "selector": service_selector(False),
            "ports": [{"name": "http", "port": 8080, "targetPort": "http", "protocol": "TCP"}],
        },
        "service scope drift",
    )
    if public:
        require(
            objects["PublicService"]["spec"]
            == {
                "type": "ClusterIP",
                "selector": service_selector(True, uid),
                "ports": [{"name": "http", "port": 8080, "targetPort": "http", "protocol": "TCP"}],
            },
            "public Service scope drift",
        )
        ingress = objects["Ingress"]
        require(
            "annotations" not in ingress["metadata"]
            and ingress["spec"]
            == {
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
                                            "name": public_service_name(uid),
                                            "port": {"number": 8080},
                                        }
                                    },
                                }
                            ]
                        },
                    }
                ],
            },
            "public ingress scope drift",
        )
    return objects


def verify_registry(r, read=command):
    def obj(kind, ref, expected):
        raw = read(["oras", kind, "fetch", "--output", "-", ref], limit=1024 * 1024)
        require(digest(raw) == expected, "registry object does not match reviewed digest")
        return unique_json(raw)

    idx = obj("manifest", IMAGE + ":" + r["imageTag"], r["imageDigest"])
    require(
        idx.get("schemaVersion") == 2 and idx.get("mediaType") in INDEX_TYPES,
        "not an OCI image index",
    )
    require(
        obj("manifest", IMAGE + "@" + r["imageDigest"], r["imageDigest"]) == idx,
        "OCI index changed",
    )
    platforms = {}
    attestations = []
    seen = set()
    for entry in idx["manifests"]:
        ident, platform = entry["digest"], entry["platform"]
        require(
            match(ident, DIGEST) and ident not in seen and entry["mediaType"] in MANIFEST_TYPES,
            "invalid image descriptor",
        )
        seen.add(ident)
        arch, os_name = platform["architecture"], platform["os"]
        if (arch, os_name) == ("unknown", "unknown"):
            a = entry.get("annotations", {})
            require(
                a.get("vnd.docker.reference.type") == "attestation-manifest",
                "unexpected image index entry",
            )
            attestations.append(a.get("vnd.docker.reference.digest"))
            continue
        require(
            os_name == "linux"
            and arch in ("amd64", "arm64")
            and arch not in platforms
            and platform.get("variant") in (None, "v8" if arch == "arm64" else None),
            "unexpected platform",
        )
        platforms[arch] = ident
    require(
        platforms == {"amd64": r["imageAmd64Digest"], "arm64": r["imageArm64Digest"]}
        and all(a in platforms.values() for a in attestations),
        "platform membership mismatch",
    )
    configs = {}
    for arch, ident in platforms.items():
        manifest = obj("manifest", IMAGE + "@" + ident, ident)
        config = manifest["config"]
        require(
            manifest.get("schemaVersion") == 2
            and manifest.get("mediaType") in MANIFEST_TYPES
            and config["mediaType"] in CONFIG_TYPES
            and match(config["digest"], DIGEST)
            and manifest["layers"]
            and all(match(layer["digest"], DIGEST) for layer in manifest["layers"]),
            "platform manifest invalid",
        )
        cfg = obj("blob", IMAGE + "@" + config["digest"], config["digest"])
        image = cfg["config"]
        labels = image["Labels"]
        require(
            cfg["os"] == "linux"
            and cfg["architecture"] == arch
            and labels["org.opencontainers.image.source"] == SOURCE
            and labels["org.opencontainers.image.revision"] == r["sourceRevision"]
            and labels["org.opencontainers.image.created"] == r["buildTimestamp"]
            and [e for e in image["Env"] if e.startswith("DSPACE_VERSION=")]
            == ["DSPACE_VERSION=" + r["buildVersion"]]
            and image.get("Volumes") in (None, {}),
            "platform source, runtime version or storage mismatch",
        )
        configs[arch] = config["digest"]
    return configs


def verify_workflow(r, raw, read=command):
    path = f"repos/{REPO}/actions/runs/{r['workflowRunId']}/attempts/{r['workflowRunAttempt']}"
    run = unique_json(read(["gh", "api", path]))
    require(
        str(run["id"]) == r["workflowRunId"]
        and str(run["run_attempt"]) == r["workflowRunAttempt"]
        and run["head_sha"] == r["sourceRevision"]
        and run["head_branch"] == "v3.3"
        and run["event"] == "workflow_dispatch"
        and run["status"] == "completed"
        and run["conclusion"] == "success"
        and run["path"].split("@")[0] == ".github/workflows/ci-image.yml"
        and run["head_repository"]["full_name"] == REPO
        and run["actor"]["login"] == "futuroptimist"
        and run["triggering_actor"]["login"] == "futuroptimist",
        "not a successful exact preview dispatch",
    )
    import tempfile

    with tempfile.TemporaryDirectory(prefix="dspace-preview-receipt-") as directory:
        name = f"dspace-v33-preview-receipt-{r['workflowRunId']}-{r['workflowRunAttempt']}"
        read(
            [
                "gh",
                "run",
                "download",
                r["workflowRunId"],
                "--repo",
                REPO,
                "--name",
                name,
                "--dir",
                directory,
            ],
            timeout=120,
        )
        files = list(Path(directory).iterdir())
        require(
            len(files) == 1
            and files[0].name == "preview-image-receipt.json"
            and bounded_file(files[0], 32 * 1024) == raw,
            "reviewed receipt bytes differ from workflow artifact",
        )


def confirmation(r, action, expected_revision, chart_digest):
    return f"{LANE}:{action}:{expected_revision}:{r['sourceRevision']}:{chart_digest}"


def render(archive, values_path, receipt, public, read=command, uid=None):
    raw = read(
        ["helm", "template", LANE, str(archive), "--namespace", LANE, "-f", str(values_path)]
    )
    validate_render(raw, receipt, public, uid)
    return raw
