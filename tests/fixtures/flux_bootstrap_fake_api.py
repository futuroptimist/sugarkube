#!/usr/bin/env python3
"""Inert fake Flux and kubectl for isolated bootstrap entrypoint tests."""

import json
import os
import sys
from pathlib import Path

import yaml

state_path = Path(os.environ["BOOTSTRAP_TEST_STATE"])
state = json.loads(state_path.read_text())
tool = sys.argv[1]
args = sys.argv[2:]
state["calls"].append([tool, *args])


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
    elif args[:2] == ["apply", "-f"]:
        if args[2].endswith("tmp-install.yaml"):
            state["crd"] = True
            if state.get("drift") == "controllers":
                state["path"] = "./clusters/prod"
            if state.get("drift") == "legacy-controllers":
                state["legacy"] = True
        elif args[2] == "-":
            docs = list(yaml.safe_load_all(sys.stdin.read()))
            state["submitted"] = docs
            platform = [d for d in docs if d["kind"] == "Kustomization"]
            state["path"] = platform[0]["spec"]["path"]
            if state.get("drift") == "sync":
                state["path"] = "./clusters/prod"
        else:
            fail()
    elif args[0] == "wait" and state.get("failure") in args:
        fail()
save()
