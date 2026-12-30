import json
import re
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
RULES = ROOT / "platform/observability/rules/tokenplace-production.yaml"
PROD_VALUES = ROOT / "clusters/prod/observability/kube-prometheus-stack.values.yaml"
STAGING_VALUES = ROOT / "clusters/staging/observability/kube-prometheus-stack.values.yaml"
PROD_ALERT_NAMES = ("TokenplaceNoHealthyComputeNodes", "TokenplaceMetricsTargetDown")
DSPACE_DEPENDENCY_ALERT = "DspaceTokenplaceDependencyFailureRatioHigh"
APP_METRICS = ROOT / "platform/observability/app-metrics.json"


def yaml_load(path: Path):
    result = subprocess.run(
        [
            "ruby",
            "-ryaml",
            "-rjson",
            "-e",
            "puts JSON.generate(YAML.safe_load_file(ARGV[0], aliases: false))",
            str(path),
        ],
        check=True,
        text=True,
        capture_output=True,
    )
    return json.loads(result.stdout)


def test_tokenplace_alerts_are_production_only_and_fail_open_for_missing_capacity_telemetry():
    rules = yaml_load(RULES)["groups"][0]["rules"]
    alerts = {rule["alert"]: rule for rule in rules}
    assert set(alerts) == {"TokenplaceNoHealthyComputeNodes", "TokenplaceMetricsTargetDown"}
    capacity = alerts["TokenplaceNoHealthyComputeNodes"]
    assert capacity["for"] == "5m"
    assert "tokenplace_compute_nodes_healthy" in capacity["expr"]
    assert "tokenplace_instrumentation_up" in capacity["expr"]
    assert "up{" in capacity["expr"]
    assert 'environment="prod"' in capacity["expr"]
    assert 'cluster="sugarkube-prod"' in capacity["expr"]
    expression = " ".join(capacity["expr"].split())
    stable_labels = r"app\s*,\s*environment\s*,\s*cluster\s*,\s*namespace\s*,\s*release"
    target_labels = stable_labels + r"\s*,\s*instance\s*,\s*job"
    assert len(re.findall(rf"max\s+by\s*\(\s*{stable_labels}\s*\)", expression)) == 1
    assert len(re.findall(rf"and\s+on\s*\(\s*{target_labels}\s*\)", expression)) == 2
    assert re.search(r"tokenplace_compute_nodes_healthy\{.*?\}\s+and\s+on", expression)
    assert re.search(r"max\s+by\s*\(.*?\)\s*\(.*\)\s*==\s*0$", expression)
    for fallback in ("absent(", "vector(0)", "queue_depth"):
        assert fallback not in capacity["expr"]
    assert alerts["TokenplaceMetricsTargetDown"]["for"] == "10m"


def parse_matcher(matcher):
    match = re.fullmatch(r'(\w+)(=~|=)"(.*)"', matcher)
    assert match is not None, "only explicit exact or regex matchers are expected"
    return match.groups()


def matcher_accepts(matcher, value):
    _, operator, expected = parse_matcher(matcher)
    return bool(re.fullmatch(expected, value)) if operator == "=~" else value == expected


def matching_staging_receivers(config, labels):
    # All configured workload routes are direct children. Return every match
    # to detect overlap instead of concealing it with first-match ordering.
    return [
        route["receiver"]
        for route in config["route"]["routes"]
        if all(
            matcher_accepts(matcher, labels.get(parse_matcher(matcher)[0], ""))
            for matcher in route["matchers"]
        )
    ] or [config["route"]["receiver"]]


def assert_staging_tokenplace_isolation(alertmanager):
    config = alertmanager["config"]
    assert config["route"]["receiver"] == "null"
    secrets = alertmanager["alertmanagerSpec"]["secrets"]
    assert len(secrets) == 3
    assert set(secrets) == {
        "alertmanager-pagerduty",
        "alertmanager-healthchecks-watchdog",
        "alertmanager-pagerduty-test",
    }
    receivers = {receiver["name"]: receiver for receiver in config["receivers"]}
    assert len(receivers) == len(config["receivers"])
    assert set(receivers) == {
        "null",
        "pagerduty-dspace",
        "pagerduty-synthetic-test",
        "healthchecks-watchdog",
    }
    # Production token.place uses the shared workload PagerDuty file path:
    # that path remains valid for DSPACE, but its production-only receiver
    # must not exist in staging. The isolated test retains its own file.
    for name, secret in (
        ("pagerduty-dspace", "alertmanager-pagerduty"),
        ("pagerduty-synthetic-test", "alertmanager-pagerduty-test"),
    ):
        assert receivers[name] == {
            "name": name,
            "pagerduty_configs": [
                {
                    "routing_key_file": f"/etc/alertmanager/secrets/{secret}/routing-key",
                    "send_resolved": True,
                }
            ],
        }
    for route in config["route"]["routes"]:
        assert route["receiver"] in receivers
        assert not route.get("routes"), "staging routes must be direct children"
        assert route["receiver"] != "pagerduty-tokenplace"
        alert_matchers = [
            matcher for matcher in route["matchers"] if parse_matcher(matcher)[0] == "alertname"
        ]
        assert len(alert_matchers) == 1
        assert not any(
            matcher_accepts(alert_matchers[0], name) for name in PROD_ALERT_NAMES
        ), "production token.place alert names cannot match any staging route"
        for matcher in route["matchers"]:
            if parse_matcher(matcher)[0] == "application":
                assert not matcher_accepts(
                    matcher, "tokenplace"
                ), "token.place application must not match any staging route"


def test_production_route_is_an_exact_tokenplace_allowlist():
    prod = yaml_load(PROD_VALUES)
    routes = prod["alertmanager"]["config"]["route"]["routes"]
    route = next(route for route in routes if route["receiver"] == "pagerduty-tokenplace")
    assert route["matchers"] == [
        'alertname=~"^(TokenplaceNoHealthyComputeNodes|TokenplaceMetricsTargetDown)$"',
        'application="tokenplace"',
        'environment="prod"',
        'cluster="sugarkube-prod"',
        'severity="critical"',
    ]
    assert_staging_tokenplace_isolation(yaml_load(STAGING_VALUES)["alertmanager"])


def test_staging_admits_only_exact_dspace_dependency_alert_labels():
    alertmanager = yaml_load(STAGING_VALUES)["alertmanager"]
    config = alertmanager["config"]
    assert_staging_tokenplace_isolation(alertmanager)
    labels = {
        "alertname": DSPACE_DEPENDENCY_ALERT,
        "application": "dspace",
        "environment": "staging",
        "cluster": "sugarkube-int",
        "severity": "critical",
    }
    assert matching_staging_receivers(config, labels) == ["pagerduty-dspace"]
    for key, wrong in (
        ("alertname", DSPACE_DEPENDENCY_ALERT + "Extra"),
        ("application", "tokenplace"),
        ("environment", "prod"),
        ("cluster", "sugarkube-prod"),
        ("severity", "warning"),
    ):
        assert matching_staging_receivers(config, {**labels, key: wrong}) == ["null"]
        assert matching_staging_receivers(
            config, {name: value for name, value in labels.items() if name != key}
        ) == ["null"]
    for alertname in PROD_ALERT_NAMES:
        production = {**labels, "alertname": alertname, "application": "tokenplace"}
        assert matching_staging_receivers(config, production) == ["null"]
        assert matching_staging_receivers(
            config, {**production, "environment": "prod", "cluster": "sugarkube-prod"}
        ) == ["null"]
        assert matching_staging_receivers(config, {**labels, "alertname": alertname}) == ["null"]


@pytest.mark.parametrize(
    "mutation",
    [
        "production-route",
        "production-alert-renamed-receiver",
        "tokenplace-application",
        "tokenplace-receiver",
        "production-secret",
        "production-file-reference",
    ],
)
def test_staging_tokenplace_isolation_rejects_semantic_route_drift(mutation):
    staging = yaml_load(STAGING_VALUES)["alertmanager"]
    prod = yaml_load(PROD_VALUES)["alertmanager"]
    config = staging["config"]
    routes = config["route"]["routes"]
    prod_route = next(
        route
        for route in prod["config"]["route"]["routes"]
        if route["receiver"] == "pagerduty-tokenplace"
    )
    if mutation == "production-route":
        routes.append(prod_route)
    elif mutation == "production-alert-renamed-receiver":
        routes.append(
            {
                "receiver": "pagerduty-dspace",
                "matchers": [
                    prod_route["matchers"][0],
                    'application="dspace"',
                    'environment="staging"',
                    'cluster="sugarkube-int"',
                    'severity="critical"',
                ],
            }
        )
    elif mutation == "tokenplace-application":
        route = next(
            route
            for route in routes
            if any(DSPACE_DEPENDENCY_ALERT in matcher for matcher in route["matchers"])
        )
        route["matchers"][1] = 'application=~"^(dspace|tokenplace)$"'
    elif mutation == "tokenplace-receiver":
        config["receivers"].append(
            next(
                receiver
                for receiver in prod["config"]["receivers"]
                if receiver["name"] == "pagerduty-tokenplace"
            )
        )
    elif mutation == "production-secret":
        staging["alertmanagerSpec"]["secrets"].append("tokenplace-prod-metrics-token")
    else:
        receiver = next(
            receiver for receiver in config["receivers"] if receiver["name"] == "pagerduty-dspace"
        )
        receiver["pagerduty_configs"][0][
            "routing_key_file"
        ] = "/etc/alertmanager/secrets/alertmanager-pagerduty-tokenplace/routing-key"
    with pytest.raises(AssertionError):
        assert_staging_tokenplace_isolation(staging)


def test_production_authenticated_metrics_contract_matches_values_overlay():
    inventory = json.loads(APP_METRICS.read_text(encoding="utf-8"))
    cfg = inventory["applications"]["tokenplace"]["environments"]["prod"]
    assert cfg["namespace"] == "tokenplace"
    assert cfg["secret"] == {"name": "tokenplace-prod-metrics-token", "key": "token"}
    assert cfg["publicMetrics"] == {
        "url": "https://token.place/metrics",
        "expectedUnauthenticatedStatus": 401,
    }
    assert cfg["serviceMonitor"]["interval"] == "30s"
    assert cfg["serviceMonitor"]["scrapeTimeout"] == "10s"
    assert cfg["targetLabels"] == {
        "app": "tokenplace",
        "environment": "prod",
        "release": "tokenplace",
        "cluster": "sugarkube-prod",
        "namespace": "tokenplace",
    }
    values = yaml_load(ROOT / "docs/examples/tokenplace.values.prod.yaml")
    assert values["metrics"] == {
        "enabled": True,
        "auth": {"existingSecret": "tokenplace-prod-metrics-token", "secretKey": "token"},
    }
    assert values["serviceMonitor"]["enabled"] is True
    assert values["serviceMonitor"]["relabelings"] == {
        "app": "tokenplace",
        "environment": "prod",
        "release": "tokenplace",
        "cluster": "sugarkube-prod",
    }
