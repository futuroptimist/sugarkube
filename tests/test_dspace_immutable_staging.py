"""Synthetic immutable staging deploy and read-only re-verification fixtures."""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_dspace_staging_coordinates import SOURCE, Fixture, encode
from test_release_manifest import helm_status, pod, runtime_proof, workloads

from scripts import dspace_immutable_staging as staging_verify
from scripts import dspace_manifest_rollback as rollback
from scripts import dspace_release_manifest as manifest
from scripts import dspace_staging_coordinates as staging

RESERVATION = "f" * 64
APPROVED = "2026-11-15T09:00:00Z"


class Staged(Fixture):
    def __init__(self, home, fault=None, *, app_version="4.2.1", chart_version="3.1.3"):
        super().__init__(home, fault, chart_version=chart_version, app_version=app_version)
        self.candidate = manifest.immutable_staging_candidate(
            self.receipt, encode(self.native), "fixture", APPROVED
        )
        self.helm = helm_status()
        self.helm["chart"]["metadata"]["version"] = self.candidate["chartVersion"]
        self.binding = manifest.helm_invocation_description(self.candidate, RESERVATION)
        self.helm["info"]["description"] = self.binding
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
            applicationVersion=app_version,
            runtimeSourceRevision=SOURCE,
            frontendSourceRevision=SOURCE,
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
            invocation_description=self.binding,
            runtime_verification=self.proof,
            helm_stored_values_result=manifest.verify_helm_stored_values(
                candidate, self.values, "staging"
            ),
        )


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

    repository = Path(staging_verify.__file__).resolve().parents[1]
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


def test_guarded_just_entry_forwards_only_staging_pair(tmp_path):
    import shutil

    just = shutil.which("just")
    if just is None:
        # TODO: Provision just in the shared Python test bootstrap.
        # Root cause: Python-only test environments may omit the just binary.
        # Estimated fix: Add just when the test tool setup is consolidated.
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
            str(staging_verify.REPO_ROOT / "justfile"),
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
    assert result["candidate"]["chartVersion"] == "3.1.3"
    assert result["candidateMode"] == 0o600
    assert not Path(result["candidatePath"]).exists()
    assert not target.exists()


def test_read_only_live_reverify(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    path = tmp_path / "private-rollout.json"
    raw = encode(rollout)
    path.write_bytes(raw)

    def runtime(cmd, **_kwargs):
        assert Path(cmd[1]).name == "dspace_runtime_verifier.py"
        assert cmd[cmd.index("--manifest") + 1] == str(path)
        assert cmd[cmd.index("--expected-helm-revision") + 1] == str(rollout["helmRevision"])
        assert cmd[-2:] == ["--config", "approved-config"]
        return SimpleNamespace(returncode=0, stdout=encode(fixture.proof))

    monkeypatch.setattr(staging_verify.subprocess, "run", runtime)
    proof = staging_verify.live_staging_proof(
        rollout, path, "mock-smoke", "approved-config", home=tmp_path, read=fixture.read
    )
    assert proof == fixture.proof
    assert not any(":v4.2.1" in arg for command in fixture.calls for arg in command)
    assert staging_verify.manifest.validate_staging_helm_binding(rollout) == fixture.candidate


@pytest.mark.parametrize(
    ("change", "error"),
    [
        ({"rolloutBinding": "not-a-helm-binding"}, "valid Helm binding"),
        ({"chartDigest": "sha256:" + "f" * 64}, "Helm binding does not match"),
        ({"imageDigest": "sha256:" + "f" * 64}, "Helm binding does not match"),
        ({"nativeVerification": None}, "native verifier summary identity"),
        ({"imagePlatforms": {}}, "invalid pinned"),
        ({"environment": "prod"}, "staging-only"),
    ],
)
def test_rollout_cannot_borrow_live_helm_binding(tmp_path, monkeypatch, change, error):
    fixture = Staged(tmp_path)
    original = fixture.rollout(monkeypatch)
    with pytest.raises(manifest.ManifestError, match=error):
        manifest.validate({**original, **change}, True)


def test_reverify_requires_complete_rollout_unchanged_triplet(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    for component in ("runtimeVerification", "rolloutBinding"):
        partial = rollout.copy()
        partial.pop(component)
        with pytest.raises(manifest.ManifestError):
            manifest.validate(partial, True)
    proof = copy.deepcopy(rollout)
    proof["verificationResults"] = [
        item
        for item in proof["verificationResults"]
        if item["check"] != "imagePlatformSourceRevision[1]"
    ]
    with pytest.raises(manifest.ManifestError, match="both image platform checks"):
        manifest.validate(proof, True)
    with pytest.raises(manifest.ManifestError, match="cannot be used as a promotion receipt"):
        manifest.staging_gate(fixture.candidate, rollout)


def test_binding_rechecks_helm_history_stored_values_and_change(tmp_path, monkeypatch):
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

    path = tmp_path / ".kube/config-sugarkube-staging"
    staging_verify.helm_binding(rollout, path, read)
    fixture.values["image"]["pullPolicy"] = "IfNotPresent"
    with pytest.raises(manifest.ManifestError, match="stored image"):
        staging_verify.helm_binding(rollout, path, read)
    fixture.helm["info"]["description"] = "another invocation"
    with pytest.raises(staging.PreflightError, match="Helm binding changed"):
        staging_verify.helm_binding(rollout, path, read)


def test_runtime_probe_failure_or_staging_drift_fails_closed(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    path = tmp_path / "rollout.json"
    path.write_bytes(encode(rollout))
    original = copy.deepcopy(fixture.helm)

    def run(fault):
        def runtime(_cmd, **_kwargs):
            if fault == "smoke":
                return SimpleNamespace(returncode=2, stdout=b"not evidence")
            fixture.helm["version"] += 1
            return SimpleNamespace(returncode=0, stdout=encode(fixture.proof))

        monkeypatch.setattr(staging_verify.subprocess, "run", runtime)
        return staging_verify.live_staging_proof(
            rollout, path, "fake-smoke", "", home=tmp_path, read=fixture.read
        )

    with pytest.raises(staging.PreflightError, match="runtime verification failed"):
        run("smoke")
    fixture.helm = original
    with pytest.raises(staging.PreflightError, match="Helm binding changed"):
        run("drift")


def test_reverify_cli_emits_only_actual_proof_and_immutable_input_hash(
    tmp_path, monkeypatch, capsys
):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    raw = encode(rollout)
    rollout_path = tmp_path / "original-rollout.json"
    rollout_path.write_bytes(raw)
    seen = []

    def verify(value, path, smoke, config, *, home):
        assert value == rollout
        assert path != rollout_path and path.read_bytes() == raw
        seen.append(path)
        return fixture.proof

    monkeypatch.setattr(staging_verify, "live_staging_proof", verify)
    args = ["--rollout", str(rollout_path), "--smoke-runner", "/offline"]
    assert staging_verify.main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result == {
        "rolloutEvidenceDigest": staging.content_digest(raw),
        "runtimeVerification": fixture.proof,
    }
    assert not seen[0].exists()
    assert rollout_path.read_bytes() == raw
    rollout_path.write_bytes(encode(fixture.receipt))
    assert staging_verify.main(args) == 2
    assert not capsys.readouterr().out


def test_version_neutral_input_binding_and_chart_pin_cli(tmp_path, capsys, monkeypatch):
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
        "--image-tag",
        "v4-aaaaaaa",
        "--provider",
        "openai",
    ]
    assert manifest.main(args) == 0
    candidate.write_text(capsys.readouterr().out, encoding="utf-8")
    value = json.loads(candidate.read_text())
    assert value["applicationVersion"] == "4.2.1"
    assert value["imageTag"] == "v4-aaaaaaa"
    assert value["expectedDefaultChatProvider"] == "openai"
    assert "semanticTag" not in value
    monkeypatch.setattr(staging, "command", fixture.read)
    # The immutable native tag that the generic fixture currently serves is main-.
    manifest._write_new(tmp_path / "default-candidate.json", fixture.candidate)
    preflight = [
        "preflight",
        "--manifest",
        str(tmp_path / "default-candidate.json"),
        "--environment",
        "staging",
        "--chart-version",
        "99.99.99",
        "--print-deployment-coordinates",
    ]
    assert manifest.main(preflight) == 2
    assert manifest.main([*preflight, "--allow-immutable-staging"]) == 0
    chart, image, selector = capsys.readouterr().out.splitlines()
    assert chart == f"oci://{manifest.CHART_REF}@{value['chartDigest']}"
    assert image == f"{fixture.candidate['imageTag']}@{value['imageDigest']}"
    assert selector == "3.1.3"
    binding_args = [
        "helm-invocation-description",
        "--manifest",
        str(candidate),
        "--reservation",
    ]
    assert manifest.main([*binding_args, RESERVATION]) == 0
    assert capsys.readouterr().out.strip() == manifest.helm_invocation_description(
        value, RESERVATION
    )
    assert manifest.main([*binding_args, "invalid"]) == 2
    native.write_bytes(encode({**fixture.native, "sourceSha": "f" * 40}))
    assert manifest.main(args) == 2
    coordinates.write_bytes(b"{bad")
    assert manifest.main(args) == 2


def test_export_cross_repo_synthetic_rollout(tmp_path, monkeypatch, capsys):
    fixture = Staged(tmp_path, app_version="3.1.0", chart_version="3.1.4")
    raw = encode(fixture.rollout(monkeypatch))
    assert manifest.validate(staging.parse(raw, staging_verify.ROLLOUT_LIMIT), True)
    if path := os.environ.get("DSPACE_EXPORT_SYNTHETIC_IMMUTABLE_ROLLOUT"):
        Path(path).write_bytes(raw)

    raw_file = tmp_path / "rollout evidence.json"
    raw_file.write_bytes(raw)
    actual_verify = staging_verify.live_staging_proof

    def verify(rollout, snapshot, smoke, config, *, home):
        return actual_verify(rollout, snapshot, smoke, config, home=tmp_path, read=fixture.read)

    def runtime(_cmd, **_kwargs):
        return SimpleNamespace(returncode=0, stdout=encode(fixture.proof))

    monkeypatch.setattr(staging_verify, "live_staging_proof", verify)
    monkeypatch.setattr(staging_verify.subprocess, "run", runtime)
    assert staging_verify.main(["--rollout", str(raw_file), "--smoke-runner", "smoke runner"]) == 0
    result = capsys.readouterr().out
    assert json.loads(result) == {
        "rolloutEvidenceDigest": staging.content_digest(raw),
        "runtimeVerification": fixture.proof,
    }
    if path := os.environ.get("DSPACE_EXPORT_SYNTHETIC_IMMUTABLE_PROOF"):
        Path(path).write_text(result, encoding="utf-8")


def test_index_is_not_a_runtime_platform(tmp_path):
    fixture = Staged(tmp_path)
    candidate = fixture.candidate.copy()
    candidate["imageDigest"] = candidate["imagePlatforms"]["linux/arm64"]["digest"]
    with pytest.raises(manifest.ManifestError, match="index and platform digests"):
        manifest.validate(candidate, False)


def test_reverify_script_entry_rejects_missing_rollout(tmp_path, monkeypatch):
    import runpy
    import sys

    source = Path(staging_verify.__file__).resolve()
    repo = str(source.parents[1])
    monkeypatch.setattr(sys, "path", [entry for entry in sys.path if entry != repo])
    monkeypatch.setattr(
        sys,
        "argv",
        [str(source), "--rollout", str(tmp_path / "absent"), "--smoke-runner", "/offline"],
    )
    with pytest.raises(SystemExit, match="2"):
        runpy.run_path(str(source), run_name="__main__")


def test_manifest_rollback_rejects_immutable_target_before_external_commands(tmp_path, monkeypatch):
    fixture = Staged(tmp_path)
    rollout = fixture.rollout(monkeypatch)
    args = SimpleNamespace(
        manifest=tmp_path / "immutable-rollout.json",
        evidence=tmp_path / "rollback-evidence.json",
        verifier=tmp_path / "runtime-verifier",
        environment="staging",
    )
    args.manifest.write_bytes(encode(rollout))
    with pytest.raises(rollback.RollbackError, match="not a supported rollback target"):
        rollback.rollback(args, runner=lambda _: pytest.fail("rollback must not run any command"))
    assert not args.evidence.exists()
