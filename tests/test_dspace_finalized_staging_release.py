"""Offline staging rollout and final release handoff fixtures."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_dspace_staging_coordinates import SOURCE, Fixture, encode
from test_release_manifest import helm_status, pod, runtime_proof, workloads

from scripts import dspace_finalized_staging_release as release
from scripts import dspace_release_manifest as manifest
from scripts import dspace_staging_coordinates as staging

BOUND = "sugarkube-release-manifest:" + "f" * 64
APPROVED = "2026-11-15T09:00:00Z"
PASSED = "2026-11-23T09:00:00Z"
FINALIZED = "2026-11-24T10:00:00Z"


class Staged(Fixture):
    def __init__(self, home, fault=None):
        super().__init__(home, fault, chart_version="3.1.4")
        self.candidate = manifest.immutable_staging_candidate(
            self.receipt, encode(self.native), "fixture", APPROVED
        )
        self.helm = helm_status()
        self.helm["chart"]["metadata"]["version"] = self.candidate["chartVersion"]
        self.helm["info"]["description"] = BOUND
        self.image = (
            f"{manifest.IMAGE_REF}:{self.candidate['imageTag']}@{self.candidate['imageDigest']}"
        )
        self.values = {
            "image": {
                "repository": staging.IMAGE,
                "tag": self.image.split(":", 1)[1],
                "pullPolicy": "Always",
            },
        }
        self.proof = runtime_proof(
            applicationVersion="3.1.0", runtimeSourceRevision=SOURCE, frontendSourceRevision=SOURCE
        )

    def read(self, argv, limit):
        if argv[0] == "helm":
            self.calls.append(argv)
            assert argv[2] == str(self.home / ".kube" / "config-sugarkube-staging")
            assert argv[3] in {"status", "get"}
            return encode(self.helm if argv[3] == "status" else self.values)
        if argv[:4] == ["oras", "manifest", "fetch", "--descriptor"]:
            self.calls.append(argv)
            return encode(
                {
                    "digest": {
                        f"{manifest.IMAGE_REF}:{self.candidate['imageTag']}": self.candidate[
                            "imageDigest"
                        ],
                        f"{manifest.CHART_REF}:{self.candidate['chartVersion']}": self.candidate[
                            "chartDigest"
                        ],
                    }[argv[4]]
                }
            )
        return super().read(argv, limit)

    def rollout(self, monkeypatch):
        monkeypatch.setattr(staging, "command", self.read)
        candidate = self.candidate
        checks = manifest.preflight(candidate, manifest.IMAGE_REF, manifest.CHART_REF, "oras")
        assert len([check for check in checks if check["check"].startswith("imagePlatform")]) == 2
        pods = [pod("dspace-a", candidate["imagePlatforms"]["linux/arm64"]["digest"])]
        pods[0]["spec"]["containers"][0]["image"] = self.image
        pods[0]["status"]["startTime"] = "2026-11-20T08:00:00Z"
        return manifest.finalize(
            candidate,
            self.helm,
            {"items": pods},
            workloads(),
            checks,
            environment="staging",
            image_tag=candidate["imageTag"],
            chart_version=candidate["chartVersion"],
            release="dspace",
            namespace="dspace",
            cluster_environment="staging",
            invocation_description=BOUND,
            runtime_verification=self.proof,
            helm_stored_values_result=manifest.verify_helm_stored_values(
                candidate, self.values, "staging"
            ),
        )

    def acceptance(self, rollout_raw, **changes):
        _, pair = release.rollout_coordinates(rollout_raw)
        value = {
            "kind": release.ACCEPTANCE_KIND,
            "schemaVersion": 1,
            **pair,
            "stagingAcceptanceRef": "https://github.com/futuroptimist/sugarkube/pull/1",
            "acceptedAt": PASSED,
            "checks": {
                name: {"passed": True, "evidenceRef": f"synthetic-run-sheet.md#{name}"}
                for name in release.CHECKS
            },
        }
        return {**value, **changes}


def test_real_finalization_shape_matches_consumer_contract(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    raw = encode(rollout)
    path = tmp_path / "rollout.json"
    path.write_bytes(raw)

    def runtime(cmd, **_kwargs):
        assert Path(cmd[1]).name == "dspace_runtime_verifier.py"
        assert cmd[cmd.index("--manifest") + 1] == str(path)
        assert cmd[cmd.index("--expected-helm-revision") + 1] == str(rollout["helmRevision"])
        return SimpleNamespace(returncode=0, stdout=encode(fixture.proof))

    monkeypatch.setattr(release.subprocess, "run", runtime)
    receipt = release.finalize(
        raw,
        encode(fixture.acceptance(raw)),
        finalized_at=FINALIZED,
        verify=lambda value: release.live_staging_proof(
            value, path, "fake-smoke-runner", "", home=tmp_path, read=fixture.read
        ),
    )
    assert receipt == {
        "kind": "dspace-finalized-staging-release-evidence",
        "schemaVersion": 1,
        "environment": "staging",
        "applicationVersion": "3.1.0",
        "sourceRevision": SOURCE,
        "imageIndexDigest": fixture.receipt["image"]["digest"],
        "platformDigests": {
            arch: item["digest"] for arch, item in fixture.receipt["image"]["platforms"].items()
        },
        "chartVersion": fixture.receipt["chart"]["version"],
        "chartDigest": fixture.receipt["chart"]["digest"],
        "helmRevision": rollout["helmRevision"],
        "rolloutEvidenceDigest": staging.content_digest(raw),
        "stagingAcceptanceRef": "https://github.com/futuroptimist/sugarkube/pull/1",
        "finalizedAt": FINALIZED,
        "checks": {"qa": True, "observability": True, "soak": True, "rollback": True},
    }
    assert "semanticTag" not in fixture.candidate
    assert not any(":v3.1.0" in arg for command in fixture.calls for arg in command)
    if export := os.environ.get("DSPACE_EXPORT_SYNTHETIC_STAGING_RECEIPT"):
        Path(export).write_text(manifest._canonical(receipt), encoding="utf-8")


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("helmRevision", 1),
        ("sourceRevision", "1" * 40),
        ("chartVersion", "99.0.0"),
        ("chartDigest", "sha256:" + "2" * 64),
        ("imageIndexDigest", "sha256:" + "3" * 64),
        ("platformDigests", {}),
        ("rolloutEvidenceDigest", "sha256:" + "4" * 64),
        ("acceptedAt", "2026-11-16T10:00:00Z"),
        ("checks", {"qa": True, "observability": True, "soak": True, "rollback": True}),
    ],
)
def test_mismatched_or_unproven_acceptance_stops_before_live_read(
    tmp_path, monkeypatch, field, replacement
):
    fixture = Staged(tmp_path)
    raw = encode(fixture.rollout(monkeypatch))
    acceptance = fixture.acceptance(raw, **{field: replacement})
    with pytest.raises(staging.PreflightError):
        release.finalize(
            raw,
            encode(acceptance),
            finalized_at=FINALIZED,
            verify=lambda _: pytest.fail("invalid acceptance must not trigger live verification"),
        )


@pytest.mark.parametrize("kind", ["candidate", "coordinate", "preflight", "missing-runtime"])
def test_unverified_input_is_not_rollout(tmp_path, monkeypatch, kind):
    fixture = Staged(tmp_path)
    if kind == "candidate":
        value = fixture.candidate
    elif kind == "coordinate":
        value = fixture.receipt
    elif kind == "preflight":
        value = fixture.run()
    else:
        value = fixture.rollout(monkeypatch)
        value.pop("runtimeVerification")
    with pytest.raises((manifest.ManifestError, staging.PreflightError)):
        release.rollout_coordinates(encode(value))


@pytest.mark.parametrize("fault", ["chart-source", "image-source", "missing-platform", "runtime"])
def test_live_digest_checks_reject_bad_registry_before_rollout(tmp_path, monkeypatch, fault):
    fixture = Staged(tmp_path, fault)
    with pytest.raises(manifest.ManifestError):
        fixture.rollout(monkeypatch)


def test_helm_drift_blocks_final_receipt(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    raw = encode(fixture.rollout(monkeypatch))
    path = tmp_path / "rollout.json"
    path.write_bytes(raw)
    fixture.helm["version"] += 1
    with pytest.raises(staging.PreflightError, match="Helm binding changed"):
        release.finalize(
            raw,
            encode(fixture.acceptance(raw)),
            finalized_at=FINALIZED,
            verify=lambda value: release.live_staging_proof(
                value, path, "fake-smoke-runner", "", home=tmp_path, read=fixture.read
            ),
        )


def test_pre_alias_rollout_is_not_a_production_promotion_record(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    candidate = copy.deepcopy(fixture.candidate)
    candidate["environment"] = "prod"
    with pytest.raises(manifest.ManifestError, match="staging-only"):
        manifest.validate(candidate, False)
    with pytest.raises(manifest.ManifestError, match="cannot be used as a promotion receipt"):
        manifest.staging_gate(fixture.candidate, json.loads(encode(rollout)))


def test_cli_writes_once_and_never_turns_template_into_acceptance(tmp_path, monkeypatch, capsys):
    fixture_home = tmp_path / "home"
    fixture_home.mkdir()
    fixture = Staged(fixture_home)
    raw = encode(fixture.rollout(monkeypatch))
    rollout_path = tmp_path / "original-rollout.json"
    acceptance_path = tmp_path / "acceptance.json"
    rollout_path.write_bytes(raw)
    monkeypatch.setattr(release, "REPO_ROOT", tmp_path)
    argv = ["--rollout", str(rollout_path)]
    assert release.main([*argv, "--print-acceptance-template"]) == 0
    template = json.loads(capsys.readouterr().out)
    assert template["rolloutEvidenceDigest"] == staging.content_digest(raw)
    assert all(not check["passed"] for check in template["checks"].values())
    calls = []
    snapshot_files = []

    def verify(value, path, smoke, config, *, home):
        assert path != rollout_path
        assert path.read_bytes() == raw
        snapshot_files.append(path)
        calls.append((value["helmRevision"], smoke, config, home))

    monkeypatch.setattr(release, "live_staging_proof", verify)
    smoke = tmp_path / "smoke"
    argv += ["--acceptance", str(acceptance_path), "--smoke-runner", str(smoke)]
    acceptance_path.write_bytes(encode(template))
    assert release.main(argv) == 2
    assert not calls
    destination = tmp_path / release.RECEIPT_DIR / f"{SOURCE}.json"
    assert not destination.exists()
    acceptance_path.write_bytes(encode(fixture.acceptance(raw)))
    assert release.main(argv) == 0
    assert not snapshot_files[0].exists()
    expected = destination.read_bytes()
    assert json.loads(expected)["kind"] == release.KIND
    assert release.main(argv) == 2
    assert destination.read_bytes() == expected


@pytest.mark.parametrize("extra", [[], ["--print-acceptance-template", "--config", "optional"]])
def test_cli_rejects_invalid_mode_arguments(extra):
    with pytest.raises(SystemExit):
        release.main(["--rollout", "not-opened", *extra])


def test_invalid_timestamp_and_missing_acceptance_reference(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    raw = encode(fixture.rollout(monkeypatch))
    for changes in (
        {"acceptedAt": "2026-02-30T10:00:00Z"},
        {"stagingAcceptanceRef": ""},
    ):
        with pytest.raises(staging.PreflightError):
            release.finalize(
                raw,
                encode(fixture.acceptance(raw, **changes)),
                finalized_at=FINALIZED,
                verify=lambda _: pytest.fail("invalid input must not reach live state"),
            )


def test_immutable_staging_input_cli_and_chart_pin(tmp_path, capsys):
    home = tmp_path / "home"
    home.mkdir()
    fixture = Staged(home)
    coordinates, native, candidate = (
        tmp_path / f"{name}.json" for name in ("coords", "native", "candidate")
    )
    coordinates.write_bytes(encode(fixture.receipt))
    native.write_bytes(encode(fixture.native))
    args = [
        "immutable-staging-input",
        "--coordinates",
        str(coordinates),
        "--native-summary",
        str(native),
        "--approved-by",
        "fixture",
    ]
    assert manifest.main(args) == 0
    candidate.write_text(capsys.readouterr().out, encoding="utf-8")
    assert manifest.main(["immutable-staging-chart-version", "--manifest", str(candidate)]) == 0
    assert capsys.readouterr().out == "3.1.4\n"
    native.write_bytes(encode({**fixture.native, "sourceSha": "f" * 40}))
    assert manifest.main(args) == 2
    native.write_bytes(b"not a JSON object")
    assert manifest.main(args) == 2
    coordinates.write_bytes(b"{bad")
    assert manifest.main(args) == 2


def test_staging_cannot_reuse_historical_chart_or_unpinned_image(tmp_path):
    past = Fixture(tmp_path)
    with pytest.raises(manifest.ManifestError, match="historical chart"):
        manifest.immutable_staging_candidate(past.receipt, encode(past.native), "fixture", APPROVED)


@pytest.mark.parametrize(
    "change",
    [
        lambda value: value.update(rolloutBinding="approved"),
        lambda value: value.update(
            verificationResults=[
                item
                for item in value["verificationResults"]
                if item["check"] != "imagePlatformSourceRevision[1]"
            ]
        ),
    ],
)
def test_rollout_requires_two_platform_checks_and_a_real_binding(tmp_path, monkeypatch, change):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    change(rollout)
    with pytest.raises(manifest.ManifestError):
        release.rollout_coordinates(encode(rollout))


def test_helm_history_fallback_and_changed_chart(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    fixture.helm.pop("chart")

    def read(argv, limit):
        if argv[:1] == ["helm"] and argv[3] == "history":
            return encode(
                [
                    {
                        "chart": f"dspace-{rollout['chartVersion']}",
                        "revision": rollout["helmRevision"],
                        "status": "deployed",
                    }
                ]
            )
        return fixture.read(argv, limit)

    release.helm_binding(rollout, tmp_path / ".kube/config-sugarkube-staging", read)
    fixture.values["image"]["pullPolicy"] = "IfNotPresent"
    with pytest.raises(manifest.ManifestError, match="stored image"):
        release.helm_binding(rollout, tmp_path / ".kube/config-sugarkube-staging", read)


def test_runtime_probe_failure_or_staging_drift_cannot_emit_final_receipt(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    path = tmp_path / "rollout.json"
    path.write_bytes(encode(rollout))

    def failed_runtime(_cmd, **_kwargs):
        return SimpleNamespace(returncode=2, stdout=b"not evidence")

    monkeypatch.setattr(release.subprocess, "run", failed_runtime)
    with pytest.raises(staging.PreflightError, match="runtime verification failed"):
        release.live_staging_proof(
            rollout, path, "fake-smoke-runner", "some-config", home=tmp_path, read=fixture.read
        )

    def changed_runtime(cmd, **_kwargs):
        assert cmd[-2:] == ["--config", "some-config"]
        fixture.helm["version"] += 1
        return SimpleNamespace(returncode=0, stdout=encode(fixture.proof))

    monkeypatch.setattr(release.subprocess, "run", changed_runtime)
    with pytest.raises(staging.PreflightError, match="Helm binding changed"):
        release.live_staging_proof(
            rollout, path, "fake-smoke-runner", "some-config", home=tmp_path, read=fixture.read
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("imageTag", "v3-aaaaaaa"),
        ("nativeVerification", {}),
        ("imagePlatforms", {}),
    ],
)
def test_typed_rollout_rejects_unbound_coordinates(tmp_path, field, value):
    fixture = Staged(tmp_path)
    candidate = {**fixture.candidate, field: value}
    with pytest.raises(manifest.ManifestError):
        manifest.validate(candidate, False)


def test_mismatched_published_immutable_tag_stops_preflight(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)

    def read(argv, limit):
        if "--descriptor" in argv:
            return encode({"digest": "sha256:" + "f" * 64})
        pytest.fail("a mismatched tag must short-circuit further reads")

    monkeypatch.setattr(staging, "command", read)
    with pytest.raises(manifest.ManifestError, match="tag does not match"):
        manifest.preflight(fixture.candidate, manifest.IMAGE_REF, manifest.CHART_REF, "oras")


def test_standalone_module_entry_uses_internal_import_fallback(tmp_path, monkeypatch):
    import builtins
    import runpy
    import sys

    repository = Path(release.__file__).resolve().parents[1]
    script = repository / "scripts" / "dspace_release_manifest.py"
    original = builtins.__import__

    def import_without_package(name, *args, **kwargs):
        if name == "scripts":
            raise ModuleNotFoundError(name)
        return original(name, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setitem(sys.modules, "dspace_staging_coordinates", staging)
        patch.setattr(builtins, "__import__", import_without_package)
        patch.setattr(
            sys,
            "argv",
            [
                str(script),
                "immutable-staging-input",
                "--coordinates",
                str(tmp_path / "missing"),
                "--native-summary",
                str(tmp_path / "missing-native"),
                "--approved-by",
                "fixture",
            ],
        )
        with pytest.raises(SystemExit, match="2"):
            runpy.run_path(str(script), run_name="__main__")

    finalizer = repository / "scripts" / "dspace_finalized_staging_release.py"
    filtered = [entry for entry in sys.path if entry != str(repository)]
    monkeypatch.setattr(sys, "path", filtered)
    monkeypatch.setattr(
        sys,
        "argv",
        [str(finalizer), "--rollout", "x", "--print-acceptance-template", "--config", "no"],
    )
    with pytest.raises(SystemExit, match="2"):
        runpy.run_path(str(finalizer), run_name="__main__")


def test_guarded_just_entry_forwards_only_staging_pair(tmp_path):
    import shutil

    just = shutil.which("just")
    if just is None:
        pytest.skip("just is not installed")
    home = tmp_path / "home"
    home.mkdir()
    fixture = Staged(home)
    coords = tmp_path / "coordinates.json"
    native = tmp_path / "native.json"
    coords.write_bytes(encode(fixture.receipt))
    native.write_bytes(encode(fixture.native))
    mocks = tmp_path / "bin"
    mocks.mkdir()
    capture = tmp_path / "nested.json"
    nested = mocks / "just"
    nested.write_text(
        """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
candidate, = (arg.split('=',1)[1] for arg in sys.argv if arg.startswith('manifest='))
Path(os.environ['CAPTURE']).write_text(json.dumps({
    'argv': sys.argv[1:],
    'candidate': json.loads(Path(candidate).read_text()),
    'candidateMode': Path(candidate).stat().st_mode & 0o777,
    'candidatePath': candidate,
}))
""",
        encoding="utf-8",
    )
    nested.chmod(0o755)
    target = tmp_path / "will-not-write-live-rollout.json"
    smoke = tmp_path / "never-runs-live-smoke"
    import subprocess

    completed = subprocess.run(
        [
            just,
            "--justfile",
            str(release.REPO_ROOT / "justfile"),
            "dspace-immutable-staging-deploy",
            str(coords),
            str(native),
            str(target),
            str(smoke),
            "fixture",
        ],
        capture_output=True,
        check=False,
        text=True,
        env={
            **os.environ,
            "HOME": str(home),
            "XDG_RUNTIME_DIR": str(home),
            "CAPTURE": str(capture),
            "PATH": str(mocks) + os.pathsep + os.environ["PATH"],
        },
    )
    assert completed.returncode == 0, completed.stderr
    result = json.loads(capture.read_text())
    assert result["argv"][2:6] == ["app-deploy", "dspace", "staging", "main-aaaaaaa"]
    assert f"evidence={target}" in result["argv"]
    assert f"smoke_runner={smoke}" in result["argv"]
    assert f"kubeconfig={home}/.kube/config-sugarkube-staging" in result["argv"]
    assert result["candidate"]["imageDigest"] == fixture.receipt["image"]["digest"]
    assert result["candidate"]["chartVersion"] == "3.1.4"
    assert result["candidateMode"] == 0o600
    assert not Path(result["candidatePath"]).exists()
    assert not target.exists()
