"""Actual Helm render and offline provenance/owner-operation guard contracts."""

import copy
import io
import json
import os
import shutil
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

        def verify_helm_artifact(self, r, public):
            calls.append(("artifact", public))

        def verify_live_ingress(self, public):
            calls.append(("ingress", public))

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
    assert calls[-4:] == [("artifact", False), ("ingress", False), "pod", "runtime"]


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


def test_network_samples_require_positive_controls_and_negative_tcp_udp(monkeypatch):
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

    monkeypatch.setattr(op.socket, "create_connection", lambda *a, **k: Positive())
    sample = {k: False for k in targets}
    udp = {"resolved": False}

    def read(argv, **kwargs):
        if argv[0] == "dig":
            return b"10.43.0.1\n"
        return raw(sample if "node:net" in argv[-2] else udp)

    target.read = read
    assert target.prove_egress(("pod", "uid", "node"), targets) == sorted(
        set(targets) | {"cluster-dns-udp"}
    )
    sample["node-api"] = True
    with pytest.raises(c.PreviewError, match="egress"):
        target.prove_egress(("pod", "uid", "node"), targets)
    sample["node-api"] = False
    udp["resolved"] = True
    with pytest.raises(c.PreviewError, match="UDP DNS"):
        target.prove_egress(("pod", "uid", "node"), targets)

    def unreachable(*a, **k):
        raise OSError

    monkeypatch.setattr(op.socket, "create_connection", unreachable)
    with pytest.raises(c.PreviewError, match="positive control"):
        target.prove_egress(("pod", "uid", "node"), targets)


def test_exact_staging_constructor_never_uses_default_or_mixed_cluster(tmp_path, monkeypatch):
    monkeypatch.setattr(op.Path, "home", staticmethod(lambda: tmp_path))
    path = tmp_path / ".kube" / "config-sugarkube-staging"
    path.parent.mkdir()
    path.write_text("fixture")
    nodes = [{"metadata": {"labels": {"sugarkube.cluster": op.CLUSTER, "sugarkube.env": "int"}}}]
    context = op.CONTEXT
    calls = []

    def read(argv, **kwargs):
        calls.append(argv)
        if "current-context" in argv:
            return context.encode()
        assert "--context" in argv and argv[argv.index("--context") + 1] == op.CONTEXT
        if "nodes" in argv:
            return raw({"items": nodes})
        return b"ok"

    assert op.Staging(path, read).nodes == nodes
    context = "sugar-prod"
    with pytest.raises(c.PreviewError, match="context"):
        op.Staging(path, read)
    context = op.CONTEXT
    nodes[0]["metadata"]["labels"]["sugarkube.cluster"] = "sugarkube-prod"
    with pytest.raises(c.PreviewError, match="cluster identity"):
        op.Staging(path, read)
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
