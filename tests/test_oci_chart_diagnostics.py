"""Fail closed on OCI fetch errors without printing registry credentials."""

import hashlib
import json
import subprocess
from argparse import Namespace
from pathlib import Path

import pytest

from scripts import app_chart


@pytest.mark.parametrize("kind", ["manifest", "blob"])
@pytest.mark.parametrize(
    ("stderr", "expected"),
    [
        (b"GET https://registry.test/p: 401 Unauthorized", "registry access denied"),
        (b"manifest unknown: 404 Not Found", "registry object not found"),
        (b"dial tcp: i/o timeout", "registry connection failed"),
        (b"unexpected response", "registry request failed"),
    ],
)
def test_fetch_diagnostics_are_actionable_and_do_not_echo_output(
    kind, stderr, expected, tmp_path, monkeypatch
):
    manifest = json.dumps(
        {
            "schemaVersion": 2,
            "layers": [
                {
                    "mediaType": app_chart.HELM_CHART_LAYER,
                    "digest": "sha256:" + "1" * 64,
                    "size": 64,
                }
            ],
        }
    ).encode()
    chart = "oci://ghcr.io/democratizedspace/charts/dspace@sha256:"
    chart += hashlib.sha256(manifest).hexdigest()
    calls = []

    def run(args, **_):
        calls.append(args[1])
        if args[1] == kind:
            return subprocess.CompletedProcess(
                args, 17, b"stdout-marker", stderr + b"?X-Amz-Signature=secret-marker"
            )
        Path(args[4]).write_bytes(manifest)
        return subprocess.CompletedProcess(args, 0, b"", b"")

    monkeypatch.setattr(app_chart.subprocess, "run", run)
    with pytest.raises(ValueError) as failure:
        app_chart.verified_oci_chart(chart, tmp_path)
    message = str(failure.value)
    assert f"ORAS {kind} fetch failed (exit 17)" in message
    assert expected in message
    assert "stdout-marker" not in message
    assert "secret-marker" not in message
    assert calls == (["manifest"] if kind == "manifest" else ["manifest", "blob"])


OCI_REPOSITORY = "ghcr.io/democratizedspace/charts/dspace"
CHART_BYTES = b"chart archive fixture"


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


@pytest.fixture
def offline_registry(monkeypatch):
    run = subprocess.run

    def configure(manifest, archive=CHART_BYTES, tamper_manifest=False):
        raw = json.dumps(manifest).encode()
        chart = f"oci://{OCI_REPOSITORY}@{digest(raw)}"

        def fetch(args, **kwargs):
            if args[0] != "oras":
                return run(args, **kwargs)
            assert args[2:4] == ["fetch", "--output"]
            assert kwargs["timeout"] == 120
            data = raw if args[1] == "manifest" else archive
            expected = digest(raw) if args[1] == "manifest" else manifest["layers"][0]["digest"]
            assert args[-1] == f"{OCI_REPOSITORY}@{expected}"
            if args[1] == "manifest" and tamper_manifest:
                data += b" "
            Path(args[4]).write_bytes(data)
            return subprocess.CompletedProcess(args, 0)

        monkeypatch.setattr(app_chart.subprocess, "run", fetch)
        return chart

    return configure


def chart_manifest():
    return {
        "schemaVersion": 2,
        "layers": [
            {
                "mediaType": app_chart.HELM_CHART_LAYER,
                "digest": digest(CHART_BYTES),
                "size": len(CHART_BYTES),
            }
        ],
    }


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        ("schema", "invalid OCI chart manifest"),
        ("no-layer", "exactly one Helm content layer"),
        ("two-layers", "exactly one Helm content layer"),
        ("invalid-digest", "invalid OCI chart content descriptor"),
        ("invalid-size", "invalid OCI chart content descriptor"),
        ("blob-size", "archive size mismatch"),
        ("blob-digest", "archive digest mismatch"),
    ],
)
def test_verified_archive_rejects_invalid_registry_data(
    mutation, message, offline_registry, tmp_path
):
    manifest = chart_manifest()
    layer = manifest["layers"][0]
    archive = CHART_BYTES
    if mutation == "schema":
        manifest["schemaVersion"] = 1
    elif mutation == "no-layer":
        manifest["layers"].clear()
    elif mutation == "two-layers":
        manifest["layers"].append(layer.copy())
    elif mutation == "invalid-digest":
        layer["digest"] = "sha256:wrong"
    elif mutation == "invalid-size":
        layer["size"] = True
    elif mutation == "blob-size":
        archive += b"x"
    else:
        archive = b"x" + archive[1:]
    chart = offline_registry(manifest, archive)
    with pytest.raises(ValueError, match=message):
        app_chart.verified_oci_chart(chart, tmp_path)


def test_manifest_size_is_checked_before_read(offline_registry, monkeypatch, tmp_path):
    monkeypatch.setattr(app_chart, "MAX_OCI_MANIFEST_BYTES", 1)
    with pytest.raises(ValueError, match="manifest is too large"):
        app_chart.verified_oci_chart(offline_registry(chart_manifest()), tmp_path)


@pytest.mark.parametrize("valid", [True, False])
def test_preflight_routes_verified_archive_only(valid, offline_registry, monkeypatch, capsys):

    chart = offline_registry(chart_manifest()) if valid else f"oci://{OCI_REPOSITORY}@invalid"
    paths = []

    def helm_show(path, version):
        paths.append(Path(path))
        assert paths[0].read_bytes() == CHART_BYTES
        assert version == ""
        return subprocess.CompletedProcess([], 0, "name: dspace\nversion: 3.1.4\n", "")

    def helm_template(args):
        assert args[:4] == ["helm", "template", "dspace", str(paths[0])]
        assert "--version" not in args
        return subprocess.CompletedProcess(args, 0, "rendered YAML", "")

    def verify(rendered, inputs):
        assert rendered == "rendered YAML"
        assert inputs.chart_origin == chart
        assert inputs.chart_archive_digest == digest(CHART_BYTES)
        return []

    monkeypatch.setattr(app_chart, "helm_show", helm_show)
    monkeypatch.setattr(app_chart, "run", helm_template)
    monkeypatch.setattr(app_chart, "validate_rendered_manifest", verify)
    monkeypatch.setattr(app_chart, "validate_dspace_values", verify)
    args = Namespace(
        app="dspace",
        env="staging",
        chart=chart,
        version="3.1.4",
        version_file="",
        values="",
        namespace="dspace",
        release="dspace",
        tag="main-abcdef0",
    )
    assert app_chart.cmd_preflight(args) == (0 if valid else 1)
    if valid:
        assert not paths[0].exists()
    else:
        assert not paths
        assert "expected canonical digest-qualified OCI chart" in capsys.readouterr().err


def test_manifest_bytes_must_match_requested_digest(offline_registry, tmp_path):
    chart = offline_registry(chart_manifest(), tamper_manifest=True)
    with pytest.raises(ValueError, match="manifest digest mismatch"):
        app_chart.verified_oci_chart(chart, tmp_path)


def test_tagged_preflight_keeps_version_flag(monkeypatch):
    chart = f"oci://{OCI_REPOSITORY}"
    version = "3.1.4"
    calls = []

    def helm(args):
        calls.append(args)
        output = f"name: dspace\nversion: {version}\n" if args[1] == "show" else ""
        return subprocess.CompletedProcess(args, 0, output, "")

    def verify(rendered, inputs):
        assert inputs.chart == chart
        assert not inputs.chart_origin
        assert not inputs.chart_archive_digest
        return []

    monkeypatch.setattr(app_chart, "run", helm)
    monkeypatch.setattr(app_chart, "validate_rendered_manifest", verify)
    monkeypatch.setattr(app_chart, "validate_dspace_values", verify)
    args = Namespace(
        app="dspace",
        env="staging",
        chart=chart,
        version=version,
        version_file="",
        values="",
        namespace="dspace",
        release="dspace",
        tag="main-abcdef0",
    )
    assert app_chart.cmd_preflight(args) == 0
    assert calls[0] == ["helm", "show", "chart", chart, "--version", version]
    assert calls[1][1:4] == ["template", "dspace", chart]
    assert calls[1][calls[1].index("--version") + 1] == version
