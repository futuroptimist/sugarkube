#!/usr/bin/env python3
"""Record the exact DSPACE 3.1.0 staging pair after staging acceptance."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import dspace_release_manifest as manifest  # noqa: E402
from scripts import dspace_staging_coordinates as staging  # noqa: E402

KIND = "dspace-finalized-staging-release-evidence"
ACCEPTANCE_KIND = "dspace-staging-release-acceptance"
CHECKS = ("qa", "observability", "soak", "rollback")
RECEIPT_DIR = Path("deployment-evidence/dspace/staging/release-candidates")
EVIDENCE_MAX = 128 * 1024


def timestamp(value):
    staging.require(
        staging.matches(value, r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z"),
        "staging timestamps must be canonical UTC",
    )
    try:
        return dt.datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
    except ValueError as exc:
        raise staging.PreflightError("staging timestamp is invalid") from exc


def rollout_coordinates(raw):
    value = staging.parse(raw, EVIDENCE_MAX)
    manifest.validate(value, True)
    staging.require(
        value["schemaVersion"] == manifest.STAGING_IMMUTABLE_SCHEMA,
        "finalized immutable staging rollout evidence required",
    )
    return value, {
        "environment": "staging",
        "applicationVersion": "3.1.0",
        "sourceRevision": value["sourceRevision"],
        "imageIndexDigest": value["imageDigest"],
        "platformDigests": {
            key: platform["digest"] for key, platform in value["imagePlatforms"].items()
        },
        "chartVersion": value["chartVersion"],
        "chartDigest": value["chartDigest"],
        "helmRevision": value["helmRevision"],
        "rolloutEvidenceDigest": staging.content_digest(raw),
    }


def validate_acceptance(raw, pair, rollout, finalized_at):
    acceptance = staging.parse(raw, EVIDENCE_MAX)
    staging.require(
        staging.fields(
            acceptance,
            "kind",
            "schemaVersion",
            *pair,
            "stagingAcceptanceRef",
            "acceptedAt",
            "checks",
        )
        and acceptance["kind"] == ACCEPTANCE_KIND
        and type(acceptance["schemaVersion"]) is int
        and acceptance["schemaVersion"] == 1
        and type(acceptance["helmRevision"]) is int
        and all(acceptance[name] == value for name, value in pair.items()),
        "staging acceptance does not match the exact rollout",
    )
    accepted_at = timestamp(acceptance["acceptedAt"])
    staging.require(
        timestamp(rollout["approvedAt"]) <= accepted_at <= timestamp(finalized_at)
        and all(timestamp(pod["startTime"]) <= accepted_at for pod in rollout["pods"]),
        "acceptance must follow the observed rollout and precede finalization",
    )
    staging.require(
        staging.matches(acceptance["stagingAcceptanceRef"], r"[A-Za-z0-9_.:/-]{1,256}"),
        "staging acceptance requires an owner-reviewed reference",
    )
    checks = acceptance["checks"]
    staging.require(
        staging.fields(checks, *CHECKS)
        and all(
            staging.fields(result, "passed", "evidenceRef")
            and result["passed"] is True
            and staging.matches(result["evidenceRef"], r"[A-Za-z0-9_.:/#-]{1,256}")
            for result in checks.values()
        ),
        "pass evidence is required for staging QA, observability, soak and rollback",
    )
    return acceptance


def helm_binding(rollout, kubeconfig, read):
    args = [
        "helm",
        "--kubeconfig",
        str(kubeconfig),
    ]
    target = ["dspace", "--namespace", "dspace", "-o", "json"]
    helm = staging.parse(
        read([*args, "status", *target], staging.MAX_METADATA), staging.MAX_METADATA
    )
    history = None
    if manifest.helm_status_needs_history(helm):
        history = json.loads(read([*args, "history", *target], staging.MAX_METADATA))
    _, _, revision = manifest.resolve_helm_identity(
        helm, history, "dspace", rollout["chartVersion"]
    )
    info = helm.get("info")
    staging.require(
        helm.get("name") == "dspace"
        and helm.get("namespace") == "dspace"
        and staging.get(info, "status") == "deployed"
        and staging.get(info, "description") == rollout["rolloutBinding"]
        and revision == rollout["helmRevision"],
        "deployed staging Helm binding changed since rollout",
    )
    values = staging.parse(
        read([*args, "get", "values", *target, "--all"], staging.MAX_METADATA), staging.MAX_METADATA
    )
    candidate = {name: rollout[name] for name in manifest.candidate_fields(rollout)}
    candidate["recordType"] = "candidate"
    manifest.verify_helm_stored_values(candidate, values, "staging")
    return candidate


def live_staging_proof(rollout, rollout_path, smoke_runner, config, *, home, read=staging.command):
    staging.verify_staging_context(read, home)
    kubeconfig = home / ".kube" / "config-sugarkube-staging"
    candidate = helm_binding(rollout, kubeconfig, read)
    manifest.verify_immutable_staging_registry(candidate, read)
    # Re-run the existing local runtime verifier against the exact bound Helm revision.
    cmd = [
        sys.executable,
        str(REPO_ROOT / "scripts/dspace_runtime_verifier.py"),
        "verify",
        "--environment",
        "staging",
        "--release",
        "dspace",
        "--namespace",
        "dspace",
        "--manifest",
        str(rollout_path),
        "--smoke-runner",
        str(smoke_runner),
        "--kubeconfig",
        str(kubeconfig),
        "--expected-helm-revision",
        str(rollout["helmRevision"]),
    ]
    if config:
        cmd.extend(("--config", config))
    result = subprocess.run(cmd, capture_output=True, timeout=360, check=False)
    staging.require(result.returncode == 0, "live staging runtime verification failed")
    runtime = staging.parse(result.stdout, staging.MAX_INPUT)
    manifest.validate_runtime_verification(runtime, candidate, "staging")
    helm_binding(rollout, kubeconfig, read)


def finalize(rollout_raw, acceptance_raw, *, finalized_at, verify):
    """Fail without output unless the persisted rollout and live staging agree."""
    rollout, pair = rollout_coordinates(rollout_raw)
    acceptance = validate_acceptance(acceptance_raw, pair, rollout, finalized_at)
    verify(rollout)
    return {
        "kind": KIND,
        "schemaVersion": 1,
        **pair,
        "stagingAcceptanceRef": acceptance["stagingAcceptanceRef"],
        "finalizedAt": finalized_at,
        "checks": {name: True for name in CHECKS},
    }


def bounded(path):
    # The existing input helper enforces nonblocking regular files and a byte cap.
    return staging.input_bytes(path, limit=EVIDENCE_MAX)


def acceptance_template(rollout_raw):
    _, pair = rollout_coordinates(rollout_raw)
    return {
        "kind": ACCEPTANCE_KIND,
        "schemaVersion": 1,
        **pair,
        "stagingAcceptanceRef": "",
        "acceptedAt": "",
        "checks": {name: {"passed": False, "evidenceRef": ""} for name in CHECKS},
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--rollout", type=Path, required=True, action=staging.OneValue)
    parser.add_argument("--acceptance", type=Path, action=staging.OneValue)
    parser.add_argument("--print-acceptance-template", action="store_true")
    parser.add_argument("--smoke-runner", type=Path, action=staging.OneValue)
    parser.add_argument("--config", action=staging.OneValue)
    args = parser.parse_args(argv)
    if args.print_acceptance_template:
        if args.acceptance is not None or args.smoke_runner is not None or args.config:
            parser.error("template mode accepts only --rollout")
    elif args.acceptance is None or args.smoke_runner is None:
        parser.error("finalization requires --acceptance and --smoke-runner")
    try:
        rollout_raw = bounded(args.rollout)
        if args.print_acceptance_template:
            sys.stdout.write(manifest._canonical(acceptance_template(rollout_raw)))
            return 0
        acceptance_raw = bounded(args.acceptance)
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        # Never let the subprocess reread a mutable caller-provided path.
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "rollout.json"
            snapshot.write_bytes(rollout_raw)
            result = finalize(
                rollout_raw,
                acceptance_raw,
                finalized_at=stamp,
                verify=lambda rollout: live_staging_proof(
                    rollout, snapshot, args.smoke_runner, args.config or "", home=Path.home()
                ),
            )
        result["finalizedAt"] = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        destination = REPO_ROOT / RECEIPT_DIR / (result["sourceRevision"] + ".json")
        manifest._write_new(destination, result)
        print(destination)
    except (
        OSError,
        TypeError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
        staging.PreflightError,
    ) as exc:
        # Do not print exceptions from raw Kubernetes, Helm, or arbitrary checked JSON.
        detail = (
            str(exc)
            if isinstance(exc, staging.PreflightError)
            else "invalid or unreadable evidence"
        )
        print(
            f"staging release finalization failed: {detail}",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
