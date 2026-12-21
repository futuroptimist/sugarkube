#!/usr/bin/env python3
"""Generate environment dashboards from the canonical observability template."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TEMPLATE = ROOT / "platform/observability/dashboards/sugarkube-observability.template.json"
PROFILES = {
    "staging": {
        "UID": "sugarkube-staging-observability",
        "TITLE": "Sugarkube Staging Observability",
        "ENVIRONMENT": "staging",
        "CLUSTER": "sugarkube-int",
        "PRIMARY_PROVIDER": "tokenplace",
        "DSPACE_STAGING_EVIDENCE_LABEL": "Staging observability projection",
        "DSPACE_STAGING_EVIDENCE": "platform/observability/evidence/dspace-staging-r37.json",
        "path": ROOT
        / "clusters/staging/observability/dashboards/sugarkube-staging-observability.json",
    },
    "prod": {
        "UID": "sugarkube-prod-observability",
        "TITLE": "Sugarkube Production Observability",
        "ENVIRONMENT": "prod",
        "CLUSTER": "sugarkube-prod",
        "PRIMARY_PROVIDER": "openai",
        "DSPACE_STAGING_EVIDENCE_LABEL": "Finalized staging evidence",
        "DSPACE_STAGING_EVIDENCE": "deployment-evidence/dspace/staging/main-22f506e-20260817T094911Z.json",
        "path": ROOT / "clusters/prod/observability/dashboards/sugarkube-prod-observability.json",
    },
}


def staging_image_pin_query(expr: str) -> str:
    """Match the pinned Deployment spec and either approved runtime digest."""
    capability = 'dspace_release_approved_info{environment=~"$environment"}'
    complete = (
        'dspace_release_approved_info{application="dspace",environment="staging",'
        'environment=~"$environment",image_spec!="",image_arm64_digest!=""}'
    )
    repo = "ghcr.io/democratizedspace/dspace"
    old_match = (
        f'label_replace(label_replace({capability}, "image_spec", "{repo}:$1", '
        f'"image", "(.*)"), "image_id", "{repo}@$1", "image_digest", "(.*)")'
    )
    accepted = " or ".join(
        f'label_replace({complete}, "image_id", "{repo}@$1", "{label}", "(.*)")'
        for label in ("image_digest", "image_arm64_digest")
    )
    if expr.count(old_match) != 1:
        raise ValueError("Image-pin panel template no longer has the expected matcher")
    presence = f"and on() (count({capability}) > 0)"
    if not expr.endswith(" " + presence):
        raise ValueError("Image-pin panel template must retain its outer presence gate")
    result = expr[: -len(presence) - 1].replace(old_match, f"({accepted})")
    return f"({result} and on() (count({complete}) > 0)) {presence}"


DSPACE_STAGING_RATIO_SELECTORS = {
    "5xx error ratio": 'dspace_http_requests_total{environment=~"$environment"}',
    "DSPACE primary-provider success ratio": (
        'dspace_dchat_requests_total{environment=~"$environment",provider="tokenplace"}'
    ),
    "DSPACE fallback-use ratio": 'dspace_dchat_requests_total{environment=~"$environment"}',
}
DSPACE_STAGING_RATIO_DESCRIPTION = " No eligible traffic is shown as NO DATA, not 0%."


def staging_dspace_ratio_query(title: str, expr: str) -> str:
    """Require positive observed traffic without dropping real zero numerators."""
    selector = DSPACE_STAGING_RATIO_SELECTORS[title]
    denominator = f"sum(rate({selector}[$__rate_interval]))"
    old_denominator = denominator
    if title != "5xx error ratio":
        old_denominator += (
            ' or on() (0 * count(dspace_instrumentation_up{environment=~"$environment"} == 1))'
        )
    old = f" / clamp_min({old_denominator}, 1e-9)"
    if expr.count(old) != 1:
        raise ValueError(f"Unexpected DSPACE ratio denominator: {title}")
    return expr.replace(old, f" / ({denominator} > 0)", 1)


def render(profile: dict[str, object]) -> str:
    source = TEMPLATE.read_text(encoding="utf-8")
    for name in (
        "UID",
        "TITLE",
        "ENVIRONMENT",
        "CLUSTER",
        "PRIMARY_PROVIDER",
        "DSPACE_STAGING_EVIDENCE",
        "DSPACE_STAGING_EVIDENCE_LABEL",
    ):
        source = source.replace("${" + name + "}", str(profile[name]))
    document = json.loads(source)
    if profile["ENVIRONMENT"] == "staging":
        image_pin = next(panel for panel in document["panels"] if panel["id"] == 45)
        image_pin["targets"][0]["expr"] = staging_image_pin_query(image_pin["targets"][0]["expr"])
        for panel in document["panels"]:
            title = panel["title"]
            if title in DSPACE_STAGING_RATIO_SELECTORS:
                target = panel["targets"][0]
                target["expr"] = staging_dspace_ratio_query(title, target["expr"])
                panel["description"] += DSPACE_STAGING_RATIO_DESCRIPTION
    return json.dumps(document, indent=2) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--check", action="store_true")
    args = parser.parse_args()
    stale = []
    for name, profile in PROFILES.items():
        expected = render(profile)
        path = profile["path"]
        if args.write:
            path.write_text(expected, encoding="utf-8")
            print(f"wrote {path.relative_to(ROOT)}")
        elif not path.is_file() or path.read_bytes() != expected.encode():
            stale.append(name)
    if stale:
        print("ERROR: stale generated dashboard(s): " + ", ".join(stale), file=sys.stderr)
        return 1
    if args.check:
        print("generated observability dashboards are current")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
