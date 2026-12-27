#!/usr/bin/env python3
"""Fail-closed, invocation-bound DSPACE synthetic producer lifecycle."""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import grp
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import stat
import struct
import subprocess
import threading
import time
from pathlib import Path

SHA = re.compile(r"[0-9a-f]{40}")
SHA256 = re.compile(r"[0-9a-f]{64}")
INVOCATION = re.compile(r"[0-9a-f]{32}")
# Keep the exact historical pair readable for retained assets.
PROVIDER_CONTRACT_COORDINATES = {
    "legacy-no-default-provider-v1": ("3.1.1", "22f506e07e0b5abfd0cf756e9c5827c0458fb4b2"),
    "chat-default-provider-v1": ("3.1.0", "027028c029eb8c3bb374c3a18ad651214b329928"),
}
APPROVED_REPOSITORY_IDENTITY = "https://github.com/democratizedspace/dspace.git"
APPROVED_TOKEN_PLACE_ORIGIN = "https://staging.token.place"
APPROVED_TOKEN_PLACE_MODEL = "qwen3-8b-instruct"
SERVICE_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_-]{0,31}")
MAX_RESULT_BYTES = 16 * 1024
MAX_BROWSER_PATH_BYTES = 4096
MAX_CHILD_DIAGNOSTIC_BYTES = 16 * 1024
MAX_CHILD_DIAGNOSTIC_EXCERPT_CHARS = 512
STDERR_DRAIN_GRACE_SECONDS = 0.25
REQUIRED = {
    "runnerRevision",
    "dspaceOrigin",
    "repositoryIdentity",
    "dspaceVersion",
    "dspaceSourceRevision",
    "identityContract",
    "providerConfigContract",
    "provider",
    "tokenPlaceOrigin",
    "tokenPlaceModel",
    "timeoutSeconds",
    "serviceAccount",
    "serviceGroup",
    "runnerRoot",
    "resultRoot",
    "metricPath",
    "metricsConsumer",
    "browserContract",
}
RUNNER_LOCAL = "runner-local-playwright-v1"
SYSTEM_CHROMIUM = "system-chromium-v1"
NODE_EXECUTABLE = "/opt/sugarkube/nodejs/v20.20.2-linux-armv7l/bin/node"
SYSTEM_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
LEGACY_RUNNER_REVISION = "97ab09f13fb098de928a878bf1fe9b8d13032cb5"
LEGACY_RUNNER_MANIFEST_SHA256 = "36fdab33edc0f1ad518a6d3d247a1bd32d233402387ba57493a9386d78ec9301"
CURRENT_CRITICAL_FILES = {
    "scripts/run-remote-chat-smoke.mjs",
    "scripts/remote-chat-smoke-completion.mjs",
    "frontend/e2e/remote-chat-smoke.spec.ts",
    "frontend/playwright.config.ts",
    "frontend/scripts/utils/ensure-playwright-browsers.js",
    "package.json",
    "frontend/package.json",
    "pnpm-workspace.yaml",
    "pnpm-lock.yaml",
}
LEGACY_COMPATIBILITY_FILES = {
    "frontend/playwright.config.ts",
    "frontend/scripts/utils/ensure-playwright-browsers.js",
}
LEGACY_CRITICAL_FILES = CURRENT_CRITICAL_FILES - LEGACY_COMPATIBILITY_FILES


class Invalid(RuntimeError):
    """Bounded validation failure (message contains no input data)."""


def load_config(path: Path, *, retained: bool = False) -> dict:
    value = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(value, dict)
        or value.get("schemaVersion") != 1
        or not REQUIRED <= value.keys()
    ):
        raise Invalid("configuration schema")
    string_keys = REQUIRED - {"timeoutSeconds", "browserContract"}
    if (
        any(not isinstance(value[key], str) for key in string_keys)
        or not isinstance(value["timeoutSeconds"], int)
        or isinstance(value["timeoutSeconds"], bool)
    ):
        raise Invalid("configuration value type")
    if not SHA.fullmatch(value["runnerRevision"]):
        raise Invalid("runner coordinate")
    manifest_sha = value.get("runnerManifestSha256")
    if manifest_sha is not None and (
        not isinstance(manifest_sha, str) or not SHA256.fullmatch(manifest_sha)
    ):
        raise Invalid("runner manifest coordinate")
    if value["repositoryIdentity"] != APPROVED_REPOSITORY_IDENTITY:
        raise Invalid("repository identity")
    if value["tokenPlaceOrigin"] != APPROVED_TOKEN_PLACE_ORIGIN:
        raise Invalid("token.place origin")
    if value["tokenPlaceModel"] != APPROVED_TOKEN_PLACE_MODEL:
        raise Invalid("token.place model")
    if any(
        not SERVICE_IDENTIFIER.fullmatch(value[key]) for key in ("serviceAccount", "serviceGroup")
    ):
        raise Invalid("service identifier")
    if value["identityContract"] != "build-info-v1":
        raise Invalid("identity contract")
    approved = PROVIDER_CONTRACT_COORDINATES.get(value["providerConfigContract"])
    if approved is None:
        raise Invalid("provider contract must be selected explicitly")
    coordinate = (value["dspaceVersion"], value["dspaceSourceRevision"])
    previous = (
        retained
        and value["providerConfigContract"] == "chat-default-provider-v1"
        and coordinate == ("3.1.0", "aaf6ecdbf30248f2ca3877b623e82ba180d3352a")
    )
    if coordinate != approved and not previous:
        raise Invalid("provider contract coordinate")
    if value["provider"] != "token-place" or not 1 <= value["timeoutSeconds"] <= 600:
        raise Invalid("provider or timeout")
    if value["dspaceOrigin"] != "https://staging.democratized.space":
        raise Invalid("DSPACE origin")
    for key in ("runnerRoot", "resultRoot", "metricPath", "metricsConsumer"):
        if not Path(value[key]).is_absolute():
            raise Invalid("configured path")
    browser = value["browserContract"]
    if not isinstance(browser, dict) or browser.get("name") not in (RUNNER_LOCAL, SYSTEM_CHROMIUM):
        raise Invalid("browser contract must be selected explicitly")
    if browser["name"] == RUNNER_LOCAL:
        if set(browser) != {"name"}:
            raise Invalid("runner-local browser contract")
    else:
        required = {
            "name",
            "architecture",
            "launcherPath",
            "launcherRealpath",
            "launcherSha256",
            "executablePath",
            "executableRealpath",
            "executableSha256",
            "owner",
            "group",
            "mode",
            "launcherExecutableRelationship",
        }
        if set(browser) != required or any(not isinstance(browser[key], str) for key in required):
            raise Invalid("system browser contract")
        if (
            browser["architecture"] not in {"aarch64", "x86_64"}
            or browser["launcherExecutableRelationship"] not in {"same-file", "distinct-files"}
            or browser["mode"] != "0755"
            or not SHA256.fullmatch(browser["launcherSha256"])
            or not SHA256.fullmatch(browser["executableSha256"])
            or any(
                not Path(browser[key]).is_absolute()
                for key in (
                    "launcherPath",
                    "launcherRealpath",
                    "executablePath",
                    "executableRealpath",
                )
            )
        ):
            raise Invalid("system browser contract")
    # Retained assets created before the pinned Node contract remain readable for
    # historical inspection. Execution and new installation paths call
    # validate_node_contract() strictly, which fails closed when this key is absent.
    if "nodeContract" not in value:
        return value
    node = value["nodeContract"]
    required_node = {
        "version",
        "architecture",
        "elfClass",
        "endianness",
        "elfMachine",
        "interpreterPath",
        "executablePath",
        "executableRealpath",
        "executableSha256",
        "distributionUrl",
        "archiveSha256",
        "owner",
        "group",
        "mode",
    }
    if (
        not isinstance(node, dict)
        or set(node) != required_node
        or any(
            not isinstance(node[key], str)
            for key in required_node - {"elfClass", "elfMachine"}
        )
        or not isinstance(node["elfClass"], int)
        or isinstance(node["elfClass"], bool)
        or not isinstance(node["elfMachine"], int)
        or isinstance(node["elfMachine"], bool)
        or node["version"] != "20.20.2"
        or node["architecture"] != "armv7l"
        or node["elfClass"] != 32
        or node["endianness"] != "little"
        or node["elfMachine"] != 40
        or node["interpreterPath"] != "/lib/ld-linux-armhf.so.3"
        or node["executablePath"] != NODE_EXECUTABLE
        or node["executableRealpath"] != node["executablePath"]
        or node["distributionUrl"]
        != "https://nodejs.org/dist/v20.20.2/node-v20.20.2-linux-armv7l.tar.xz"
        or node["archiveSha256"]
        != "f704ce75d9a194c30c378049b516000e49612c2f046ac83c7435eb33ec2926f0"
        or node["executableSha256"]
        != "9dcda398973e57977269150896e7ffbc00553169bece0ea06ace0515d967cb54"
        or node["owner"] != "root"
        or node["group"] != "root"
        or node["mode"] != "0755"
    ):
        raise Invalid("Node runtime contract")
    return value


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def normalize_root(root: Path) -> Path:
    """Return an existing real root without dereferencing caller identity."""
    if ".." in root.parts:
        raise Invalid("filesystem source root")
    supplied = Path(os.path.abspath(root))
    try:
        info = supplied.lstat()
        resolved = supplied.resolve(strict=True)
    except (OSError, RuntimeError):
        raise Invalid("filesystem source root") from None
    if not stat.S_ISDIR(info.st_mode) or supplied != resolved:
        raise Invalid("filesystem source root")
    return resolved


def discover_playwright_browser(runner: Path, node_executable: str) -> Path:
    """Return Playwright's executable only when it is runner-local and usable."""
    browser_root = runner / "playwright-browser"
    try:
        browser_root_info = browser_root.lstat()
    except OSError:
        raise Invalid("Playwright browser discovery") from None
    if browser_root.is_symlink() or not stat.S_ISDIR(browser_root_info.st_mode):
        raise Invalid("Playwright browser discovery")
    completed = subprocess.run(
        [
            node_executable,
            "-e",
            "const {chromium}=require('@playwright/test');"
            "const p=chromium.executablePath();"
            f"if(typeof p!=='string'||Buffer.byteLength(p)>{MAX_BROWSER_PATH_BYTES})"
            "process.exit(2);"
            "process.stdout.write(p);",
        ],
        cwd=runner / "frontend",
        env={"PLAYWRIGHT_BROWSERS_PATH": str(browser_root)},
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    output = completed.stdout
    if not isinstance(output, bytes) or not output or len(output) > MAX_BROWSER_PATH_BYTES:
        raise Invalid("Playwright browser discovery")
    try:
        discovered = Path(output.decode("utf-8"))
        if not discovered.is_absolute():
            raise Invalid("Playwright browser discovery")
        resolved_root = browser_root.resolve(strict=True)
        resolved = discovered.resolve(strict=True)
        resolved.relative_to(resolved_root)
    except Invalid:
        raise
    except (OSError, UnicodeError, ValueError):
        raise Invalid("Playwright browser discovery") from None
    info = discovered.lstat()
    if (
        discovered.is_symlink()
        or not stat.S_ISREG(info.st_mode)
        or not os.access(discovered, os.X_OK)
    ):
        raise Invalid("Playwright browser discovery")
    return resolved


def _rooted(root: Path, absolute: str) -> Path:
    coordinate = Path(absolute)
    if not coordinate.is_absolute() or ".." in coordinate.parts:
        raise Invalid("rooted coordinate")
    return root / coordinate.relative_to("/")


def node_service_identity(config: dict, root: Path) -> tuple[int, int]:
    """Resolve the service identity, using the root group for private rehearsals."""
    if root != Path("/"):
        return -1, root.stat().st_gid
    try:
        account = pwd.getpwnam(config["serviceAccount"])
        group = grp.getgrnam(config["serviceGroup"])
    except KeyError:
        raise Invalid("Node runtime provenance") from None
    return account.pw_uid, group.gr_gid


def validate_node_ancestors(
    config: dict,
    root: Path,
    path: Path,
    *,
    allow_missing: bool = False,
) -> None:
    """Require confined, root-controlled ancestors traversable by the service."""
    expected_uid, expected_gid = (0, 0) if root == Path("/") else (
        root.stat().st_uid,
        root.stat().st_gid,
    )
    service_uid, service_gid = node_service_identity(config, root)
    try:
        path.relative_to(root)
        parents = []
        parent = path.parent
        while True:
            parents.append(parent)
            if parent == root:
                break
            parent = parent.parent
    except ValueError:
        raise Invalid("Node runtime provenance") from None
    try:
        for parent in parents:
            try:
                info = parent.lstat()
            except FileNotFoundError:
                if allow_missing:
                    continue
                raise
            execute_bit = (
                stat.S_IXUSR
                if info.st_uid == service_uid
                else stat.S_IXGRP if info.st_gid == service_gid else stat.S_IXOTH
            )
            if (
                stat.S_ISLNK(info.st_mode)
                or not stat.S_ISDIR(info.st_mode)
                or info.st_uid != expected_uid
                or info.st_gid != expected_gid
                or info.st_mode & 0o022
                or not info.st_mode & execute_bit
            ):
                raise Invalid("Node runtime provenance")
    except OSError:
        raise Invalid("Node runtime provenance") from None


def validate_elf_contract(path: Path, contract: dict, *, require_interpreter: bool) -> str | None:
    """Parse bounded ELF metadata and return its sole dynamic interpreter."""
    try:
        size = path.stat().st_size
        with path.open("rb") as stream:
            header = stream.read(64)
            if len(header) < 52 or header[:4] != b"\x7fELF":
                raise Invalid("Node ELF contract")
            elf_class = {1: 32, 2: 64}.get(header[4])
            byte_order = {1: "little", 2: "big"}.get(header[5])
            if elf_class != contract["elfClass"] or byte_order != contract["endianness"]:
                raise Invalid("Node ELF contract")
            prefix = "<" if byte_order == "little" else ">"
            machine = struct.unpack_from(prefix + "H", header, 18)[0]
            if machine != contract["elfMachine"]:
                raise Invalid("Node ELF contract")
            if elf_class == 32:
                phoff = struct.unpack_from(prefix + "I", header, 28)[0]
                phentsize, phnum = struct.unpack_from(prefix + "HH", header, 42)
                minimum_entry, offset_field, filesz_field = 32, 4, 16
                integer = "I"
            else:
                phoff = struct.unpack_from(prefix + "Q", header, 32)[0]
                phentsize, phnum = struct.unpack_from(prefix + "HH", header, 54)
                minimum_entry, offset_field, filesz_field = 56, 8, 32
                integer = "Q"
            if phnum == 0 or phentsize < minimum_entry or phoff > size:
                raise Invalid("Node ELF program headers")
            table_size = phentsize * phnum
            if table_size > size - phoff:
                raise Invalid("Node ELF program headers")
            stream.seek(phoff)
            entries = stream.read(table_size)
            interpreters = []
            for index in range(phnum):
                entry = entries[index * phentsize : (index + 1) * phentsize]
                if struct.unpack_from(prefix + "I", entry)[0] != 3:  # PT_INTERP
                    continue
                offset = struct.unpack_from(prefix + integer, entry, offset_field)[0]
                length = struct.unpack_from(prefix + integer, entry, filesz_field)[0]
                if length < 2 or offset > size or length > size - offset:
                    raise Invalid("Node ELF interpreter")
                position = stream.tell()
                stream.seek(offset)
                raw = stream.read(length)
                stream.seek(position)
                if len(raw) != length or not raw.endswith(b"\0") or b"\0" in raw[:-1]:
                    raise Invalid("Node ELF interpreter")
                try:
                    interpreter = raw[:-1].decode("utf-8")
                except UnicodeDecodeError:
                    raise Invalid("Node ELF interpreter") from None
                if not Path(interpreter).is_absolute() or ".." in Path(interpreter).parts:
                    raise Invalid("Node ELF interpreter")
                interpreters.append(interpreter)
    except Invalid:
        raise
    except (OSError, KeyError, struct.error, OverflowError):
        raise Invalid("Node ELF contract") from None
    if require_interpreter:
        if len(interpreters) != 1 or interpreters[0] != contract["interpreterPath"]:
            raise Invalid("Node ELF interpreter")
        return interpreters[0]
    if interpreters:
        raise Invalid("Node ELF interpreter")
    return None


def validate_node_interpreter(config: dict, root: Path) -> None:
    """Validate the contracted userspace loader inside the selected root."""
    contract = config["nodeContract"]
    interpreter = _rooted(root, contract["interpreterPath"])
    try:
        root_info = root.lstat()
    except OSError:
        raise Invalid("Node runtime provenance") from None
    expected_uid, expected_gid = (0, 0) if root == Path("/") else (
        root_info.st_uid,
        root_info.st_gid,
    )
    if (
        stat.S_ISLNK(root_info.st_mode)
        or not stat.S_ISDIR(root_info.st_mode)
        or root_info.st_uid != expected_uid
        or root_info.st_gid != expected_gid
        or root_info.st_mode & 0o022
    ):
        raise Invalid("Node runtime provenance")
    service_uid, service_gid = node_service_identity(config, root)
    root_execute_bit = (
        stat.S_IXUSR
        if root_info.st_uid == service_uid
        else stat.S_IXGRP if root_info.st_gid == service_gid else stat.S_IXOTH
    )
    if not root_info.st_mode & root_execute_bit:
        raise Invalid("Node runtime provenance")
    pending = list(interpreter.relative_to(root).parts)
    current = root
    symlink_hops = 0
    seen_links: set[Path] = set()
    try:
        while pending:
            component = pending.pop(0)
            if component in ("", "."):
                continue
            if component == "..":
                if current == root:
                    raise Invalid("Node runtime provenance")
                current = current.parent
                continue
            candidate = current / component
            info = candidate.lstat()
            if stat.S_ISLNK(info.st_mode):
                symlink_hops += 1
                if (
                    symlink_hops > 40
                    or candidate in seen_links
                    or info.st_uid != expected_uid
                    or info.st_gid != expected_gid
                ):
                    raise Invalid("Node runtime provenance")
                seen_links.add(candidate)
                target = Path(os.readlink(candidate))
                if target.is_absolute():
                    current = root
                    pending = list(target.parts[1:]) + pending
                else:
                    pending = list(target.parts) + pending
                continue
            if pending:
                execute_bit = (
                    stat.S_IXUSR
                    if info.st_uid == service_uid
                    else stat.S_IXGRP if info.st_gid == service_gid else stat.S_IXOTH
                )
                if (
                    not stat.S_ISDIR(info.st_mode)
                    or info.st_uid != expected_uid
                    or info.st_gid != expected_gid
                    or info.st_mode & 0o022
                    or not info.st_mode & execute_bit
                ):
                    raise Invalid("Node runtime provenance")
            current = candidate
        resolved = current
        resolved.relative_to(root)
        target_info = resolved.lstat()
    except Invalid:
        raise
    except (OSError, ValueError, RuntimeError):
        raise Invalid("Node runtime provenance") from None
    execute_bit = (
        stat.S_IXUSR
        if target_info.st_uid == service_uid
        else stat.S_IXGRP if target_info.st_gid == service_gid else stat.S_IXOTH
    )
    if (
        not stat.S_ISREG(target_info.st_mode)
        or target_info.st_uid != expected_uid
        or target_info.st_gid != expected_gid
        or target_info.st_mode & 0o022
        or not target_info.st_mode & execute_bit
    ):
        raise Invalid("Node runtime provenance")
    validate_elf_contract(resolved, contract, require_interpreter=False)


def validate_node_contract(
    config: dict, root: Path = Path("/"), *, allow_legacy_missing: bool = False
) -> dict | None:
    """Validate the pinned root-controlled native Node executable without running it."""
    if allow_legacy_missing and "nodeContract" not in config:
        return None
    contract = config.get("nodeContract")
    if not isinstance(contract, dict):
        raise Invalid("Node runtime contract")
    root = normalize_root(root)
    path = _rooted(root, contract["executablePath"])
    if contract["executablePath"].startswith("/home/"):
        raise Invalid("Node runtime provenance")
    try:
        info = path.lstat()
        resolved = path.resolve(strict=True)
        resolved.relative_to(root)
    except (OSError, KeyError, ValueError, RuntimeError):
        raise Invalid("Node runtime provenance") from None
    expected = _rooted(root, contract["executableRealpath"])
    expected_uid, expected_gid = (0, 0) if root == Path("/") else (
        root.stat().st_uid,
        root.stat().st_gid,
    )
    service_uid, service_gid = node_service_identity(config, root)
    execute_bit = (
        stat.S_IXUSR
        if info.st_uid == service_uid
        else stat.S_IXGRP if info.st_gid == service_gid else stat.S_IXOTH
    )
    if (
        path.is_symlink()
        or not stat.S_ISREG(info.st_mode)
        or info.st_nlink != 1
        or not info.st_mode & execute_bit
        or resolved != expected
        or info.st_uid != expected_uid
        or info.st_gid != expected_gid
        or f"{stat.S_IMODE(info.st_mode):04o}" != contract["mode"]
    ):
        raise Invalid("Node runtime provenance")
    validate_node_ancestors(config, root, path)
    interpreter = validate_elf_contract(resolved, contract, require_interpreter=True)
    if sha256(resolved) != contract["executableSha256"]:
        raise Invalid("Node runtime provenance")
    if interpreter != contract["interpreterPath"]:
        raise Invalid("Node ELF interpreter")
    validate_node_interpreter(config, root)
    return dict(contract)


def validate_browser_contract(
    config: dict,
    runner: Path,
    root: Path = Path("/"),
    node_executable: str | None = NODE_EXECUTABLE,
) -> dict:
    """Validate and describe the explicitly selected browser without fallback."""
    contract = config["browserContract"]
    if contract["name"] == RUNNER_LOCAL:
        if node_executable is None:
            raise Invalid("validated Node coordinate")
        executable = discover_playwright_browser(runner, node_executable)
        return {
            "name": RUNNER_LOCAL,
            "architecture": platform.machine(),
            "executablePath": str(executable.relative_to(runner)),
            "executableSha256": sha256(executable),
        }
    if contract["name"] != SYSTEM_CHROMIUM or platform.machine() != contract["architecture"]:
        raise Invalid("browser architecture or contract")
    root = normalize_root(root)
    validated = []
    for prefix in ("launcher", "executable"):
        configured = contract[f"{prefix}Path"]
        path = _rooted(root, configured)
        try:
            info = path.lstat()
            resolved = path.resolve(strict=True)
            resolved.relative_to(root)
            owner = pwd.getpwuid(info.st_uid).pw_name
            group = grp.getgrgid(info.st_gid).gr_name
        except (OSError, KeyError, ValueError):
            raise Invalid("system browser provenance") from None
        expected_realpath = _rooted(root, contract[f"{prefix}Realpath"])
        if (
            path.is_symlink()
            or not stat.S_ISREG(info.st_mode)
            or not os.access(path, os.X_OK)
            or resolved != expected_realpath
            or sha256(path) != contract[f"{prefix}Sha256"]
            or owner != contract["owner"]
            or group != contract["group"]
            or f"{stat.S_IMODE(info.st_mode):04o}" != contract["mode"]
        ):
            raise Invalid("system browser provenance")
        validated.append(resolved)
    same = validated[0].samefile(validated[1])
    if same != (contract["launcherExecutableRelationship"] == "same-file"):
        raise Invalid("system browser provenance relationship")
    return {
        "name": SYSTEM_CHROMIUM,
        "architecture": contract["architecture"],
        "launcherPath": contract["launcherPath"],
        "launcherRealpath": contract["launcherRealpath"],
        "launcherSha256": contract["launcherSha256"],
        "executablePath": contract["executablePath"],
        "executableRealpath": contract["executableRealpath"],
        "executableSha256": contract["executableSha256"],
        "owner": contract["owner"],
        "group": contract["group"],
        "mode": contract["mode"],
        "launcherExecutableRelationship": contract["launcherExecutableRelationship"],
    }


def runner_storage_identity(config: dict) -> str:
    """Return the immutable storage identity, separate from the Git revision."""
    revision = config["runnerRevision"]
    manifest_sha = config.get("runnerManifestSha256")
    return revision if manifest_sha is None else f"{revision}-{manifest_sha}"


def validate_runner(config: dict, node_executable: str | None = NODE_EXECUTABLE) -> Path:
    configured_root = Path(config["runnerRoot"])
    if not configured_root.is_absolute() or ".." in configured_root.parts:
        raise Invalid("runner path")
    runner_root = normalize_root(configured_root)
    derived_identity = runner_storage_identity(config)
    storage_identity = config.get("_runnerStorageIdentity", derived_identity)
    if (
        not isinstance(storage_identity, str)
        or Path(storage_identity).parts != (storage_identity,)
        or storage_identity != derived_identity
    ):
        raise Invalid("runner storage identity")
    runner = runner_root / storage_identity
    try:
        runner_info = runner.lstat()
        resolved_runner = runner.resolve(strict=True)
        resolved_runner.relative_to(runner_root)
    except (OSError, RuntimeError, ValueError):
        raise Invalid("runner path") from None
    if (
        not stat.S_ISDIR(runner_info.st_mode)
        or runner.is_symlink()
        or runner != resolved_runner
        or runner.parent != runner_root
    ):
        raise Invalid("runner path")
    runner = resolved_runner
    manifest_path = runner / "sugarkube-runner-manifest.json"
    try:
        manifest_info = manifest_path.lstat()
    except OSError:
        raise Invalid("runner manifest file") from None
    if manifest_path.is_symlink() or not stat.S_ISREG(manifest_info.st_mode):
        raise Invalid("runner manifest file")
    expected_manifest_sha = config.get("runnerManifestSha256")
    actual_manifest_sha = sha256(manifest_path)
    legacy_contract = expected_manifest_sha is None
    if legacy_contract:
        if (
            config["runnerRevision"] != LEGACY_RUNNER_REVISION
            or storage_identity != LEGACY_RUNNER_REVISION
            or actual_manifest_sha != LEGACY_RUNNER_MANIFEST_SHA256
        ):
            raise Invalid("legacy runner manifest coordinate")
    elif actual_manifest_sha != expected_manifest_sha:
        raise Invalid("runner manifest digest")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    files = manifest.get("files")
    browser_relative = manifest.get("playwrightBrowserExecutable")
    if (
        manifest.get("schemaVersion") != 1
        or not isinstance(files, dict)
        or not files
        or manifest.get("runnerRevision") != config["runnerRevision"]
        or manifest.get("repositoryIdentity") != config["repositoryIdentity"]
        or manifest.get("browserContract") != config["browserContract"]
    ):
        raise Invalid("wrapper/config coordinate mismatch")
    for relative, expected in files.items():
        if not isinstance(relative, str) or not isinstance(expected, str):
            raise Invalid("critical file manifest")
        relative_path = Path(relative)
        if (
            relative_path.is_absolute()
            or ".." in relative_path.parts
            or not SHA256.fullmatch(expected)
        ):
            raise Invalid("critical file manifest")
    if (legacy_contract and set(files) != LEGACY_CRITICAL_FILES) or (
        not legacy_contract and not CURRENT_CRITICAL_FILES <= files.keys()
    ):
        raise Invalid("critical file manifest")
    if config["browserContract"]["name"] == RUNNER_LOCAL:
        if not isinstance(browser_relative, str):
            raise Invalid("Playwright browser manifest")
        browser_path = Path(browser_relative)
        if (
            browser_path.is_absolute()
            or ".." in browser_path.parts
            or not browser_path.parts
            or browser_path.parts[0] != "playwright-browser"
            or browser_relative not in files
        ):
            raise Invalid("Playwright browser manifest")
    elif browser_relative is not None:
        raise Invalid("system browser manifest")
    git_metadata = runner / ".git"
    if git_metadata.is_symlink() or not git_metadata.is_dir():
        raise Invalid("complete Git metadata")
    git_environment = {
        key: value for key, value in os.environ.items() if not key.startswith("GIT_")
    }
    git_environment.update(
        {
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_CONFIG_COUNT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_NO_REPLACE_OBJECTS": "1",
        }
    )

    def runner_git(*arguments: str) -> subprocess.CompletedProcess[str]:
        """Run read-only Git with trust scoped to this exact validated runner."""
        return subprocess.run(
            ["git", "-c", f"safe.directory={runner}", "-C", str(runner), *arguments],
            env=git_environment,
            capture_output=True,
            text=True,
            check=True,
        )

    def runner_git_bytes(*arguments: str) -> bytes:
        """Read an exact tracked blob using the same invocation-local trust boundary."""
        return subprocess.run(
            ["git", "-c", f"safe.directory={runner}", "-C", str(runner), *arguments],
            env=git_environment,
            capture_output=True,
            check=True,
        ).stdout

    if runner_git("rev-parse", "HEAD").stdout.strip() != config["runnerRevision"]:
        raise Invalid("runner HEAD")
    if runner_git("status", "--porcelain", "--untracked-files=no").stdout:
        raise Invalid("runner tracked state")
    if (runner / ".git/objects/info/alternates").exists():
        raise Invalid("external object store")
    if runner_git("rev-parse", "--is-shallow-repository").stdout.strip() != "false":
        raise Invalid("shallow repository")
    runner_git("fsck", "--full")
    for relative, expected in files.items():
        target = runner / relative
        if target.is_symlink() or not target.is_file() or sha256(target) != expected:
            raise Invalid("critical file hash")
    if legacy_contract:
        for relative in LEGACY_COMPATIBILITY_FILES:
            target = runner / relative
            try:
                entry = runner_git_bytes("ls-tree", "-z", "HEAD", "--", relative)
                metadata, separator, tracked_path = entry.partition(b"\t")
                fields = metadata.split()
                if (
                    separator != b"\t"
                    or tracked_path != os.fsencode(relative) + b"\0"
                    or len(fields) != 3
                    or fields[0] not in {b"100644", b"100755"}
                    or fields[1] != b"blob"
                    or not SHA.fullmatch(fields[2].decode("ascii"))
                ):
                    raise Invalid("legacy compatibility file")
                tracked_contents = runner_git_bytes("cat-file", "blob", fields[2].decode("ascii"))
            except (OSError, UnicodeError, subprocess.CalledProcessError):
                raise Invalid("legacy compatibility file") from None
            if (
                target.is_symlink()
                or not target.is_file()
                or target.read_bytes() != tracked_contents
            ):
                raise Invalid("legacy compatibility file")
    if not (runner / "node_modules/.pnpm").is_dir():
        raise Invalid("root pnpm store")
    cli = runner / "frontend/node_modules/.bin/playwright"
    if not cli.is_file() or not os.access(cli, os.X_OK):
        raise Invalid("Playwright CLI")
    entrypoint = runner / "scripts/run-remote-chat-smoke.mjs"
    if not entrypoint.is_file():
        raise Invalid("runner entrypoint")
    if config["browserContract"]["name"] == RUNNER_LOCAL:
        if node_executable is None:
            raise Invalid("validated Node coordinate")
        discovered = discover_playwright_browser(runner, node_executable)
        if discovered != (runner / browser_relative).resolve(strict=True):
            raise Invalid("Playwright browser manifest")
    return runner


def validate_dir(path: Path, uid: int, gid: int, mode: int) -> None:
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or (info.st_uid, info.st_gid, stat.S_IMODE(info.st_mode)) != (
        uid,
        gid,
        mode,
    ):
        raise Invalid("ownership or mode")


def read_result(path: Path, uid: int, gid: int) -> dict:
    flags = os.O_RDONLY | os.O_CLOEXEC
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags)
    try:
        info = os.fstat(descriptor)
        if (
            not stat.S_ISREG(info.st_mode)
            or (
                info.st_uid,
                info.st_gid,
                stat.S_IMODE(info.st_mode),
            )
            != (uid, gid, 0o600)
            or info.st_nlink != 1
        ):
            raise Invalid("current result provenance")
        if info.st_size > MAX_RESULT_BYTES:
            raise Invalid("current result size")
        contents = os.read(descriptor, MAX_RESULT_BYTES + 1)
        if len(contents) > MAX_RESULT_BYTES:
            raise Invalid("current result size")
        try:
            return json.loads(contents.decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError):
            raise Invalid("current result contract") from None
    finally:
        os.close(descriptor)


def cleanup_invocation(invocation_dir: Path) -> None:
    """Remove only direct children of this invocation, without following links."""
    try:
        entries = list(os.scandir(invocation_dir))
    except OSError:
        return
    for entry in entries:
        try:
            if entry.is_dir(follow_symlinks=False):
                os.rmdir(entry.path)
            else:
                os.unlink(entry.path)
        except OSError:
            pass
    try:
        invocation_dir.rmdir()
    except OSError:
        pass


def classify_missing_result(stderr: bytes, child_status: int, metadata: dict) -> tuple[str, dict]:
    """Classify a missing result and retain only bounded, sanitized child evidence."""
    text = stderr.decode("utf-8", errors="replace").lower()
    node_launch_failure = (
        child_status == 1
        and metadata.get("stderrCaptureComplete") is True
        and metadata.get("stderrTruncated") is False
        and re.fullmatch(
            rb"runuser: failed to execute (?:/usr/bin/node|"
            rb"/opt/sugarkube/nodejs/v20\.20\.2-linux-armv7l/bin/node): "
            rb"(?:No such file or directory|Permission denied)\r?\n?",
            stderr,
        )
        is not None
    )
    if node_launch_failure:
        classification = "node-executable-launch-failure"
    elif any(
        marker in text
        for marker in (
            "executable doesn't exist",
            "browsertype.launch: failed to launch",
            "browser.launch: failed to launch",
        )
    ):
        classification = "browser-executable-launch-failure"
    elif any(
        marker in text
        for marker in (
            "error loading config",
            "configuration file",
            "playwright.config",
            "unknown project",
        )
    ):
        classification = "playwright-configuration-failure"
    elif "result publication failed" in text:
        classification = "completion-publisher-failure"
    elif child_status == 0:
        classification = "current-result-missing-after-child-success"
    elif "journey completion was not confirmed" in text:
        classification = "test-failure-before-completion-publication"
    else:
        classification = "current-result-missing-after-child-failure"
    return classification, {**metadata, "stderrExcerpt": sanitized_diagnostic_excerpt(stderr)}


def sanitized_diagnostic_excerpt(stderr: bytes) -> str:
    """Map child stderr to a fixed allowlist of credential-free diagnostics."""
    text = stderr.decode("utf-8", errors="replace")
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "?", text)
    text = " ".join(text.split())
    if not text:
        return ""
    lowered = text.lower()
    if re.fullmatch(
        r"runuser: failed to execute (?:/usr/bin/node|"
        r"/opt/sugarkube/nodejs/v20\.20\.2-linux-armv7l/bin/node): "
        r"(?:no such file or directory|permission denied)",
        text,
        flags=re.IGNORECASE,
    ):
        return "[node-executable-launch-diagnostic]"
    allowlisted = (
        (
            (
                "executable doesn't exist",
                "browsertype.launch: failed to launch",
                "browser.launch: failed to launch",
            ),
            "[browser-executable-launch-diagnostic]",
        ),
        (
            ("error loading config", "configuration file", "playwright.config", "unknown project"),
            "[playwright-configuration-diagnostic]",
        ),
        (("result publication failed",), "[completion-publisher-diagnostic]"),
        (("journey completion was not confirmed",), "[journey-incomplete-diagnostic]"),
    )
    for markers, diagnostic in allowlisted:
        if any(marker in lowered for marker in markers):
            return diagnostic
    return "[redacted-unrecognized-diagnostic]"


def sanitized_reporter_diagnostic(stdout: bytes) -> str:
    """Return a fixed, advisory category from Playwright failure headings, never raw output."""
    text = stdout.decode("utf-8", errors="replace")
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    labels = {
        "identity": "[playwright-identity-diagnostic]",
        "routing/configuration": "[playwright-routing-diagnostic]",
        "hydration": "[playwright-hydration-diagnostic]",
        "provider availability": "[playwright-provider-diagnostic]",
        "secret-safety": "[playwright-secret-safety-diagnostic]",
    }
    # Fixed static assertions and titles from the remote Chat smoke contract.
    # Do not emit assertion arguments, received values, or unrecognized titles.
    routing_assertions = {
        "routing/configuration: /chat origin drift": "chat-origin",
        "routing/configuration: /build-info.json origin drift": "identity-origin",
        "routing/configuration: /build-meta.json origin drift": "identity-origin",
        "routing/configuration: /config.json origin drift": "config-origin",
        "routing/configuration: default provider drift": "default-provider",
        "LIVE_DEFAULT_PROVIDER_DISAGREEMENT": "default-provider",
        "routing/configuration: token.place configured origin drift": "config-origin",
        "routing/configuration: token.place configured model drift": "config-model",
        "routing/configuration: token.place origin drift": "relay-origin",
        "routing/configuration: token.place model drift": "relay-model",
        "routing/configuration: encrypted dispatch model drift": "relay-model",
        "routing/configuration: encrypted dispatch could not be verified": "relay-dispatch",
        "routing/configuration: token.place reservation identity missing": "relay-reservation",
        "routing/configuration: token.place reservation handoff mismatch": "relay-reservation",
        "routing/configuration: blocked unmatched provider transport": "relay-transport",
        "routing/configuration: unexpected token.place proxy operation": "relay-transport",
        "routing/configuration: unexpected chat proxy request": "relay-transport",
        "routing/configuration: OpenAI key gate": "openai-key-gate",
    }
    routing_titles = {
        "routing/configuration and submission: approved default journey": "default-journey",
        "routing/configuration: OpenAI remains discoverable and key-gated": "openai-key-gate",
    }
    # A numbered failure heading or explicit Error: prefix is evidence of a
    # failure; the ordinary progress list also contains the same test titles.
    categories = set()
    assertions = set()
    titles = set()
    ambiguous_routing = False
    heading_count = 0
    assertion_before_heading = False
    for line in text.splitlines():
        stripped = line.strip()
        assertion = None
        title = None
        if stripped.startswith("Error:"):
            assertion = routing_assertions.get(stripped.removeprefix("Error:").strip())
            if assertion is not None:
                categories.add(labels["routing/configuration"])
                assertions.add(assertion)
                if heading_count == 0:
                    assertion_before_heading = True
        if re.match(r"^\d+\)\s+\[chromium\]", stripped):
            heading_count += 1
            # List reporters can append terminal-width horizontal padding.
            heading = re.sub(r"[ \t─]+$", "", stripped.rsplit("›", 1)[-1].lstrip())
            title = routing_titles.get(heading)
            if title is not None:
                categories.add(labels["routing/configuration"])
                titles.add(title)
            elif heading.startswith("routing/configuration and submission:"):
                categories.add(labels["routing/configuration"])
                ambiguous_routing = True
        match = re.match(
            r"^\s*(?:Error:\s*|\d+\)\s+\[chromium\].*?›\s*)"
            r"(identity|routing/configuration|hydration|provider availability|secret-safety):",
            line,
        )
        if match:
            categories.add(labels[match.group(1)])
            if match.group(1) == "routing/configuration" and assertion is None and title is None:
                # Unrecognized routing evidence can come from another failed
                # assertion or attempt. It must not be hidden by a known detail.
                ambiguous_routing = True
    if len(categories) == 1:
        category = next(iter(categories))
        multiple_failures = heading_count > 1 or bool(
            re.search(r"(?m)^\s*(?:[2-9]|[1-9]\d+) failed(?:\s|$)", text)
        )
        if (
            category == labels["routing/configuration"]
            and not ambiguous_routing
            and not multiple_failures
            and not (heading_count and assertion_before_heading)
        ):
            # A tail can start in an earlier failure section. An exact
            # assertion outranks a title only when its heading precedes it.
            if len(titles) <= 1 and len(assertions) == 1:
                return f"[playwright-routing-{next(iter(assertions))}-diagnostic]"
            if not assertions and len(titles) == 1:
                return f"[playwright-routing-{next(iter(titles))}-diagnostic]"
        return category
    if categories or re.search(r"(?m)^\s*\d+ failed(?:\s|$)", text):
        return "[playwright-reporter-failure-diagnostic]"
    return ""


class BoundedDiagnosticStream:
    """Drain a child pipe while retaining only a fixed prefix or suffix in memory."""

    def __init__(self, *, tail: bool = False) -> None:
        self.read_fd, self.write_fd = os.pipe()
        self.captured = bytearray()
        self.digest = hashlib.sha256()
        self.count = 0
        self.lock = threading.Lock()
        self.tail = tail
        self.reader = threading.Thread(target=self.drain, daemon=True)
        self.reader.start()

    def drain(self) -> None:
        with os.fdopen(self.read_fd, "rb", closefd=True) as stream:
            for block in iter(lambda: stream.read(8192), b""):
                with self.lock:
                    self.count += len(block)
                    self.digest.update(block)
                    if self.tail:
                        self.captured.extend(block)
                        del self.captured[:-MAX_CHILD_DIAGNOSTIC_BYTES]
                    else:
                        remaining = MAX_CHILD_DIAGNOSTIC_BYTES - len(self.captured)
                        if remaining > 0:
                            self.captured.extend(block[:remaining])

    def snapshot(self, prefix: str) -> tuple[bytes, dict]:
        self.reader.join(STDERR_DRAIN_GRACE_SECONDS)
        with self.lock:
            return bytes(self.captured), {
                f"{prefix}Bytes": self.count,
                f"{prefix}Sha256": self.digest.hexdigest(),
                f"{prefix}Truncated": self.count > MAX_CHILD_DIAGNOSTIC_BYTES,
                f"{prefix}CaptureComplete": not self.reader.is_alive(),
            }


def bounded_stderr_run(
    argv: list[str], *, capture_stdout: bool = False, **kwargs
) -> tuple[subprocess.CompletedProcess, bytes, dict]:
    """Drain child stderr and optionally reporter stdout, never logging raw bytes."""
    stderr = BoundedDiagnosticStream()
    stdout = None
    timeout_error = None
    with contextlib.ExitStack() as stack:
        error_stream = stack.enter_context(os.fdopen(stderr.write_fd, "wb", closefd=True))
        if capture_stdout:
            # The reporter prints failure details at the end of its output.
            # Keep only a bounded suffix, never an artifact or raw transcript.
            stdout = BoundedDiagnosticStream(tail=True)
            kwargs["stdout"] = stack.enter_context(os.fdopen(stdout.write_fd, "wb", closefd=True))
        try:
            completed = subprocess.run(argv, stderr=error_stream, **kwargs)
        except subprocess.TimeoutExpired as error:
            timeout_error = error
    captured, metadata = stderr.snapshot("stderr")
    if stdout is not None:
        reporter, reporter_metadata = stdout.snapshot("stdout")
        # Record only the fixed category, not stdout contents, URLs or credentials.
        if reporter_metadata["stdoutCaptureComplete"]:
            if reporter_metadata["stdoutTruncated"]:
                # The first retained line may be partial.
                reporter = reporter.partition(b"\n")[2]
            category = sanitized_reporter_diagnostic(reporter)
            if category:
                metadata["stdoutDiagnostic"] = category
    if timeout_error is not None:
        timeout_error.bounded_stderr = captured
        timeout_error.diagnostic_metadata = metadata
        raise timeout_error
    return completed, captured, metadata


def archive_classification(
    root: Path, invocation: str, classification: str, metadata: dict
) -> None:
    """Atomically replace the single bounded classification record."""
    path = root / "latest-classification.json"
    payload = {
        "schemaVersion": 1,
        "invocation": invocation,
        "classification": classification,
        **metadata,
    }
    temporary = root / f".latest-classification-{invocation}.tmp"
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            os.chmod(temporary, 0o600)
            json.dump(payload, stream, sort_keys=True, separators=(",", ":"))
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def launcher_termination_metadata(returncode: int) -> dict:
    """Retain runuser's opaque status without attributing it to its child."""
    return {"launcherSource": "runuser", "launcherStatus": returncode}


def run(config: dict) -> int:
    invocation = os.environ.get("INVOCATION_ID", "")
    if not INVOCATION.fullmatch(invocation):
        raise Invalid("systemd invocation identity")
    account = pwd.getpwnam(config["serviceAccount"])
    group = grp.getgrnam(config["serviceGroup"])
    if account.pw_gid != group.gr_gid:
        raise Invalid("service account/group")
    for executable in ("/usr/bin/python3", "git", "runuser", config["metricsConsumer"]):
        resolved = executable if Path(executable).is_absolute() else shutil.which(executable)
        if not resolved or not Path(resolved).is_file() or not os.access(resolved, os.X_OK):
            raise Invalid("required executable")
    node = validate_node_contract(config)
    runner = validate_runner(config, node["executablePath"])
    browser = validate_browser_contract(config, runner, node_executable=node["executablePath"])
    if (
        browser
        != json.loads((runner / "sugarkube-runner-manifest.json").read_text())["browserProvenance"]
    ):
        raise Invalid("runner browser provenance")
    root = Path(config["resultRoot"])
    validate_dir(root, 0, account.pw_gid, 0o710)
    invocation_dir = root / f"uid-{account.pw_uid}-{invocation}"
    with (root / ".lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise Invalid("overlapping execution") from error
        if os.path.lexists(invocation_dir):
            raise Invalid("pre-existing invocation path")
        invocation_dir.mkdir(mode=0o770)
        try:
            os.chown(invocation_dir, 0, account.pw_gid)
            os.chmod(invocation_dir, 0o770)
            validate_dir(invocation_dir, 0, account.pw_gid, 0o770)
            result = invocation_dir / "result.json"
            started = int(time.time())
            argv = [
                node["executablePath"],
                str(runner / "scripts/run-remote-chat-smoke.mjs"),
                "--base-url",
                config["dspaceOrigin"],
                "--expected-version",
                config["dspaceVersion"],
                "--expected-revision",
                config["dspaceSourceRevision"],
                "--identity-contract",
                config["identityContract"],
                "--provider-config-contract",
                config["providerConfigContract"],
                "--expected-provider",
                config["provider"],
                "--expected-token-place-origin",
                config["tokenPlaceOrigin"],
                "--expected-token-place-model",
                config["tokenPlaceModel"],
                "--result-file",
                str(result),
                "--runner-revision",
                config["runnerRevision"],
            ]
            try:
                # Revalidate immediately before launch so drift cannot produce a current result.
                node = validate_node_contract(config)
                argv[0] = node["executablePath"]
                browser = validate_browser_contract(
                    config, runner, node_executable=node["executablePath"]
                )
                child_env = {
                    "HOME": account.pw_dir,
                    "LANG": "C.UTF-8",
                    "LC_ALL": "C.UTF-8",
                    "LOGNAME": account.pw_name,
                    "PATH": f"{Path(node['executablePath']).parent}:{SYSTEM_PATH}",
                    "USER": account.pw_name,
                    "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1",
                }
                if browser["name"] == RUNNER_LOCAL:
                    child_env["PLAYWRIGHT_BROWSERS_PATH"] = str(runner / "playwright-browser")
                else:
                    child_env["PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH"] = browser["executablePath"]
                try:
                    completed, child_diagnostic, diagnostic_metadata = bounded_stderr_run(
                        ["runuser", "--user", config["serviceAccount"], "--", *argv],
                        cwd=runner,
                        capture_stdout=True,
                        env=child_env,
                        timeout=config["timeoutSeconds"],
                        check=False,
                    )
                except subprocess.TimeoutExpired as error:
                    child_diagnostic = getattr(error, "bounded_stderr", b"")
                    diagnostic_metadata = getattr(error, "diagnostic_metadata", None)
                    if diagnostic_metadata is None:
                        diagnostic_metadata = {
                            "stderrBytes": len(child_diagnostic),
                            "stderrSha256": hashlib.sha256(child_diagnostic).hexdigest(),
                            "stderrTruncated": False,
                            "stderrCaptureComplete": False,
                        }
                    archive_classification(
                        root,
                        invocation,
                        "launcher-timeout",
                        {"launcherSource": "runuser", **diagnostic_metadata},
                    )
                    print(
                        f"invocation={invocation} diagnosticMetadata="
                        f"{root / 'latest-classification.json'} "
                        "classification=launcher-timeout launcherSource=runuser"
                    )
                    raise Invalid("launcher timeout") from error
                ended = int(time.time())
                try:
                    payload = read_result(result, account.pw_uid, account.pw_gid)
                except FileNotFoundError:
                    classification, metadata = classify_missing_result(
                        child_diagnostic, completed.returncode, diagnostic_metadata
                    )
                    archive_classification(
                        root,
                        invocation,
                        classification,
                        {**launcher_termination_metadata(completed.returncode), **metadata},
                    )
                    print(
                        f"invocation={invocation} diagnosticMetadata="
                        f"{root / 'latest-classification.json'} "
                        f"classification={classification} launcherSource=runuser "
                        f"launcherStatus={completed.returncode}"
                    )
                    raise Invalid(classification.replace("-", " "))
                expected_keys = {
                    "schemaVersion",
                    "journey",
                    "passed",
                    "executedAt",
                    "runnerRevision",
                    "transport",
                    "mutationEnabled",
                }
                if (
                    not isinstance(payload, dict)
                    or set(payload) != expected_keys
                    or payload.get("runnerRevision") != config["runnerRevision"]
                    or type(payload.get("passed")) is not bool
                    or type(payload.get("executedAt")) is not int
                    or not started <= payload["executedAt"] <= ended
                    or (completed.returncode == 0) != payload["passed"]
                ):
                    raise Invalid("current result contract")
                # The bounded consumer validates the schema and publishes atomically.
                subprocess.run(
                    [
                        "/usr/bin/python3",
                        config["metricsConsumer"],
                        "--result",
                        str(result),
                        "--output",
                        config["metricPath"],
                        "--runner-revision",
                        config["runnerRevision"],
                        "--environment",
                        "staging",
                    ],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
                # Only the fixed allowlist token survives a published failure.
                # Never report the raw stderr or attach evidence to a success.
                diagnostic = ""
                if not payload["passed"]:
                    category = sanitized_diagnostic_excerpt(child_diagnostic)
                    if category in ("", "[redacted-unrecognized-diagnostic]"):
                        category = diagnostic_metadata.get("stdoutDiagnostic") or category
                    diagnostic = f" diagnostic={category or '[no-child-diagnostic]'}"
                print(
                    f"invocation={invocation} outcome=published "
                    f"child_status={completed.returncode} start={started} end={ended}{diagnostic}"
                )
                return 0 if completed.returncode == 0 else 1
            except Invalid as error:
                print(
                    f"invocation={invocation} outcome=preserved "
                    f"reason={str(error).replace(' ', '-')} start={started}"
                )
                return 1
            except (OSError, subprocess.SubprocessError):
                print(
                    f"invocation={invocation} outcome=preserved "
                    f"reason=execution-error start={started}"
                )
                return 1
        finally:
            cleanup_invocation(invocation_dir)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    args = parser.parse_args()
    try:
        return run(load_config(args.config))
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError, Invalid):
        print("outcome=preserved reason=preflight")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
