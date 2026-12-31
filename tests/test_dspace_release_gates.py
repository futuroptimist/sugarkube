"""Evaluate the staging-only release gates with the actual Prometheus evaluator."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
INTEGRITY = ROOT / "platform/observability/rules/dspace-release-integrity.yaml"
GATES = ROOT / "platform/observability/rules/dspace-release-gates-staging.yaml"
RULES = yaml.safe_load(GATES.read_text(encoding="utf-8"))["groups"][0]["rules"]
APPROVED = yaml.safe_load(INTEGRITY.read_text(encoding="utf-8"))["groups"][0]["rules"][0]["labels"][
    "revision"
]
ALERTS = {rule["alert"]: rule for rule in RULES if "alert" in rule}
IDENTITY = {
    "application": "dspace",
    "environment": "staging",
    "cluster": "sugarkube-int",
    "severity": "critical",
}
SCOPE = {
    "app": "dspace",
    "namespace": "dspace",
    "environment": "staging",
    "release": "dspace",
    "cluster": "sugarkube-int",
}
PODS = ("dspace-a", "dspace-b")
SAMPLES = 81  # t=0 through t=40m, at the exact 30s application scrape interval.
FULL = "1x80"
ZERO = "0x80"


def series(name, values, **labels):
    encoded = ",".join(f"{key}={json.dumps(value)}" for key, value in sorted(labels.items()))
    return {"series": f"{name}{{{encoded}}}", "values": values}


def ksm(name, values, pod=None, **labels):
    identity = {"namespace": "dspace", "instance": "ksm-synthetic-fixture"}
    if pod is not None:
        identity.update(pod=pod, uid=f"uid-{pod}")
    return series(name, values, **(identity | labels))


def app(name, values, pod, **labels):
    identity = SCOPE | {"pod": pod, "instance": f"{pod}:http"}
    return series(name, values, **(identity | labels))


def base(pods=PODS):
    samples = []
    for pod in pods:
        samples.extend(
            [
                ksm("kube_pod_container_status_ready", FULL, pod, container="dspace"),
                ksm("kube_pod_status_phase", FULL, pod, phase="Running"),
                app("up", FULL, pod),
                app("dspace_instrumentation_up", FULL, pod),
                app("dspace_build_info", FULL, pod, revision=APPROVED, version="3.1.0"),
            ]
        )
    return samples


def counter(step):
    return f"0+{step}x80"


def sparse(period=10):
    # Actual nondecreasing integer observations rather than fractional requests.
    return " ".join(str(i // period) for i in range(SAMPLES))


def stop_after(values, last=48):
    expanded = values.split()
    if len(expanded) == 1:
        first_sample = expanded[0]
        if "+" in first_sample:
            step = int(first_sample.split("+")[1].split("x")[0])
            expanded = [str(i * step) for i in range(SAMPLES)]
        else:
            expanded = [first_sample.split("x")[0]] * SAMPLES
    return " ".join(expanded[: last + 1] + ["_"] * (SAMPLES - last - 1))


def reset_after(step=2, at=48):
    return " ".join(str(i * step if i < at else (i - at) * step) for i in range(SAMPLES))


def http(ok=counter(3), error=counter(1), route="/", pods=PODS, **overrides):
    data = []
    for pod in pods:
        fields = {"route": route, "method": "GET"} | overrides
        if ok is not None:
            data.append(
                app(
                    "dspace_http_requests_total",
                    ok,
                    pod,
                    **(fields | {"status_class": "2xx", "outcome": "success"}),
                )
            )
        if error is not None:
            data.append(
                app(
                    "dspace_http_requests_total",
                    error,
                    pod,
                    **(fields | {"status_class": "5xx", "outcome": "server_error"}),
                )
            )
    return data


BUCKETS = ("0.05", "0.1", "0.25", "0.5", "1.0", "2.5", "5.0", "10.0", "30.0", "+Inf")
LEGACY_BOUNDARIES = {"1.0": "1", "5.0": "5", "10.0": "10", "30.0": "30"}


def histogram(
    values=counter(2), cutoff="1.0", route="/docs/[slug]", missing=None, legacy_pods=(), **overrides
):
    data = []
    for pod in PODS:
        fields = {
            "route": route,
            "method": "GET",
            "status_class": "2xx",
            "outcome": "success",
        } | overrides
        data.append(app("dspace_http_request_duration_seconds_count", values, pod, **fields))
        for bucket in BUCKETS:
            if missing == (pod, bucket):
                continue
            amount = values if BUCKETS.index(bucket) >= BUCKETS.index(cutoff) else ZERO
            observed_boundary = (
                LEGACY_BOUNDARIES.get(bucket, bucket) if pod in legacy_pods else bucket
            )
            data.append(
                app(
                    "dspace_http_request_duration_seconds_bucket",
                    amount,
                    pod,
                    le=observed_boundary,
                    **fields,
                )
            )
    return data


def dependency(ok=counter(3), error=counter(1), dependency_name="tokenplace", **overrides):
    data = []
    for pod in PODS:
        fields = {"dependency": dependency_name} | overrides
        if ok is not None:
            data.append(
                app("dspace_dependency_requests_total", ok, pod, outcome="success", **fields)
            )
        if error is not None:
            data.append(
                app(
                    "dspace_dependency_requests_total",
                    error,
                    pod,
                    outcome="dependency_failure",
                    **fields,
                )
            )
    return data


def chat(ok=counter(3), error=counter(1), provider="tokenplace", outcome="timeout", **overrides):
    data = []
    for pod in PODS:
        fields = {"provider": provider} | overrides
        if ok is not None:
            data.append(app("dspace_dchat_requests_total", ok, pod, outcome="success", **fields))
        if error is not None:
            data.append(app("dspace_dchat_requests_total", error, pod, outcome=outcome, **fields))
    return data


def expected(alert, **labels):
    return {
        "exp_labels": IDENTITY | labels,
        "exp_annotations": ALERTS[alert]["annotations"],
    }


def alert_at(alert, when="26m", firing=False, **labels):
    return {
        "eval_time": when,
        "alertname": alert,
        "exp_alerts": [expected(alert, **labels)] if firing else [],
    }


def has_count(metric, present, when="26m", labels="{}"):
    query = f"count({metric})"
    return {
        "expr": query,
        "eval_time": when,
        "exp_samples": [{"labels": labels, "value": 1}] if present else [],
    }


def is_zero(metric, when="26m"):
    labels = '{application="dspace",cluster="sugarkube-int",environment="staging"}'
    return {
        "expr": metric + " == bool 0",
        "eval_time": when,
        "exp_samples": [{"labels": labels, "value": 1}],
    }


def is_low(metric, threshold, when="26m"):
    return {
        "expr": f"count(({metric} > 0) and ({metric} < {threshold}))",
        "eval_time": when,
        "exp_samples": [{"labels": "{}", "value": 1}],
    }


def case(samples, alerts, queries=()):
    return {
        "interval": "30s",
        "input_series": samples,
        "alert_rule_test": alerts,
        "promql_expr_test": list(queries),
    }


def deployment(desired="2x80", available=ZERO, **labels):
    fields = {"deployment": "dspace"} | labels
    return [
        ksm("kube_deployment_spec_replicas", desired, **fields),
        ksm("kube_deployment_status_replicas_available", available, **fields),
    ]


H = "DspaceHttp5xxRatioHigh"
L = "DspaceHttpLatencyRegression"
D = "DspaceTokenplaceDependencyFailureRatioHigh"
C = "DspaceChatTimeoutOrRateLimitSpike"
A = "DspaceApplicationUnavailable"
R = "DspaceRepeatedPodRestarts"
HTTP_COUNT = "dspace_release_gate_http_eligible_requests_10m"
LAT_COUNT = "dspace_release_gate_latency_eligible_observations_10m"
DEP_COUNT = "dspace_release_gate_tokenplace_eligible_calls_15m"
CHAT_COUNT = 'dspace_release_gate_chat_eligible_calls_15m{provider="tokenplace"}'


def test_release_gate_inventory_and_static_labels():
    assert set(ALERTS) == {A, H, L, D, C, R}
    assert {name: r["for"] for name, r in ALERTS.items()} == {
        A: "5m",
        H: "5m",
        L: "5m",
        D: "5m",
        C: "5m",
        R: "2m",
    }
    for r in ALERTS.values():
        assert r["labels"] == IDENTITY
    assert all("vector(0)" not in r["expr"] for r in RULES)


def test_exact_release_gate_promql_positive_and_negative_matrix(tmp_path):
    promtool = os.environ.get("PROMTOOL") or shutil.which("promtool")
    assert promtool, "promtool is required for release-gate qualification"
    checks = subprocess.run(
        [promtool, "check", "rules", str(INTEGRITY), str(GATES)],
        text=True,
        capture_output=True,
        check=False,
    )
    assert checks.returncode == 0, checks.stdout + checks.stderr

    old_pod = "dspace-replaced"
    old = base((old_pod,))
    for sample in old:
        sample["values"] = stop_after(sample["values"], last=38)
    # A previously serving pod or target disappearing inside the window is a
    # cohort change, not complete coverage for the current two replicas.
    missing_target = base()
    missing_target = [
        s
        for s in missing_target
        if not (s["series"].startswith("up{") and 'pod="dspace-b"' in s["series"])
    ]
    stale_target = base()
    next(
        s for s in stale_target if s["series"].startswith("up{") and 'pod="dspace-b"' in s["series"]
    )["values"] = stop_after(FULL)
    stale_error = http()
    next(
        s
        for s in stale_error
        if 'status_class="5xx"' in s["series"] and 'pod="dspace-b"' in s["series"]
    )["values"] = stop_after(counter(1))
    reset_error = http()
    next(
        s
        for s in reset_error
        if 'status_class="5xx"' in s["series"] and 'pod="dspace-b"' in s["series"]
    )["values"] = reset_after(1)
    wrong_build = base()
    next(
        s
        for s in wrong_build
        if s["series"].startswith("dspace_build_info{") and 'pod="dspace-b"' in s["series"]
    )["series"] = app(
        "dspace_build_info", FULL, "dspace-b", revision="unapproved", version="3.1.0"
    )[
        "series"
    ]

    def extra_bucket(boundary, **labels):
        return app(
            "dspace_http_request_duration_seconds_bucket",
            counter(2),
            "dspace-a",
            **(
                {
                    "route": "/docs/[slug]",
                    "method": "GET",
                    "status_class": "2xx",
                    "outcome": "success",
                    "le": boundary,
                }
                | labels
            ),
        )

    mismatch_hist = histogram()
    next(
        s for s in mismatch_hist if 'le="+Inf"' in s["series"] and 'pod="dspace-b"' in s["series"]
    )["values"] = counter(3)

    restart_values = " ".join(
        str(int(i >= 26) + int(i >= 28) + int(i >= 30)) for i in range(SAMPLES)
    )
    one_restart = " ".join(str(int(i >= 30)) for i in range(SAMPLES))
    restart_series = [
        ksm(
            "kube_pod_container_status_restarts_total",
            restart_values,
            "dspace-a",
            container="dspace",
        ),
        ksm("kube_pod_status_phase", FULL, "dspace-a", phase="Running"),
    ]
    low_restarts = []
    for pod in ("a", "b", "c"):
        low_restarts.extend(
            [
                ksm(
                    "kube_pod_container_status_restarts_total", one_restart, pod, container="dspace"
                ),
                ksm("kube_pod_status_phase", FULL, pod, phase="Running"),
            ]
        )
    reset_restarts = " ".join(str(i // 10 if i < 48 else (i - 48) // 10) for i in range(SAMPLES))

    tests = [
        case(
            deployment(),
            [alert_at(A, "4m"), alert_at(A, "5m", True, namespace="dspace", deployment="dspace")],
        ),
        case(deployment(available="1x80"), [alert_at(A)]),
        case(deployment(desired=ZERO), [alert_at(A)]),
        case(deployment(available=stop_after(ZERO)), [alert_at(A)]),
        case(deployment(deployment="other"), [alert_at(A)]),
        case(deployment()[:1], [alert_at(A)]),
        case(
            base() + http(),
            [alert_at(H, "14m"), alert_at(H, "15m", True)],
            [has_count(HTTP_COUNT, True)],
        ),
        case(
            base() + http(ok=counter(20), error=counter(1)),
            [alert_at(H)],
            [has_count(HTTP_COUNT, True)],
        ),
        case(
            base() + http(ok=counter(2), error=None), [alert_at(H)], [has_count(HTTP_COUNT, True)]
        ),
        case(base() + http(ok=ZERO, error=None), [alert_at(H)], [is_zero(HTTP_COUNT)]),
        case(base() + http(ok=sparse(), error=sparse()), [alert_at(H)], [is_low(HTTP_COUNT, 20)]),
        case(base(), [alert_at(H)], [has_count(HTTP_COUNT, False)]),
        case(base() + http(pods=("dspace-a",)), [alert_at(H)], [has_count(HTTP_COUNT, False)]),
        case(missing_target + http(), [alert_at(H)], [has_count(HTTP_COUNT, False)]),
        case(stale_target + http(), [alert_at(H)], [has_count(HTTP_COUNT, False)]),
        case(wrong_build + http(), [alert_at(H)], [has_count(HTTP_COUNT, False)]),
        case(base() + stale_error, [alert_at(H)], [has_count(HTTP_COUNT, False)]),
        case(base() + reset_error, [alert_at(H)], [has_count(HTTP_COUNT, False)]),
        case(base() + old + http(), [alert_at(H)], [has_count(HTTP_COUNT, False)]),
        case(
            base()
            + http(error=None)
            + http(ok=None, route="/metrics")
            + http(ok=None, route="/healthz")
            + http(ok=None, route="/health")
            + http(ok=None, route="/livez")
            + http(ok=None, route="/raw-private-route"),
            [alert_at(H)],
            [has_count(HTTP_COUNT, True)],
        ),
        case(
            base()
            + http(error=None)
            + http(ok=None, environment="prod")
            + http(ok=None, cluster="wrong")
            + http(ok=None, release="other")
            + http(ok=None, namespace="other")
            + http(ok=None, app="other"),
            [alert_at(H)],
            [has_count(HTTP_COUNT, True)],
        ),
        case(
            base() + histogram(),
            [alert_at(L, "14m"), alert_at(L, "15m", True)],
            [has_count(LAT_COUNT, True)],
        ),
        case(
            base() + histogram(legacy_pods=PODS),
            [alert_at(L, "15m", True)],
            [has_count(LAT_COUNT, True)],
        ),
        case(
            base() + histogram(legacy_pods=("dspace-b",)),
            [alert_at(L, "15m", True)],
            [has_count(LAT_COUNT, True)],
        ),
        case(
            base() + histogram(missing=("dspace-a", "1.0")),
            [alert_at(L)],
            [has_count(LAT_COUNT, False)],
        ),
        case(
            base() + histogram() + [extra_bucket("1")],
            [alert_at(L)],
            [has_count(LAT_COUNT, False)],
        ),
        # Duplicate equivalent boundary plus a missing distinct one: raw count
        # still equals ten, but normalized coverage must fail.
        case(
            base() + histogram(missing=("dspace-a", "5.0")) + [extra_bucket("1")],
            [alert_at(L)],
            [has_count(LAT_COUNT, False)],
        ),
        case(
            base()
            + histogram(missing=("dspace-a", "5.0"))
            + [extra_bucket("1.0", job="duplicate-scrape")],
            [alert_at(L)],
            [has_count(LAT_COUNT, False)],
        ),
        case(
            base() + histogram() + [extra_bucket("1.00")],
            [alert_at(L)],
            [has_count(LAT_COUNT, False)],
        ),
        # Duplicate +Inf or _count must suppress qualification without a
        # vector-matching evaluation error, even though their labels differ.
        case(
            base() + histogram() + [extra_bucket("+Inf", job="duplicate-scrape")],
            [alert_at(L)],
            [has_count(LAT_COUNT, False)],
        ),
        case(
            base()
            + histogram()
            + [
                app(
                    "dspace_http_request_duration_seconds_count",
                    counter(2),
                    "dspace-a",
                    route="/docs/[slug]",
                    method="GET",
                    status_class="2xx",
                    outcome="success",
                    job="duplicate-scrape",
                ),
            ],
            [alert_at(L)],
            [has_count(LAT_COUNT, False)],
        ),
        case(base() + histogram(cutoff="0.25"), [alert_at(L)], [has_count(LAT_COUNT, True)]),
        case(
            base()
            + histogram(cutoff="0.25")
            + histogram(route="/api/chat")
            + histogram(route="/assets/*")
            + histogram(route="/unknown"),
            [alert_at(L)],
            [has_count(LAT_COUNT, True)],
        ),
        case(base() + histogram(values=sparse()), [alert_at(L)], [is_low(LAT_COUNT, 20)]),
        case(
            base() + histogram(missing=("dspace-a", "0.5")),
            [alert_at(L)],
            [has_count(LAT_COUNT, False)],
        ),
        case(base() + mismatch_hist, [alert_at(L)], [has_count(LAT_COUNT, False)]),
        case(base(), [alert_at(L)], [has_count(LAT_COUNT, False)]),
        case(
            base() + dependency(),
            [alert_at(D, "19m"), alert_at(D, "20m", True)],
            [has_count(DEP_COUNT, True)],
        ),
        case(
            base() + dependency(ok=counter(20), error=counter(1)),
            [alert_at(D)],
            [has_count(DEP_COUNT, True)],
        ),
        case(
            base()
            + dependency(ok=counter(2), error=None)
            + dependency(ok=None, dependency_name="openai"),
            [alert_at(D)],
            [has_count(DEP_COUNT, True)],
        ),
        case(base() + dependency(ok=ZERO, error=None), [alert_at(D)], [is_zero(DEP_COUNT)]),
        case(
            base() + dependency(ok=sparse(20), error=sparse(20)),
            [alert_at(D)],
            [is_low(DEP_COUNT, 10)],
        ),
        case(
            base()
            + [series("up", FULL, namespace="tokenplace", app="tokenplace", environment="staging")],
            [alert_at(D)],
            [has_count(DEP_COUNT, False)],
        ),
        case(
            base() + dependency(error=reset_after(1)), [alert_at(D)], [has_count(DEP_COUNT, False)]
        ),
        case(
            base() + chat() + chat(ok=counter(30), error=None, provider="openai"),
            [alert_at(C, "19m"), alert_at(C, "20m", True, provider="tokenplace")],
            [has_count(CHAT_COUNT, True)],
        ),
        case(
            base() + chat(provider="openai", outcome="rate_limited"),
            [alert_at(C, "20m", True, provider="openai")],
            [has_count(CHAT_COUNT, False)],
        ),
        case(
            base() + chat(ok=counter(20), error=counter(1)),
            [alert_at(C)],
            [has_count(CHAT_COUNT, True)],
        ),
        case(
            base() + chat(ok=ZERO, error=sparse(60)), [alert_at(C)], [has_count(CHAT_COUNT, True)]
        ),
        case(
            base() + chat(provider="none") + chat(provider="unknown"),
            [alert_at(C)],
            [has_count(CHAT_COUNT, False)],
        ),
        case(base(), [alert_at(C)], [has_count(CHAT_COUNT, False)]),
        case(base() + chat(error=reset_after(1)), [alert_at(C)], [has_count(CHAT_COUNT, False)]),
        case(
            base() + [s for s in chat() if 'pod="dspace-a"' in s["series"]],
            [alert_at(C)],
            [has_count(CHAT_COUNT, False)],
        ),
        case(
            restart_series,
            [alert_at(R, "18m", True, namespace="dspace", pod="dspace-a", uid="uid-dspace-a")],
        ),
        case(low_restarts, [alert_at(R)]),
        case(
            restart_series + [ksm("kube_pod_deletion_timestamp", FULL, "dspace-a")], [alert_at(R)]
        ),
        case(
            [
                ksm(
                    "kube_pod_container_status_restarts_total",
                    restart_values,
                    "dspace-a",
                    container="dspace",
                    uid="",
                ),
                ksm("kube_pod_status_phase", FULL, "dspace-a", phase="Running", uid=""),
            ],
            [alert_at(R)],
        ),
        case(
            [
                ksm(
                    "kube_pod_container_status_restarts_total",
                    one_restart,
                    "dspace-a",
                    container="dspace",
                    uid=uid,
                )
                for uid in ("old", "new", "another")
            ]
            + [
                ksm("kube_pod_status_phase", FULL, "dspace-a", phase="Running", uid=uid)
                for uid in ("old", "new", "another")
            ],
            [alert_at(R)],
        ),
        case(
            [
                ksm(
                    "kube_pod_container_status_restarts_total",
                    reset_restarts,
                    "dspace-a",
                    container="dspace",
                ),
                restart_series[1],
            ],
            [alert_at(R)],
        ),
        case(
            [
                ksm(
                    "kube_pod_container_status_restarts_total",
                    stop_after(restart_values),
                    "dspace-a",
                    container="dspace",
                ),
                restart_series[1],
            ],
            [alert_at(R)],
        ),
        case(
            [
                ksm(
                    "kube_pod_container_status_restarts_total",
                    restart_values,
                    "dspace-a",
                    container="other",
                ),
                restart_series[1],
            ],
            [alert_at(R)],
        ),
    ]
    fixture = tmp_path / "staging-release-gates.yaml"
    fixture.write_text(
        json.dumps(
            {
                "rule_files": [str(INTEGRITY), str(GATES)],
                "evaluation_interval": "1m",
                "group_eval_order": ["dspace-release-integrity", "dspace-release-gates-staging"],
                "tests": tests,
            }
        ),
        encoding="utf-8",
    )
    result = subprocess.run(
        [promtool, "test", "rules", str(fixture)], text=True, capture_output=True, check=False
    )
    assert result.returncode == 0, result.stdout + result.stderr
