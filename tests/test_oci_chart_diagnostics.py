"""Fail closed on OCI fetch errors without printing registry credentials."""

import hashlib
import json
import subprocess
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
