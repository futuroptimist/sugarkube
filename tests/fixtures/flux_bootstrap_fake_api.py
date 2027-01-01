#!/usr/bin/env python3
"""Inert fake Flux and kubectl for isolated bootstrap entrypoint tests."""

import json
import os
import sys
from pathlib import Path

import yaml

tool = sys.argv[1]
args = sys.argv[2:]
# A dry-run Secret producer and its piped consumer start together. Wait for
# stdin EOF before *any* state-file read so the completed producer write is
# visible and cannot be observed in the middle of Path.write_text().
stdin_payload = sys.stdin.read() if tool == "kubectl" and args[:3] == ["apply", "-f", "-"] else ""
state_path = Path(os.environ["BOOTSTRAP_TEST_STATE"])
state = json.loads(state_path.read_text())
call = [tool, *args]
state["calls"].append(call)


def save():
    state_path.write_text(json.dumps(state))


def fail():
    save()
    sys.exit(1)


if tool == "flux":
    if args == ["install", "--export"]:
        print("kind: List")
    elif args[:3] == ["reconcile", "source", "git"]:
        if state.get("drift") == "source":
            state["path"] = "./clusters/prod"
elif tool == "kubectl":
    if args[:2] == ["get", "crd"]:
        if state.get("failure") == "crd-read":
            fail()
        if state["crd"]:
            print("customresourcedefinition/kustomizations.kustomize.toolkit.fluxcd.io")
    elif args[:5] == ["-n", "flux-system", "get", "kustomization", "flux-system"]:
        if state.get("failure") == "legacy-read":
            fail()
        if state.get("legacy"):
            print("kustomization.kustomize.toolkit.fluxcd.io/flux-system")
    elif args[:5] == ["-n", "flux-system", "get", "kustomization", "platform"]:
        if state.get("failure") == "platform-read":
            fail()
        if state["path"] is None:
            if "--ignore-not-found" not in args:
                fail()
        elif "--ignore-not-found" in args:
            print("platform\t" + state["path"], end="")
        else:
            print(state["path"], end="")
    elif args == ["get", "secret", "-n", "flux-system", "sops-age"]:
        if not state.get("secret_exists", True):
            fail()
    elif args[:4] == ["create", "secret", "generic", "sops-age"]:
        if args != [
            "create",
            "secret",
            "generic",
            "sops-age",
            "--namespace",
            "flux-system",
            "--from-literal=age.agekey=AGE-SECRET-KEY-PLACEHOLDER",
            "--dry-run=client",
            "-o",
            "yaml",
        ]:
            fail()
        state["secret_created_dry_run"] = True
        print(
            yaml.safe_dump(
                {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "sops-age", "namespace": "flux-system"},
                }
            )
        )
    elif args[:2] == ["apply", "-f"]:
        if args[2].endswith("tmp-install.yaml"):
            state["crd"] = True
            if state.get("drift") == "controllers":
                state["path"] = "./clusters/prod"
            if state.get("drift") == "legacy-controllers":
                state["legacy"] = True
        elif args[2] == "-":
            docs = list(yaml.safe_load_all(stdin_payload))
            if args == ["apply", "-f", "-", "--server-side", "--force-conflicts"]:
                if len(docs) != 2 or [d.get("kind") for d in docs if d] != [
                    "GitRepository",
                    "Kustomization",
                ]:
                    fail()
                state["submitted"] = docs
                state["path"] = docs[1]["spec"]["path"]
                if state.get("drift") == "sync":
                    state["path"] = "./clusters/prod"
            elif args == ["apply", "-f", "-"]:
                expected = {
                    "apiVersion": "v1",
                    "kind": "Secret",
                    "metadata": {"name": "sops-age", "namespace": "flux-system"},
                }
                if docs != [expected] or not state.get("secret_created_dry_run"):
                    fail()
                state["secret_applied"] = docs[0]
                state["secret_exists"] = True
            else:
                fail()
        else:
            fail()
    elif args[0] == "wait" and state.get("failure") in args:
        fail()
save()
