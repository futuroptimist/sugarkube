#!/usr/bin/env python3
"""Validate DSPACE release manifests and record deployment evidence."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

UPSTREAM_FIELDS_V1 = (
    "schemaVersion",
    "app",
    "applicationVersion",
    "sourceRevision",
    "imageTag",
    "imageDigest",
    "chartVersion",
    "chartDigest",
    "semanticTag",
)
UPSTREAM_FIELDS_V2 = UPSTREAM_FIELDS_V1[:4] + ("chartSourceRevision",) + UPSTREAM_FIELDS_V1[4:]
STAGING_IMMUTABLE_SCHEMA = 3
STAGING_IMMUTABLE_KIND = "dspace-immutable-staging-rollout"
STAGING_HELM_DESCRIPTION = re.compile(
    r"sugarkube-immutable-staging:([a-f0-9]{64}):sha256:[a-f0-9]{64}"
)
STAGING_IMMUTABLE_FIELDS = UPSTREAM_FIELDS_V1[:-1] + (
    "kind",
    "imagePlatforms",
    "chartContentDigest",
    "nativeVerification",
)
# Retain the public constants for schema-v1 callers and tests.
UPSTREAM_FIELDS = UPSTREAM_FIELDS_V1
CANDIDATE_SUFFIX = (
    "recordType",
    "environment",
    "expectedDefaultChatProvider",
    "approvedAt",
    "approvedBy",
)
FINAL_SUFFIX = (
    "helmRevision",
    "pods",
    "runtimeSourceRevision",
    "runtimeSourceRevisionMethod",
    "verificationResults",
)
CANDIDATE_FIELDS = UPSTREAM_FIELDS_V1 + CANDIDATE_SUFFIX
FINAL_FIELDS = CANDIDATE_FIELDS + FINAL_SUFFIX
OPTIONAL_FINAL_FIELDS = ("runtimeVerification",)
VERIFIER_CAPABILITIES_V1 = (
    "applicationVersion",
    "runtimeSourceRevision",
    "frontendSourceRevision",
    "defaultProvider",
    "publicJourneys",
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SEMVER_RE = re.compile(
    r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
    r"(?:-(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9][0-9]*|[0-9A-Za-z-]*[A-Za-z-][0-9A-Za-z-]*))*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
IMAGE_TAG_RE = re.compile(r"^(?:(?:main|v[0-9]+)-([0-9a-f]{7})|hotfix-([0-9a-f]{40}))$")
PROVIDERS = {"token-place", "openai"}
REVISION_ANNOTATION = "org.opencontainers.image.revision"
RUNTIME_METHOD = "podImageID+ociRevisionAnnotation"
IMAGE_REF = "ghcr.io/democratizedspace/dspace"
CHART_REF = "ghcr.io/democratizedspace/charts/dspace"
RESERVATION_SUFFIX = ".reservation"
FINAL_FIXED_CHECKS = {
    "imageDigest",
    "chartDigest",
    "chartSourceRevision",
    "selectedCoordinates",
    "clusterEnvironment",
    "helmRelease",
    "installedChart",
    "releaseOwnershipAndReadiness",
    "podImageCoordinates",
    "podImageDigests",
}
SCHEMA_V2_FINAL_CHECKS = {"helmStoredValues"}
RUNTIME_VERIFICATION_FIELDS = (
    "schemaVersion",
    "environment",
    "release",
    "namespace",
    "applicationVersion",
    "runtimeSourceRevision",
    "frontendSourceRevision",
    "defaultProvider",
    "journeys",
)
RUNTIME_VERIFICATION_CHECKS = {
    "runtimeIdentity",
    "frontendIdentity",
    "replicaAgreement",
    "publicDirectAgreement",
    "defaultProvider",
    "remoteChatSmoke",
}
PUBLIC_PATH_RE = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*")
PLATFORM_CHECK_RE = re.compile(r"^imagePlatformSourceRevision\[(0|[1-9][0-9]*)\]$")
POD_SETTLE_TIMEOUT_SECONDS = 60.0
POD_SETTLE_INTERVAL_SECONDS = 2.0


class ManifestError(ValueError):
    """A release record is missing or inconsistent."""


def helm_status_needs_history(status: object) -> bool:
    """Validate the status revision and report whether chart metadata is absent."""
    if not isinstance(status, dict):
        raise ManifestError("invalid Helm release identity")
    revision = status.get("version")
    if type(revision) is not int or revision < 1:
        raise ManifestError("invalid Helm release identity")
    chart = status.get("chart")
    metadata_missing = "chart" not in status or chart is None
    if isinstance(chart, dict):
        metadata_missing = "metadata" not in chart or chart.get("metadata") is None
    elif not metadata_missing:
        raise ManifestError("invalid Helm release identity")
    return metadata_missing


def resolve_helm_identity(
    status: object,
    history: object,
    expected_name: str,
    expected_version: str,
) -> tuple[str, str, int]:
    """Resolve an exact chart identity, using history only when status omits it."""
    metadata_missing = helm_status_needs_history(status)
    assert isinstance(status, dict)
    revision = status["version"]
    if not metadata_missing:
        metadata = status["chart"]["metadata"]
        if not isinstance(metadata, dict):
            raise ManifestError("invalid Helm release identity")
        name, version = metadata.get("name"), metadata.get("version")
        if name != expected_name or version != expected_version:
            raise ManifestError("invalid Helm release identity")
        return name, version, revision

    if not isinstance(history, list):
        raise ManifestError("invalid Helm release identity")
    matches = []
    for record in history:
        if not isinstance(record, dict):
            raise ManifestError("invalid Helm release identity")
        record_revision = record.get("revision")
        coordinate = record.get("chart")
        if (
            type(record_revision) is not int
            or record_revision < 1
            or not isinstance(coordinate, str)
            or not coordinate
        ):
            raise ManifestError("invalid Helm release identity")
        if record_revision == revision:
            matches.append(record)
    if (
        len(matches) != 1
        or max(record["revision"] for record in history) != revision
        or matches[0]["chart"] != f"{expected_name}-{expected_version}"
    ):
        raise ManifestError("invalid Helm release identity")
    return expected_name, expected_version, revision


def _object(path: Path) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot read JSON from {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ManifestError("manifest must be a JSON object")
    return value


def _exact_fields(value: dict[str, Any], expected: tuple[str, ...]) -> None:
    missing = sorted(set(expected) - value.keys())
    unknown = sorted(value.keys() - set(expected))
    if missing or unknown:
        parts = []
        if missing:
            parts.append("missing fields: " + ", ".join(missing))
        if unknown:
            parts.append("unknown fields: " + ", ".join(unknown))
        raise ManifestError("; ".join(parts))


def _upstream_fields(value: dict[str, Any]) -> tuple[str, ...]:
    version = value.get("schemaVersion")
    if type(version) is not int or version not in {1, 2}:
        raise ManifestError("schemaVersion must be integer 1 or 2")
    return UPSTREAM_FIELDS_V1 if version == 1 else UPSTREAM_FIELDS_V2


def candidate_fields(value: dict[str, Any]) -> tuple[str, ...]:
    if value.get("schemaVersion") == STAGING_IMMUTABLE_SCHEMA:
        if value.get("kind") != STAGING_IMMUTABLE_KIND:
            raise ManifestError("immutable schemaVersion requires the staging rollout kind")
        return STAGING_IMMUTABLE_FIELDS + CANDIDATE_SUFFIX
    return _upstream_fields(value) + CANDIDATE_SUFFIX


def _final_fields(value: dict[str, Any]) -> tuple[str, ...]:
    fields = candidate_fields(value) + FINAL_SUFFIX
    return (
        fields + ("rolloutBinding",)
        if value.get("schemaVersion") == STAGING_IMMUTABLE_SCHEMA
        else fields
    )


def chart_source_revision(value: dict[str, Any]) -> str:
    """Return explicit v2 chart provenance or the schema-v1 same-source invariant."""
    return value["chartSourceRevision"] if value["schemaVersion"] == 2 else value["sourceRevision"]


def required_final_checks(value: dict[str, Any]) -> set[str]:
    """Return the evidence checks required by this record's schema."""
    checks = set(FINAL_FIXED_CHECKS)
    if value["schemaVersion"] in {2, STAGING_IMMUTABLE_SCHEMA}:
        checks.update(SCHEMA_V2_FINAL_CHECKS)
    return checks


def _validate_upstream(value: dict[str, Any]) -> None:
    immutable = value.get("schemaVersion") == STAGING_IMMUTABLE_SCHEMA
    if immutable:
        if (
            type(value["schemaVersion"]) is not int
            or value["kind"] != STAGING_IMMUTABLE_KIND
            or value["environment"] != "staging"
        ):
            raise ManifestError("immutable rollout records are staging-only")
    else:
        _upstream_fields(value)
    if value["app"] != "dspace":
        raise ManifestError("app must be 'dspace'")
    if not isinstance(value["applicationVersion"], str) or not SEMVER_RE.fullmatch(
        value["applicationVersion"]
    ):
        raise ManifestError("applicationVersion must be strict SemVer")
    sha = value["sourceRevision"]
    if not isinstance(sha, str) or not SHA_RE.fullmatch(sha):
        raise ManifestError("sourceRevision must be a full 40-character lowercase Git SHA")
    chart_sha = chart_source_revision(value)
    if not isinstance(chart_sha, str) or not SHA_RE.fullmatch(chart_sha):
        raise ManifestError("chartSourceRevision must be a full 40-character lowercase Git SHA")
    tag = value["imageTag"]
    match = IMAGE_TAG_RE.fullmatch(tag) if isinstance(tag, str) else None
    if not match:
        raise ManifestError(
            "imageTag must be main/vN-<7 lowercase hex> or hotfix-<40 lowercase hex>"
        )
    suffix = match.group(2) or match.group(1)
    expected_suffix = sha if match.group(2) else sha[:7]
    if suffix != expected_suffix:
        raise ManifestError("imageTag suffix does not match sourceRevision")
    for field in ("imageDigest", "chartDigest"):
        if not isinstance(value[field], str) or not DIGEST_RE.fullmatch(value[field]):
            raise ManifestError(f"{field} must be a lowercase sha256 digest")
    if not isinstance(value["chartVersion"], str) or not SEMVER_RE.fullmatch(value["chartVersion"]):
        raise ManifestError("chartVersion must be strict SemVer")
    if immutable:
        # The existing coordinate validator checks the exact AMD64 and ARM64 descriptors.
        _validate_staging_coordinates(_staging_coordinates(value))
        module = _coordinates_module()
        if value["imageDigest"] in {item["digest"] for item in value["imagePlatforms"].values()}:
            raise ManifestError("immutable staging index and platform digests must be different")
        native = value["nativeVerification"]
        if not (
            module.fields(native, "node", "workflowSha", "runId", "runAttempt", "summaryDigest")
            and module.matches(native["node"], module.VERSION_PATTERN)
            and module.matches(native["workflowSha"], module.SHA)
            and module.matches(native["runId"], module.RUN_ID)
            and module.matches(native["runAttempt"], module.RUN_ID)
            and module.matches(native["summaryDigest"], module.DIGEST)
        ):
            raise ManifestError("immutable staging requires the native verifier summary identity")
    else:
        semantic = value["semanticTag"]
        if not isinstance(semantic, str) or semantic != f"v{value['applicationVersion']}":
            raise ManifestError("semanticTag must equal v<applicationVersion>")


def _coordinates_module():
    try:
        from scripts import dspace_staging_coordinates
    except ModuleNotFoundError:
        import dspace_staging_coordinates
    return dspace_staging_coordinates


def _staging_coordinates(value: dict[str, Any]) -> dict[str, Any]:
    # For digest verification only, not a preflight receipt or approval.
    return {
        "applicationVersion": value["applicationVersion"],
        "sourceRevision": value["sourceRevision"],
        "image": {
            "repository": IMAGE_REF,
            "digest": value["imageDigest"],
            "platforms": value["imagePlatforms"],
        },
        "chart": {
            "repository": "oci://" + CHART_REF,
            "version": value["chartVersion"],
            "digest": value["chartDigest"],
            "contentDigest": value["chartContentDigest"],
        },
    }


def _validate_staging_coordinates(coordinates: dict[str, Any]) -> None:
    module = _coordinates_module()
    try:
        module.validate_artifacts(coordinates)
    except module.PreflightError as exc:
        raise ManifestError(str(exc)) from exc


def staging_native_expectations(value):
    return {
        "node": value["nativeVerification"]["node"],
        "runtimeVersion": f"v{value['applicationVersion']}+{value['sourceRevision'][:7]}",
    }


def verify_immutable_staging_registry(value, read):
    """Read the independent version tags and authenticate the exact digest-qualified bytes."""
    module = _coordinates_module()
    coordinates = _staging_coordinates(value)
    try:
        for reference, digest in (
            (f"{IMAGE_REF}:{value['imageTag']}", value["imageDigest"]),
            (f"{CHART_REF}:{value['chartVersion']}", value["chartDigest"]),
        ):
            descriptor = module.parse(
                read(["oras", "manifest", "fetch", "--descriptor", reference], module.MAX_METADATA),
                module.MAX_METADATA,
            )
            module.require(descriptor.get("digest") == digest, "immutable OCI tag does not match")
        module.verify_platforms(read, coordinates, staging_native_expectations(value))
        module.verify_chart(read, coordinates)
    except module.PreflightError as exc:
        raise ManifestError(str(exc)) from exc


def immutable_staging_candidate(
    coordinates, native_raw, approved_by, approved_at, provider="token-place", image_tag=""
):
    """Translate existing immutable coordinates into an ephemeral rollout input."""
    module = _coordinates_module()
    try:
        module.validate_coordinates(coordinates, immutable_staging=True)
        native = module.validate_native_summary(coordinates, native_raw)
    except module.PreflightError as exc:
        raise ManifestError(str(exc)) from exc
    source = coordinates["sourceRevision"]
    image, chart = coordinates["image"], coordinates["chart"]
    return validate(
        {
            "schemaVersion": STAGING_IMMUTABLE_SCHEMA,
            "kind": STAGING_IMMUTABLE_KIND,
            "app": "dspace",
            "applicationVersion": coordinates["applicationVersion"],
            "sourceRevision": source,
            "imageTag": image_tag or "main-" + source[:7],
            "imageDigest": image["digest"],
            "imagePlatforms": image["platforms"],
            "chartVersion": chart["version"],
            "chartDigest": chart["digest"],
            "chartContentDigest": chart["contentDigest"],
            "nativeVerification": {
                **{name: native[name] for name in ("node", "workflowSha", "runId", "runAttempt")},
                "summaryDigest": module.content_digest(native_raw),
            },
            "recordType": "candidate",
            "environment": "staging",
            "expectedDefaultChatProvider": provider,
            "approvedAt": approved_at,
            "approvedBy": approved_by,
        },
        False,
    )


def validate_runtime_verification(
    proof: object,
    manifest: dict[str, Any],
    environment: str,
    release: str = "dspace",
    namespace: str = "dspace",
) -> dict[str, Any]:
    """Validate and return a standalone verifier proof without trusting its output."""
    if not isinstance(proof, dict) or set(proof) != set(RUNTIME_VERIFICATION_FIELDS):
        raise ManifestError("runtimeVerification has an incompatible verifier schema")
    if type(proof["schemaVersion"]) is not int or proof["schemaVersion"] != 1:
        raise ManifestError("runtimeVerification schemaVersion must be integer 1")
    expected = {
        "environment": environment,
        "release": release,
        "namespace": namespace,
        "applicationVersion": manifest["applicationVersion"],
        "runtimeSourceRevision": manifest["sourceRevision"],
        "frontendSourceRevision": manifest["sourceRevision"],
        "defaultProvider": manifest["expectedDefaultChatProvider"],
    }
    if manifest.get("environment") != environment or any(
        proof[field] != expected_value for field, expected_value in expected.items()
    ):
        raise ManifestError("runtimeVerification does not match approved release")
    journeys = proof["journeys"]
    if not isinstance(journeys, list) or not journeys:
        raise ManifestError("runtimeVerification lacks successful bounded journeys")
    journey_names: set[str] = set()
    for item in journeys:
        if (
            not isinstance(item, dict)
            or set(item) != {"name", "passed"}
            or not isinstance(item["name"], str)
            or not PUBLIC_PATH_RE.fullmatch(item["name"])
            or item["name"] in journey_names
            or item["passed"] is not True
        ):
            raise ManifestError("runtimeVerification lacks successful bounded journeys")
        journey_names.add(item["name"])
    if "/chat" not in journey_names:
        raise ManifestError("runtimeVerification lacks successful bounded journeys")
    return proof


def validate(value: dict[str, Any], finalized: bool | None = None) -> dict[str, Any]:
    record_type = value.get("recordType")
    if finalized is None:
        finalized = record_type == "final"
    expected = _final_fields(value) if finalized else candidate_fields(value)
    if finalized and "runtimeVerification" in value:
        expected += OPTIONAL_FINAL_FIELDS
    _exact_fields(value, expected)
    _validate_upstream(value)
    if record_type != ("final" if finalized else "candidate"):
        raise ManifestError("recordType does not match the requested record kind")
    if value["environment"] not in {"staging", "prod"}:
        raise ManifestError("environment must be staging or prod")
    if value["expectedDefaultChatProvider"] not in PROVIDERS:
        raise ManifestError("expectedDefaultChatProvider must be token-place or openai")
    if not isinstance(value["approvedBy"], str) or not value["approvedBy"].strip():
        raise ManifestError("approvedBy must be non-empty")
    approved = value["approvedAt"]
    if not isinstance(approved, str) or not re.fullmatch(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", approved
    ):
        raise ManifestError("approvedAt must be canonical UTC YYYY-MM-DDTHH:MM:SSZ")
    try:
        dt.datetime.strptime(approved, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ManifestError("approvedAt is not a valid UTC timestamp") from exc
    if finalized:
        if value["schemaVersion"] == STAGING_IMMUTABLE_SCHEMA:
            validate_staging_helm_binding(value)
            if "runtimeVerification" not in value:
                raise ManifestError("immutable staging rollout requires runtime proof")
        if (
            not isinstance(value["helmRevision"], int)
            or isinstance(value["helmRevision"], bool)
            or value["helmRevision"] < 1
        ):
            raise ManifestError("helmRevision must be a positive integer")
        pods = value["pods"]
        if not isinstance(pods, list) or not pods:
            raise ManifestError("pods must be a non-empty list")
        names: set[str] = set()
        for pod in pods:
            if not isinstance(pod, dict):
                raise ManifestError("each pod must be an object")
            _exact_fields(pod, ("name", "startTime", "imageID"))
            if not all(isinstance(pod[k], str) and pod[k] for k in pod):
                raise ManifestError("pod evidence values must be non-empty strings")
            if pod["name"] in names:
                raise ManifestError("pod names must be unique")
            names.add(pod["name"])
            if _image_id_digest(pod["imageID"]) not in runtime_image_digests(value):
                raise ManifestError(
                    f"pod {pod['name']} imageID does not match approved imageDigest"
                )
        if value["runtimeSourceRevision"] != value["sourceRevision"]:
            raise ManifestError("runtimeSourceRevision must match sourceRevision")
        if value["runtimeSourceRevisionMethod"] != RUNTIME_METHOD:
            raise ManifestError(f"runtimeSourceRevisionMethod must be {RUNTIME_METHOD}")
        if "runtimeVerification" in value:
            validate_runtime_verification(value["runtimeVerification"], value, value["environment"])
        results = value["verificationResults"]
        if not isinstance(results, list) or not results:
            raise ManifestError("verificationResults must be a non-empty list")
        checks: set[str] = set()
        platform_indices: list[int] = []
        for result in results:
            if not isinstance(result, dict):
                raise ManifestError("verification results must be objects")
            _exact_fields(result, ("check", "passed", "details"))
            if (
                not isinstance(result["check"], str)
                or not isinstance(result["passed"], bool)
                or not isinstance(result["details"], str)
                or not result["check"]
                or not result["details"]
            ):
                raise ManifestError("verification result fields have invalid types")
            if not result["passed"]:
                raise ManifestError(f"verification failed: {result['check']}")
            check = result["check"]
            if check in checks:
                raise ManifestError(f"duplicate verification result: {check}")
            checks.add(check)
            platform_match = PLATFORM_CHECK_RE.fullmatch(check)
            if platform_match:
                platform_indices.append(int(platform_match.group(1)))
            elif check not in required_final_checks(value) | RUNTIME_VERIFICATION_CHECKS:
                raise ManifestError(f"unknown verification result: {check}")
        missing = sorted(required_final_checks(value) - checks)
        if missing:
            raise ManifestError("missing verification results: " + ", ".join(missing))
        if "runtimeVerification" in value:
            missing_runtime = sorted(RUNTIME_VERIFICATION_CHECKS - checks)
            if missing_runtime:
                raise ManifestError(
                    "missing runtime verification results: " + ", ".join(missing_runtime)
                )
        elif checks & RUNTIME_VERIFICATION_CHECKS:
            raise ManifestError("runtime verification results require runtimeVerification proof")
        if sorted(platform_indices) != list(range(len(platform_indices))):
            raise ManifestError("image platform verification indices must be contiguous from zero")
        if value["schemaVersion"] == STAGING_IMMUTABLE_SCHEMA:
            if len(platform_indices) != 2:
                raise ManifestError("immutable staging requires both image platform checks")
        elif not platform_indices:
            raise ManifestError("at least one image platform verification result is required")
    return value


def _canonical(value: dict[str, Any]) -> str:
    return json.dumps(value, indent=2, ensure_ascii=True) + "\n"


def _write_new(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(_canonical(value))
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, path)
        except FileExistsError as exc:
            raise ManifestError(f"refusing to overwrite existing record: {path}") from exc
        _sync_directory(path.parent)
    finally:
        Path(temporary).unlink(missing_ok=True)


def _sync_directory(path: Path) -> None:
    try:
        directory_fd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    except OSError:
        pass


def reservation_path(output: Path) -> Path:
    """Return the non-secret sidecar used to reserve an evidence destination."""
    normalized = output.expanduser().resolve(strict=False)
    return normalized.with_name(normalized.name + RESERVATION_SUFFIX)


def helm_invocation_description(candidate: dict[str, Any], reservation: str) -> str:
    """Bind the Helm invocation to its reservation and, for immutable staging, the pair."""
    validate(candidate, False)
    if candidate["schemaVersion"] != STAGING_IMMUTABLE_SCHEMA:
        return f"sugarkube-release-manifest:{reservation}"
    if not re.fullmatch(r"[a-f0-9]{64}", reservation):
        raise ManifestError("invalid immutable staging reservation")
    raw = json.dumps(candidate, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return f"sugarkube-immutable-staging:{reservation}:sha256:{digest}"


def validate_staging_helm_binding(rollout: dict[str, Any]) -> dict[str, Any]:
    """Recompute the immutable candidate fingerprint from the observed rollout."""
    binding = rollout["rolloutBinding"]
    match = STAGING_HELM_DESCRIPTION.fullmatch(binding) if isinstance(binding, str) else None
    if not match:
        raise ManifestError("immutable staging rollout lacks a valid Helm binding")
    candidate = {name: rollout[name] for name in candidate_fields(rollout)}
    candidate["recordType"] = "candidate"
    if helm_invocation_description(candidate, match.group(1)) != binding:
        raise ManifestError("immutable staging Helm binding does not match the candidate")
    return candidate


def _candidate_fingerprint(value: dict[str, Any]) -> str:
    validate(value, False)
    return hashlib.sha256(_canonical(value).encode()).hexdigest()


def reserve(
    output: Path, value: dict[str, Any], environment: str, release: str, namespace: str
) -> str:
    """Atomically reserve output for one invocation and return its opaque ID."""
    validate(value, False)
    if value["environment"] != environment:
        raise ManifestError("reservation environment does not match candidate")
    normalized = output.expanduser().resolve(strict=False)
    sidecar = reservation_path(normalized)
    normalized.parent.mkdir(parents=True, exist_ok=True)
    if normalized.exists():
        raise ManifestError(f"refusing to overwrite existing record: {normalized}")
    identifier = secrets.token_hex(32)
    metadata = {
        "schemaVersion": 1,
        "output": str(normalized),
        "candidateFingerprint": _candidate_fingerprint(value),
        "environment": environment,
        "release": release,
        "namespace": namespace,
        "reservationId": identifier,
    }
    try:
        fd = os.open(sidecar, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError as exc:
        raise ManifestError(f"evidence destination is already reserved: {sidecar}") from exc
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(_canonical(metadata))
            stream.flush()
            os.fsync(stream.fileno())
        _sync_directory(normalized.parent)
    except BaseException:
        sidecar.unlink(missing_ok=True)
        raise
    return identifier


def verify_reservation(
    output: Path,
    value: dict[str, Any],
    environment: str,
    release: str,
    namespace: str,
    identifier: str,
) -> Path:
    normalized = output.expanduser().resolve(strict=False)
    sidecar = reservation_path(normalized)
    metadata = _object(sidecar)
    expected = {
        "schemaVersion": 1,
        "output": str(normalized),
        "candidateFingerprint": _candidate_fingerprint(value),
        "environment": environment,
        "release": release,
        "namespace": namespace,
        "reservationId": identifier,
    }
    if not secrets.compare_digest(
        json.dumps(metadata, sort_keys=True), json.dumps(expected, sort_keys=True)
    ):
        raise ManifestError("reservation ownership or deployment coordinates do not match")
    if normalized.exists():
        raise ManifestError(f"refusing to overwrite existing record: {normalized}")
    return sidecar


def candidate(
    upstream: dict[str, Any],
    environment: str,
    provider: str,
    approved_at: str,
    approved_by: str,
) -> dict[str, Any]:
    _exact_fields(upstream, _upstream_fields(upstream))
    _validate_upstream(upstream)
    fields = _upstream_fields(upstream)
    result = {field: upstream[field] for field in fields}
    result.update(
        recordType="candidate",
        environment=environment,
        expectedDefaultChatProvider=provider,
        approvedAt=approved_at,
        approvedBy=approved_by,
    )
    return validate(result, False)


def evidence_path(value: dict[str, Any]) -> Path:
    """Return the stable, approval-unique default evidence destination."""
    validate(value, False)
    approved = value["approvedAt"].replace("-", "").replace(":", "")
    return (
        Path("deployment-evidence")
        / "dspace"
        / value["environment"]
        / (f"{value['imageTag']}-{approved}.json")
    )


def _run(command: list[str]) -> str:
    completed = subprocess.run(command, check=False, capture_output=True, text=True)
    if completed.returncode:
        raise ManifestError(
            f"command failed ({command[0]}): {completed.stderr.strip() or completed.stdout.strip()}"
        )
    return completed.stdout


def _json_run(runner, command: list[str]) -> dict[str, Any]:
    try:
        value = json.loads(runner(command))
    except json.JSONDecodeError as exc:
        raise ManifestError(f"invalid JSON returned by {command[0]}") from exc
    if not isinstance(value, dict):
        raise ManifestError(f"{command[0]} returned a non-object JSON value")
    return value


def _revision(config: dict[str, Any]) -> str | None:
    labels = config.get("config", {}).get("Labels", {})
    annotations = config.get("annotations", {})
    return labels.get(REVISION_ANNOTATION) or annotations.get(REVISION_ANNOTATION)


def _descriptor(oras: str, tagged_ref: str, runner) -> str:
    value = _json_run(runner, [oras, "manifest", "fetch", "--descriptor", tagged_ref])
    digest = value.get("digest")
    if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
        raise ManifestError(f"OCI descriptor for {tagged_ref} lacks a canonical digest")
    return digest


def _image_descriptors(manifests: list[Any]) -> tuple[set[str], dict[str, str]]:
    """Recognize only bound BuildKit attestations as non-runnable index members."""
    runnable: set[str] = set()
    attestations: dict[str, str] = {}
    seen: set[str] = set()
    for descriptor in manifests:
        digest = descriptor.get("digest") if isinstance(descriptor, dict) else None
        if not isinstance(digest, str) or not DIGEST_RE.fullmatch(digest):
            raise ManifestError("image index contains a non-canonical platform digest")
        if digest in seen:
            raise ManifestError("image index contains a duplicate manifest digest")
        seen.add(digest)
        platform = descriptor.get("platform")
        annotations = descriptor.get("annotations", {})
        if not isinstance(annotations, dict):
            raise ManifestError("image index contains invalid descriptor annotations")
        reference_type = "vnd.docker.reference.type"
        reference_digest = "vnd.docker.reference.digest"
        if reference_type in annotations or reference_digest in annotations:
            target = annotations.get(reference_digest)
            if (
                descriptor.get("mediaType") != "application/vnd.oci.image.manifest.v1+json"
                or platform != {"os": "unknown", "architecture": "unknown"}
                or annotations.get(reference_type) != "attestation-manifest"
                or not isinstance(target, str)
                or not DIGEST_RE.fullmatch(target)
            ):
                raise ManifestError(
                    "image index contains an invalid BuildKit attestation descriptor"
                )
            attestations[digest] = target
        else:
            if not isinstance(platform, dict) or any(
                not isinstance(platform.get(field), str)
                or not re.fullmatch(r"[a-z0-9][a-z0-9._-]*", platform[field])
                or platform[field] == "unknown"
                for field in ("os", "architecture")
            ):
                raise ManifestError("image index contains an unrecognized non-runnable platform")
            runnable.add(digest)
    if not runnable:
        raise ManifestError("image index must contain at least one runnable platform")
    if any(target not in runnable for target in attestations.values()):
        raise ManifestError("BuildKit attestation must reference a runnable manifest in this index")
    return runnable, attestations


def _validate_buildkit_attestation(
    image_manifest: dict[str, Any], config: dict[str, Any], target_digest: str
) -> None:
    """Exclude metadata only after confirming the observed non-runnable BuildKit shape."""
    if "artifactType" in image_manifest and (
        image_manifest["artifactType"] != "application/vnd.docker.attestation.manifest.v1+json"
    ):
        raise ManifestError("invalid BuildKit attestation artifact type")
    if "subject" in image_manifest:
        subject = image_manifest["subject"]
        if (
            not isinstance(subject, dict)
            or subject.get("mediaType") != "application/vnd.oci.image.manifest.v1+json"
            or subject.get("digest") != target_digest
        ):
            raise ManifestError("BuildKit attestation subject does not match its index reference")
    layers = image_manifest.get("layers")
    if (
        image_manifest.get("mediaType") != "application/vnd.oci.image.manifest.v1+json"
        or image_manifest["config"].get("mediaType")
        not in {"application/vnd.oci.empty.v1+json", "application/vnd.oci.image.config.v1+json"}
        or config != {}
        or not isinstance(layers, list)
        or not layers
    ):
        raise ManifestError("invalid non-runnable BuildKit attestation manifest or config")
    for layer in layers:
        if (
            not isinstance(layer, dict)
            or layer.get("mediaType") != "application/vnd.in-toto+json"
            or not isinstance(layer.get("digest"), str)
            or not DIGEST_RE.fullmatch(layer["digest"])
        ):
            raise ManifestError("invalid BuildKit attestation layer descriptor")


def _image_evidence(oras: str, repository: str, tag: str, runner) -> tuple[str, list[str]]:
    digest = _descriptor(oras, f"{repository}:{tag}", runner)
    index = _json_run(runner, [oras, "manifest", "fetch", f"{repository}@{digest}"])
    manifests = index.get("manifests")
    if not isinstance(manifests, list) or not manifests:
        raise ManifestError("image artifact must be an OCI image index with platform manifests")
    _, attestations = _image_descriptors(manifests)
    revisions = []
    for platform in manifests:
        platform_digest = platform["digest"]
        image_manifest = _json_run(
            runner, [oras, "manifest", "fetch", f"{repository}@{platform_digest}"]
        )
        config_descriptor = image_manifest.get("config")
        config_digest = (
            config_descriptor.get("digest") if isinstance(config_descriptor, dict) else None
        )
        if not isinstance(config_digest, str) or not DIGEST_RE.fullmatch(config_digest):
            raise ManifestError("image manifest lacks a canonical config digest")
        config = _json_run(
            runner, [oras, "blob", "fetch", "--output", "-", f"{repository}@{config_digest}"]
        )
        if platform_digest in attestations:
            _validate_buildkit_attestation(image_manifest, config, attestations[platform_digest])
            continue
        try:
            revision = _revision(config)
        except (AttributeError, TypeError):
            revision = None
        if not isinstance(revision, str):
            raise ManifestError("image config lacks OCI revision label")
        if any(
            config.get(field) != platform["platform"][field] for field in ("os", "architecture")
        ):
            raise ManifestError("image config platform does not match its index descriptor")
        revisions.append(revision)
    return digest, revisions


def _chart_evidence(oras: str, repository: str, version: str, runner) -> tuple[str, str]:
    digest = _descriptor(oras, f"{repository}:{version}", runner)
    artifact = _json_run(runner, [oras, "manifest", "fetch", f"{repository}@{digest}"])
    config_digest = artifact.get("config", {}).get("digest")
    if not isinstance(config_digest, str) or not DIGEST_RE.fullmatch(config_digest):
        raise ManifestError("chart artifact lacks a canonical config digest")
    config = _json_run(
        runner, [oras, "blob", "fetch", "--output", "-", f"{repository}@{config_digest}"]
    )
    revision = _revision(config)
    if not isinstance(revision, str):
        raise ManifestError("chart config lacks OCI revision metadata")
    return digest, revision


def preflight(
    value: dict[str, Any],
    image_ref: str,
    chart_ref: str,
    oras: str,
    environment: str | None = None,
    image_tag: str | None = None,
    chart_version: str | None = None,
    runner=_run,
) -> list[dict[str, Any]]:
    validate(value, False)
    selected = (
        ("environment", environment),
        ("imageTag", image_tag),
        ("chartVersion", chart_version),
    )
    for field, expected in selected:
        if expected is not None and value[field] != expected:
            raise ManifestError(f"selected {field} does not match approved manifest")
    image_ref = image_ref.removeprefix("oci://")
    chart_ref = chart_ref.removeprefix("oci://")
    if image_ref != IMAGE_REF:
        raise ManifestError(f"image reference must be {IMAGE_REF}")
    if chart_ref != CHART_REF:
        raise ManifestError(f"chart reference must be oci://{CHART_REF}")
    if value["schemaVersion"] == STAGING_IMMUTABLE_SCHEMA:
        module = _coordinates_module()

        def read(command, limit):
            return module.command([oras, *command[1:]], limit)

        verify_immutable_staging_registry(value, read)
        image_digest = value["imageDigest"]
        image_revisions = [value["sourceRevision"]] * 2
        chart_digest = value["chartDigest"]
        chart_revision = value["sourceRevision"]
    else:
        image_digest, image_revisions = _image_evidence(oras, image_ref, value["imageTag"], runner)
        chart_digest, chart_revision = _chart_evidence(
            oras, chart_ref, value["chartVersion"], runner
        )
    checks = (
        ("imageDigest", image_digest, value["imageDigest"]),
        ("chartDigest", chart_digest, value["chartDigest"]),
        ("chartSourceRevision", chart_revision, chart_source_revision(value)),
    )
    results = [
        {
            "check": name,
            "passed": actual == expected,
            "details": f"expected {expected}; resolved {actual}",
        }
        for name, actual, expected in checks
    ]
    results.extend(
        {
            "check": f"imagePlatformSourceRevision[{index}]",
            "passed": revision == value["sourceRevision"],
            "details": f"expected {value['sourceRevision']}; resolved {revision}",
        }
        for index, revision in enumerate(image_revisions)
    )
    failed = [item["check"] for item in results if not item["passed"]]
    if failed:
        raise ManifestError("OCI preflight mismatch: " + ", ".join(failed))
    return results


def chart_coordinate(value: dict[str, Any]) -> str:
    """Return the immutable Helm coordinate approved by a validated candidate."""
    validate(value, False)
    return f"oci://{CHART_REF}@{value['chartDigest']}"


def runtime_image_digests(value: dict[str, Any]) -> set[str]:
    allowed = {value["imageDigest"]}
    if value["schemaVersion"] == STAGING_IMMUTABLE_SCHEMA:
        allowed.update(item["digest"] for item in value["imagePlatforms"].values())
    return allowed


def _image_id_digest(image_id: str) -> str:
    match = re.search(r"sha256:[0-9a-f]{64}$", image_id)
    if not match:
        raise ManifestError(f"non-canonical pod imageID: {image_id}")
    return match.group(0)


def _settle_release_pods(
    command: list[str],
    *,
    runner: Any = None,
    monotonic: Any = None,
    sleeper: Any = None,
) -> dict[str, Any]:
    """Wait boundedly for release pods undergoing graceful deletion to disappear."""
    runner = _run if runner is None else runner
    monotonic = time.monotonic if monotonic is None else monotonic
    sleeper = time.sleep if sleeper is None else sleeper
    deadline = monotonic() + POD_SETTLE_TIMEOUT_SECONDS
    while True:
        pods = json.loads(runner(command))
        terminating = [
            item
            for item in pods.get("items", [])
            if isinstance(item, dict)
            and item.get("metadata", {}).get("deletionTimestamp") is not None
        ]
        if not terminating:
            return pods
        if monotonic() >= deadline:
            raise ManifestError("timed out waiting for terminating release pods")
        sleeper(POD_SETTLE_INTERVAL_SECONDS)


def finalize(
    value: dict[str, Any],
    helm_json: dict[str, Any],
    pods_json: dict[str, Any],
    workloads_json: dict[str, Any],
    preflight_results: list[dict[str, Any]],
    *,
    environment: str,
    image_tag: str,
    chart_version: str,
    release: str,
    namespace: str,
    cluster_environment: str,
    invocation_description: str,
    expected_image_coordinate: str | None = None,
    runtime_verification: dict[str, Any] | None = None,
    helm_stored_values_result: dict[str, Any] | None = None,
    helm_history: object = None,
) -> dict[str, Any]:
    validate(value, False)
    pinned_image = f"{IMAGE_REF}:{value['imageTag']}@{value['imageDigest']}"
    if expected_image_coordinate is not None and expected_image_coordinate != pinned_image:
        raise ManifestError("expected image coordinate must preserve the approved digest")
    selected = {
        "environment": environment,
        "imageTag": image_tag,
        "chartVersion": chart_version,
    }
    for field, actual in selected.items():
        if value[field] != actual:
            raise ManifestError(f"selected {field} does not match approved manifest")
    if cluster_environment != environment:
        raise ManifestError("connected cluster environment does not match selected environment")

    if helm_json.get("name") != release or helm_json.get("namespace") != namespace:
        raise ManifestError("Helm status does not match selected release and namespace")
    helm_info = helm_json.get("info", {})
    if helm_info.get("status") != "deployed":
        raise ManifestError("Helm release status must be deployed")
    if helm_info.get("description") != invocation_description:
        raise ManifestError("Helm release description does not match this invocation")
    try:
        _, _, revision = resolve_helm_identity(helm_json, helm_history, "dspace", chart_version)
    except ManifestError as exc:
        raise ManifestError(
            "installed Helm chart identity or version does not match approval"
        ) from exc

    selector_labels = {
        "app.kubernetes.io/name": "dspace",
        "app.kubernetes.io/instance": release,
    }
    workloads: dict[tuple[str, str], dict[str, Any]] = {}
    for item in workloads_json.get("items", []):
        metadata = item.get("metadata", {}) if isinstance(item, dict) else {}
        kind = item.get("kind") if isinstance(item, dict) else None
        name = metadata.get("name")
        if kind not in {"ReplicaSet", "Deployment"} or not isinstance(name, str):
            raise ManifestError("release workload discovery returned an unexpected object")
        if any(
            metadata.get("labels", {}).get(key) != expected
            for key, expected in selector_labels.items()
        ):
            raise ManifestError("release workload labels do not match selected release")
        if kind == "Deployment":
            annotations = metadata.get("annotations", {})
            if (
                metadata.get("labels", {}).get("app.kubernetes.io/managed-by") != "Helm"
                or annotations.get("meta.helm.sh/release-name") != release
                or annotations.get("meta.helm.sh/release-namespace") != namespace
            ):
                raise ManifestError("Deployment is not owned by the selected Helm release")
        workloads[(kind, name)] = item

    def controller(item: dict[str, Any], expected_kind: str) -> dict[str, Any]:
        references = item.get("metadata", {}).get("ownerReferences", [])
        owners = [
            ref for ref in references if isinstance(ref, dict) and ref.get("controller") is True
        ]
        if len(owners) != 1 or owners[0].get("kind") != expected_kind:
            raise ManifestError(f"broken {expected_kind} controller owner-reference chain")
        owner = workloads.get((expected_kind, owners[0].get("name")))
        if owner is None or owner.get("metadata", {}).get("uid") != owners[0].get("uid"):
            raise ManifestError(f"broken {expected_kind} controller owner-reference chain")
        return owner

    pods = []
    for item in pods_json.get("items", []):
        metadata = item.get("metadata", {}) if isinstance(item, dict) else {}
        if any(
            metadata.get("labels", {}).get(key) != expected
            for key, expected in selector_labels.items()
        ):
            raise ManifestError("pod labels do not match selected release")
        if metadata.get("deletionTimestamp") is not None:
            raise ManifestError("terminating pods cannot provide serving evidence")
        replica_set = controller(item, "ReplicaSet")
        controller(replica_set, "Deployment")
        status = item.get("status", {})
        if status.get("phase") != "Running":
            raise ManifestError("all release pods must be Running")
        conditions = status.get("conditions", [])
        if not any(c.get("type") == "Ready" and c.get("status") == "True" for c in conditions):
            raise ManifestError("all release pods must be Ready")
        containers = item.get("spec", {}).get("containers", [])
        application = [container for container in containers if container.get("name") == "dspace"]
        if len(application) != 1:
            raise ManifestError("pod must contain exactly one dspace application container")
        expected_image = pinned_image
        if application[0].get("image") != expected_image:
            raise ManifestError(
                "pod application image does not match approved repository and imageTag"
            )
        statuses = [
            container
            for container in status.get("containerStatuses", [])
            if container.get("name") == "dspace"
        ]
        if len(statuses) != 1 or statuses[0].get("state", {}).get("running") is None:
            raise ManifestError("dspace application container must be running")
        pods.append(
            {
                "name": metadata.get("name"),
                "startTime": status.get("startTime"),
                "imageID": statuses[0].get("imageID"),
            }
        )
    pods.sort(key=lambda item: str(item["name"]))
    checks = {
        item.get("check")
        for item in preflight_results
        if isinstance(item, dict) and item.get("passed") is True
    }
    required = {"imageDigest", "chartDigest", "chartSourceRevision"}
    if not required <= checks or not any(
        str(check).startswith("imagePlatformSourceRevision[") for check in checks
    ):
        raise ManifestError("finalization requires complete fresh OCI preflight results")
    results = [
        *preflight_results,
        {
            "check": "selectedCoordinates",
            "passed": True,
            "details": (
                f"environment={environment}; imageTag={image_tag}; chartVersion={chart_version}"
            ),
        },
        {
            "check": "clusterEnvironment",
            "passed": True,
            "details": f"connected cluster environment={cluster_environment}",
        },
        {
            "check": "helmRelease",
            "passed": True,
            "details": (
                f"release={release}; namespace={namespace}; revision={revision}; "
                "status=deployed; binding=Helm mutation description"
            ),
        },
        {
            "check": "installedChart",
            "passed": True,
            # Helm metadata proves name/version, not immutable OCI content. The
            # guarded mutation therefore installs this approved digest directly.
            "details": (
                f"chart=dspace; version={chart_version}; " f"coordinate={chart_coordinate(value)}"
            ),
        },
        {
            "check": "releaseOwnershipAndReadiness",
            "passed": True,
            "details": f"{len(pods)} pod(s) owned by release workloads and serving",
        },
        {
            "check": "podImageCoordinates",
            "passed": True,
            "details": f"all dspace containers use {IMAGE_REF}:{image_tag}",
        },
        {
            "check": "podImageDigests",
            "passed": True,
            "details": "every running pod imageID matched approved image digest",
        },
    ]
    if value["schemaVersion"] in {2, STAGING_IMMUTABLE_SCHEMA}:
        if helm_stored_values_result is None:
            raise ManifestError("schema-v2 finalization requires Helm stored-values verification")
        results.append(helm_stored_values_result)
    if runtime_verification is not None:
        runtime_checks = (
            ("runtimeIdentity", "approved runtime source and image identity verified"),
            ("frontendIdentity", "approved frontend revision marker verified"),
            ("replicaAgreement", "all ready serving replicas agreed"),
            ("publicDirectAgreement", "public and direct build identities agreed"),
            ("defaultProvider", "approved default provider verified"),
            ("remoteChatSmoke", "bounded remote /chat journey passed"),
        )
        results.extend(
            {"check": name, "passed": True, "details": details} for name, details in runtime_checks
        )
    result = dict(value)
    result.update(
        recordType="final",
        helmRevision=revision,
        pods=pods,
        runtimeSourceRevision=value["sourceRevision"],
        runtimeSourceRevisionMethod=RUNTIME_METHOD,
        verificationResults=results,
    )
    if value["schemaVersion"] == STAGING_IMMUTABLE_SCHEMA:
        result["rolloutBinding"] = invocation_description
    if runtime_verification is not None:
        result["runtimeVerification"] = runtime_verification
    return validate(result, True)


def verify_helm_stored_values(
    value: dict[str, Any], stored_values: object, environment: str
) -> dict[str, Any]:
    """Verify selected non-secret Helm values without retaining or reporting the raw values."""
    validate(value, False)
    if not isinstance(stored_values, dict):
        raise ManifestError("Helm stored values must be a JSON object")

    image = stored_values.get("image")
    if not isinstance(image, dict):
        raise ManifestError("Helm stored image values do not match approved coordinates")
    expected = {
        "repository": IMAGE_REF,
        "tag": f"{value['imageTag']}@{value['imageDigest']}",
        "pullPolicy": "Always",
    }
    if any(image.get(field) != expected_value for field, expected_value in expected.items()):
        raise ManifestError("Helm stored image values do not match approved coordinates")

    if environment == "prod":
        expected_metrics = {
            "enabled": True,
            "path": "/metrics",
            "auth": {"existingSecret": "dspace-prod-metrics-token", "secretKey": "token"},
        }
        expected_monitor = {
            "enabled": True,
            "interval": "30s",
            "scrapeTimeout": "10s",
            "additionalLabels": {"release": "kube-prometheus-stack"},
            "cluster": "sugarkube-prod",
        }
        observed_monitor = stored_values.get("serviceMonitor")
        if isinstance(observed_monitor, dict) and observed_monitor.get("relabelings") == []:
            observed_monitor = dict(observed_monitor)
            observed_monitor.pop("relabelings")
        if (
            stored_values.get("metrics") != expected_metrics
            or observed_monitor != expected_monitor
            or contains_staging_reference(stored_values)
            or contains_inline_credential(
                {
                    key: item
                    for key, item in stored_values.items()
                    if key not in {"metrics", "serviceMonitor"}
                }
            )
        ):
            raise ManifestError(
                "Helm stored production metrics values do not match the approved contract "
                "or contain staging-only settings"
            )
    return {
        "check": "helmStoredValues",
        "passed": True,
        "details": (
            "stored image coordinates, pull policy, and environment isolation matched approval"
        ),
    }


def contains_staging_reference(value: object) -> bool:
    """Detect known staging-only scalar values without reflecting them in diagnostics."""
    forbidden = {
        "dspace-staging-metrics-token",
        "sugarkube-int",
        "staging.democratized.space",
    }
    if isinstance(value, dict):
        return any(
            contains_staging_reference(key) or contains_staging_reference(item)
            for key, item in value.items()
        )
    if isinstance(value, list):
        return any(contains_staging_reference(item) for item in value)
    return isinstance(value, str) and value in forbidden


def contains_inline_credential(value: object) -> bool:
    """Detect inline credential material while allowing references and empty defaults."""
    sensitive = re.compile(
        r"(?:authorization|bearer|credential|pass"
        r"word|passwd|secret|token|api[_-]?key|access[_-]?key|private[_-]?key)",
        re.I,
    )
    reference_keys = {
        "automountserviceaccounttoken",
        "existingsecret",
        "secretkey",
        "secretkeyref",
        "secretname",
    }
    # Only these reviewed public name/value pairs may bypass the name-based check.
    # Keeping the values explicit prevents an exempt variable from carrying an
    # authenticated URL, query token, or other credential material.
    public_token_place_settings = {
        "DSPACE_TOKEN_PLACE_URL": "https://token.place",
        "DSPACE_TOKEN_PLACE_CHAT_MODEL": "llama-3.1-8b-instruct",
    }

    def is_empty(item: object) -> bool:
        return item is None or item is False or item == "" or item == {} or item == []

    if isinstance(value, dict):
        name = value.get("name")
        approved_public_value = (
            isinstance(name, str)
            and "value" in value
            and value["value"] == public_token_place_settings.get(name)
        )
        if (
            isinstance(name, str)
            and sensitive.search(name)
            and not approved_public_value
            and "value" in value
            and not is_empty(value["value"])
        ):
            return True
        for key, item in value.items():
            if isinstance(key, str) and key.lower() == "secret" and isinstance(item, dict):
                if item.get("enabled") is True:
                    return True
                if not is_empty(item.get("data")) or not is_empty(item.get("stringData")):
                    return True
                if contains_inline_credential(
                    {
                        child_key: child_value
                        for child_key, child_value in item.items()
                        if child_key not in {"enabled", "data", "stringData"}
                    }
                ):
                    return True
                continue
            if isinstance(key, str) and sensitive.search(key):
                if key.lower() in reference_keys:
                    if isinstance(item, (dict, list)) and contains_inline_credential(item):
                        return True
                    continue
                if is_empty(item):
                    continue
                return True
            if contains_inline_credential(item):
                return True
        return False
    if isinstance(value, list):
        return any(contains_inline_credential(item) for item in value)
    return False


def staging_gate(candidate_value: dict[str, Any], evidence_value: dict[str, Any]) -> int:
    """Validate finalized staging proof and return its recorded Helm revision."""
    validate(candidate_value, False)
    validate(evidence_value, True)
    if evidence_value["schemaVersion"] == STAGING_IMMUTABLE_SCHEMA:
        raise ManifestError("immutable staging rollout cannot be used as a promotion receipt")
    if candidate_value["environment"] != "prod" or evidence_value["environment"] != "staging":
        raise ManifestError("staging gate requires prod candidate and staging final evidence")
    coordinates = (
        "applicationVersion",
        "sourceRevision",
        "chartSourceRevision",
        "imageTag",
        "imageDigest",
        "chartVersion",
        "chartDigest",
        "semanticTag",
        "expectedDefaultChatProvider",
    )
    if any(
        (
            chart_source_revision(candidate_value)
            if field == "chartSourceRevision"
            else candidate_value[field]
        )
        != (
            chart_source_revision(evidence_value)
            if field == "chartSourceRevision"
            else evidence_value[field]
        )
        for field in coordinates
    ):
        raise ManifestError("manifest/evidence mismatch: staging and prod coordinates differ")
    if "runtimeVerification" not in evidence_value:
        raise ManifestError("staging evidence lacks mandatory runtime verification")
    return evidence_value["helmRevision"]


def production_authorization(candidate_value: dict[str, Any], supplied: str) -> None:
    """Require approval that is independent of, and bound more tightly than, staging proof."""
    validate(candidate_value, False)
    if candidate_value["environment"] != "prod":
        raise ManifestError("production authorization requires a prod candidate")
    expected = f"dspace:prod:{candidate_value['sourceRevision']}"
    if supplied != expected:
        raise ManifestError(f"production authorization must exactly equal {expected}")


def validate_verifier_capabilities(
    value: object, environment: str, release: str, namespace: str
) -> None:
    """Fail closed unless the repository verifier advertises its complete v1 contract."""
    expected_fields = {"schemaVersion", "environment", "release", "namespace", "capabilities"}
    if not isinstance(value, dict) or set(value) != expected_fields:
        raise ManifestError("runtime verifier capabilities are malformed")
    capabilities = value.get("capabilities")
    if type(value.get("schemaVersion")) is not int or value["schemaVersion"] != 1:
        raise ManifestError("runtime verifier capabilities require schemaVersion 1")
    if value.get("environment") != environment:
        raise ManifestError("runtime verifier capabilities environment mismatch")
    if value.get("release") != release:
        raise ManifestError("runtime verifier capabilities release mismatch")
    if value.get("namespace") != namespace:
        raise ManifestError("runtime verifier capabilities namespace mismatch")
    if not isinstance(capabilities, list) or not all(
        isinstance(capability, str) for capability in capabilities
    ):
        raise ManifestError("runtime verifier capabilities must be a list of strings")
    if capabilities != list(VERIFIER_CAPABILITIES_V1):
        raise ManifestError("runtime verifier capabilities do not match the ordered v1 contract")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("candidate")
    make.add_argument("--upstream", type=Path, required=True)
    make.add_argument("--output", type=Path, required=True)
    make.add_argument("--environment", required=True)
    make.add_argument("--provider", required=True)
    make.add_argument("--approved-at", required=True)
    make.add_argument("--approved-by", required=True)
    immutable = sub.add_parser("immutable-staging-input")
    immutable.add_argument("--coordinates", type=Path, required=True)
    immutable.add_argument("--native-summary", type=Path, required=True)
    immutable.add_argument("--approved-by", required=True)
    immutable.add_argument("--image-tag", default="")
    immutable.add_argument("--provider", choices=sorted(PROVIDERS), default="token-place")
    binding = sub.add_parser("helm-invocation-description")
    binding.add_argument("--manifest", type=Path, required=True)
    binding.add_argument("--reservation", required=True)
    check = sub.add_parser("validate")
    check.add_argument("--manifest", type=Path, required=True)
    check.add_argument("--final", action="store_const", const=True, default=None)
    flight = sub.add_parser("preflight")
    flight.add_argument("--manifest", type=Path, required=True)
    flight.add_argument("--image-ref", default=IMAGE_REF)
    flight.add_argument("--chart-ref", default=CHART_REF)
    flight.add_argument("--oras-command", default=os.environ.get("SUGARKUBE_ORAS_COMMAND", "oras"))
    flight.add_argument("--environment")
    flight.add_argument("--allow-immutable-staging", action="store_true")
    flight.add_argument("--image-tag")
    flight.add_argument("--chart-version")
    flight.add_argument("--print-chart-coordinate", action="store_true")
    flight.add_argument("--print-deployment-coordinates", action="store_true")
    finish = sub.add_parser("finalize")
    finish.add_argument("--manifest", type=Path, required=True)
    finish.add_argument("--output", type=Path, required=True)
    finish.add_argument("--environment", required=True)
    finish.add_argument("--image-tag", required=True)
    finish.add_argument("--chart-version", required=True)
    finish.add_argument("--kubeconfig", required=True)
    finish.add_argument("--release", required=True)
    finish.add_argument("--namespace", required=True)
    finish.add_argument("--image-ref", default=IMAGE_REF)
    finish.add_argument("--chart-ref", default=CHART_REF)
    finish.add_argument("--reservation", required=True)
    finish.add_argument("--oras-command", default=os.environ.get("SUGARKUBE_ORAS_COMMAND", "oras"))
    finish.add_argument("--runtime-verification", type=Path)
    gate = sub.add_parser("staging-gate")
    gate.add_argument("--manifest", type=Path, required=True)
    gate.add_argument("--staging-evidence", type=Path, required=True)
    authorize = sub.add_parser("authorize-production")
    authorize.add_argument("--manifest", type=Path, required=True)
    authorize.add_argument("--confirm", default="")
    capabilities = sub.add_parser("verifier-capabilities")
    capabilities.add_argument("--input", type=Path, required=True)
    capabilities.add_argument("--environment", required=True)
    capabilities.add_argument("--release", required=True)
    capabilities.add_argument("--namespace", required=True)
    proof = sub.add_parser("verifier-proof")
    proof.add_argument("--input", type=Path, required=True)
    proof.add_argument("--manifest", type=Path, required=True)
    proof.add_argument("--environment", required=True)
    proof.add_argument("--release", required=True)
    proof.add_argument("--namespace", required=True)
    available = sub.add_parser("check-output")
    available.add_argument("--output", type=Path, required=True)
    destination = sub.add_parser("evidence-path")
    destination.add_argument("--manifest", type=Path, required=True)
    claim = sub.add_parser("reserve")
    claim.add_argument("--manifest", type=Path, required=True)
    claim.add_argument("--output", type=Path, required=True)
    claim.add_argument("--environment", required=True)
    claim.add_argument("--release", required=True)
    claim.add_argument("--namespace", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "candidate":
            result = candidate(
                _object(args.upstream),
                args.environment,
                args.provider,
                args.approved_at,
                args.approved_by,
            )
            _write_new(args.output, result)
        elif args.command == "immutable-staging-input":
            module = _coordinates_module()
            try:
                pair = module.parse(module.input_bytes(args.coordinates), module.MAX_INPUT)
                native = module.input_bytes(args.native_summary)
            except (OSError, module.PreflightError) as exc:
                raise ManifestError(
                    "could not read valid staging coordinates and native evidence"
                ) from exc
            stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            sys.stdout.write(
                _canonical(
                    immutable_staging_candidate(
                        pair, native, args.approved_by, stamp, args.provider, args.image_tag
                    )
                )
            )
        elif args.command == "helm-invocation-description":
            print(helm_invocation_description(_object(args.manifest), args.reservation))
        elif args.command == "validate":
            result = validate(_object(args.manifest), args.final)
            sys.stdout.write(_canonical(result))
        elif args.command == "preflight":
            source = _object(args.manifest)
            immutable = source.get("schemaVersion") == STAGING_IMMUTABLE_SCHEMA
            if immutable and (not args.allow_immutable_staging or args.environment != "staging"):
                raise ManifestError("immutable staging requires the guarded staging deploy path")
            result = preflight(
                source,
                args.image_ref,
                args.chart_ref,
                args.oras_command,
                args.environment,
                args.image_tag,
                source["chartVersion"] if immutable else args.chart_version,
            )
            if args.print_deployment_coordinates:
                sys.stdout.write(chart_coordinate(source) + "\n")
                sys.stdout.write(f"{source['imageTag']}@{source['imageDigest']}\n")
                if immutable:
                    print(source["chartVersion"])
            elif args.print_chart_coordinate:
                sys.stdout.write(chart_coordinate(source) + "\n")
            else:
                sys.stdout.write(_canonical(result))
        elif args.command == "finalize":
            source = _object(args.manifest)
            sidecar = verify_reservation(
                args.output,
                source,
                args.environment,
                args.release,
                args.namespace,
                args.reservation,
            )
            invocation_description = helm_invocation_description(source, args.reservation)
            results = preflight(
                source,
                args.image_ref,
                args.chart_ref,
                args.oras_command,
                args.environment,
                args.image_tag,
                args.chart_version,
            )
            cluster_environment = _run(
                [
                    sys.executable,
                    str(Path(__file__).with_name("cluster_identity.py")),
                    "assert",
                    "--kubeconfig",
                    args.kubeconfig,
                    "--env",
                    args.environment,
                ]
            ).strip()
            helm_command = [
                "helm",
                "--kubeconfig",
                args.kubeconfig,
                "status",
                args.release,
                "--namespace",
                args.namespace,
                "-o",
                "json",
            ]
            history_command = [
                "helm",
                "--kubeconfig",
                args.kubeconfig,
                "history",
                args.release,
                "--namespace",
                args.namespace,
                "-o",
                "json",
            ]

            def helm_snapshot() -> tuple[dict[str, Any], object, tuple[Any, ...]]:
                try:
                    status = json.loads(_run(helm_command))
                except (ManifestError, json.JSONDecodeError) as exc:
                    raise ManifestError("cannot read Helm release identity") from exc
                history = None
                if helm_status_needs_history(status):
                    try:
                        history = json.loads(_run(history_command))
                    except (ManifestError, json.JSONDecodeError) as exc:
                        raise ManifestError("cannot read Helm release identity") from exc
                name, version, revision = resolve_helm_identity(
                    status, history, "dspace", args.chart_version
                )
                info = status.get("info", {})
                if not isinstance(info, dict):
                    raise ManifestError("invalid Helm release identity")
                binding = (
                    status.get("name"),
                    status.get("namespace"),
                    info.get("status"),
                    revision,
                    info.get("description"),
                    name,
                    version,
                )
                return status, history, binding

            helm, helm_history, helm_binding = helm_snapshot()
            stored_values_result = None
            if source["schemaVersion"] in {2, STAGING_IMMUTABLE_SCHEMA}:
                stored_values = json.loads(
                    _run(
                        [
                            "helm",
                            "--kubeconfig",
                            args.kubeconfig,
                            "get",
                            "values",
                            args.release,
                            "--namespace",
                            args.namespace,
                            "--all",
                            "-o",
                            "json",
                        ]
                    )
                )
                stored_values_result = verify_helm_stored_values(
                    source, stored_values, args.environment
                )
            pod_command = [
                "kubectl",
                "--kubeconfig",
                args.kubeconfig,
                "-n",
                args.namespace,
                "get",
                "pods",
                "-l",
                f"app.kubernetes.io/name=dspace,app.kubernetes.io/instance={args.release}",
                "-o",
                "json",
            ]
            pods = _settle_release_pods(pod_command)
            _, _, settled_binding = helm_snapshot()
            workloads = json.loads(
                _run(
                    [
                        "kubectl",
                        "--kubeconfig",
                        args.kubeconfig,
                        "-n",
                        args.namespace,
                        "get",
                        "replicasets,deployments",
                        "-l",
                        f"app.kubernetes.io/name=dspace,app.kubernetes.io/instance={args.release}",
                        "-o",
                        "json",
                    ]
                )
            )
            result = finalize(
                source,
                helm,
                pods,
                workloads,
                results,
                environment=args.environment,
                image_tag=args.image_tag,
                chart_version=args.chart_version,
                release=args.release,
                namespace=args.namespace,
                cluster_environment=cluster_environment,
                invocation_description=invocation_description,
                runtime_verification=(
                    _object(args.runtime_verification) if args.runtime_verification else None
                ),
                helm_stored_values_result=stored_values_result,
                helm_history=helm_history,
            )
            sidecar = verify_reservation(
                args.output,
                source,
                args.environment,
                args.release,
                args.namespace,
                args.reservation,
            )
            _, _, stable_binding = helm_snapshot()

            if settled_binding != helm_binding or stable_binding != helm_binding:
                raise ManifestError("Helm release changed during evidence collection")
            _write_new(args.output, result)
            sidecar.unlink()
            _sync_directory(args.output.expanduser().resolve(strict=False).parent)
        elif args.command == "staging-gate":
            print(staging_gate(_object(args.manifest), _object(args.staging_evidence)))
        elif args.command == "authorize-production":
            production_authorization(_object(args.manifest), args.confirm)
        elif args.command == "verifier-capabilities":
            validate_verifier_capabilities(
                _object(args.input), args.environment, args.release, args.namespace
            )
        elif args.command == "verifier-proof":
            selected_manifest = validate(_object(args.manifest))
            validated_proof = validate_runtime_verification(
                _object(args.input),
                selected_manifest,
                args.environment,
                args.release,
                args.namespace,
            )
            sys.stdout.write(_canonical(validated_proof))
        elif args.command == "check-output":
            if args.output.exists():
                raise ManifestError(f"refusing to overwrite existing record: {args.output}")
        elif args.command == "reserve":
            sys.stdout.write(
                reserve(
                    args.output,
                    _object(args.manifest),
                    args.environment,
                    args.release,
                    args.namespace,
                )
                + "\n"
            )
        else:
            sys.stdout.write(str(evidence_path(_object(args.manifest))) + "\n")
    except (ManifestError, json.JSONDecodeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
