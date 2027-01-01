"""Offline guards for the owner-approved, conditional image-only change."""

import datetime as dt
import importlib.util
import json
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location(
    "upgrade", ROOT / "scripts/cloudflare_tunnel_image_upgrade.py"
)
upgrade = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(upgrade)


def deployment():
    return {
        "metadata": {
            "name": upgrade.NAME,
            "namespace": upgrade.NS,
            "uid": "fixture-uid",
            "resourceVersion": "4",
            "generation": 3,
            "labels": {"app.kubernetes.io/managed-by": "Helm"},
            "annotations": {
                "meta.helm.sh/release-name": upgrade.NAME,
                "meta.helm.sh/release-namespace": upgrade.NS,
            },
        },
        "spec": {
            "replicas": 2,
            "strategy": {
                "type": "RollingUpdate",
                "rollingUpdate": {"maxUnavailable": 0, "maxSurge": 1},
            },
            "selector": {"matchLabels": upgrade.LABELS},
            "template": {
                "metadata": {"labels": upgrade.LABELS},
                "spec": {
                    "affinity": {
                        "podAntiAffinity": {
                            "requiredDuringSchedulingIgnoredDuringExecution": [
                                {
                                    "topologyKey": "kubernetes.io/hostname",
                                    "labelSelector": {"matchLabels": upgrade.LABELS},
                                }
                            ]
                        }
                    },
                    "containers": [
                        {
                            "name": "cloudflared",
                            "image": upgrade.OLD["staging"][0],
                            "command": [
                                "cloudflared",
                                "tunnel",
                                "--no-autoupdate",
                                "--metrics",
                                "0.0.0.0:2000",
                                "run",
                            ],
                            "readinessProbe": {"httpGet": {"path": "/ready", "port": 2000}},
                            "env": [
                                {
                                    "name": "TUNNEL_TOKEN",
                                    "valueFrom": {
                                        "secretKeyRef": {"name": "tunnel-token", "key": "token"}
                                    },
                                }
                            ],
                        }
                    ],
                },
            },
        },
        "status": {
            "observedGeneration": 3,
            "replicas": 2,
            "updatedReplicas": 2,
            "readyReplicas": 2,
            "availableReplicas": 2,
        },
    }


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d["spec"].update(replicas=1),
        lambda d: d["metadata"].pop("resourceVersion"),
        lambda d: d["metadata"].update(resourceVersion=""),
        lambda d: d["spec"]["strategy"]["rollingUpdate"].update(maxUnavailable=1),
        lambda d: d["spec"]["strategy"]["rollingUpdate"].update(maxSurge=0),
        lambda d: d["spec"]["template"]["spec"].update(affinity={}),
        lambda d: d["spec"]["template"]["spec"].update(nodeSelector={"custom": "value"}),
        lambda d: d["spec"]["template"]["spec"]["containers"][0].update(livenessProbe={"x": 1}),
        lambda d: d["spec"]["template"]["spec"]["containers"][0].update(
            env=[{"name": "TUNNEL_TOKEN", "value": "fixture-only"}]
        ),
        lambda d: d["spec"]["template"]["spec"]["containers"][0].update(
            resources={"requests": {"cpu": "10m"}}
        ),
        lambda d: d["metadata"]["annotations"].update({"meta.helm.sh/release-name": "other"}),
        lambda d: d["spec"]["template"]["spec"]["containers"][0].update(image="untrusted:latest"),
    ],
)
def test_drift_fails_closed(mutate):
    value = deployment()
    mutate(value)
    with pytest.raises(upgrade.Stop):
        upgrade.deployment_guard(value, (upgrade.OLD["staging"][0],))


def test_atomic_patch_has_exact_four_tests_and_one_replacement():
    value = deployment()
    before = upgrade.deployment_guard(value, (upgrade.OLD["staging"][0],))
    ops = upgrade.patch_operations(before, upgrade.PIN)
    assert [op["op"] for op in ops] == ["test"] * 4 + ["replace"]
    assert ops[0]["value"] == "fixture-uid"
    assert ops[1]["value"] == "4"
    assert ops[-2]["value"] == upgrade.OLD["staging"][0]
    assert ops[-1] == {
        "op": "replace",
        "path": "/spec/template/spec/containers/0/image",
        "value": upgrade.PIN,
    }
    value["spec"]["template"]["spec"]["containers"][0]["image"] = upgrade.PIN
    after = upgrade.deployment_guard(value, (upgrade.PIN,))
    assert after["templateHash"] == before["templateHash"]
    assert upgrade.settled(value)
    value["metadata"]["generation"] += 1
    assert not upgrade.settled(value)


def test_window_and_plan_checksum():
    current = dt.datetime(2026, 12, 31, 22, 0, tzinfo=dt.timezone.utc)
    plan = {"captured": current.isoformat()}
    checksum = upgrade.digest(plan)
    deadline = (current + dt.timedelta(minutes=10)).isoformat()
    upgrade.owner_window(plan, checksum, deadline, current)
    for proposed, end, timestamp in [
        ("wrong", deadline, current),
        (checksum, (current + dt.timedelta(minutes=5)).isoformat(), current),
        (checksum, (current + dt.timedelta(hours=2)).isoformat(), current),
        (
            checksum,
            (current + dt.timedelta(hours=1)).isoformat(),
            current + dt.timedelta(minutes=11),
        ),
    ]:
        with pytest.raises(upgrade.Stop):
            upgrade.owner_window(plan, proposed, end, timestamp)


def test_exclusive_private_receipt(tmp_path):
    marker = tmp_path / "attempt"
    upgrade.write_new(marker, {"status": "ATTEMPT_ONLY"})
    assert marker.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        upgrade.write_new(marker, {"status": "RETRY"})
    assert json.loads(marker.read_text()) == {"status": "ATTEMPT_ONLY"}


def test_existing_installer_never_patches_legacy_version():
    source = (ROOT / "justfile").read_text()
    recipe = source[source.index("cf-tunnel-install env=") : source.index("cf-tunnel-verify env=")]
    assert "2024.8.3" not in recipe and "2026.7.3" not in recipe
    assert recipe.count(upgrade.PIN) == 2
    assert upgrade.PIN.split(":2026.12.2")[1].split("@")[1] in recipe
    assert "helm upgrade --install" not in recipe and "helm uninstall" not in recipe
    # The historical drill is NOT another current pin to bump.
    assert (
        upgrade.OLD["staging"][0]
        in (ROOT / "scripts/cloudflare_wan_dependency_loss_drill.sh").read_text()
    )


def test_no_live_mutation_on_failed_plan_or_repeated_attempt(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(upgrade, "attempt_directory", lambda: tmp_path)
    """Exercise the actual CLI entry logic with a synthetic, command-free cluster."""
    plan_path = tmp_path / "plan.json"
    prerequisite = "1" * 64
    before = {
        "deployment": upgrade.deployment_guard(deployment(), (upgrade.OLD["staging"][0],)),
        "release": {"revision": "2", "chart": "cloudflare-tunnel-0.3.2"},
    }
    config = tmp_path / "fixture-config"
    config.touch()

    class FakeCluster:
        context = "sugar-staging"
        attempts = 0
        drift = False
        config_drift = False

        def __init__(self, env, config):
            assert env == "staging"
            self.config = str(config)

        def snapshot(self, allowed, image_id, previous_image=None):
            result = json.loads(json.dumps(before))
            if self.drift:
                result["deployment"]["resourceVersion"] = "5"
            if self.config_drift:
                Path(self.config).write_text("synthetic replacement during preflight")
            return result

        def patch(self, operations):
            type(self).attempts += 1
            raise upgrade.Stop("synthetic ambiguous result")

    monkeypatch.setattr(upgrade, "Cluster", FakeCluster)
    base = [
        "--env",
        "staging",
        "--kubeconfig",
        str(config),
        "--plan",
        str(plan_path),
        "--prerequisite-sha256",
        prerequisite,
        "--approved-hosts",
        ",".join(upgrade.HOSTS["staging"]),
    ]
    monkeypatch.setattr("sys.argv", ["upgrade", "plan", *base])
    upgrade.main()
    assert FakeCluster.attempts == 0
    plan = json.loads(plan_path.read_text())
    deadline = (upgrade.now() + dt.timedelta(minutes=15)).isoformat()
    apply = ["upgrade", "apply", *base, "--confirm", upgrade.digest(plan), "--window-end", deadline]
    monkeypatch.setattr("sys.argv", apply)
    config.write_text("synthetic replacement at same path")
    with pytest.raises(upgrade.Stop, match="plan identity"):
        upgrade.main()
    assert FakeCluster.attempts == 0
    config.write_bytes(b"")
    FakeCluster.config_drift = True
    with pytest.raises(upgrade.Stop, match="kubeconfig changed during preflight"):
        upgrade.main()
    assert FakeCluster.attempts == 0
    FakeCluster.config_drift = False
    config.write_bytes(b"")
    FakeCluster.drift = True
    with pytest.raises(upgrade.Stop, match="stale"):
        upgrade.main()
    assert FakeCluster.attempts == 0
    FakeCluster.drift = False
    with pytest.raises(upgrade.Stop, match="ambiguous"):
        upgrade.main()
    assert FakeCluster.attempts == 1
    with pytest.raises(FileExistsError):
        upgrade.main()
    assert FakeCluster.attempts == 1
    copied = tmp_path / "copied-plan.json"
    copied.write_bytes(plan_path.read_bytes())
    renamed = [str(copied) if x == str(plan_path) else x for x in apply]
    monkeypatch.setattr("sys.argv", renamed)
    with pytest.raises(upgrade.Stop, match="plan identity"):
        upgrade.main()
    # Replanning the same unchanged operation cannot bypass the global attempt ID.
    new_base = [str(copied) if x == str(plan_path) else x for x in base]
    regenerated = tmp_path / "regenerated.json"
    new_base = [str(regenerated) if x == str(copied) else x for x in new_base]
    monkeypatch.setattr("sys.argv", ["upgrade", "plan", *new_base])
    upgrade.main()
    new_plan = json.loads(regenerated.read_text())
    assert new_plan["operationID"] == plan["operationID"]
    monkeypatch.setattr(
        "sys.argv",
        [
            "upgrade",
            "apply",
            *new_base,
            "--confirm",
            upgrade.digest(new_plan),
            "--window-end",
            deadline,
        ],
    )
    with pytest.raises(FileExistsError):
        upgrade.main()
    assert FakeCluster.attempts == 1


@pytest.mark.parametrize(
    "case",
    [
        "good",
        "index",
        "node",
        "taint",
        "capacity",
        "pdb",
        "image",
        "pending",
        "terminating",
        "unexpected-terminating",
        "terminating-owner",
        "terminating-node",
        "terminating-excess",
        "target-terminating",
        "target-extra-active",
    ],
)
def test_snapshot_qualification_is_fail_closed(monkeypatch, tmp_path, case):
    config = tmp_path / "config"
    config.touch()
    c = upgrade.Cluster("staging", config)
    dep = deployment()
    nodes = [
        {
            "metadata": {
                "name": f"sugarkube{i}",
                "uid": f"node-{i}",
                "labels": {
                    "sugarkube.cluster": "sugar",
                    "sugarkube.env": "staging",
                    "kubernetes.io/arch": "arm64",
                    "kubernetes.io/hostname": f"sugarkube{i}",
                },
            },
            "spec": {},
            "status": {
                "allocatable": {"pods": "20"},
                "conditions": [{"type": "Ready", "status": "True"}],
            },
        }
        for i in range(3, 6)
    ]
    owners = [
        {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "name": upgrade.NAME,
            "uid": dep["metadata"]["uid"],
            "controller": True,
            "blockOwnerDeletion": True,
        }
    ]
    rs = {"metadata": {"uid": "rs-uid", "ownerReferences": owners}}
    pods = [
        {
            "metadata": {
                "name": f"cloudflare-{i}",
                "uid": f"pod-{i}",
                "ownerReferences": [{"uid": "rs-uid", "controller": True}],
            },
            "spec": {
                "nodeName": f"sugarkube{i}",
                "containers": [{"image": upgrade.OLD["staging"][0]}],
            },
            "status": {
                "phase": "Running",
                "conditions": [{"type": "Ready", "status": "True"}],
                "containerStatuses": [{"ready": True, "imageID": upgrade.OLD["staging"][1]}],
            },
        }
        for i in (3, 4)
    ]
    pdb = {
        "metadata": {"generation": 1},
        "spec": {"minAvailable": 1, "selector": {"matchLabels": upgrade.LABELS}},
        "status": {
            "currentHealthy": 2,
            "expectedPods": 2,
            "desiredHealthy": 1,
            "observedGeneration": 1,
            "disruptionsAllowed": 1,
        },
    }
    svc = {
        "spec": {
            "type": "ClusterIP",
            "selector": upgrade.LABELS,
            "ports": [{"name": "metrics", "port": 2000, "protocol": "TCP", "targetPort": 2000}],
        }
    }
    monitor = {
        "metadata": {"labels": {"release": "kube-prometheus-stack"}},
        "spec": {
            "selector": {"matchLabels": upgrade.LABELS},
            "namespaceSelector": {"matchNames": [upgrade.NS]},
            "endpoints": [
                {"port": "metrics", "path": "/metrics", "interval": "30s", "scrapeTimeout": "10s"}
            ],
        },
    }
    release = {
        "name": upgrade.NAME,
        "namespace": upgrade.NS,
        "revision": "2",
        "status": "deployed",
        "chart": "cloudflare-tunnel-0.3.2",
    }
    history = [{"revision": 2, "status": "deployed", "chart": release["chart"]}]
    if case == "node":
        nodes[2]["metadata"]["labels"]["sugarkube.env"] = "prod"
    if case == "taint":
        nodes[2]["spec"]["taints"] = [{"effect": "NoSchedule"}]
    if case == "capacity":
        nodes[2]["status"]["allocatable"]["pods"] = "0"
    if case == "pdb":
        pdb["status"]["currentHealthy"] = 1
    if case == "image":
        pods[0]["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "0" * 64
    if case == "index":
        pods[0]["status"]["containerStatuses"][0]["imageID"] = upgrade.OLD["staging"][0].split("@")[
            1
        ]
    if case in (
        "terminating",
        "unexpected-terminating",
        "terminating-owner",
        "terminating-node",
        "terminating-excess",
        "target-terminating",
        "target-extra-active",
    ):
        old_pod = json.loads(json.dumps(pods[0]))
        old_pod["metadata"].update(
            name="terminating", uid="terminating", deletionTimestamp="fixture"
        )
        if case == "unexpected-terminating":
            old_pod["spec"]["containers"][0]["image"] = upgrade.OLD["prod"][0]
        if case == "terminating-owner":
            old_pod["metadata"]["ownerReferences"][0]["uid"] = "unrelated"
        if case == "terminating-node":
            old_pod["spec"]["nodeName"] = "foreign"
        if case == "target-extra-active":
            old_pod["metadata"].pop("deletionTimestamp")
        pods.append(old_pod)
        if case == "terminating-excess":
            for j in range(2):
                extra = json.loads(json.dumps(old_pod))
                extra["metadata"].update(name=f"extra-{j}", uid=f"extra-{j}")
                pods.append(extra)
    if case in ("target-terminating", "target-extra-active"):
        dep["spec"]["template"]["spec"]["containers"][0]["image"] = upgrade.PIN
        for pod in pods[:2]:
            pod["spec"]["containers"][0]["image"] = upgrade.PIN
            pod["status"]["containerStatuses"][0]["imageID"] = upgrade.NEW_ARM
    if case == "pending":
        history.append({"revision": 3, "status": "pending-upgrade", "chart": release["chart"]})
    objects = {
        "nodes": {"items": nodes},
        "deployment": {"items": [dep]},
        "pods": {"items": pods},
        "rs": {"items": [rs]},
        "pdb": pdb,
        "service": svc,
        "servicemonitor": monitor,
    }
    monkeypatch.setattr(upgrade, "command", lambda argv: "sugar-staging")
    monkeypatch.setattr(c, "get", lambda *args: objects[args[0]])
    monkeypatch.setattr(c, "helm", lambda *args: [release] if args[0] == "list" else history)
    monkeypatch.setattr(c, "kube", lambda *args: "fixture-pod")
    monkeypatch.setattr(c, "edge", lambda pods: None)
    monkeypatch.setattr(c, "endpoints", lambda: upgrade.HOSTS["staging"])
    if case in ("good", "index"):
        state = c.snapshot((upgrade.OLD["staging"][0],), upgrade.OLD["staging"][1])
        assert state["surgeNode"] == "sugarkube5"
        assert len(state["pods"]) == 2
        assert state["pods"][0]["imageIDKind"] == (
            "verified-index" if case == "index" else "arm64-manifest"
        )
    elif case == "terminating":
        with pytest.raises(upgrade.PendingTermination):
            c.snapshot(
                (upgrade.OLD["staging"][0],),
                upgrade.OLD["staging"][1],
                previous_image=upgrade.OLD["staging"][0],
            )
        with pytest.raises(upgrade.Stop, match="unexpected terminating"):
            c.snapshot((upgrade.OLD["staging"][0],), upgrade.OLD["staging"][1])
    elif case in (
        "unexpected-terminating",
        "terminating-owner",
        "terminating-node",
        "terminating-excess",
    ):
        with pytest.raises(upgrade.Stop, match="unexpected (excess )?terminating"):
            c.snapshot(
                (upgrade.OLD["staging"][0],),
                upgrade.OLD["staging"][1],
                previous_image=upgrade.OLD["staging"][0],
            )
    elif case == "target-terminating":
        with pytest.raises(upgrade.PendingTermination):
            c.snapshot((upgrade.PIN,), upgrade.NEW_ARM, previous_image=upgrade.OLD["staging"][0])
        pods.pop()
        state = c.snapshot(
            (upgrade.PIN,), upgrade.NEW_ARM, previous_image=upgrade.OLD["staging"][0]
        )
        assert all(p["imageID"] == upgrade.NEW_ARM for p in state["pods"])
    elif case == "target-extra-active":
        with pytest.raises(upgrade.Stop, match="two nonterminating"):
            c.snapshot((upgrade.PIN,), upgrade.NEW_ARM, previous_image=upgrade.OLD["staging"][0])
    else:
        with pytest.raises(upgrade.Stop):
            c.snapshot((upgrade.OLD["staging"][0],), upgrade.OLD["staging"][1])


def test_rollback_requires_second_explicit_emergency_approval(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr(upgrade, "attempt_directory", lambda: tmp_path)
    previous = upgrade.deployment_guard(deployment(), (upgrade.OLD["staging"][0],))
    plan = {
        "env": "staging",
        "target": upgrade.PIN,
        "before": {
            "deployment": previous,
            "release": {"revision": "2", "chart": "cloudflare-tunnel-0.3.2"},
        },
    }
    plan["operationID"] = upgrade.operation_id(plan["env"], plan["before"], plan["target"])
    forward = tmp_path / "forward-plan"
    forward.write_text(json.dumps(plan))
    upgrade.attempt_path(plan).write_text(json.dumps({"planHash": upgrade.digest(plan)}))
    rollback = tmp_path / "rollback-plan"
    config = tmp_path / "config"
    config.touch()
    new_dep = deployment()
    new_dep["spec"]["template"]["spec"]["containers"][0]["image"] = upgrade.PIN
    state = {
        "deployment": upgrade.deployment_guard(new_dep, (upgrade.PIN,)),
        "release": plan["before"]["release"],
    }

    class FakeCluster:
        context = "sugar-staging"
        attempts = []

        def __init__(self, env, config):
            self.config = str(config)

        def snapshot(self, allowed, image_id, previous_image=None):
            assert allowed == (upgrade.PIN,)
            assert image_id == upgrade.NEW_ARM
            return state

        def patch(self, operations):
            self.attempts.append(operations)
            raise upgrade.Stop("synthetic rollback attempt")

    monkeypatch.setattr(upgrade, "Cluster", FakeCluster)
    base = [
        "--env",
        "staging",
        "--kubeconfig",
        str(config),
        "--plan",
        str(rollback),
        "--prerequisite-sha256",
        "a" * 64,
        "--approved-hosts",
        ",".join(upgrade.HOSTS["staging"]),
    ]
    proposed = ["upgrade", "plan", *base, "--rollback-from", str(forward)]
    monkeypatch.setattr("sys.argv", proposed)
    with pytest.raises(upgrade.Stop, match="emergency plan"):
        upgrade.main()
    monkeypatch.setattr("sys.argv", proposed + ["--emergency-rollback"])
    upgrade.main()
    rollback_plan = json.loads(rollback.read_text())
    assert rollback_plan["target"] == upgrade.OLD["staging"][0]
    assert rollback_plan["targetARM"] == upgrade.OLD["staging"][1]
    assert FakeCluster.attempts == []
    apply = [
        "upgrade",
        "apply",
        *base,
        "--confirm",
        upgrade.digest(rollback_plan),
        "--window-end",
        (upgrade.now() + dt.timedelta(minutes=15)).isoformat(),
    ]
    monkeypatch.setattr("sys.argv", apply)
    with pytest.raises(upgrade.Stop, match="explicit emergency confirmation"):
        upgrade.main()
    assert FakeCluster.attempts == []
    monkeypatch.setattr("sys.argv", apply + ["--emergency-rollback"])
    with pytest.raises(upgrade.Stop, match="synthetic rollback attempt"):
        upgrade.main()
    assert len(FakeCluster.attempts) == 1
    assert FakeCluster.attempts[0][-1]["value"] == upgrade.OLD["staging"][0]


@pytest.mark.parametrize(
    "case",
    [
        "good",
        "inf",
        "nonunit",
        "fraction",
        "stale",
        "rule_age",
        "rule_z",
        "rule_nano_z",
        "rule_stale_z",
        "rule_future_z",
        "rule_naive",
        "rule_invalid_offset",
    ],
)
def test_real_prometheus_paths_and_exact_fresh_values(monkeypatch, tmp_path, case):
    import urllib.parse

    config = tmp_path / "config"
    config.touch()
    c = upgrade.Cluster("staging", config)
    timestamp = upgrade.now().timestamp()
    names = ("pod-a", "pod-b")
    calls = []

    def kube(*args):
        assert args[:2] == ("get", "--raw")
        path = args[2]
        calls.append(path)
        prefix = upgrade.METRICS + "/api/v1/"
        assert path.startswith(prefix)
        assert "/api/v1/api/v1/" not in path
        if path.endswith("rules?type=alert"):
            evaluation = upgrade.now() - dt.timedelta(
                seconds=(
                    120
                    if case in ("rule_age", "rule_stale_z")
                    else -5 if case == "rule_future_z" else 5
                )
            )
            formatted = evaluation.isoformat()
            if case == "rule_z":
                formatted = evaluation.strftime("%Y-%m-%dT%H:%M:%SZ")
            if case in ("rule_nano_z", "rule_stale_z", "rule_future_z"):
                formatted = (
                    evaluation.strftime("%Y-%m-%dT%H:%M:%S") + f".{evaluation.microsecond:06d}123Z"
                )
            if case == "rule_naive":
                formatted = evaluation.replace(tzinfo=None).isoformat()
            if case == "rule_invalid_offset":
                formatted = evaluation.isoformat().replace("+00:00", "+00:60")
            return json.dumps(
                {
                    "status": "success",
                    "data": {
                        "groups": [
                            {
                                "rules": [
                                    {
                                        "name": name,
                                        "health": "ok",
                                        "state": "inactive",
                                        "lastEvaluation": formatted,
                                    }
                                    for name in upgrade.RULES
                                ]
                            }
                        ]
                    },
                }
            )
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["query"][0]
        assert path.startswith(prefix + "query?")
        if query.startswith("timestamp("):
            value = timestamp - (120 if case == "stale" else 5)
        elif query.startswith("up{"):
            value = "Inf" if case == "inf" else "2" if case == "nonunit" else "1"
        else:
            value = "4.5" if case == "fraction" else "4"
        return json.dumps(
            {
                "status": "success",
                "data": {
                    "result": [
                        {"metric": {"pod": name}, "value": [timestamp, value]} for name in names
                    ]
                },
            }
        )

    monkeypatch.setattr(c, "kube", kube)
    if case in ("good", "rule_z", "rule_nano_z"):
        c.edge([{"name": name} for name in names])
        assert len(calls) == 5
    else:
        with pytest.raises(upgrade.Stop):
            c.edge([{"name": name} for name in names])


def test_owner_host_inventory_includes_actual_public_preview():
    inventory = ",".join(upgrade.HOSTS["staging"])
    assert len(upgrade.approved_host_inventory("staging", inventory)) == 6
    with pytest.raises(upgrade.Stop):
        upgrade.approved_host_inventory("staging", ",".join(upgrade.HOSTS["staging"][:-1]))
    with pytest.raises(upgrade.Stop):
        upgrade.approved_host_inventory("prod", inventory)


def test_attempt_identity_ignores_status_resource_version_but_binds_generation():
    before = {
        "deployment": upgrade.deployment_guard(deployment(), (upgrade.OLD["staging"][0],)),
        "release": {"revision": "2", "chart": "cloudflare-tunnel-0.3.2"},
    }
    operation = upgrade.operation_id("staging", before, upgrade.PIN)
    before["deployment"]["resourceVersion"] = "new-status-version"
    assert upgrade.operation_id("staging", before, upgrade.PIN) == operation
    before["deployment"]["generation"] += 1
    assert upgrade.operation_id("staging", before, upgrade.PIN) != operation


@pytest.mark.parametrize(
    "case", ["good", "uid", "generation", "node", "release", "template", "late"]
)
def test_final_receipt_requires_same_deployment_and_approved_window(case):
    before = {
        "deployment": upgrade.deployment_guard(deployment(), (upgrade.OLD["staging"][0],)),
        "release": {"revision": "2"},
        "nodeUIDs": [["sugarkube3", "node-uid"]],
    }
    after = json.loads(json.dumps(before))
    after["deployment"]["generation"] += 1
    current = upgrade.now()
    deadline = current + dt.timedelta(seconds=10)
    if case == "uid":
        after["deployment"]["uid"] = "replacement"
    if case == "generation":
        after["deployment"]["generation"] += 1
    if case == "node":
        after["nodeUIDs"][0][1] = "replacement"
    if case == "release":
        after["release"]["revision"] = "3"
    if case == "template":
        after["deployment"]["templateHash"] = "replacement"
    if case == "late":
        current = deadline
    if case == "good":
        upgrade.final_receipt_guard(before, after, deadline, current)
    else:
        with pytest.raises(upgrade.Stop):
            upgrade.final_receipt_guard(before, after, deadline, current)


@pytest.mark.parametrize(
    "case", ["good", "missing", "stale", "unhealthy", "inf", "duplicate", "bad_age"]
)
def test_rolling_metrics_never_mask_fresh_unhealthy_connector(case):
    timestamp = upgrade.now().timestamp()
    names = {"a", "b"}
    rows = [{"metric": {"pod": p}, "value": [timestamp, "1"]} for p in sorted(names)]
    ages = [{"metric": {"pod": p}, "value": [timestamp, timestamp - 5]} for p in sorted(names)]
    if case == "missing":
        rows.pop()
    if case == "stale":
        ages[1]["value"][1] = timestamp - 120
    if case == "unhealthy":
        rows[1]["value"][1] = "0"
    if case == "inf":
        rows[1]["value"][1] = "+Inf"
    if case == "duplicate":
        rows.append(rows[1].copy())
    if case == "bad_age":
        ages[1]["value"][1] = "+Inf"
    if case == "good":
        assert upgrade.watch_healthy(rows, ages, names, 1, timestamp) == names
    elif case in ("missing", "stale"):
        assert upgrade.watch_healthy(rows, ages, names, 1, timestamp) == {"a"}
    else:
        with pytest.raises(upgrade.Stop):
            upgrade.watch_healthy(rows, ages, names, 1, timestamp)


def test_exact_kubectl_helm_and_patch_argv_and_redacted_failure(monkeypatch, tmp_path):
    """Execute real transport wrappers with an in-process subprocess recorder."""
    import subprocess

    config = tmp_path / "test-kubeconfig"
    config.touch()
    cluster = upgrade.Cluster("staging", config)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        assert kwargs == {"capture_output": True, "text": True, "timeout": 30, "check": False}
        if argv[-1] == "invalid-fixture":
            return subprocess.CompletedProcess(argv, 1, "private-fixture", "private-fixture")
        if "patch" in argv:
            return subprocess.CompletedProcess(argv, 0, "deployment.apps/cloudflare-tunnel", "")
        return subprocess.CompletedProcess(argv, 0, '{"fixture": true}', "")

    monkeypatch.setattr(upgrade.subprocess, "run", run)
    assert cluster.get("nodes") == {"fixture": True}
    assert calls[0] == [
        "kubectl",
        "--kubeconfig",
        str(config),
        "--context",
        "sugar-staging",
        "--request-timeout=20s",
        "get",
        "nodes",
        "-o",
        "json",
    ]
    assert cluster.helm("list", "-A") == {"fixture": True}
    assert calls[1] == [
        "helm",
        "--kubeconfig",
        str(config),
        "--kube-context",
        "sugar-staging",
        "list",
        "-A",
        "-o",
        "json",
    ]
    snapshot = upgrade.deployment_guard(deployment(), (upgrade.OLD["staging"][0],))
    operations = upgrade.patch_operations(snapshot, upgrade.PIN)
    cluster.patch(operations)
    assert calls[2][-10:] == [
        "-n",
        upgrade.NS,
        "patch",
        "deployment",
        upgrade.NAME,
        "--type=json",
        "--patch",
        json.dumps(operations),
        "-o",
        "name",
    ]
    assert sum("patch" in command for command in calls) == 1
    with pytest.raises(upgrade.Stop, match="no raw output retained") as exc:
        upgrade.command(["fixture", "invalid-fixture"])
    assert "private-fixture" not in str(exc.value)


def test_private_attempt_registry_uses_actual_owner_permissions(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    directory = upgrade.attempt_directory()
    assert directory.stat().st_uid == upgrade.os.getuid()
    assert directory.stat().st_mode & 0o777 == 0o700
    assert upgrade.attempt_directory() == directory
    directory.chmod(0o755)
    with pytest.raises(upgrade.Stop, match="not owner-private"):
        upgrade.attempt_directory()


def test_route_checks_cover_exact_hosts_and_do_not_follow_redirects(monkeypatch, tmp_path):
    config = tmp_path / "fixture-config"
    config.touch()
    cluster = upgrade.Cluster("staging", config)
    calls = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    class Opener:
        def open(self, url, timeout):
            assert timeout == 8
            calls.append(url)
            return Response()

    def build_opener(handler_class):
        handler = handler_class()
        assert handler.redirect_request(None, None, 302, "fixture", {}, "https://bad.test") is None
        return Opener()

    monkeypatch.setattr(upgrade.urllib.request, "build_opener", build_opener)
    receipts = cluster.endpoints()
    assert len(receipts) == 18 and len(calls) == 18
    assert {r["host"] for r in receipts} == set(upgrade.HOSTS["staging"])
    assert {r["path"] for r in receipts if r["host"].startswith("v3-3-")} == {
        "/healthz",
        "/config.json",
        "/play",
    }
    assert all(r["status"] == 200 for r in receipts)
    Response.status = 302
    with pytest.raises(upgrade.Stop, match="route unhealthy"):
        cluster.endpoints()


def test_watch_missing_timestamp_is_pending_not_claimed_healthy():
    timestamp = upgrade.now().timestamp()
    rows = [
        {"metric": {"pod": "a"}, "value": [timestamp, "1"]},
        {"metric": {"pod": "b"}, "value": [timestamp, "1"]},
    ]
    ages = [{"metric": {"pod": "a"}, "value": [timestamp, timestamp - 5]}]
    assert upgrade.watch_healthy(rows, ages, {"a", "b"}, 1, timestamp) == {"a"}


@pytest.mark.parametrize(
    "case",
    [
        "good",
        "index",
        "owner",
        "image",
        "digest",
        "count",
        "node",
        "edge",
        "terminating",
        "extra-active",
        "pending-node",
        "all-target-pending",
        "all-target-fresh",
        "all-target-unhealthy",
        "all-target-invalid",
        "all-target-unhealthy-no-age",
        "all-target-invalid-no-age",
        "all-target-future-age-only",
        "all-target-invalid-age-only",
        "all-target-route-failure",
        "all-target-extra-starting",
    ],
)
def test_actual_watch_observes_old_new_and_pending_connector(monkeypatch, tmp_path, case):
    config = tmp_path / "fixture-config"
    config.touch()
    c = upgrade.Cluster("staging", config)
    old, old_arm = upgrade.OLD["staging"]
    owner = {
        "uid": "deployment-uid",
        "controller": True,
        "kind": "Deployment",
        "name": upgrade.NAME,
    }

    def pod(name, node, image, arm, is_ready=True, terminating=False):
        meta = {
            "name": name,
            "uid": name + "-uid",
            "ownerReferences": [{"uid": "rs-uid", "controller": True}],
        }
        if terminating:
            meta["deletionTimestamp"] = "fixture-time"
        return {
            "metadata": meta,
            "spec": {"nodeName": node, "containers": [{"image": image}]},
            "status": {
                "phase": "Running" if is_ready else "Pending",
                "conditions": [{"type": "Ready", "status": "True" if is_ready else "False"}],
                "containerStatuses": [{"ready": is_ready, "imageID": arm}],
            },
        }

    pods = [
        pod("old", "sugarkube3", old, old_arm),
        pod("new", "sugarkube4", upgrade.PIN, upgrade.NEW_ARM),
        pod("starting", "sugarkube5", upgrade.PIN, upgrade.NEW_ARM, is_ready=False),
        pod("terminating", "sugarkube5", old, old_arm, terminating=True),
    ]
    rs = {"metadata": {"uid": "rs-uid", "ownerReferences": [owner]}}
    if case == "owner":
        pods[0]["metadata"]["ownerReferences"][0]["uid"] = "unrelated"
    if case == "index":
        pods[0]["status"]["containerStatuses"][0]["imageID"] = old.split("@")[1]
        pods[1]["status"]["containerStatuses"][0]["imageID"] = upgrade.PIN.split("@")[1]
    if case == "terminating":
        pods[3]["spec"]["containers"][0]["image"] = upgrade.PIN
    if case == "image":
        pods[1]["spec"]["containers"][0]["image"] = "unapproved:latest"
    if case == "digest":
        pods[1]["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "1" * 64
    if case == "count":
        pods[1]["metadata"]["deletionTimestamp"] = "fixture"
    if case == "node":
        pods[1]["spec"]["nodeName"] = "unapproved-node"
    if case == "pending-node":
        pods[2]["spec"]["nodeName"] = "unapproved-node"
    if case == "extra-active":
        extra = json.loads(json.dumps(pods[2]))
        extra["metadata"].update(name="extra", uid="extra")
        pods.append(extra)

    if case.startswith("all-target"):
        pods[0] = pod("target-a", "sugarkube3", upgrade.PIN, upgrade.NEW_ARM)
        pods[1] = pod("target-b", "sugarkube4", upgrade.PIN, upgrade.NEW_ARM)
        if case != "all-target-extra-starting":
            pods.pop(2)
        # The previous connector is still deleting, not a healthy edge witness.

    monkeypatch.setattr(c, "get", lambda kind, *args: {"items": pods if kind == "pods" else [rs]})
    timestamp = upgrade.now().timestamp()

    def metric(query):
        if case in (
            "edge",
            "all-target-pending",
            "all-target-route-failure",
            "all-target-extra-starting",
        ):
            return []
        if case.startswith("all-target"):
            if case.endswith("no-age") and query.startswith("timestamp("):
                return []
            if case.endswith("age-only"):
                if not query.startswith("timestamp("):
                    return []
                age = timestamp + 1 if "future" in case else "+Inf"
                return [{"metric": {"pod": "target-a"}, "value": [timestamp, age]}]
            value = (
                timestamp - 5
                if query.startswith("timestamp(")
                else "1" if query.startswith("up{") else "4"
            )
            if not query.startswith("timestamp("):
                if "unhealthy" in case:
                    value = "0"
                if "invalid" in case:
                    value = "+Inf"
            return [
                {"metric": {"pod": name}, "value": [timestamp, value]}
                for name in ("target-a", "target-b")
            ]
        # New connector is Ready, but its Prometheus scrape has not arrived.
        return [
            {
                "metric": {"pod": "old"},
                "value": [
                    timestamp,
                    (
                        timestamp - 5
                        if query.startswith("timestamp(")
                        else "1" if query.startswith("up{") else "4"
                    ),
                ],
            }
        ]

    monkeypatch.setattr(c, "metric", metric)

    def routes():
        if case == "all-target-route-failure":
            raise upgrade.Stop("synthetic route failed")
        return [{"host": "fixture", "status": 200}]

    monkeypatch.setattr(c, "endpoints", routes)
    if case in ("all-target-pending", "all-target-fresh"):
        observed = c.watch({"uid": "deployment-uid"}, old, old_arm, upgrade.PIN, upgrade.NEW_ARM)
        assert {p["name"] for p in observed["pods"]} == {"target-a", "target-b"}
        assert observed["routes"] == [{"host": "fixture", "status": 200}]
        assert observed["healthyEdgePods"] == (
            [] if case.endswith("pending") else ["target-a", "target-b"]
        )
        assert observed["pendingEdgePods"] == (
            ["target-a", "target-b"] if case.endswith("pending") else []
        )
        assert observed["edgeQualification"] == (
            "pending-target-scrapes" if case.endswith("pending") else "observed-healthy"
        )
    elif case in ("good", "index"):
        observed = c.watch({"uid": "deployment-uid"}, old, old_arm, upgrade.PIN, upgrade.NEW_ARM)
        assert {p["name"] for p in observed["pods"]} == {"old", "new"}
        assert observed["healthyEdgePods"] == ["old"]
        assert observed["pendingEdgePods"] == ["new"]
        assert observed["routes"] == [{"host": "fixture", "status": 200}]
        assert {p["imageIDKind"] for p in observed["pods"]} == (
            {"verified-index"} if case == "index" else {"arm64-manifest"}
        )
    else:
        with pytest.raises(upgrade.Stop):
            c.watch({"uid": "deployment-uid"}, old, old_arm, upgrade.PIN, upgrade.NEW_ARM)


@pytest.mark.parametrize(
    "case",
    [
        "success",
        "termination",
        "deadline",
        "replacement",
        "stall",
        "scrape-pending",
        "scrape-timeout",
        "config-rollout",
        "config-receipt",
        "sync-fails",
        "sync-window-expired",
    ],
)
def test_apply_observes_rollout_and_only_writes_completion_on_success(monkeypatch, tmp_path, case):
    """Exercise the full CLI control flow, using a command-free simulated cluster."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    now = [dt.datetime(2027, 1, 1, 7, 0, tzinfo=dt.timezone.utc)]
    monkeypatch.setattr(upgrade, "now", lambda: now[0])
    if case in ("sync-fails", "sync-window-expired"):
        original_sync = upgrade.os.fsync

        def slow_or_failed_sync(fd):
            if upgrade.stat.S_ISDIR(upgrade.os.fstat(fd).st_mode):
                if case == "sync-fails":
                    raise OSError("synthetic directory sync failure")
                now[0] += dt.timedelta(minutes=16)
            return original_sync(fd)

        monkeypatch.setattr(upgrade.os, "fsync", slow_or_failed_sync)
    monkeypatch.setattr(
        upgrade.time,
        "sleep",
        lambda seconds: now.__setitem__(0, now[0] + dt.timedelta(seconds=seconds)),
    )
    plan_path = tmp_path / "plan"
    config = tmp_path / "fixture-kubeconfig"
    config.touch()
    old = deployment()
    before = {
        "deployment": upgrade.deployment_guard(old, (upgrade.OLD["staging"][0],)),
        "release": {"revision": "2", "chart": "cloudflare-tunnel-0.3.2"},
        "nodeUIDs": [["sugarkube3", "node-fixture"]],
    }
    new = json.loads(json.dumps(old))
    new["metadata"].update(generation=4, resourceVersion="9")
    new["spec"]["template"]["spec"]["containers"][0]["image"] = upgrade.PIN
    new["status"].update(observedGeneration=4)
    after = {**before, "deployment": upgrade.deployment_guard(new, (upgrade.PIN,))}
    if case == "replacement":
        after["deployment"]["uid"] = "different-deployment"

    class FakeCluster:
        context = "sugar-staging"
        patches = []
        reads = 0
        snapshots = 0

        def __init__(self, env, config):
            self.config = config

        def snapshot(self, allowed, image_id, previous_image=None):
            if allowed == (upgrade.PIN,):
                type(self).snapshots += 1
                assert previous_image == upgrade.OLD["staging"][0]
                if case == "scrape-timeout" or (
                    self.snapshots == 1 and case in ("success", "scrape-pending")
                ):
                    raise upgrade.PendingMetrics("synthetic scrape pending")
                if self.snapshots == 1 and case == "termination":
                    raise upgrade.PendingTermination("synthetic previous pod deleting")
                if case == "config-receipt":
                    Path(self.config).write_text("synthetic changed before receipt")
                return after
            return before

        def patch(self, operations):
            self.patches.append(operations)
            if case == "config-rollout":
                Path(self.config).write_text("synthetic changed after patch")
            if case == "stall":
                # Accepted mutation, but the owner window already expired.
                now[0] += dt.timedelta(minutes=16)

        def get(self, *args):
            type(self).reads += 1
            dep = json.loads(json.dumps(new))
            if self.reads == 1 and case == "success":
                dep["status"]["updatedReplicas"] = 1
            return dep

        def watch(self, state, *args):
            if case == "deadline":
                now[0] += dt.timedelta(minutes=6)
            pending = case == "scrape-timeout" or (case == "scrape-pending" and self.reads == 1)
            if case.startswith("scrape-"):
                return {
                    "pods": ["target-a", "target-b"],
                    "healthyEdgePods": [] if pending else ["target-a", "target-b"],
                    "pendingEdgePods": ["target-a", "target-b"] if pending else [],
                    "routes": [{"host": "fixture", "status": 200}],
                    "edgeQualification": (
                        "pending-target-scrapes" if pending else "observed-healthy"
                    ),
                }
            return {"pods": [], "healthyEdgePods": [], "pendingEdgePods": [], "routes": []}

    monkeypatch.setattr(upgrade, "Cluster", FakeCluster)
    base = [
        "--env",
        "staging",
        "--kubeconfig",
        str(config),
        "--plan",
        str(plan_path),
        "--prerequisite-sha256",
        "a" * 64,
        "--approved-hosts",
        ",".join(upgrade.HOSTS["staging"]),
    ]
    monkeypatch.setattr("sys.argv", ["upgrade", "plan", *base])
    upgrade.main()
    plan = json.loads(plan_path.read_text())
    args = [
        "upgrade",
        "apply",
        *base,
        "--confirm",
        upgrade.digest(plan),
        "--window-end",
        (now[0] + dt.timedelta(minutes=15)).isoformat(),
    ]
    monkeypatch.setattr("sys.argv", args)
    if case in ("success", "termination", "scrape-pending"):
        upgrade.main()
        assert json.loads(Path(str(plan_path) + ".complete").read_text())["after"] == after
        assert FakeCluster.reads == (3 if case == "success" else 2) and FakeCluster.snapshots == 2
        assert len(list(upgrade.attempt_directory().glob("*.observation-*.json"))) == (
            3 if case == "success" else 2
        )
    else:
        failure = OSError if case == "sync-fails" else upgrade.Stop
        with pytest.raises(failure):
            upgrade.main()
        assert not Path(str(plan_path) + ".complete").exists()
    assert len(FakeCluster.patches) == (0 if case.startswith("sync-") else 1)
    assert upgrade.attempt_path(plan).is_file()
    if case in ("scrape-pending", "scrape-timeout"):
        observations = sorted(upgrade.attempt_directory().glob("*.observation-*.json"))
        first = json.loads(observations[0].read_text())["watch"]
        assert first["edgeQualification"] == "pending-target-scrapes"
        assert not first["healthyEdgePods"]
        if case == "scrape-timeout":
            assert len(observations) == 60 and FakeCluster.snapshots == 60
            assert all(
                json.loads(p.read_text())["watch"]["edgeQualification"] == "pending-target-scrapes"
                for p in observations
            )
        else:
            assert (
                json.loads(observations[-1].read_text())["watch"]["edgeQualification"]
                == "observed-healthy"
            )


def test_cli_stop_is_local_and_does_not_print_raw_values(monkeypatch, tmp_path, capsys):
    import runpy

    monkeypatch.setattr(
        "sys.argv",
        [
            "upgrade",
            "plan",
            "--env",
            "staging",
            "--kubeconfig",
            str(tmp_path / "nonexistent"),
            "--plan",
            str(tmp_path / "plan"),
            "--prerequisite-sha256",
            "invalid-fixture",
            "--approved-hosts",
            ",".join(upgrade.HOSTS["staging"]),
        ],
    )
    with pytest.raises(SystemExit) as exc:
        runpy.run_path(
            str(ROOT / "scripts/cloudflare_tunnel_image_upgrade.py"), run_name="__main__"
        )
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "STOP:" in captured.err
    assert "invalid-fixture" not in captured.err


@pytest.mark.parametrize(
    "arm,index",
    [
        (upgrade.NEW_ARM, upgrade.PIN.split("@")[1]),
        (upgrade.OLD["staging"][1], upgrade.OLD["staging"][0].split("@")[1]),
        (upgrade.OLD["prod"][1], upgrade.OLD["prod"][0].split("@")[1]),
    ],
)
def test_verified_runtime_kind_accepts_only_index_and_manifest(arm, index):
    assert upgrade.verified_runtime_kind(arm, arm) == "arm64-manifest"
    assert upgrade.verified_runtime_kind(index, arm) == "verified-index"
    with pytest.raises(upgrade.Stop):
        upgrade.verified_runtime_kind("sha256:" + "9" * 64, arm)
    with pytest.raises(upgrade.Stop):
        upgrade.verified_runtime_kind(index, "sha256:" + "8" * 64)


def test_config_binding_file_contents_and_regular_file(tmp_path):
    config = tmp_path / "fixture"
    config.write_text("synthetic contents")
    first = upgrade.config_binding(config)
    config.write_text("synthetic changed")
    assert upgrade.config_binding(config) != first
    with pytest.raises(upgrade.Stop, match="regular file"):
        upgrade.config_binding(tmp_path)


@pytest.mark.parametrize("case", ["oversize", "alias", "drift"])
def test_config_binding_rejects_unsafe_fixture(tmp_path, monkeypatch, case):
    config = tmp_path / "fixture"
    config.write_bytes(b"synthetic")
    if case == "oversize":
        config.write_bytes(b"x" * (1024 * 1024 + 1))
    elif case == "alias":
        alias = tmp_path / "alias"
        alias.symlink_to(config)
        config = alias
    else:
        original_read = upgrade.os.read

        def changed(fd, count):
            data = original_read(fd, count)
            if data:
                config.write_bytes(b"synthetic altered")
            return data

        monkeypatch.setattr(upgrade.os, "read", changed)
    with pytest.raises(upgrade.Stop):
        upgrade.config_binding(config)


def test_sync_attempt_registry_directory_entries_leaf_to_owner_home(monkeypatch, tmp_path):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    registry = upgrade.attempt_directory()
    marker = registry / "fixture.json"
    upgrade.write_new(marker, {"status": "ATTEMPT_ONLY"})
    parents = [
        registry,
        registry.parent,
        registry.parent.parent,
        registry.parent.parent.parent,
        tmp_path,
    ]
    expected = [(p.stat().st_dev, p.stat().st_ino) for p in parents]
    observed = []
    original_sync = upgrade.os.fsync

    def record(fd):
        identity = upgrade.os.fstat(fd)
        observed.append((identity.st_dev, identity.st_ino))
        return original_sync(fd)

    monkeypatch.setattr(upgrade.os, "fsync", record)
    upgrade.sync_attempt_registry(marker)
    assert observed == expected
    with pytest.raises(upgrade.Stop, match="path changed"):
        upgrade.sync_attempt_registry(tmp_path.parent / "fixture.json")


@pytest.mark.parametrize(
    "fraction,expected",
    [("", 0), (".1", 100000), (".1234", 123400), (".123456", 123456), (".123456789", 123456)],
)
def test_rfc3339_utc_and_offset_precision(fraction, expected):
    utc = upgrade.instant("2027-01-01T01:00:00" + fraction + "Z")
    offset = upgrade.instant("2027-01-01T03:30:00" + fraction + "+02:30")
    assert utc == offset == dt.datetime(2027, 1, 1, 1, 0, 0, expected, tzinfo=dt.timezone.utc)


@pytest.mark.parametrize(
    "value",
    [
        "2027-01-01T01:00:00",
        "2027-01-01T01:00:00z",
        "2027-01-01T01:00:00+00:60",
        "2027-01-01T01:00:00+24:00",
        "2027-01-01T01:00:00.1234567890Z",
        "2027-02-30T01:00:00Z",
        "2027-01-01T01:00:60Z",
        "2027-01-01T01:00:00ZZ",
    ],
)
def test_rfc3339_rejects_invalid_or_naive(value):
    with pytest.raises((upgrade.Stop, ValueError)):
        upgrade.instant(value)


def test_rfc3339_owner_window_boundaries_are_unchanged():
    current = upgrade.instant("2027-01-01T01:00:00.123456789Z")
    plan = {"captured": "2027-01-01T00:50:00.123456Z"}
    checksum = upgrade.digest(plan)
    upgrade.owner_window(plan, checksum, "2027-01-01T01:06:00.123456Z", current)
    upgrade.owner_window(plan, checksum, "2027-01-01T02:00:00.123456Z", current)
    for end in ("2027-01-01T01:06:00.123455Z", "2027-01-01T02:00:00.123457Z"):
        with pytest.raises(upgrade.Stop):
            upgrade.owner_window(plan, checksum, end, current)
    with pytest.raises(upgrade.Stop):
        upgrade.owner_window(
            plan, checksum, "2027-01-01T01:06:00.123456Z", current + dt.timedelta(microseconds=1)
        )
