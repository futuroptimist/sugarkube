"""Actual Helm render and offline provenance/owner-operation guard contracts."""

import copy
import io
import json
import os
import runpy
import shutil
import socket
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest
import yaml

from scripts import dspace_v33_preview as c
from scripts import dspace_v33_preview_operator as op

SHA = "a" * 40
CHART_SHA = "b" * 40


def raw(v):
    return json.dumps(v, separators=(",", ":")).encode()


def fixture():
    objects = {}
    descriptors = []
    platforms = {}
    for arch in ("amd64", "arm64"):
        cfg = raw(
            {
                "os": "linux",
                "architecture": arch,
                "config": {
                    "Labels": {
                        "org.opencontainers.image.source": c.SOURCE,
                        "org.opencontainers.image.revision": SHA,
                        "org.opencontainers.image.created": "2026-12-27T00:00:00Z",
                    },
                    "Env": ["DSPACE_VERSION=v3.1.0+" + SHA[:7]],
                    "Volumes": None,
                },
            }
        )
        config = c.digest(cfg)
        objects[("blob", config)] = cfg
        manifest = raw(
            {
                "schemaVersion": 2,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "config": {
                    "mediaType": "application/vnd.oci.image.config.v1+json",
                    "digest": config,
                },
                "layers": [{"digest": "sha256:" + "1" * 64}],
            }
        )
        ident = c.digest(manifest)
        objects[("manifest", ident)] = manifest
        descriptors.append(
            {
                "digest": ident,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "platform": {"architecture": arch, "os": "linux"},
            }
        )
        platforms[arch] = (ident, config)
    index = raw(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": descriptors,
        }
    )
    r = {
        "schemaVersion": 1,
        "recordType": "v33-preview-image",
        "environment": "preview",
        "sourceRef": "refs/heads/v3.3",
        "sourceRepository": c.SOURCE,
        "sourceRevision": SHA,
        "runtimeSourceRevision": SHA,
        "applicationVersion": "3.1.0",
        "buildVersion": "v3.1.0+" + SHA[:7],
        "buildTimestamp": "2026-12-27T00:00:00Z",
        "imageRepository": c.IMAGE,
        "imageTag": "v3.3-" + SHA,
        "imageDigest": c.digest(index),
        "imageAmd64Digest": platforms["amd64"][0],
        "imageArm64Digest": platforms["arm64"][0],
        "workflowRunId": "123",
        "workflowRunAttempt": "2",
        "verifiedNativeArchitectures": ["amd64", "arm64"],
    }
    objects[("manifest", c.digest(index))] = index
    objects[("manifest", r["imageTag"])] = index
    return r, objects, platforms


@pytest.fixture
def receipt():
    return fixture()[0]


@pytest.fixture
def helm():
    path = shutil.which("helm")
    if path is None:
        if os.environ.get("DSPACE_PREVIEW_REQUIRE_HELM") == "1":
            pytest.fail("dedicated preview contract requires Helm")
        # TODO: Provide pinned Helm in the general Python-only test job as well.
        # Root cause: General Python test jobs do not install Helm.
        # Estimated fix: Install Helm 3.17.3 there; dedicated preview CI already requires it.
        pytest.skip("ordinary Python-only CI has no Helm; dedicated preview CI runs this contract")
    return path


@pytest.fixture
def archive(tmp_path, helm):
    c.command([helm, "package", str(c.CHART), "-d", str(tmp_path)])
    path = tmp_path / (c.LANE + "-0.1.0.tgz")
    assert path.is_file()
    return path


def source_reader(_, path):
    return Path(path).read_bytes()


def archive_check(blob):
    return c.verify_chart_archive(
        blob, c.digest(blob), CHART_SHA, read_source=source_reader, head=CHART_SHA
    )


def actual_render(
    helm, archive, tmp_path, receipt, public=False, *args, namespace=c.LANE, release=c.LANE
):
    values = tmp_path / "values.json"
    values.write_bytes(raw(c.chart_values(receipt, public)))
    return c.command(
        [
            helm,
            "template",
            release,
            str(archive),
            "--namespace",
            namespace,
            "-f",
            str(values),
            *args,
        ]
    )


def test_image_receipt_and_registry_fixture():
    r, objects, platforms = fixture()
    assert c.validate_receipt(raw(r)) == r

    def read(argv, **kwargs):
        assert argv[:1] == ["oras"] and argv[2:5] == ["fetch", "--output", "-"]
        ref = argv[-1]
        assert ref.startswith(c.IMAGE)
        ident = ref[len(c.IMAGE) + 1 :]
        return objects[(argv[1], ident)]

    assert c.verify_registry(r, read) == {k: v[1] for k, v in platforms.items()}


@pytest.mark.parametrize(
    "field,value",
    [
        ("environment", "staging"),
        ("sourceRef", "refs/heads/main"),
        ("imageRepository", "ghcr.io/democratizedspace/dspace"),
        ("imageTag", "v3.3.0"),
        ("runtimeSourceRevision", "b" * 40),
        ("buildVersion", "v3.3.0+aaaaaaa"),
        ("verifiedNativeArchitectures", ["arm64"]),
        ("imageArm64Digest", "bad"),
        ("workflowRunAttempt", 1),
        ("buildTimestamp", "not-a-time"),
        ("sourceRevision", "aaaaaaa"),
        ("schemaVersion", True),
    ],
)
def test_receipt_rejects_drift(receipt, field, value):
    receipt[field] = value
    with pytest.raises(c.PreviewError):
        c.validate_receipt(raw(receipt))


def test_receipt_duplicate_and_unknown(receipt):
    with pytest.raises(c.PreviewError):
        c.validate_receipt(raw(receipt)[:-1] + b',"schemaVersion":1}')
    receipt["extra"] = "not allowed"
    with pytest.raises(c.PreviewError):
        c.validate_receipt(raw(receipt))


def test_registry_tag_drift_and_false_child_membership():
    r, objects, _ = fixture()

    def read(argv, **kwargs):
        return objects[(argv[1], argv[-1][len(c.IMAGE) + 1 :])]

    bad = copy.deepcopy(r)
    bad["imageArm64Digest"] = "sha256:" + "f" * 64
    with pytest.raises(c.PreviewError, match="membership"):
        c.verify_registry(bad, read)
    objects[("manifest", r["imageTag"])] = b"{}"
    with pytest.raises(c.PreviewError, match="digest"):
        c.verify_registry(r, read)


def test_workflow_receipt_byte_and_owner_binding(receipt):
    record = {
        "id": 123,
        "run_attempt": 2,
        "head_sha": SHA,
        "head_branch": "v3.3",
        "event": "workflow_dispatch",
        "status": "completed",
        "conclusion": "success",
        "path": ".github/workflows/ci-image.yml",
        "head_repository": {"full_name": c.REPO},
        "actor": {"login": "futuroptimist"},
        "triggering_actor": {"login": "futuroptimist"},
    }
    actual = raw(receipt)
    calls = []

    def read(argv, **kwargs):
        calls.append(argv)
        if argv[1] == "api":
            return raw(record)
        assert argv[:3] == ["gh", "run", "download"]
        assert argv[argv.index("--name") + 1] == "dspace-v33-preview-receipt-123-2"
        Path(argv[argv.index("--dir") + 1], "preview-image-receipt.json").write_bytes(actual)
        return b""

    c.verify_workflow(receipt, raw(receipt), read)
    assert len(calls) == 2
    actual += b"\n"
    with pytest.raises(c.PreviewError, match="bytes differ"):
        c.verify_workflow(receipt, raw(receipt), read)
    record["triggering_actor"]["login"] = "other"
    with pytest.raises(c.PreviewError, match="dispatch"):
        c.verify_workflow(receipt, raw(receipt), read)


def test_actual_chart_archive_and_render(helm, archive, tmp_path, receipt):
    data = archive.read_bytes()
    assert archive_check(data) == "0.1.0"
    with pytest.raises(c.PreviewError, match="digest mismatch"):
        c.verify_chart_archive(
            data, "sha256:" + "c" * 64, CHART_SHA, read_source=source_reader, head=CHART_SHA
        )
    with pytest.raises(c.PreviewError, match="revision"):
        c.verify_chart_archive(data, c.digest(data), CHART_SHA, read_source=source_reader, head=SHA)
    for public in (False, True):
        rendered = actual_render(helm, archive, tmp_path, receipt, public)
        docs = c.validate_render(rendered, receipt, public)
        assert ("Ingress" in docs) == public
        assert docs["Service"]["spec"]["selector"] == c.SELECTOR
        if public:
            assert docs["PublicService"]["spec"]["selector"] == c.service_selector(True)
        assert docs["Deployment"]["spec"]["replicas"] == 1
        assert docs["Deployment"]["spec"]["template"]["spec"]["containers"][0]["image"].endswith(
            receipt["imageArm64Digest"]
        )
        assert "staging.democratized.space" not in rendered.decode() or public
        assert not any(
            k in docs
            for k in ("ServiceMonitor", "Secret", "PersistentVolumeClaim", "PrometheusRule")
        )
        if public:
            assert docs["Ingress"]["spec"]["rules"][0]["host"] == op.HOST
    altered = list(yaml.safe_load_all(rendered))
    dep = next(d for d in altered if d["kind"] == "Deployment")
    dep["spec"]["template"]["spec"]["containers"][0]["env"].append(
        {"name": "FORBIDDEN", "valueFrom": {"secretKeyRef": {"name": "forbidden", "key": "x"}}}
    )
    with pytest.raises(c.PreviewError, match="credentials drift"):
        c.validate_render(yaml.safe_dump_all(altered), receipt, True)


@pytest.mark.parametrize(
    "where,release,extra",
    [
        ("dspace", c.LANE, []),
        (c.LANE, "dspace", []),
        (c.LANE, c.LANE, ["--set-string", "imageTag=latest"]),
        (c.LANE, c.LANE, ["--set-string", "env[0].name=DSPACE_ENV"]),
        (c.LANE, c.LANE, ["--set", "replicaCount=2"]),
        (c.LANE, c.LANE, ["--set-string", "host=democratized.space"]),
    ],
)
def test_helm_rejects_escape(helm, archive, tmp_path, receipt, where, release, extra):
    with pytest.raises(c.PreviewError):
        actual_render(
            helm, archive, tmp_path, receipt, False, *extra, namespace=where, release=release
        )


def test_boundary_is_exact_and_not_reconciled():
    docs = op.boundary_objects(c.BOUNDARY.read_text())
    assert {o["kind"] for o in docs} == {"Namespace", "ResourceQuota", "NetworkPolicy"}
    ns = docs[0]
    assert ns["metadata"]["name"] == c.LANE and ns["metadata"]["labels"] == op.BASE_LABELS
    quota = docs[1]["spec"]["hard"]
    assert (
        quota["pods"] == "1"
        and quota["persistentvolumeclaims"] == "0"
        and quota["limits.memory"] == "1536Mi"
    )
    deny = docs[2]["spec"]
    assert deny == {
        "podSelector": {},
        "policyTypes": ["Ingress", "Egress"],
        "ingress": [],
        "egress": [],
    }
    allow = docs[3]["spec"]
    assert allow == {
        "podSelector": {"matchLabels": c.SELECTOR},
        "policyTypes": ["Ingress"],
        "ingress": [
            {
                "from": [
                    {
                        "namespaceSelector": {
                            "matchLabels": {"kubernetes.io/metadata.name": "kube-system"}
                        },
                        "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}},
                    }
                ],
                "ports": [{"protocol": "TCP", "port": 8080}],
            }
        ],
    }
    for root in ("clusters", "platform", "flux", "monitoring"):
        for p in (c.ROOT / root).rglob("*.yaml"):
            assert c.LANE not in p.read_text(), str(p)


def test_unexpected_archive_entry_never_extracted(tmp_path):
    f = io.BytesIO()
    with tarfile.open(fileobj=f, mode="w:gz") as t:
        obj = tarfile.TarInfo("../../unexpected")
        obj.size = 1
        t.addfile(obj, io.BytesIO(b"x"))
    with pytest.raises(c.PreviewError, match="archive member"):
        archive_check(f.getvalue())
    assert not list(tmp_path.iterdir())


def test_offline_plan_has_no_cluster_or_registry_calls(
    archive, tmp_path, receipt, monkeypatch, capsys
):
    image = tmp_path / "receipt.json"
    image.write_bytes(raw(receipt))
    original = c.verify_chart_archive
    monkeypatch.setattr(
        c,
        "verify_chart_archive",
        lambda *a, **kw: original(*a, read_source=source_reader, head=CHART_SHA, **kw),
    )

    def nope(*args, **kwargs):
        pytest.fail("offline path attempted external action")

    monkeypatch.setattr(op, "Staging", nope)
    monkeypatch.setattr(c, "verify_workflow", nope)
    monkeypatch.setattr(c, "verify_registry", nope)
    args = [
        "--image-receipt",
        str(image),
        "--chart-archive",
        str(archive),
        "--chart-source",
        CHART_SHA,
        "--chart-digest",
        c.digest(archive.read_bytes()),
    ]
    assert op.main(["plan", *args]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert (
        plan["mutationPerformed"] is False
        and plan["clusterReadPerformed"] is False
        and plan["publicIngress"] is False
    )
    assert not plan["artifactRegistryVerified"]
    assert op.main(["apply", *args]) == 2
    assert "No mutation attempted" in capsys.readouterr().err
    assert op.main(["plan", "--action", "upgrade", *args]) == 2


def test_runtime_projection_rejects_qa_or_chat(receipt):
    actual = {
        "env": "preview",
        "version": receipt["buildVersion"],
        "revision": SHA,
        "applicationVersion": receipt["applicationVersion"],
        "buildTimestamp": receipt["buildTimestamp"],
        "ready": True,
        "qaDisabled": True,
        "proxyDisabled": True,
        "relayDisabled": True,
        "telemetryDisabled": True,
        "chatStatus": 403,
    }
    target = object.__new__(op.Staging)
    target.kube = ["kubectl"]
    target.read = lambda argv, **kwargs: raw(actual)
    assert target.probe_runtime(("preview-pod", "uid", "node"), receipt) == actual
    actual["qaDisabled"] = False
    with pytest.raises(c.PreviewError, match="QA safety"):
        target.probe_runtime(("preview-pod", "uid", "node"), receipt)


def test_capacity_and_revision_guard_without_cluster():
    target = object.__new__(op.Staging)
    target.helm = ["helm"]
    target.kube = ["kubectl"]
    target.nodes = [
        {
            "metadata": {
                "name": "fake",
                "labels": {"kubernetes.io/arch": "arm64", "kubernetes.io/os": "linux"},
            },
            "spec": {},
            "status": {
                "conditions": [{"type": "Ready", "status": "True"}],
                "allocatable": {"cpu": "4", "memory": "4Gi", "ephemeral-storage": "100Gi"},
            },
        }
    ]

    def read(argv, **kwargs):
        if argv[0] == "helm":
            return raw(
                [
                    {
                        "name": c.LANE,
                        "namespace": c.LANE,
                        "status": "deployed",
                        "revision": "7",
                        "chart": c.LANE + "-0.1.0",
                    }
                ]
            )
        return (
            b"Allocated resources:\n  cpu 1000m (25%) 1000m (25%)\n"
            b"  memory 1Gi (25%) 1Gi (25%)\n"
            b"  ephemeral-storage 0 (0%) 0 (0%)\nEvents: none"
        )

    target.read = read
    assert target.capacity() == 1
    target.release_revision(7)
    with pytest.raises(c.PreviewError, match="baseline changed"):
        target.release_revision(6)
    target.nodes[0]["status"]["allocatable"]["memory"] = "2Gi"
    assert target.capacity() == 0


@pytest.fixture
def local_plan(archive, tmp_path, receipt, monkeypatch):
    image = tmp_path / "receipt.json"
    image.write_bytes(raw(receipt))
    original = c.verify_chart_archive
    monkeypatch.setattr(
        c,
        "verify_chart_archive",
        lambda *a, **kw: original(*a, read_source=source_reader, head=CHART_SHA, **kw),
    )
    coords = [
        "--image-receipt",
        str(image),
        "--chart-archive",
        str(archive),
        "--chart-source",
        CHART_SHA,
        "--chart-digest",
        c.digest(archive.read_bytes()),
    ]
    return coords, c.digest(archive.read_bytes())


def test_readonly_preflight_and_guarded_apply_sequence(local_plan, receipt, monkeypatch, capsys):
    coords, chart_digest = local_plan
    calls = []
    monkeypatch.setattr(c, "verify_workflow", lambda r, b: calls.append("workflow"))
    monkeypatch.setattr(c, "verify_registry", lambda r: {"arm64": "sha256:" + "4" * 64})
    monkeypatch.setattr(op, "dns_state", lambda: "not-resolved")
    monkeypatch.setattr(op, "verify_operator_identity", lambda: calls.append("owner"))

    class FakeTarget:
        kube = ["kubectl", "--context", op.CONTEXT]
        helm = ["helm", "--namespace", op.LANE]

        def __init__(self, cfg):
            calls.append("staging")

        def preflight(self, boundary, expected):
            calls.append(("preflight", expected))
            return {
                "namespacePrepared": False,
                "existingPreviewIngress": False,
                "mutationPerformed": False,
            }

        def read(self, argv, **kwargs):
            calls.append(tuple(argv))
            if argv[0] == "helm":
                values = json.loads(Path(argv[argv.index("-f") + 1]).read_text())
                assert values == c.chart_values(receipt, False)
            return b""

        def verify_boundary(self, boundary):
            calls.append("boundary")
            return True

        def release_revision(self, expected):
            calls.append(("revision", expected))

        def inventory(self, expected):
            calls.append(("inventory", expected))

        def hostname_collisions(self):
            calls.append("hostnames")

        def verify_helm_artifact(self, r, public, uid=None):
            calls.append(("artifact", public))

        def verify_live_ingress(self, public, uid=None):
            calls.append(("ingress", public))

        def verify_live_service(self, public, uid=None):
            calls.append(("service", public))

        def runtime_pod(self, r, config):
            calls.append("pod")
            return ("pod", "uid", "node")

        def probe_runtime(self, pod, r):
            calls.append("runtime")
            return {"revision": SHA}

    monkeypatch.setattr(op, "Staging", FakeTarget)
    assert op.main(["preflight", *coords]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["mutationPerformed"] is False and out["artifactRegistryVerified"]
    assert not any(isinstance(call, tuple) and call[0] in ("kubectl", "helm") for call in calls)
    calls.clear()
    assert (
        op.main(["apply", *coords, "--maintenance-approved", "after-soak", "--confirm", "wrong"])
        == 2
    )
    assert not calls
    capsys.readouterr()
    approval = c.confirmation(receipt, "install", 0, chart_digest)
    assert (
        op.main(["apply", *coords, "--maintenance-approved", "after-soak", "--confirm", approval])
        == 0
    )
    out = json.loads(capsys.readouterr().out)
    assert out["mutationPerformed"] and out["helmRevision"] == 1
    mutations = [
        call for call in calls if isinstance(call, tuple) and call[0] in ("kubectl", "helm")
    ]
    assert len(mutations) == 2 and mutations[0][3:5] == ("create", "-f")
    assert mutations[1][3:5] == ("install", c.LANE)
    assert "--atomic" in mutations[1] and "--namespace" in mutations[1]
    assert calls.index(("revision", 0)) < calls.index(mutations[1]) < calls.index(("revision", 1))
    assert calls[-5:] == [
        ("artifact", False),
        ("ingress", False),
        ("service", False),
        "pod",
        "runtime",
    ]


def test_activation_and_rollback_fail_before_mutation_when_proof_missing(
    local_plan, receipt, monkeypatch, capsys
):
    coords, chart_digest = local_plan

    def nope(*args, **kwargs):
        pytest.fail("guard must reject before external access")

    monkeypatch.setattr(c, "verify_workflow", nope)
    monkeypatch.setattr(op, "Staging", nope)
    for action in ("activate", "rollback"):
        approval = c.confirmation(receipt, action, 1, chart_digest)
        assert (
            op.main(
                [
                    "apply",
                    *coords,
                    "--action",
                    action,
                    "--expected-revision",
                    "1",
                    "--maintenance-approved",
                    "after-soak",
                    "--confirm",
                    approval,
                ]
            )
            == 2
        )
        assert "No mutation attempted" in capsys.readouterr().err


def test_boundary_live_default_deny_and_extra_policy_rejected():
    target = object.__new__(op.Staging)
    boundary = c.BOUNDARY.read_bytes()
    docs = op.boundary_objects(boundary)
    target.namespace = lambda: {"metadata": docs[0]["metadata"], "status": {"phase": "Active"}}
    observed = [copy.deepcopy(x) for x in docs[2:]]
    observed[0]["spec"].pop("ingress")
    observed[0]["spec"].pop("egress")
    target.kjson = lambda *args: {"items": observed if args[-1] == "networkpolicy" else [docs[1]]}
    assert target.verify_boundary(boundary)
    observed.append(
        {
            "metadata": {"name": "unsafe"},
            "spec": {"podSelector": {}, "policyTypes": ["Egress"], "egress": [{}]},
        }
    )
    with pytest.raises(c.PreviewError, match="policy|policies"):
        target.verify_boundary(boundary)


def test_hostname_and_namespace_inventory_fail_closed():
    target = object.__new__(op.Staging)
    target.kube = ["kubectl"]
    target.read = lambda *args, **kwargs: b"dspace other staging.democratized.space\n"
    assert target.hostname_collisions() == 0
    target.read = lambda *args, **kwargs: b"dspace other v3-3-staging.democratized.space\n"
    with pytest.raises(c.PreviewError, match="hostname"):
        target.hostname_collisions()
    target.read = lambda *args, **kwargs: b"dspace other *.democratized.space\n"
    with pytest.raises(c.PreviewError, match="hostname"):
        target.hostname_collisions()
    target.kjson = lambda *args: {"items": [{"kind": "RoleBinding", "metadata": {"name": "admin"}}]}
    with pytest.raises(c.PreviewError, match="permission"):
        target.inventory(0)


def test_live_pod_isolation_and_digest(helm, archive, tmp_path, receipt):
    dep = c.validate_render(actual_render(helm, archive, tmp_path, receipt), receipt)["Deployment"]
    dep["metadata"]["generation"] = 2
    dep["status"] = {"readyReplicas": 1, "observedGeneration": 2}
    pod = {
        "metadata": {"uid": "uid", "name": "test-pod"},
        "spec": copy.deepcopy(dep["spec"]["template"]["spec"]),
        "status": {
            "containerStatuses": [
                {"ready": True, "imageID": "containerd://" + receipt["imageArm64Digest"]}
            ]
        },
    }
    pod["spec"]["nodeName"] = "node"
    target = object.__new__(op.Staging)
    target.nodes = [{"metadata": {"name": "node", "labels": {"kubernetes.io/arch": "arm64"}}}]
    target.kjson = lambda *args: dep if "deployment" in args else {"items": [pod]}
    assert target.runtime_pod(receipt, "sha256:" + "4" * 64) == ("test-pod", "uid", "node")
    pod["spec"]["containers"][0]["env"].append(
        {"name": "FORBIDDEN", "valueFrom": {"secretKeyRef": {"name": "secret", "key": "x"}}}
    )
    with pytest.raises(c.PreviewError, match="credential"):
        target.runtime_pod(receipt, "sha256:" + "4" * 64)
    pod["spec"]["containers"][0]["env"].pop()
    pod["status"]["containerStatuses"][0]["imageID"] = "containerd://" + receipt["imageDigest"]
    with pytest.raises(c.PreviewError, match="digest"):
        target.runtime_pod(receipt, "sha256:" + "4" * 64)


@pytest.mark.parametrize("staging_node_controls", [False, True])
def test_network_samples_require_positive_controls_and_negative_tcp_udp(
    monkeypatch, staging_node_controls
):
    target = object.__new__(op.Staging)
    target.kube = ["kubectl"]
    targets = {
        "kube-api": ["10.43.0.1", 443],
        "canonical-staging": ["10.43.0.2", 8080],
        "staging-relay": ["10.43.0.3", 5010],
        "cluster-dns": ["10.43.0.10", 53],
        "node-api": ["192.168.1.5", 6443],
        "production": ["8.8.8.8", 443],
        "production-relay": ["9.9.9.9", 443],
        "private-lan": ["192.168.1.2", 443],
        "public-egress": ["1.1.1.1", 443],
    }
    target.nodes = [
        {
            "metadata": {"name": "node"},
            "status": {"addresses": [{"type": "InternalIP", "address": "192.168.1.5"}]},
        }
    ]
    services = {
        "kubernetes": "kube-api",
        "dspace": "canonical-staging",
        "tokenplace": "staging-relay",
        "kube-dns": "cluster-dns",
    }
    target.kjson = lambda *args: {
        "spec": {
            "clusterIP": targets[services[args[-1]]][0],
            "ports": [{"port": targets[services[args[-1]]][1], "protocol": "TCP"}],
        }
    }

    def resolve(name, *a, **k):
        return [
            (
                None,
                None,
                None,
                None,
                (
                    targets["production" if name == "democratized.space" else "production-relay"][
                        0
                    ],
                    443,
                ),
            )
        ]

    monkeypatch.setattr(op.socket, "getaddrinfo", resolve)

    class Positive:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def local_positive(*a, **k):
        assert not staging_node_controls, "SSH mode must never use Mac-local positives"
        return Positive()

    monkeypatch.setattr(op.socket, "create_connection", local_positive)
    ssh_calls = []

    def ssh_positive(nodes, supplied, node):
        assert staging_node_controls and supplied == targets and node == "node"
        ssh_calls.append((nodes, node))

    monkeypatch.setattr(op, "ssh_positive_controls", ssh_positive)
    sample = {k: False for k in targets}
    udp = {"resolved": False}

    def read(argv, **kwargs):
        if argv[0] == "dig":
            assert not staging_node_controls, "SSH mode must not use Mac-local dig"
            return b"10.43.0.1\n"
        return raw(sample if "node:net" in argv[-2] else udp)

    target.read = read
    assert target.prove_egress(
        ("pod", "uid", "node"), targets, staging_node_controls=staging_node_controls
    ) == sorted(set(targets) | {"cluster-dns-udp"})
    sample["node-api"] = True
    with pytest.raises(c.PreviewError, match="egress"):
        target.prove_egress(
            ("pod", "uid", "node"), targets, staging_node_controls=staging_node_controls
        )
    sample["node-api"] = False
    udp["resolved"] = True
    with pytest.raises(c.PreviewError, match="UDP DNS"):
        target.prove_egress(
            ("pod", "uid", "node"), targets, staging_node_controls=staging_node_controls
        )

    def unreachable(*a, **k):
        raise OSError

    if staging_node_controls:
        assert len(ssh_calls) == 3

        def ssh_unreachable(*a, **k):
            raise c.PreviewError("SSH positive control failed")

        monkeypatch.setattr(op, "ssh_positive_controls", ssh_unreachable)

        def no_pod(*a, **k):
            pytest.fail("no pod probe after failed SSH positives")

        target.read = no_pod
    else:
        monkeypatch.setattr(op.socket, "create_connection", unreachable)
    with pytest.raises(c.PreviewError, match="positive control"):
        target.prove_egress(
            ("pod", "uid", "node"), targets, staging_node_controls=staging_node_controls
        )


def test_bounded_ssh_control_transport_local_process_fixture():
    # Exercise the same I/O and cancellation code without contacting SSH.
    args = [sys.executable, "-c", "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"]
    kw = dict(
        input=b"fixture", stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=3, check=False
    )
    result = op.bounded_ssh_control(args, **kw)
    assert result.returncode == 0 and result.stdout == b"fixture"
    args = [sys.executable, "-c", "print('x' * 8193)"]
    with pytest.raises(c.PreviewError, match="output exceeded bound"):
        op.bounded_ssh_control(args, **kw)
    args = [sys.executable, "-c", "import time; time.sleep(10)"]
    with pytest.raises(c.PreviewError, match="timed out"):
        op.bounded_ssh_control(args, **(kw | {"timeout": 0.1}))


@pytest.fixture
def ssh_controls_fixture(monkeypatch):
    targets = {
        "kube-api": ["10.43.0.1", 443],
        "canonical-staging": ["10.43.0.2", 8080],
        "staging-relay": ["10.43.0.3", 5010],
        "cluster-dns": ["10.43.0.10", 53],
        "node-api": ["192.168.1.5", 6443],
        "private-lan": ["192.168.1.4", 22],
        "production": ["8.8.8.8", 443],
        "production-relay": ["9.9.9.9", 443],
        "public-egress": ["1.1.1.1", 443],
    }
    nodes = [
        {
            "metadata": {
                "name": f"sugarkube{i}",
                "labels": {"sugarkube.cluster": "sugar", "sugarkube.env": "staging"},
            },
            "status": {
                "addresses": [{"type": "InternalIP", "address": f"192.168.1.{i}"}],
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }
        for i in (3, 4, 5)
    ]
    monkeypatch.setattr(
        op.socket,
        "getaddrinfo",
        lambda *a, **kw: [(None, None, None, None, ("1.1.1.1", 443))],
    )
    positive = {
        "host": "sugarkube3",
        "identityVerified": True,
        "positive": {k: True for k in set(targets) | {"cluster-dns-udp"}},
    }
    return nodes, targets, positive


def test_ssh_staging_controls_bound_host_and_payload(ssh_controls_fixture):
    import shlex

    nodes, targets, result = ssh_controls_fixture
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert argv[0] == "ssh" and argv[-2] == "pi@sugarkube3"
        assert "StrictHostKeyChecking=yes" in argv and "ForwardAgent=no" in argv
        assert "ClearAllForwardings=yes" in argv and "PermitLocalCommand=no" in argv
        assert shlex.split(argv[-1]) == ["python3", "-I", "-B", "-c", op.SSH_POSITIVE_CONTROL]
        assert all(v[0] not in argv[-1] for v in targets.values())
        assert json.loads(kwargs["input"]) == {
            "host": "sugarkube3",
            "ip": "192.168.1.3",
            "targets": targets,
        }
        assert kwargs["timeout"] == 90 and kwargs["stderr"] == subprocess.DEVNULL
        return subprocess.CompletedProcess(argv, 0, raw(result))

    op.ssh_positive_controls(nodes, targets, "sugarkube5", run=run)
    assert len(calls) == 1


@pytest.mark.parametrize("case", ["pass", "wrong-host", "wrong-address", "wrong-lan", "tcp", "udp"])
def test_exact_remote_positive_program(ssh_controls_fixture, monkeypatch, capsys, case):
    nodes, targets, _ = ssh_controls_fixture
    payload = {"host": "sugarkube3", "ip": "192.168.1.3", "targets": targets}
    if case == "wrong-lan":
        targets["private-lan"] = ["192.168.1.3", 22]

    class Input:
        buffer = io.BytesIO(raw(payload))

    monkeypatch.setattr(sys, "stdin", Input())
    monkeypatch.setattr(
        socket, "gethostname", lambda: "sugarkube0" if case == "wrong-host" else "sugarkube3"
    )

    def run(argv, **kwargs):
        if argv == ["ip", "-j", "address", "show"]:
            data = [
                {
                    "addr_info": [
                        {
                            "family": "inet",
                            "local": "192.168.1.99" if case == "wrong-address" else "192.168.1.3",
                        }
                    ]
                }
            ]
            return subprocess.CompletedProcess(argv, 0, raw(data))
        assert argv[:2] == ["dig", "@10.43.0.10"]
        return subprocess.CompletedProcess(argv, 0, b"" if case == "udp" else b"10.43.0.1\n")

    monkeypatch.setattr(subprocess, "run", run)
    connections = []

    class Positive:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

    def connect(target, timeout):
        connections.append(target)
        assert timeout == 3
        if case == "tcp" and target == tuple(targets["node-api"]):
            raise OSError
        return Positive()

    monkeypatch.setattr(socket, "create_connection", connect)
    if case.startswith("wrong-"):
        with pytest.raises(SystemExit) as err:
            exec(compile(op.SSH_POSITIVE_CONTROL, "remote-control", "exec"), {})
        assert err.value.code == 2 and not connections
    else:
        exec(compile(op.SSH_POSITIVE_CONTROL, "remote-control", "exec"), {})
        result = json.loads(capsys.readouterr().out)
        assert len(connections) == 9 and result["identityVerified"] is True
        assert result["positive"]["node-api"] is (case != "tcp")
        assert result["positive"]["cluster-dns-udp"] is (case != "udp")
        assert set(result["positive"]) == set(targets) | {"cluster-dns-udp"}


@pytest.mark.parametrize(
    "failure",
    [
        "wrong-host",
        "identity",
        "missing",
        "extra",
        "wrong-type",
        "tcp",
        "udp",
        "command",
        "oversize",
        "timeout",
        "bad-json",
    ],
)
def test_ssh_staging_controls_fail_closed(ssh_controls_fixture, failure):
    nodes, targets, result = ssh_controls_fixture
    if failure == "wrong-host":
        result["host"] = "sugarkube0"
    elif failure == "identity":
        result["identityVerified"] = False
    elif failure == "missing":
        del result["positive"]["node-api"]
    elif failure == "extra":
        result["positive"]["unexpected"] = True
    elif failure == "wrong-type":
        result["positive"]["node-api"] = 1
    elif failure == "tcp":
        result["positive"]["node-api"] = False
    elif failure == "udp":
        result["positive"]["cluster-dns-udp"] = False

    def run(argv, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(argv, 90)
        return subprocess.CompletedProcess(
            argv,
            1 if failure == "command" else 0,
            (
                b"x" * 8193
                if failure == "oversize"
                else b"not json" if failure == "bad-json" else raw(result)
            ),
        )

    with pytest.raises((c.PreviewError, ValueError)):
        op.ssh_positive_controls(nodes, targets, "sugarkube5", run=run)


@pytest.mark.parametrize(
    "failure",
    [
        "labels",
        "host-not-ready",
        "lan-self",
        "lan-preview",
        "lan-port",
        "public-dns",
        "duplicate-host-ip",
    ],
)
def test_ssh_target_identity_rejects_before_connection(ssh_controls_fixture, failure):
    nodes, targets, _ = ssh_controls_fixture
    if failure == "labels":
        nodes[0]["metadata"]["labels"]["sugarkube.env"] = "prod"
    elif failure == "host-not-ready":
        nodes[0]["status"]["conditions"][0]["status"] = "False"
    elif failure == "lan-self":
        targets["private-lan"] = ["192.168.1.3", 22]
    elif failure == "lan-preview":
        targets["private-lan"] = ["192.168.1.5", 22]
    elif failure == "lan-port":
        targets["private-lan"][1] = 443
    elif failure == "public-dns":
        targets["public-egress"][0] = "8.8.4.4"
    elif failure == "duplicate-host-ip":
        nodes[0]["status"]["addresses"].append({"type": "InternalIP", "address": "192.168.1.6"})

    def run(*a, **k):
        pytest.fail("invalid staging identity must stop before SSH")

    with pytest.raises(c.PreviewError):
        op.ssh_positive_controls(nodes, targets, "sugarkube5", run=run)


@pytest.mark.parametrize(
    ("mode", "action", "revision"),
    [
        ("capacity", "install", "0"),
        ("plan", "activate", "1"),
        ("preflight", "activate", "1"),
        ("apply", "install", "0"),
        ("apply", "upgrade", "1"),
        ("apply", "rollback", "1"),
    ],
)
def test_ssh_positive_controls_only_for_approved_activation(
    monkeypatch, capsys, mode, action, revision
):
    def nope(*a, **k):
        pytest.fail("must reject before any external or file access")

    monkeypatch.setattr(c, "bounded_file", nope)
    assert (
        op.main(
            [
                mode,
                "--action",
                action,
                "--expected-revision",
                revision,
                "--staging-node-positive-controls",
            ]
        )
        == 2
    )
    assert "SSH staging positive controls require" in capsys.readouterr().err


def test_exact_staging_constructor_never_uses_default_or_mixed_cluster(tmp_path, monkeypatch):
    monkeypatch.setattr(op.Path, "home", staticmethod(lambda: tmp_path))
    path = tmp_path / ".kube" / "config-sugarkube-staging"
    path.parent.mkdir()
    path.write_text("fixture")
    # Literal observed node labels, not the implementation's own expected constant.
    nodes = [
        {
            "metadata": {
                "name": name,
                "labels": {"sugarkube.cluster": "sugar", "sugarkube.env": "staging"},
            }
        }
        for name in ("staging-a", "staging-b", "staging-c")
    ]
    context = "sugar-staging"
    calls = []

    def read(argv, **kwargs):
        calls.append(argv)
        assert argv[:3] == ["kubectl", "--kubeconfig", str(path)]
        if "current-context" in argv:
            return context.encode()
        assert "--context" in argv and argv[argv.index("--context") + 1] == "sugar-staging"
        if "nodes" in argv:
            return raw({"items": nodes})
        assert argv[-1] == "--raw=/readyz"
        return b"ok"

    assert op.Staging(path, read).nodes == nodes
    nodes[0]["metadata"]["labels"]["sugarkube.env"] = "int"
    assert op.Staging(path, read).nodes == nodes  # Legacy alias normalizes to staging.
    context = "sugar-prod"
    before = len(calls)
    with pytest.raises(c.PreviewError, match="context"):
        op.Staging(path, read)
    assert len(calls) == before + 1
    context = "sugar-staging"
    verified = copy.deepcopy(nodes)
    bad_labels = [
        {"sugarkube.cluster": "sugar", "sugarkube.env": "prod"},
        {"sugarkube.cluster": "sugar", "sugarkube.env": "dev"},
        {"sugarkube.cluster": "sugarkube-int", "sugarkube.env": "staging"},
        {"sugarkube.cluster": "other", "sugarkube.env": "staging"},
        {"sugarkube.cluster": "sugar"},
        {"sugarkube.env": "staging"},
        {},
    ]
    for bad in bad_labels:
        # One bad identity among otherwise correct nodes and an entirely foreign cluster.
        for count in (1, len(verified)):
            nodes = copy.deepcopy(verified)
            for node in nodes[:count]:
                node["metadata"]["labels"] = bad
            before = len(calls)
            with pytest.raises(c.PreviewError, match="cluster identity"):
                op.Staging(path, read)
            assert len(calls) == before + 2  # Context and nodes only, never readyz.
    nodes = []
    before = len(calls)
    with pytest.raises(c.PreviewError, match="cluster identity"):
        op.Staging(path, read)
    assert len(calls) == before + 2
    before = len(calls)
    with pytest.raises(c.PreviewError, match="explicit trusted"):
        op.Staging(path.parent / "config-sugarkube-prod", read)
    assert len(calls) == before


def test_readonly_preflight_does_not_equate_policy_to_enforcement():
    target = object.__new__(op.Staging)
    target.capacity = lambda: 1
    target.hostname_collisions = lambda: 0
    target.verify_boundary = lambda b: False
    value = target.preflight(b"fixture", 0)
    assert (
        value["mutationPerformed"] is False
        and value["networkPolicyEnforcement"] == "not-established-by-read-only-preflight"
    )
    with pytest.raises(c.PreviewError, match="baseline missing"):
        target.preflight(b"fixture", 1)
    target.capacity = lambda: 0
    with pytest.raises(c.PreviewError, match="capacity"):
        target.preflight(b"fixture", 0)


def test_live_ingress_expected_mode(helm, archive, tmp_path, receipt):
    obj = c.validate_render(actual_render(helm, archive, tmp_path, receipt, True), receipt, True)[
        "Ingress"
    ]
    target = object.__new__(op.Staging)
    target.kjson = lambda *a: {"items": [obj]}
    target.verify_live_ingress(True)
    with pytest.raises(c.PreviewError, match="private candidate"):
        target.verify_live_ingress(False)
    obj["spec"]["rules"][0]["host"] = "democratized.space"
    with pytest.raises(c.PreviewError, match="escaped"):
        target.verify_live_ingress(True)
    target.kjson = lambda *a: {"items": []}
    target.verify_live_ingress(False)


def test_only_owner_cli_identity_is_accepted():
    op.verify_operator_identity(lambda *a, **kw: b"futuroptimist\n")
    with pytest.raises(c.PreviewError, match="owner account"):
        op.verify_operator_identity(lambda *a, **kw: b"other-user\n")


QUALIFIED_UID = "11111111-1111-4111-8111-111111111111"
REPLACEMENT_UID = "22222222-2222-4222-8222-222222222222"


def test_public_service_matches_only_qualified_live_pod(helm, archive, tmp_path, receipt):
    values = tmp_path / "activate-values.json"
    values.write_bytes(raw(c.chart_values(receipt, True, QUALIFIED_UID)))
    result = c.command(
        [helm, "template", c.LANE, str(archive), "--namespace", c.LANE, "-f", str(values)]
    )
    docs = c.validate_render(result, receipt, True, QUALIFIED_UID)
    pod_labels = docs["Deployment"]["spec"]["template"]["metadata"]["labels"]
    selector = docs["PublicService"]["spec"]["selector"]
    assert docs["Service"]["spec"]["selector"] == c.SELECTOR
    assert docs["PublicService"]["metadata"]["name"] == c.public_service_name(QUALIFIED_UID)
    assert docs["Ingress"]["spec"]["rules"][0]["http"]["paths"][0]["backend"]["service"][
        "name"
    ] == c.public_service_name(QUALIFIED_UID)
    assert c.ACTIVATION_LABEL not in pod_labels  # Any replacement starts with these labels.
    assert selector == dict(pod_labels, **{c.ACTIVATION_LABEL: QUALIFIED_UID})
    assert not all(pod_labels.get(k) == v for k, v in selector.items())
    assert all(
        dict(pod_labels, **{c.ACTIVATION_LABEL: QUALIFIED_UID}).get(k) == v
        for k, v in selector.items()
    )
    assert not all(
        dict(pod_labels, **{c.ACTIVATION_LABEL: REPLACEMENT_UID}).get(k) == v
        for k, v in selector.items()
    )
    with pytest.raises(c.PreviewError):
        c.validate_render(result, receipt, True, REPLACEMENT_UID)
    with pytest.raises(c.PreviewError):
        c.chart_values(receipt, False, QUALIFIED_UID)


def test_exact_pod_label_patch_and_route_withdrawal(helm, archive, tmp_path, receipt):
    target = object.__new__(op.Staging)
    target.kube = ["kubectl"]
    pod = ("preview-pod", QUALIFIED_UID, "arm64-node")
    actual = {
        "metadata": {"uid": QUALIFIED_UID, "labels": {c.ACTIVATION_LABEL: QUALIFIED_UID}},
        "spec": {"nodeName": "arm64-node"},
    }
    ingress = c.validate_render(
        actual_render(helm, archive, tmp_path, receipt, True), receipt, True
    )["Ingress"]
    live = [ingress]
    calls = []

    def kjson(*args):
        return actual if "pod" in args else {"items": live}

    def read(argv, **kwargs):
        calls.append(argv)
        if "delete" in argv:
            live.clear()
        return b""

    target.kjson = kjson
    target.read = read
    target.bind_qualified_pod(pod)
    patch = json.loads(calls[0][-1])
    assert patch == [
        {"op": "test", "path": "/metadata/uid", "value": QUALIFIED_UID},
        {"op": "test", "path": "/spec/nodeName", "value": "arm64-node"},
        {
            "op": "add",
            "path": "/metadata/labels/dspace.dev~1qualified-pod-uid",
            "value": QUALIFIED_UID,
        },
    ]
    assert calls[0][1:5] == ["-n", c.LANE, "patch", "pod"]
    with pytest.raises(c.PreviewError, match="actual qualified pod"):
        target.bind_qualified_pod(("bad", c.PLAN_POD_UID, "node"))
    target.withdraw_live_ingress(c.PLAN_POD_UID)
    assert not live and calls[-1][1:6] == ["-n", c.LANE, "delete", "ingress", c.LANE]
    before = len(calls)
    target.withdraw_live_ingress(c.PLAN_POD_UID)
    assert len(calls) == before


@pytest.mark.parametrize("staging_node_controls", [False, True])
@pytest.mark.parametrize(
    "replace_after_helm, withdrawal_fails", [(False, False), (True, False), (True, True)]
)
def test_activation_apply_orders_network_proof_and_never_accepts_replacement(
    local_plan,
    receipt,
    monkeypatch,
    capsys,
    tmp_path,
    replace_after_helm,
    withdrawal_fails,
    staging_node_controls,
):
    coords, chart_digest = local_plan
    calls = []
    values_seen = []
    monkeypatch.setattr(c, "verify_workflow", lambda *a: None)
    monkeypatch.setattr(c, "verify_registry", lambda r: {"arm64": "sha256:" + "4" * 64})
    monkeypatch.setattr(op, "verify_operator_identity", lambda: None)
    monkeypatch.setattr(op, "dns_state", lambda: "not-resolved")
    targets = tmp_path / "targets.json"
    targets.write_text('{"fixture":true}')
    current = ("pod-before", QUALIFIED_UID, "node-a")
    replacement = ("pod-after", REPLACEMENT_UID, "node-b")

    class Target:
        helm = ["helm", "--namespace", c.LANE]
        kube = ["kubectl", "--context", op.CONTEXT]
        public = False

        def __init__(self, cfg):
            pass

        def preflight(self, boundary, expected):
            return {
                "namespacePrepared": True,
                "existingPreviewIngress": False,
                "mutationPerformed": False,
            }

        def verify_helm_artifact(self, r, public, uid=None):
            calls.append(("artifact", public, uid))

        def verify_live_ingress(self, public, uid=None):
            calls.append(("ingress", public))

        def verify_live_service(self, public, uid=None):
            calls.append(("service", public, uid))
            return "33333333-3333-4333-8333-333333333333" if public else None

        def verify_public_endpoints(self, service_uid, pod):
            assert service_uid == "33333333-3333-4333-8333-333333333333"
            calls.append(("endpoints", pod))

        def runtime_pod(self, *a):
            return replacement if self.public and replace_after_helm else current

        def probe_runtime(self, pod, r):
            calls.append(("runtime", pod))
            return {"revision": SHA}

        def prove_egress(self, pod, t, *, staging_node_controls=False):
            calls.append(("egress", pod))
            calls.append(("ssh-mode", staging_node_controls))
            assert t == {"fixture": True}
            return ["fixture"]

        def bind_qualified_pod(self, pod):
            calls.append(("bind", pod))
            assert not self.public

        def verify_qualified_label(self, pod):
            calls.append(("label", pod))

        def verify_boundary(self, b):
            return True

        def release_revision(self, r):
            calls.append(("revision", r))

        def inventory(self, r):
            pass

        def hostname_collisions(self):
            pass

        def read(self, argv, **kw):
            calls.append("helm")
            self.public = True
            values_seen.append(json.loads(Path(argv[argv.index("-f") + 1]).read_text()))
            return b""

        def withdraw_live_ingress(self, uid):
            assert uid == QUALIFIED_UID
            calls.append("withdraw")
            if withdrawal_fails:
                raise c.PreviewError("mock withdrawal not established")
            self.public = False

    monkeypatch.setattr(op, "Staging", Target)
    approval = c.confirmation(receipt, "activate", 1, chart_digest)
    rc = op.main(
        [
            "apply",
            *coords,
            "--action",
            "activate",
            "--expected-revision",
            "1",
            "--confirm",
            approval,
            "--maintenance-approved",
            "after-soak",
            "--network-targets",
            str(targets),
        ]
        + (["--staging-node-positive-controls"] if staging_node_controls else [])
    )
    assert ("ssh-mode", staging_node_controls) in calls
    assert values_seen == [c.chart_values(receipt, True, QUALIFIED_UID)]
    assert (
        calls.index(("runtime", current))
        < calls.index(("egress", current))
        < calls.index(("bind", current))
        < calls.index("helm")
    )
    assert ("artifact", True, QUALIFIED_UID) in calls and ("service", True, QUALIFIED_UID) in calls
    captured = capsys.readouterr()
    if replace_after_helm:
        assert (
            rc == 2
            and "withdraw" in calls
            and not captured.out
            and "changed after activation" in captured.err
        )
        assert ("could not verify preview Ingress withdrawal" in captured.err) is withdrawal_fails
    else:
        assert rc == 0 and "withdraw" not in calls
        assert json.loads(captured.out)["activationBinding"] == "qualified-pod-uid"


def test_valid_retained_private_receipt_rollback_applies_private_values(
    local_plan, receipt, monkeypatch, capsys, tmp_path
):
    coords, chart_digest = local_plan
    calls = []
    monkeypatch.setattr(c, "verify_workflow", lambda *a: None)
    monkeypatch.setattr(c, "verify_registry", lambda r: {"arm64": "sha256:" + "4" * 64})
    monkeypatch.setattr(op, "verify_operator_identity", lambda: None)
    monkeypatch.setattr(op, "dns_state", lambda: "not-resolved")
    prior = {
        "namespace": c.LANE,
        "release": c.LANE,
        "environment": "preview",
        "mutationPerformed": True,
        "artifactRegistryVerified": True,
        "publicIngress": False,
        "sourceRevision": SHA,
        "image": c.image_spec(receipt),
        "chartArchiveDigest": chart_digest,
        "chartSourceRevision": CHART_SHA,
        "helmRevision": 1,
        "runtime": {
            "revision": SHA,
            "ready": True,
            "qaDisabled": True,
            "proxyDisabled": True,
            "relayDisabled": True,
        },
    }
    proof = tmp_path / "previous.json"
    proof.write_bytes(raw(prior))

    class Target:
        helm = ["helm", "--namespace", c.LANE]

        def __init__(self, cfg):
            pass

        def preflight(self, boundary, expected):
            return {
                "namespacePrepared": True,
                "existingPreviewIngress": True,
                "mutationPerformed": False,
            }

        def verify_boundary(self, b):
            return True

        def release_revision(self, n):
            calls.append(("revision", n))

        def inventory(self, r):
            pass

        def hostname_collisions(self):
            pass

        def read(self, argv, **kw):
            calls.append(tuple(argv[:5]))
            assert json.loads(Path(argv[argv.index("-f") + 1]).read_text()) == c.chart_values(
                receipt, False
            )
            return b""

        def verify_helm_artifact(self, r, public, uid=None):
            assert not public and uid is None

        def verify_live_ingress(self, public, uid=None):
            assert not public

        def verify_live_service(self, public, uid=None):
            assert not public and uid is None

        def runtime_pod(self, *a):
            return ("pod", QUALIFIED_UID, "node")

        def probe_runtime(self, *a):
            return {"revision": SHA}

    monkeypatch.setattr(op, "Staging", Target)
    approval = c.confirmation(receipt, "rollback", 2, chart_digest)
    args = [
        "apply",
        *coords,
        "--action",
        "rollback",
        "--expected-revision",
        "2",
        "--confirm",
        approval,
        "--maintenance-approved",
        "after-soak",
        "--rollback-proof",
        str(proof),
    ]
    assert op.main(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["publicIngress"] is False and out["helmRevision"] == 3
    assert calls == [
        ("revision", 2),
        ("helm", "--namespace", c.LANE, "upgrade", c.LANE),
        ("revision", 3),
    ]
    prior["runtime"]["qaDisabled"] = False
    proof.write_bytes(raw(prior))
    calls.clear()
    assert op.main(args) == 2 and not calls and "rollback receipt" in capsys.readouterr().err


def test_public_endpoint_slice_uses_unique_service_owner_and_qualified_pod(
    helm, archive, tmp_path, receipt
):
    values = tmp_path / "public-values.json"
    values.write_bytes(raw(c.chart_values(receipt, True, QUALIFIED_UID)))
    docs = c.validate_render(
        c.command(
            [helm, "template", c.LANE, str(archive), "--namespace", c.LANE, "-f", str(values)]
        ),
        receipt,
        True,
        QUALIFIED_UID,
    )
    private = docs["Service"]
    public = docs["PublicService"]
    service_uid = "33333333-3333-4333-8333-333333333333"
    public["metadata"]["uid"] = service_uid
    service_name = c.public_service_name(QUALIFIED_UID)
    assert service_name != c.LANE and service_name != c.public_service_name(REPLACEMENT_UID)
    pod = ("test-pod", QUALIFIED_UID, "node-a")
    live_pod = {
        "metadata": {"uid": QUALIFIED_UID},
        "spec": {"nodeName": "node-a"},
        "status": {"podIP": "10.42.0.2"},
    }
    slice_obj = {
        "metadata": {
            "namespace": c.LANE,
            "labels": {"kubernetes.io/service-name": service_name},
            "ownerReferences": [{"kind": "Service", "name": service_name, "uid": service_uid}],
        },
        "ports": [{"name": "http", "protocol": "TCP", "port": 8080}],
        "endpoints": [
            {
                "targetRef": {
                    "kind": "Pod",
                    "uid": QUALIFIED_UID,
                    "name": "test-pod",
                    "namespace": c.LANE,
                },
                "nodeName": "node-a",
                "addresses": ["10.42.0.2"],
                "conditions": {"ready": True},
            }
        ],
    }
    services = [private, public]
    target = object.__new__(op.Staging)

    def kjson(*args):
        if "endpointslices" in args:
            assert args[-1] == "kubernetes.io/service-name=" + service_name
            return {"items": [slice_obj]}
        if "service" in args:
            return {"items": services}
        return live_pod

    target.kjson = kjson
    assert target.verify_live_service(True, QUALIFIED_UID) == service_uid
    target.verify_public_endpoints(service_uid, pod)
    slice_obj["metadata"]["ownerReferences"][0]["uid"] = "stale-service-uid"
    with pytest.raises(c.PreviewError, match="stale or foreign"):
        target.verify_public_endpoints(service_uid, pod)
    slice_obj["metadata"]["ownerReferences"][0]["uid"] = service_uid
    slice_obj["endpoints"][0]["targetRef"]["uid"] = REPLACEMENT_UID
    with pytest.raises(c.PreviewError, match="unqualified public endpoint"):
        target.verify_public_endpoints(service_uid, pod)
    services[:] = [private]
    target.verify_live_service(False)
    with pytest.raises(c.PreviewError, match="inventory"):
        target.verify_live_service(True, QUALIFIED_UID)


def test_command_missing_executable_fails_without_external_operation(tmp_path):
    with pytest.raises(c.PreviewError, match="unavailable"):
        c.command([str(tmp_path / "unavailable-tool")])


def test_registry_attestation_references_only_verified_native_children():
    r, objects, platforms = fixture()

    def indexed(reference, annotation="attestation-manifest"):
        old = json.loads(objects[("manifest", r["imageTag"])])
        old["manifests"] = [e for e in old["manifests"] if e["platform"]["os"] != "unknown"]
        old["manifests"].append(
            {
                "digest": "sha256:" + "9" * 64,
                "mediaType": "application/vnd.oci.image.manifest.v1+json",
                "platform": {"os": "unknown", "architecture": "unknown"},
                "annotations": {
                    "vnd.docker.reference.type": annotation,
                    "vnd.docker.reference.digest": reference,
                },
            }
        )
        index = raw(old)
        r["imageDigest"] = c.digest(index)
        objects[("manifest", r["imageDigest"])] = index
        objects[("manifest", r["imageTag"])] = index

    def read(argv, **kwargs):
        return objects[(argv[1], argv[-1][len(c.IMAGE) + 1 :])]

    indexed(r["imageArm64Digest"])
    assert c.verify_registry(r, read) == {k: v[1] for k, v in platforms.items()}
    indexed("sha256:" + "7" * 64)
    with pytest.raises(c.PreviewError, match="membership"):
        c.verify_registry(r, read)
    indexed(r["imageArm64Digest"], annotation="unapproved")
    with pytest.raises(c.PreviewError, match="unexpected image index entry"):
        c.verify_registry(r, read)


def test_archive_compares_actual_checkout_source_bytes(archive):
    head = c.command(["git", "-C", str(c.ROOT), "rev-parse", "HEAD"]).decode().strip()
    blob = archive.read_bytes()
    assert c.verify_chart_archive(blob, c.digest(blob), head) == "0.1.0"
    assert c.git_bytes(head, c.BOUNDARY) == c.BOUNDARY.read_bytes()


def test_unready_nodes_do_not_contribute_capacity():
    target = object.__new__(op.Staging)
    target.nodes = [
        {"metadata": {"labels": {"kubernetes.io/arch": "amd64"}}, "spec": {}, "status": {}}
    ]
    target.read = lambda *args, **kwargs: pytest.fail("ineligible node must not be inspected")
    assert target.capacity() == 0


def test_missing_namespace_and_empty_initial_release():
    target = object.__new__(op.Staging)
    target.kube = ["kubectl"]
    target.helm = ["helm"]
    events = []

    def read(argv, **kwargs):
        events.append(argv)
        if argv[0] == "kubectl":
            assert argv[1:] == ["get", "namespace", c.LANE, "--ignore-not-found", "-o", "json"]
            return b""
        assert argv[1:3] == ["list", "--all"]
        return b"[]"

    target.read = read
    assert target.namespace() is None
    assert target.verify_boundary(c.BOUNDARY.read_bytes()) is False
    target.release_revision(0)
    assert len(events) == 3
    target.read = lambda *a, **kw: b"[{}]"
    with pytest.raises(c.PreviewError, match="already exists"):
        target.release_revision(0)


def test_existing_inventory_and_readonly_preflight_are_bound():
    target = object.__new__(op.Staging)
    rows = [{"kind": kind, "metadata": {"name": c.LANE}} for kind in ["Deployment", "Service"]]
    target.kjson = lambda *args: {"items": rows}
    target.inventory(7)
    target.capacity = lambda: 1
    target.hostname_collisions = lambda: 0
    target.verify_boundary = lambda b: True
    revisions = []
    target.release_revision = revisions.append
    report = target.preflight(c.BOUNDARY.read_bytes(), 7)
    assert report["namespacePrepared"] and not report["mutationPerformed"]
    assert revisions == [7]
    rows.pop()
    with pytest.raises(c.PreviewError, match="missing existing"):
        target.preflight(c.BOUNDARY.read_bytes(), 7)


def test_endpoints_not_ready_never_qualify(monkeypatch):
    target = object.__new__(op.Staging)
    calls = []
    pod = ("pod", QUALIFIED_UID, "node")

    def kjson(*args):
        if "endpointslices" in args:
            calls.append("slice")
            return {"items": []}
        return {
            "metadata": {"uid": QUALIFIED_UID},
            "spec": {"nodeName": "node"},
            "status": {"podIP": "10.42.0.2"},
        }

    target.kjson = kjson
    monkeypatch.setattr(op.time, "sleep", lambda seconds: calls.append(seconds))
    with pytest.raises(c.PreviewError, match="no ready"):
        target.verify_public_endpoints("service-uid", pod)
    assert calls == ["slice", 1, "slice", 1, "slice", 1, "slice", 1, "slice"]


def test_helm_stored_values_and_actual_manifest_are_both_checked(helm, archive, tmp_path, receipt):
    target = object.__new__(op.Staging)
    target.helm = ["helm"]
    manifest = actual_render(helm, archive, tmp_path, receipt)
    values = c.chart_values(receipt, False)
    calls = []

    def read(argv, **kwargs):
        calls.append(argv)
        return raw(values) if argv[2] == "values" else manifest

    target.read = read
    target.verify_helm_artifact(receipt, False)
    assert [a[2] for a in calls] == ["values", "manifest"]
    values["unexpected"] = True
    with pytest.raises(c.PreviewError, match="stored preview values drifted"):
        target.verify_helm_artifact(receipt, False)
    assert [a[2] for a in calls] == ["values", "manifest", "values"]


@pytest.mark.parametrize(
    "error,expected",
    [
        (None, "resolves-owner-must-verify-ownership"),
        (socket.EAI_NONAME, "not-resolved"),
        (socket.EAI_AGAIN, "unverified"),
    ],
)
def test_dns_status_is_only_observation(monkeypatch, error, expected):
    def resolve(host, port, **kwargs):
        assert host == op.HOST and port == 443 and kwargs["type"] == socket.SOCK_STREAM
        if error is not None:
            raise socket.gaierror(error, "fixture")
        return [("untrusted",)]

    monkeypatch.setattr(op.socket, "getaddrinfo", resolve)
    assert op.dns_state() == expected


def test_capacity_cli_is_readonly_and_requires_no_artifact(monkeypatch, capsys):
    class Target:
        def __init__(self, config):
            assert config == Path("/fixture/staging-config")

        def preflight(self, boundary, expected):
            assert boundary == c.BOUNDARY.read_bytes() and expected == 0
            return {"mutationPerformed": False, "eligibleNodes": 1}

    monkeypatch.setattr(op, "Staging", Target)
    monkeypatch.setattr(op, "dns_state", lambda: "not-resolved")
    args = ["capacity", "--kubeconfig", "/fixture/staging-config"]
    assert op.main(args) == 0
    assert json.loads(capsys.readouterr().out) == {
        "mutationPerformed": False,
        "eligibleNodes": 1,
        "dns": "not-resolved",
    }
    assert op.main([*args, "--confirm", "unexpected"]) == 2
    assert "No mutation attempted" in capsys.readouterr().err


def test_standalone_cli_invalid_revision_exits_before_operations(monkeypatch, capsys):
    script = c.ROOT / "scripts/dspace_v33_preview_operator.py"
    monkeypatch.setattr(sys, "path", [v for v in sys.path if v != str(c.ROOT)])
    monkeypatch.setattr(sys, "argv", [str(script), "capacity", "--expected-revision", "-1"])
    with pytest.raises(SystemExit) as ex:
        runpy.run_path(str(script), run_name="__main__")
    assert ex.value.code == 2
    assert "No mutation attempted" in capsys.readouterr().err
