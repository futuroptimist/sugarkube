#!/usr/bin/env python3
"""Detect and assert Sugarkube cluster identity from Kubernetes node labels."""
from __future__ import annotations

import argparse
import json
import os
import selectors
import stat
import subprocess
import sys
import time
from pathlib import Path

VALID_ENVS = {"dev", "staging", "prod"}
LAST_DETAILS = {"envs": set(), "clusters": set(), "nodes": []}


def norm_env(value: str) -> str:
    value = value.strip().lower()
    return "staging" if value == "int" else value


def run_kubectl(kubeconfig: str, args: list[str]) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    return subprocess.run(["kubectl", "--kubeconfig", kubeconfig, *args], env=env, text=True, capture_output=True, check=False)


def safe_info(kubeconfig: str) -> tuple[str, str]:
    ctx = run_kubectl(kubeconfig, ["config", "current-context"])
    context = ctx.stdout.strip() if ctx.returncode == 0 else "unknown"
    server = "unknown"
    if context and context != "unknown":
        view = run_kubectl(kubeconfig, ["config", "view", "--minify", "-o", "jsonpath={.clusters[0].cluster.server}"])
        if view.returncode == 0 and view.stdout.strip():
            server = view.stdout.strip()
    return context, server


def fail(message: str, *, requested: str | None, detected: set[str], clusters: set[str], nodes: list[str], kubeconfig: str) -> int:
    context, server = safe_info(kubeconfig)
    print(f"ERROR: {message}", file=sys.stderr)
    if requested:
        print(f"Requested env: {requested}", file=sys.stderr)
    print(f"Detected env(s): {', '.join(sorted(detected)) if detected else '<none>'}", file=sys.stderr)
    print(f"Cluster label(s): {', '.join(sorted(clusters)) if clusters else '<none>'}", file=sys.stderr)
    print(f"Context: {context}", file=sys.stderr)
    print(f"Server: {server}", file=sys.stderr)
    print(f"Connected nodes: {', '.join(nodes) if nodes else '<none>'}", file=sys.stderr)
    return 1


def load_identity(kubeconfig: str, requested: str | None = None) -> tuple[int, str | None]:
    proc = run_kubectl(kubeconfig, ["get", "nodes", "-o", "json"])
    if proc.returncode != 0:
        return fail("failed to query Kubernetes nodes; refusing to trust cluster identity.", requested=requested, detected=set(), clusters=set(), nodes=[], kubeconfig=kubeconfig), None
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return fail("kubectl returned malformed node JSON; refusing to trust cluster identity.", requested=requested, detected=set(), clusters=set(), nodes=[], kubeconfig=kubeconfig), None
    items = data.get("items")
    if not isinstance(items, list) or not items:
        return fail("connected Kubernetes API returned zero nodes; refusing to run a mutating command.", requested=requested, detected=set(), clusters=set(), nodes=[], kubeconfig=kubeconfig), None

    nodes: list[str] = []
    envs: set[str] = set()
    clusters: set[str] = set()
    missing_env: list[str] = []
    missing_cluster: list[str] = []
    malformed: list[str] = []
    for item in items:
        meta = item.get("metadata", {}) if isinstance(item, dict) else {}
        name = str(meta.get("name") or "<unnamed>")
        nodes.append(name)
        labels = meta.get("labels", {}) if isinstance(meta, dict) else {}
        if not isinstance(labels, dict):
            labels = {}
        raw_env = str(labels.get("sugarkube.env") or "").strip()
        raw_cluster = str(labels.get("sugarkube.cluster") or "").strip()
        if raw_cluster:
            clusters.add(raw_cluster)
        else:
            missing_cluster.append(name)
        if not raw_env:
            missing_env.append(name)
            continue
        env = norm_env(raw_env)
        if env not in VALID_ENVS:
            malformed.append(f"{name}={raw_env}")
        envs.add(env)

    if missing_env:
        return fail(f"one or more nodes are missing sugarkube.env labels: {', '.join(missing_env)}.", requested=requested, detected=envs, clusters=clusters, nodes=nodes, kubeconfig=kubeconfig), None
    if missing_cluster:
        return fail(f"one or more nodes are missing sugarkube.cluster labels: {', '.join(missing_cluster)}.", requested=requested, detected=envs, clusters=clusters, nodes=nodes, kubeconfig=kubeconfig), None
    if malformed:
        return fail(f"one or more nodes have malformed sugarkube.env labels: {', '.join(malformed)}.", requested=requested, detected=envs, clusters=clusters, nodes=nodes, kubeconfig=kubeconfig), None
    LAST_DETAILS["envs"] = set(envs)
    LAST_DETAILS["clusters"] = set(clusters)
    LAST_DETAILS["nodes"] = list(nodes)
    if len(clusters) != 1:
        return fail("mixed or ambiguous sugarkube.cluster labels detected; refusing to run a mutating command.", requested=requested, detected=envs, clusters=clusters, nodes=nodes, kubeconfig=kubeconfig), None
    if len(envs) != 1:
        return fail("mixed or ambiguous sugarkube.env labels detected; refusing to run a mutating command.", requested=requested, detected=envs, clusters=clusters, nodes=nodes, kubeconfig=kubeconfig), None
    # The requested environment is this helper's authorization input. The
    # cluster label is still required to be complete and unanimous for
    # consistency checks and diagnostics; binding to a separately requested
    # physical-cluster identity would require a distinct operator interface.
    detected = next(iter(envs))
    return 0, detected


STAGING_CONTEXT = "sugar-staging"
STAGING_NODES = {"sugarkube3", "sugarkube4", "sugarkube5"}


class StagingOutputLimit(Exception):
    """A staging child exceeded a byte cap; never retain the excess output."""


def run_staging_kubectl(
    kubeconfig: str, args: list[str], *, timeout: int, stdout_limit: int
) -> subprocess.CompletedProcess[str]:
    """Capture limited binary pipes with a deadline and bounded child cleanup.

    Mac/Linux pipe selectors provide backpressure before buffering output.
    Unsupported pipe transports fail closed. The last second of the subprocess
    budget is reserved for killing and reaping our own child after a stop.
    """
    env = os.environ.copy()
    env["KUBECONFIG"] = kubeconfig
    argv = ["kubectl", "--kubeconfig", kubeconfig, *args]
    deadline = time.monotonic() + timeout
    read_deadline = deadline - min(1, timeout / 2)

    def remaining() -> float:
        seconds = read_deadline - time.monotonic()
        if seconds <= 0:
            raise subprocess.TimeoutExpired(argv, timeout)
        return seconds

    child = subprocess.Popen(
        argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, bufsize=0,
    )
    stdout, stderr = bytearray(), bytearray()
    try:
        with selectors.DefaultSelector() as reader:
            reader.register(child.stdout, selectors.EVENT_READ, (stdout, stdout_limit))
            reader.register(child.stderr, selectors.EVENT_READ, (stderr, 65_536))
            while reader.get_map():
                events = reader.select(remaining())
                if not events:
                    raise subprocess.TimeoutExpired(argv, timeout)
                for key, _ in events:
                    remaining()
                    buffer, limit = key.data
                    chunk = os.read(key.fd, min(65_536, limit - len(buffer) + 1))
                    if not chunk:
                        reader.unregister(key.fileobj)
                    elif len(chunk) > limit - len(buffer):
                        raise StagingOutputLimit()
                    else:
                        buffer.extend(chunk)
        code = child.wait(timeout=remaining())
        result = subprocess.CompletedProcess(
            argv, code, stdout.decode("utf-8"), stderr.decode("utf-8", errors="replace"),
        )
        remaining()
        return result
    finally:
        child.stdout.close()
        child.stderr.close()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=max(0, deadline - time.monotonic()))


def staging_get_failure(stderr: str) -> str:
    """Classify familiar transport errors without emitting their raw contents."""
    text = stderr.casefold()
    categories = (
        ("AUTH_STOP", ("unauthorized", "provide credentials")),
        ("RBAC_STOP", ("forbidden",)),
        ("TLS_STOP", ("certificate", "x509", "tls handshake")),
        ("DNS_STOP", ("no such host", "server misbehaving")),
        ("TCP_REFUSED", ("connection refused",)),
        ("TIMEOUT", ("timeout", "deadline exceeded")),
        ("ROUTE_STOP", ("no route to host", "network is unreachable")),
    )
    for category, phrases in categories:
        if any(phrase in text for phrase in phrases):
            return category
    return "OTHER_READ_STOP"


def select_staging(kubeconfig: str | None) -> int:
    """Select one existing workstation staging kubeconfig, never the default.

    This read-only admission check is not a rollout approval; callers must
    retain the exact selected file/context and their own operation-specific gates.
    """
    def stop(reason: str) -> int:
        print(f"ERROR: staging selection stopped: {reason}", file=sys.stderr)
        return 1

    if kubeconfig == "":
        return stop("explicit kubeconfig is empty")
    try:
        path = Path(kubeconfig).expanduser() if kubeconfig is not None else (
            Path.home() / ".kube" / "config-sugarkube-staging"
        )
        if ".." in path.parts or any(ord(char) < 32 for char in str(path)):
            raise ValueError("ambiguous path")
        path = Path(os.path.abspath(path))

        def identity() -> tuple[int, int, int, int, int]:
            if path.resolve(strict=True) != path:
                raise ValueError("noncanonical path")
            record = path.stat(follow_symlinks=False)
            if not stat.S_ISREG(record.st_mode) or record.st_size <= 0:
                raise ValueError("not a nonempty regular file")
            return (record.st_dev, record.st_ino, record.st_size,
                    record.st_mtime_ns, record.st_ctime_ns)

        before = identity()
    except (OSError, ValueError, RuntimeError):
        return stop("missing or noncanonical staging kubeconfig; use the existing dedicated file")

    try:
        context = run_staging_kubectl(
            str(path), ["config", "current-context"], timeout=10, stdout_limit=1024,
        )
        if context.returncode != 0 or context.stdout.strip() != STAGING_CONTEXT:
            return stop("current context is not sugar-staging")
        if identity() != before:
            return stop("kubeconfig changed during selection")
        try:
            response = run_staging_kubectl(
                str(path), ["--context", STAGING_CONTEXT, "--request-timeout=10s",
                            "get", "nodes", "-o", "json"], timeout=15, stdout_limit=2_000_000,
            )
        except StagingOutputLimit:
            return stop("node GET: OUTPUT_LIMIT_STOP")
        except subprocess.TimeoutExpired:
            return stop("node GET: TIMEOUT")
        except OSError:
            return stop("node GET: LOCAL_EXEC_STOP")
        if response.returncode != 0:
            return stop(f"node GET: {staging_get_failure(response.stderr)}")
        items = json.loads(response.stdout)["items"]
        if not isinstance(items, list) or len(items) != len(STAGING_NODES):
            return stop("unexpected staging node inventory")
        names = set()
        for item in items:
            metadata = item["metadata"]
            name, labels = metadata["name"], metadata["labels"]
            if name not in STAGING_NODES or name in names or (
                labels.get("sugarkube.cluster") != "sugar"
                or labels.get("sugarkube.env") != "staging"
            ):
                return stop("unexpected staging node identity")
            names.add(name)
        if identity() != before:
            return stop("kubeconfig changed during selection")
    except StagingOutputLimit:
        return stop("context read: OUTPUT_LIMIT_STOP")
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RuntimeError,
            subprocess.TimeoutExpired):
        return stop("staging identity could not be verified")

    # Only the caller-selected local path is printed. Never print kubeconfig
    # contents, node payloads, endpoint details or kubectl error output.
    print(path)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["detect", "assert", "select-staging"])
    parser.add_argument("--kubeconfig")
    parser.add_argument("--env")
    args = parser.parse_args()
    if args.command == "select-staging":
        if args.env is not None:
            parser.error("select-staging does not accept --env")
        return select_staging(args.kubeconfig)
    if args.kubeconfig is None:
        parser.error("--kubeconfig is required")
    kubeconfig = str(Path(args.kubeconfig).expanduser())
    requested = norm_env(args.env) if args.env else None
    if args.command == "assert" and not requested:
        print("ERROR: assert requires --env dev|staging|prod (legacy int normalizes to staging).", file=sys.stderr)
        return 1
    if requested and requested not in VALID_ENVS:
        print("ERROR: env must be one of dev|staging|prod (legacy int normalizes to staging).", file=sys.stderr)
        return 1
    code, detected = load_identity(kubeconfig, requested)
    if code != 0:
        return code
    assert detected is not None
    if args.command == "assert" and requested != detected:
        return fail(f"requested env={requested}, but the connected Kubernetes cluster identifies as env={detected}.\nRefusing to run a mutating command.", requested=requested, detected={detected}, clusters=LAST_DETAILS["clusters"], nodes=LAST_DETAILS["nodes"], kubeconfig=kubeconfig)
    if args.command == "detect":
        context, server = safe_info(kubeconfig)
        clusters = sorted(LAST_DETAILS["clusters"])
        nodes = LAST_DETAILS["nodes"]
        print(f"Environment: {detected}")
        print(f"Cluster: {clusters[0] if clusters else '<none>'}")
        print(f"Nodes: {', '.join(nodes) if nodes else '<none>'}")
        print(f"Context: {context}")
        print(f"Server: {server}")
    else:
        print(detected)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
