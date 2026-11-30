#!/usr/bin/env python3
"""Reverify an immutable DSPACE staging rollout without mutating infrastructure."""

from __future__ import annotations

import argparse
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

ROLLOUT_LIMIT = 128 * 1024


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
    candidate = manifest.validate_staging_helm_binding(rollout)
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
    return runtime


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--rollout", type=Path, required=True, action=staging.OneValue)
    parser.add_argument("--smoke-runner", type=Path, required=True, action=staging.OneValue)
    parser.add_argument("--config", action=staging.OneValue)
    args = parser.parse_args(argv)
    try:
        raw = staging.input_bytes(args.rollout, limit=ROLLOUT_LIMIT)
        rollout = staging.parse(raw, ROLLOUT_LIMIT)
        manifest.validate(rollout, True)
        staging.require(
            rollout["schemaVersion"] == manifest.STAGING_IMMUTABLE_SCHEMA,
            "finalized immutable staging rollout evidence required",
        )
        # Do not let a live subprocess reread a mutable caller-provided path.
        with tempfile.TemporaryDirectory() as directory:
            snapshot = Path(directory) / "rollout.json"
            snapshot.write_bytes(raw)
            runtime = live_staging_proof(
                rollout, snapshot, args.smoke_runner, args.config or "", home=Path.home()
            )
        print(
            json.dumps(
                {
                    "rolloutEvidenceDigest": staging.content_digest(raw),
                    "runtimeVerification": runtime,
                }
            )
        )
    except (
        OSError,
        TypeError,
        ValueError,
        KeyError,
        subprocess.SubprocessError,
        staging.PreflightError,
    ) as exc:
        # Never expose raw Kubernetes/Helm documents or tool errors.
        detail = (
            str(exc)
            if isinstance(exc, staging.PreflightError)
            else "invalid or unreadable evidence"
        )
        print(f"staging rollout verification failed: {detail}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
