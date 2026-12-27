#!/usr/bin/env python3
"""Render, verify, install, status-check, or explicitly roll back the producer."""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tarfile
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = {
    "usr/local/libexec/sugarkube-dspace-chat-synthetic": (
        "scripts/dspace_chat_synthetic_wrapper.sh"
    ),
    "usr/local/libexec/sugarkube-dspace-chat-synthetic-runtime": (
        "scripts/dspace_chat_synthetic_runtime.py"
    ),
    "usr/local/libexec/sugarkube-dspace-chat-synthetic-metrics": (
        "scripts/dspace_chat_synthetic_metrics.py"
    ),
    "etc/sugarkube/dspace-chat-synthetic.json": "config/dspace-chat-synthetic.json",
    "etc/systemd/system/dspace-chat-synthetic.service": (
        "scripts/systemd/dspace-chat-synthetic.service"
    ),
    "etc/systemd/system/dspace-chat-synthetic.timer": "scripts/systemd/dspace-chat-synthetic.timer",
}
REVISION = re.compile(r"[0-9a-f]{40}")
ASSET_REVISION = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
APPROVED_RUNNER_REVISION = "97ab09f13fb098de928a878bf1fe9b8d13032cb5"
CURRENT_RUNNER_REVISION = "d5efb6df872317b0f654c5baf25b8fac29023c99"
CURRENT_RUNNER_MANIFEST_SHA256 = "3bad2a45e9449dc21e97e873f057e0ab242cb2e06cee44d34fa73d19577ff527"
# Exact former manifest-qualified coordinates are eligible only for retained rollback.
RETAINED_RUNNER_MANIFESTS = {
    "aaf6ecdbf30248f2ca3877b623e82ba180d3352a": (
        "74c6a21306c166052fb3d53a35e736f8cda0c8b02a0ce19f91aab62147107c4e"
    ),
    "f14b9e978cff52930c3f8adc1fe96beae6936cef": (
        "b0d08bda3cb459ca5576a57b5f1066427b9c1612e6e148ad0a9af1f3caeb57a5"
    ),
}
ASSET_MANIFEST_SCHEMA_VERSION = 1
CLASSIFICATION_PERSISTENCE_CAPABILITY = "classificationRuntimeDirectoryPreserve"
CRITICAL = (
    "scripts/run-remote-chat-smoke.mjs",
    "scripts/remote-chat-smoke-completion.mjs",
    "frontend/e2e/remote-chat-smoke.spec.ts",
    "frontend/playwright.config.ts",
    "frontend/scripts/utils/ensure-playwright-browsers.js",
    "package.json",
    "frontend/package.json",
    "pnpm-workspace.yaml",
    "pnpm-lock.yaml",
)


def runtime_module():
    """Load the runtime's canonical snapshot validator without path assumptions."""
    path = ROOT / "scripts/dspace_chat_synthetic_runtime.py"
    spec = importlib.util.spec_from_file_location("dspace_chat_synthetic_runtime", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("runtime validator is unavailable")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def command(*argv: str, cwd: Path | None = None) -> str:
    return subprocess.run(argv, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


def systemd_service_value(unit: str, directive: str) -> str | None:
    """Return the last active value assigned to a service directive."""
    section = ""
    value = None
    for raw_line in unit.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "Service" or "=" not in line:
            continue
        key, candidate = line.split("=", 1)
        if key.strip() == directive:
            value = candidate.strip()
    return value


def systemd_service_list_values(unit: str, directive: str) -> list[str]:
    """Return the effective words from a repeatable service directive."""
    section = ""
    values: list[str] = []
    for raw_line in unit.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if section != "Service" or "=" not in line:
            continue
        key, candidate = line.split("=", 1)
        if key.strip() != directive:
            continue
        candidate = candidate.strip()
        if not candidate:
            values.clear()
        else:
            values.extend(shlex.split(candidate))
    return values


def verify_source(source: Path, revision: str, identity: str) -> None:
    if not REVISION.fullmatch(revision) or not (source / ".git").is_dir():
        raise ValueError("complete Git metadata and an exact commit are required")
    if command("git", "-C", str(source), "rev-parse", "--is-shallow-repository") != "false":
        raise ValueError("shallow Git metadata")
    if (source / ".git/objects/info/alternates").exists() or (source / ".git").is_file():
        raise ValueError("external or indirect Git metadata")
    if command("git", "-C", str(source), "rev-parse", "HEAD") != revision:
        raise ValueError("source HEAD does not equal revision")
    command("git", "-C", str(source), "cat-file", "-e", f"{revision}^{{commit}}")
    if command("git", "-C", str(source), "status", "--porcelain"):
        raise ValueError("source index or worktree is dirty")
    origins = command("git", "-C", str(source), "remote", "get-url", "--all", "origin").splitlines()
    if identity.rstrip("/") not in {origin.rstrip("/") for origin in origins}:
        raise ValueError("repository identity mismatch")


def validate_runner(snapshot: Path, revision: str) -> None:
    if command("git", "-C", str(snapshot), "rev-parse", "HEAD") != revision:
        raise ValueError("snapshot HEAD mismatch")
    command("git", "-C", str(snapshot), "fsck", "--full")
    if (snapshot / ".git/objects/info/alternates").exists() or not (
        snapshot / "node_modules/.pnpm"
    ).is_dir():
        raise ValueError("snapshot is externally dependent or incomplete")
    cli = snapshot / "frontend/node_modules/.bin/playwright"
    if not cli.is_file() or not os.access(cli, os.X_OK):
        raise ValueError("frontend Playwright CLI missing")
    for link in (snapshot / "frontend/node_modules").rglob("*"):
        if link.is_symlink() and not link.exists():
            raise ValueError("broken frontend dependency link")


def materialize(
    source: Path,
    revision: str,
    identity: str,
    output: Path,
    pnpm: str,
    pnpm_version: str,
    browser_bundle: Path | None,
    browser_contract: dict,
    browser_source_root: Path,
    node_executable: str,
) -> None:
    runtime = runtime_module()
    browser_source_root = runtime.normalize_root(browser_source_root)
    verify_source(source, revision, identity)
    if output.exists():
        raise ValueError("output exists")
    if browser_contract["name"] == runtime.RUNNER_LOCAL:
        if browser_bundle is None or not browser_bundle.is_dir():
            raise ValueError("browser bundle is invalid")
    elif browser_contract["name"] == runtime.SYSTEM_CHROMIUM:
        if browser_bundle is not None:
            raise ValueError("system browser contract forbids a browser bundle")
        # Validate host-owned inputs before creating the staging directory or
        # running dependency installation. Runner-local discovery intentionally
        # remains below, after its bundle has been copied into the snapshot.
        browser_provenance = runtime.validate_browser_contract(
            {"browserContract": browser_contract},
            output,
            browser_source_root,
            node_executable,
        )
    else:
        raise ValueError("unsupported browser contract")
    if command(pnpm, "--version") != pnpm_version:
        raise ValueError("pnpm version mismatch")
    output.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=".runner.", dir=output.parent))
    try:
        command(
            "git",
            "clone",
            "--no-local",
            "--no-hardlinks",
            "--no-checkout",
            str(source),
            str(staging),
        )
        command("git", "checkout", "--detach", revision, cwd=staging)
        subprocess.run(
            [pnpm, "install", "--frozen-lockfile", "--offline"],
            cwd=staging,
            check=True,
            env={
                **os.environ,
                "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1",
                **(
                    {"PLAYWRIGHT_BROWSERS_PATH": str(staging / "playwright-browser")}
                    if browser_contract["name"] == runtime.RUNNER_LOCAL
                    else {}
                ),
            },
        )
        if browser_bundle is not None:
            shutil.copytree(browser_bundle, staging / "playwright-browser")
        validate_runner(staging, revision)
        if browser_contract["name"] == runtime.RUNNER_LOCAL:
            browser_provenance = runtime.validate_browser_contract(
                {"browserContract": browser_contract},
                staging,
                browser_source_root,
                node_executable,
            )
        files = {relative: sha(staging / relative) for relative in CRITICAL}
        browser_relative = None
        if browser_contract["name"] == runtime.RUNNER_LOCAL:
            browser_relative = browser_provenance["executablePath"]
            files[browser_relative] = sha(staging / browser_relative)
        manifest = {
            "schemaVersion": 1,
            "runnerRevision": revision,
            "repositoryIdentity": identity.rstrip("/"),
            "pnpmVersion": pnpm_version,
            "playwrightBrowserExecutable": browser_relative,
            "browserContract": browser_contract,
            "browserProvenance": browser_provenance,
            "files": files,
        }
        (staging / "sugarkube-runner-manifest.json").write_text(
            json.dumps(manifest, sort_keys=True, indent=2) + "\n"
        )
        os.replace(staging, output)
        validate_runner(output, revision)
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def regular_file(path: Path, description: str) -> Path:
    """Return path only when it is an existing, non-symlink regular file."""
    try:
        info = path.lstat()
    except OSError as error:
        raise ValueError(f"{description} is missing or invalid") from error
    if path.is_symlink() or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{description} must be a real regular file")
    return path


def render(destination: Path) -> dict[str, str]:
    hashes = {}
    for target, source in ASSETS.items():
        src = ROOT / source
        out = destination / target
        out.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, out)
        out.chmod(0o755 if "/libexec/" in target else 0o644)
        hashes[target] = sha(out)
    manifest = {
        "schemaVersion": ASSET_MANIFEST_SCHEMA_VERSION,
        "capabilities": {CLASSIFICATION_PERSISTENCE_CAPABILITY: True},
        "assets": hashes,
    }
    (destination / "manifest.json").write_text(
        json.dumps(manifest, sort_keys=True, indent=2) + "\n"
    )
    return hashes


def parse_asset_manifest(path: Path) -> tuple[dict[str, str], bool]:
    """Return exact asset hashes and whether the current contract was declared."""
    manifest = json.loads(path.read_text())
    if not isinstance(manifest, dict):
        raise ValueError("asset manifest is malformed")
    # The supported bare mapping, rather than retention or any particular digest,
    # is the compatibility boundary for assets created under the legacy contract.
    if set(manifest) == set(ASSETS):
        assets = manifest
        current_contract = False
    elif set(manifest) == {"schemaVersion", "capabilities", "assets"}:
        if manifest["schemaVersion"] != ASSET_MANIFEST_SCHEMA_VERSION or manifest[
            "capabilities"
        ] != {CLASSIFICATION_PERSISTENCE_CAPABILITY: True}:
            raise ValueError("asset manifest contract is unsupported")
        assets = manifest["assets"]
        current_contract = True
    else:
        raise ValueError("asset manifest contract is unsupported")
    if not isinstance(assets, dict) or set(assets) != set(ASSETS):
        raise ValueError("asset manifest is incomplete")
    if any(
        not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value)
        for value in assets.values()
    ):
        raise ValueError("asset manifest hash is malformed")
    return assets, current_contract


def _validate_retained_asset_contract(tree: Path) -> tuple[dict[str, str], bool]:
    """Validate immutable integrity and the baseline retained-asset contract."""
    try:
        tree_stat = tree.lstat()
    except OSError as error:
        raise ValueError("asset tree is missing or invalid") from error
    if tree.is_symlink() or not stat.S_ISDIR(tree_stat.st_mode):
        raise ValueError("asset tree must be a real directory")

    def regular_file(relative: str) -> Path:
        path = tree
        parts = Path(relative).parts
        for component in parts[:-1]:
            path /= component
            try:
                component_stat = path.lstat()
            except OSError as error:
                raise ValueError("asset path is missing or invalid") from error
            if path.is_symlink() or not stat.S_ISDIR(component_stat.st_mode):
                raise ValueError("asset path contains an invalid directory")
        path /= parts[-1]
        try:
            file_stat = path.lstat()
        except OSError as error:
            raise ValueError("asset file is missing or invalid") from error
        if path.is_symlink() or not stat.S_ISREG(file_stat.st_mode):
            raise ValueError("asset file must be a real regular file")
        return path

    manifest, current_contract = parse_asset_manifest(regular_file("manifest.json"))
    for target, expected in manifest.items():
        path = regular_file(target)
        if sha(path) != expected:
            raise ValueError("staged asset hash mismatch")
    config = json.loads((tree / "etc/sugarkube/dspace-chat-synthetic.json").read_text())
    runner_revision = config.get("runnerRevision")
    if not isinstance(runner_revision, str):
        raise ValueError("unapproved runner revision")
    if runner_revision == CURRENT_RUNNER_REVISION:
        if config.get("runnerManifestSha256") != CURRENT_RUNNER_MANIFEST_SHA256:
            raise ValueError("unapproved runner revision")
    elif runner_revision in RETAINED_RUNNER_MANIFESTS:
        if config.get("runnerManifestSha256") != RETAINED_RUNNER_MANIFESTS[runner_revision]:
            raise ValueError("unapproved runner revision")
    elif runner_revision != APPROVED_RUNNER_REVISION:
        raise ValueError("unapproved runner revision")
    if (
        "Persistent=true"
        not in (tree / "etc/systemd/system/dspace-chat-synthetic.timer").read_text()
    ):
        raise ValueError("timer is not persistent")
    service = (tree / "etc/systemd/system/dspace-chat-synthetic.service").read_text()
    if current_contract:
        if systemd_service_value(service, "RuntimeDirectoryPreserve") != "yes":
            raise ValueError("classification runtime directory is not preserved")
        if (
            systemd_service_value(service, "RuntimeDirectory")
            != "sugarkube/dspace-chat-synthetic"
            or systemd_service_value(service, "RuntimeDirectoryMode") != "0710"
            or systemd_service_value(service, "Group") != config.get("serviceGroup")
            or systemd_service_value(service, "User") not in (None, "root")
        ):
            raise ValueError("runtime directory DAC contract is incompatible with child")
        writable = systemd_service_list_values(service, "ReadWritePaths")
        if "/run/sugarkube/dspace-chat-synthetic" not in writable:
            raise ValueError("runtime directory write namespace contract is missing")
    return manifest, current_contract


def validate_retained_asset(tree: Path) -> dict[str, str]:
    """Validate an immutable retained asset and return its exact hashes."""
    manifest, _ = _validate_retained_asset_contract(tree)
    return manifest


def validate_current_candidate(tree: Path) -> dict[str, str]:
    """Validate a newly rendered or installed asset against current policy."""
    manifest, current_contract = _validate_retained_asset_contract(tree)
    if not current_contract:
        raise ValueError("current asset manifest contract is required")
    config = json.loads((tree / "etc/sugarkube/dspace-chat-synthetic.json").read_text())
    if config.get("runnerRevision") in RETAINED_RUNNER_MANIFESTS:
        raise ValueError("previous runner is approved for retained rollback only")
    service = (tree / "etc/systemd/system/dspace-chat-synthetic.service").read_text()
    if systemd_service_value(service, "RuntimeDirectoryPreserve") != "yes":
        raise ValueError("classification runtime directory is not preserved")
    return manifest


def validate_live_assets(root: Path, retained: Path, manifest: dict[str, str]) -> None:
    """Require every active asset to be the retained manifest's regular file."""
    for relative, expected in manifest.items():
        live = root
        try:
            for component in Path(relative).parts[:-1]:
                live /= component
                parent_info = live.lstat()
                if live.is_symlink() or not stat.S_ISDIR(parent_info.st_mode):
                    raise ValueError("live asset path contains an invalid directory")
            live /= Path(relative).parts[-1]
            live_info = live.lstat()
        except OSError as error:
            raise ValueError("live asset is missing or invalid") from error
        if live.is_symlink() or not stat.S_ISREG(live_info.st_mode) or sha(live) != expected:
            raise ValueError("live asset does not match current retained revision")
    config = "etc/sugarkube/dspace-chat-synthetic.json"
    if (root / config).read_bytes() != (retained / config).read_bytes():
        raise ValueError("live configuration does not match current retained revision")


def load_snapshot_config(staged: Path, snapshot: Path, *, retained: bool = False) -> dict:
    """Load approved rendered coordinates and point them at a staged snapshot."""
    runtime = runtime_module()
    config = runtime.load_config(
        staged / "etc/sugarkube/dspace-chat-synthetic.json", retained=retained
    )
    revision = config["runnerRevision"]
    storage_identity = runtime.runner_storage_identity(config)
    if (
        snapshot.is_symlink()
        or not snapshot.is_dir()
        or snapshot.name not in {revision, storage_identity}
    ):
        raise ValueError("runner snapshot must be a real exact-identity directory")
    config["runnerRoot"] = str(snapshot.parent)
    config["_runnerStorageIdentity"] = snapshot.name
    return config


def validate_snapshot(
    staged: Path,
    snapshot: Path,
    root: Path = Path("/"),
    *,
    allow_legacy_missing: bool = False,
    retained_asset: bool = False,
) -> str:
    """Apply the runtime's complete runner contract to an installation input."""
    runtime = runtime_module()
    config = load_snapshot_config(staged, snapshot, retained=retained_asset)
    if allow_legacy_missing:
        node = runtime.validate_node_contract(config, root, allow_legacy_missing=True)
    else:
        node = runtime.validate_node_contract(config, root)
    node_executable = node["executablePath"] if node else None
    runner = runtime.validate_runner(config, node_executable)
    provenance = runtime.validate_browser_contract(
        config, runner, root, node_executable
    )
    manifest = json.loads((runner / "sugarkube-runner-manifest.json").read_text())
    if provenance != manifest.get("browserProvenance"):
        raise ValueError("runner browser provenance mismatch")
    return config["runnerRevision"]


def rooted(root: Path, absolute: str) -> Path:
    coordinate = Path(absolute)
    if not coordinate.is_absolute() or ".." in coordinate.parts:
        raise ValueError("rooted coordinate must be absolute and confined")
    return root / coordinate.relative_to("/")


def service_identity(config: dict, root: Path) -> tuple[int, int]:
    """Resolve the configured child identity, with a host-free rehearsal mapping."""
    if root.resolve() != Path("/"):
        # Alternate roots deliberately model a distinct child reached through
        # the configured service-group permissions, without requiring that
        # account or group to exist on the test/rehearsal host.
        return -1, os.getgid()
    import grp
    import pwd

    try:
        account = pwd.getpwnam(config["serviceAccount"])
        group = grp.getgrnam(config["serviceGroup"])
    except KeyError:
        raise ValueError("configured service identity is unavailable") from None
    if account.pw_gid != group.gr_gid:
        raise ValueError("configured service account primary group does not match service group")
    return account.pw_uid, group.gr_gid


def runner_access_paths(root: Path, runner_parent: Path) -> list[Path]:
    """Return only the application-owned parents needed to reach the runner."""
    base = rooted(root, "/var/lib/sugarkube")
    try:
        relative = runner_parent.relative_to(base)
    except ValueError:
        raise ValueError("runner parent must be within /var/lib/sugarkube") from None
    paths = [base]
    for component in relative.parts:
        paths.append(paths[-1] / component)
    return paths


def normalize_runner_access(config: dict, runner: Path, root: Path) -> None:
    """Make an immutable root-owned runner usable by the configured child group."""
    plan = runner_access_plan(config, runner, root)
    apply_runner_access_plan(plan)


def apply_runner_access_plan(
    plan: list[tuple[Path, int, int, int | None, bool]],
) -> None:
    """Apply only metadata fields that differ from the fully validated plan."""
    for path, uid, gid, mode, follow_symlinks in plan:
        info = path.lstat()
        if info.st_uid != uid or info.st_gid != gid:
            os.chown(path, uid, gid, follow_symlinks=follow_symlinks)
        if mode is not None and stat.S_IMODE(info.st_mode) != mode:
            path.chmod(mode)


def runner_access_plan(
    config: dict, runner: Path, root: Path
) -> list[tuple[Path, int, int, int | None, bool]]:
    """Validate the complete runner tree and return its metadata-only change plan."""
    _account_uid, group_gid = service_identity(config, root)
    owner_uid = 0 if root.resolve() == Path("/") else os.getuid()
    plan: list[tuple[Path, int, int, int | None, bool]] = []
    for parent in runner_access_paths(root, runner.parent):
        if parent.is_symlink() or not parent.is_dir():
            raise ValueError("runner parent is missing or invalid")
        plan.append((parent, owner_uid, group_gid, 0o710, True))
    if runner.is_symlink() or not runner.is_dir():
        raise ValueError("installed runner revision is missing or invalid")
    runner_real = runner.resolve(strict=True)
    for path in [runner, *runner.rglob("*")]:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            try:
                target = path.resolve(strict=True)
                target.relative_to(runner_real)
            except (FileNotFoundError, RuntimeError, ValueError):
                raise ValueError(
                    "runner symlink target is missing or escapes runner tree"
                ) from None
            target_info = target.stat()
            if not (stat.S_ISDIR(target_info.st_mode) or stat.S_ISREG(target_info.st_mode)):
                raise ValueError("runner symlink target has an unsupported file type")
            plan.append((path, owner_uid, group_gid, None, False))
        elif stat.S_ISDIR(info.st_mode):
            plan.append((path, owner_uid, group_gid, 0o750, True))
        elif stat.S_ISREG(info.st_mode):
            executable = bool(stat.S_IMODE(info.st_mode) & 0o111)
            plan.append((path, owner_uid, group_gid, 0o750 if executable else 0o640, True))
        else:
            raise ValueError("runner contains an unsupported file type")
    return plan


def validate_runner_access(config: dict, runner: Path, root: Path) -> None:
    """Model access as the explicit account plus explicit service group."""
    account_uid, _group_gid = service_identity(config, root)
    plan = runner_access_plan(config, runner, root)
    desired = {path: mode for path, _uid, _gid, mode, _follow in plan}
    for path, owner_uid, expected_gid, expected_mode, _follow in plan:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            if info.st_uid != owner_uid or info.st_gid != expected_gid:
                raise ValueError("installed runner access metadata is invalid")
            target = path.resolve(strict=True)
            target_mode = desired[target]
            needed = 0o5 if target.is_dir() or target_mode & 0o111 else 0o4
            target_info = target.stat()
            effective = (
                (target_mode >> 6) if account_uid == target_info.st_uid else (target_mode >> 3)
            )
            if effective & needed != needed:
                raise ValueError("configured child cannot access runner symlink target")
            continue
        mode = stat.S_IMODE(info.st_mode)
        if info.st_uid != owner_uid or info.st_gid != expected_gid or mode != expected_mode:
            raise ValueError("installed runner access metadata is invalid")
        effective = (mode >> 6) if account_uid == info.st_uid else (mode >> 3)
        needed = 0o1 if expected_mode == 0o710 else (0o5 if path.is_dir() or mode & 0o111 else 0o4)
        if effective & needed != needed:
            raise ValueError("configured child cannot access installed runner")


def install_runner(staged: Path, snapshot: Path, root: Path) -> tuple[Path, bool]:
    """Copy, revalidate, and atomically expose an immutable runner snapshot."""
    runtime = runtime_module()
    config = runtime.load_config(staged / "etc/sugarkube/dspace-chat-synthetic.json")
    revision = config["runnerRevision"]
    identity = runtime.runner_storage_identity(config)
    parent = rooted(root, config["runnerRoot"])
    destination = parent / identity
    if destination.exists() or destination.is_symlink():
        if destination.is_symlink() or not destination.is_dir():
            raise ValueError("runner storage identity destination is invalid")
        manifest = "sugarkube-runner-manifest.json"
        staged_manifest = regular_file(snapshot / manifest, "runner snapshot manifest")
        installed_manifest = regular_file(destination / manifest, "installed runner manifest")
        if staged_manifest.read_bytes() != installed_manifest.read_bytes():
            raise ValueError("existing runner manifest does not match snapshot")
        validate_snapshot(staged, destination, root)
        normalize_runner_access(config, destination, root)
        validate_runner_access(config, destination, root)
        return destination, False
    parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix=f".{revision}.", dir=parent))
    temporary.rmdir()
    try:
        shutil.copytree(snapshot, temporary, symlinks=True)
        # Validation expects the immutable storage identity basename, so use
        # a private exact-name parent before the atomic destination rename.
        validation_parent = Path(tempfile.mkdtemp(prefix=".validate.", dir=parent))
        validation_runner = validation_parent / identity
        os.replace(temporary, validation_runner)
        try:
            normalize_runner_access(config, validation_runner, root)
            validate_snapshot(staged, validation_runner, root)
            validate_runner_access(config, validation_runner, root)
            os.replace(validation_runner, destination)
            normalize_runner_access(config, destination, root)
            validate_runner_access(config, destination, root)
        finally:
            shutil.rmtree(validation_parent, ignore_errors=True)
        return destination, True
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise


def repair_runner_access(
    root: Path, revision: str, asset_revision: str, manifest_sha256: str, apply: bool
) -> int:
    """Validate, and only when explicitly authorized repair, one installed runner."""
    if not REVISION.fullmatch(revision) or not re.fullmatch(r"[0-9a-f]{64}", manifest_sha256):
        raise ValueError("exact runner revision and manifest SHA-256 are required")
    installations = root / "var/lib/sugarkube/dspace-chat-installations"
    current = installations / "current"
    if not current.is_symlink():
        raise ValueError("current asset revision pointer is missing or invalid")
    current_revision = os.readlink(current)
    if (
        not ASSET_REVISION.fullmatch(asset_revision)
        or current_revision != asset_revision
        or Path(current_revision).parts != (current_revision,)
    ):
        raise ValueError("current asset revision pointer is invalid")
    retained = installations / asset_revision
    retained_manifest = validate_retained_asset(retained)
    validate_live_assets(root, retained, retained_manifest)
    config = runtime_module().load_config(
        retained / "etc/sugarkube/dspace-chat-synthetic.json", retained=True
    )
    if config["runnerRevision"] != revision:
        raise ValueError("installed runner revision does not match authorization")
    runner = rooted(root, config["runnerRoot"]) / runtime_module().runner_storage_identity(config)
    if runner.is_symlink() or not runner.is_dir():
        raise ValueError("installed runner revision is missing or invalid")
    manifest = runner / "sugarkube-runner-manifest.json"
    if manifest.is_symlink() or not manifest.is_file() or sha(manifest) != manifest_sha256:
        raise ValueError("installed runner manifest does not match authorization")
    validate_snapshot(retained, runner, root, retained_asset=True)
    plan = runner_access_plan(config, runner, root)
    access = "already-correct"
    for path, uid, gid, mode, _follow in plan:
        info = path.lstat()
        if info.st_uid != uid or info.st_gid != gid:
            access = "repair-required"
        if mode is not None and stat.S_IMODE(info.st_mode) != mode:
            access = "repair-required"
    if not apply:
        print(f"runnerRevision={revision}")
        print(f"runnerManifestSha256={manifest_sha256}")
        print(f"runnerAccess={access} mutation=none authorization=required")
        return 0
    if access == "already-correct":
        print("runnerAccess=already-correct mutation=none")
        return 0
    apply_runner_access_plan(plan)
    validate_snapshot(retained, runner, root, retained_asset=True)
    validate_runner_access(config, runner, root)
    if sha(manifest) != manifest_sha256:
        raise ValueError("runner content changed during access repair")
    print("runnerAccess=repaired mutation=metadata-only")
    return 0


def apply_installation(staged: Path, snapshot: Path, root: Path, asset_revision: str) -> None:
    """Install a fully validated runner and roll it back on later asset failure."""
    validate_current_candidate(staged)
    validate_snapshot(staged, snapshot, root)
    installations = root / "var/lib/sugarkube/dspace-chat-installations"
    retained = installations / asset_revision
    if retained.exists():
        if retained.is_symlink() or not retained.is_dir():
            raise ValueError("exact retained revision is invalid")
        current = installations / "current"
        if not current.is_symlink() or os.readlink(current) != asset_revision:
            raise ValueError("exact retained revision conflicts with current installation")
        staged_manifest = regular_file(staged / "manifest.json", "staged asset manifest")
        retained_manifest_path = regular_file(retained / "manifest.json", "retained asset manifest")
        if (
            sha(retained_manifest_path) != asset_revision
            or retained_manifest_path.read_bytes() != staged_manifest.read_bytes()
        ):
            raise ValueError("retained asset does not match staged candidate")
        retained_manifest = validate_current_candidate(retained)
        validate_live_assets(root, retained, retained_manifest)
        config = runtime_module().load_config(retained / "etc/sugarkube/dspace-chat-synthetic.json")
        runner = rooted(root, config["runnerRoot"]) / runtime_module().runner_storage_identity(
            config
        )
        validate_snapshot(retained, runner, root)
        validate_runner_access(config, runner, root)
        return
    runner, created = install_runner(staged, snapshot, root)
    try:
        install(staged, root, asset_revision)
    except Exception:
        shutil.rmtree(retained, ignore_errors=True)
        if created:
            shutil.rmtree(runner, ignore_errors=True)
        raise


def status(root: Path) -> int:
    root = runtime_module().normalize_root(root)
    installations = root / "var/lib/sugarkube/dspace-chat-installations"
    current = installations / "current"
    live_paths = {target: root / target for target in ASSETS}
    if not installations.exists() and not any(
        path.exists() or path.is_symlink() for path in live_paths.values()
    ):
        for target in ASSETS:
            print(f"{target} sha256=missing")
        print("installation=absent")
        if root.resolve() != Path("/"):
            print("activation=not-queried")
            return 0
        return activation_status()

    if not current.is_symlink():
        raise ValueError("current asset revision pointer is missing or invalid")
    revision = os.readlink(current)
    target = Path(revision)
    if target.is_absolute() or len(target.parts) != 1 or not ASSET_REVISION.fullmatch(revision):
        raise ValueError("current asset revision pointer is invalid")
    retained = installations / revision
    if retained.is_symlink() or not retained.is_dir():
        raise ValueError("current retained asset revision is missing or invalid")
    manifest = validate_retained_asset(retained)
    validate_live_assets(root, retained, manifest)

    runtime = runtime_module()
    config = runtime.load_config(
        live_paths["etc/sugarkube/dspace-chat-synthetic.json"], retained=True
    )
    runner_parent = rooted(root, config["runnerRoot"])
    expected_runner = runner_parent / runtime.runner_storage_identity(config)
    if expected_runner.is_symlink() or not expected_runner.is_dir():
        raise ValueError("installed runner revision is missing or invalid")
    runner_manifest_path = expected_runner / "sugarkube-runner-manifest.json"
    if runner_manifest_path.is_symlink() or not runner_manifest_path.is_file():
        raise ValueError("installed runner manifest is missing or invalid")
    runner_manifest = json.loads(runner_manifest_path.read_text())
    if (
        not isinstance(runner_manifest.get("pnpmVersion"), str)
        or not runner_manifest["pnpmVersion"]
    ):
        raise ValueError("installed runner pnpm provenance is invalid")
    if config["browserContract"]["name"] == runtime.RUNNER_LOCAL and (
        not isinstance(runner_manifest.get("playwrightBrowserExecutable"), str)
        or not runner_manifest["playwrightBrowserExecutable"]
    ):
        raise ValueError("installed runner browser provenance is invalid")

    rooted_config = dict(config, runnerRoot=str(runner_parent))
    node_provenance = runtime.validate_node_contract(
        rooted_config, root, allow_legacy_missing=True
    )
    runner = runtime.validate_runner(
        rooted_config, node_provenance["executablePath"] if node_provenance else None
    )
    if runner != expected_runner:
        raise ValueError("installed runner validation returned an unexpected revision")
    provenance = runtime.validate_browser_contract(
        rooted_config,
        runner,
        root,
        node_provenance["executablePath"] if node_provenance else None,
    )
    if provenance != runner_manifest.get("browserProvenance"):
        raise ValueError("installed runner browser provenance is invalid")

    print(f"assetRevision={revision}")
    service = retained / "etc/systemd/system/dspace-chat-synthetic.service"
    preservation = systemd_service_value(service.read_text(), "RuntimeDirectoryPreserve")
    print(f"classificationRuntimeDirectoryPreserve={'yes' if preservation == 'yes' else 'no'}")
    for target_name, path in live_paths.items():
        print(f"{target_name} sha256={sha(path)}")
    print("runnerValidation=passed")
    print(f"runnerRevision={config['runnerRevision']}")
    print(f"runnerStorageIdentity={runtime.runner_storage_identity(config)}")
    print(f"runnerManifestSha256={sha(runner_manifest_path)}")
    if node_provenance is None:
        print("nodeValidation=legacy-not-declared")
    else:
        print(f"nodeVersion={node_provenance['version']}")
        print(f"nodeArchitecture={node_provenance['architecture']}")
        print(f"nodeExecutablePath={node_provenance['executablePath']}")
        print(f"nodeExecutableSha256={node_provenance['executableSha256']}")
        print(f"nodeArchiveSha256={node_provenance['archiveSha256']}")
    for key in (
        "dspaceVersion",
        "dspaceSourceRevision",
        "repositoryIdentity",
        "identityContract",
        "providerConfigContract",
        "provider",
        "tokenPlaceOrigin",
        "tokenPlaceModel",
        "dspaceOrigin",
    ):
        print(f"{key}={config[key]}")
    print(f"pnpmVersion={runner_manifest['pnpmVersion']}")
    playwright_executable = runner_manifest.get("playwrightBrowserExecutable") or "none"
    print(f"playwrightBrowserExecutable={playwright_executable}")
    print(f"browserContract={config['browserContract']['name']}")
    print(f"browserArchitecture={provenance['architecture']}")
    print(f"browserExecutablePath={provenance['executablePath']}")
    print(f"browserExecutableSha256={provenance['executableSha256']}")
    if provenance["name"] == runtime.SYSTEM_CHROMIUM:
        print(f"browserLauncherPath={provenance['launcherPath']}")
        print(f"browserLauncherSha256={provenance['launcherSha256']}")
    if root.resolve() != Path("/"):
        print("activation=not-queried")
        return 0
    return activation_status()


def activation_status() -> int:
    """Report systemd state without changing the manager or its units."""
    for unit in ("dspace-chat-synthetic.service", "dspace-chat-synthetic.timer"):
        states = []
        for inspection in ("is-active", "is-enabled"):
            result = (
                subprocess.run(
                    ["systemctl", inspection, unit],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                if shutil.which("systemctl")
                else None
            )
            state = result.stdout.strip()[:128] if result else "unknown"
            states.append(f"{inspection.removeprefix('is-')}={state}")
        print(f"{unit} {' '.join(states)}")
    return 0


def activate(retained: Path, root: Path, revision: str) -> None:
    if not ASSET_REVISION.fullmatch(revision):
        raise ValueError("revision must be a lowercase hexadecimal asset revision")
    validate_retained_asset(retained)
    current = retained.parent / "current"
    temporary = retained.parent / ".current.new"
    prepared = []
    backups = []
    try:
        # Prepare every replacement before changing the live installation.
        for target in ASSETS:
            destination = root / target
            destination.parent.mkdir(parents=True, exist_ok=True)
            temp = destination.with_name(f".{destination.name}.new")
            backup = destination.with_name(f".{destination.name}.old")
            temp.unlink(missing_ok=True)
            backup.unlink(missing_ok=True)
            shutil.copy2(retained / target, temp)
            prepared.append((destination, temp, backup))
        for destination, temp, backup in prepared:
            existed = destination.exists()
            if existed:
                os.replace(destination, backup)
            backups.append((destination, backup, existed))
            os.replace(temp, destination)
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(revision)
        os.replace(temporary, current)
    except Exception:
        for destination, backup, existed in reversed(backups):
            destination.unlink(missing_ok=True)
            if existed and backup.exists():
                os.replace(backup, destination)
        raise
    finally:
        temporary.unlink(missing_ok=True)
        for destination, temp, backup in prepared:
            temp.unlink(missing_ok=True)
            backup.unlink(missing_ok=True)


def install(staged: Path, root: Path, revision: str) -> None:
    if not ASSET_REVISION.fullmatch(revision):
        raise ValueError("revision must be a lowercase hexadecimal asset revision")
    validate_current_candidate(staged)
    retained = root / "var/lib/sugarkube/dspace-chat-installations" / revision
    if retained.exists():
        raise ValueError("exact retained revision already exists")
    retained.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(staged, retained)
    activate(retained, root, revision)


def provision_node(archive: Path, root: Path, apply: bool) -> int:
    """Validate an operator-supplied official archive and optionally install its exact Node."""
    runtime = runtime_module()
    config = runtime.load_config(ROOT / "config/dspace-chat-synthetic.json")
    contract = config["nodeContract"]
    root = runtime.normalize_root(root)
    # Resolve the service identity before any apply-side filesystem mutation.
    runtime.node_service_identity(config, root)
    runtime.validate_node_interpreter(config, root)
    regular_file(archive, "Node distribution archive")
    if sha(archive) != contract["archiveSha256"]:
        raise ValueError("Node distribution archive digest mismatch")
    member_name = f"node-v{contract['version']}-linux-{contract['architecture']}/bin/node"
    with tarfile.open(archive, "r:xz") as bundle:
        members = [member for member in bundle.getmembers() if member.name == member_name]
        if len(members) != 1 or not members[0].isfile() or members[0].islnk() or members[0].issym():
            raise ValueError("Node distribution executable identity is ambiguous")
        stream = bundle.extractfile(members[0])
        if stream is None:
            raise ValueError("Node distribution executable is missing")
        with tempfile.NamedTemporaryFile() as candidate:
            shutil.copyfileobj(stream, candidate)
            candidate.flush()
            try:
                runtime.validate_elf_contract(
                    Path(candidate.name), contract, require_interpreter=True
                )
            except runtime.Invalid as error:
                raise ValueError("Node executable ELF contract mismatch") from error
            if sha(Path(candidate.name)) != contract["executableSha256"]:
                raise ValueError("Node executable digest mismatch")
    if not apply:
        print("nodeValidation=passed mutation=none authorization=required")
        return 0
    destination = rooted(root, contract["executablePath"])
    expected_uid, expected_gid = (
        (0, 0)
        if root == Path("/")
        else (
            root.stat().st_uid,
            root.stat().st_gid,
        )
    )
    # Use the runtime's exact ownership and effective execute-bit rule, while
    # permitting parents that this invocation will create below.
    try:
        runtime.validate_node_ancestors(config, root, destination, allow_missing=True)
    except runtime.Invalid as error:
        raise ValueError("Node destination ancestor is insecure") from error
    if os.path.lexists(destination):
        runtime.validate_node_contract(config, root)
        print("nodeProvisioning=already-current mutation=none")
        return 0
    if root == Path("/") and os.geteuid() != 0:
        raise PermissionError("real-root Node provisioning requires root authorization")
    cursor = root
    missing_parents = []
    for component in destination.relative_to(root).parts[:-1]:
        cursor /= component
        if not os.path.lexists(cursor):
            missing_parents.append(cursor)
    destination.parent.mkdir(parents=True, mode=0o755, exist_ok=True)
    # mkdir's requested mode is filtered by umask. Correct only directories this
    # operation created; pre-existing unsafe ancestors are rejected below.
    for created in missing_parents:
        created.chmod(0o755)
        os.chown(created, expected_uid, expected_gid)
    runtime.validate_node_ancestors(config, root, destination)
    with tarfile.open(archive, "r:xz") as bundle:
        stream = bundle.extractfile(member_name)
        assert stream is not None
        descriptor, temporary_name = tempfile.mkstemp(
            prefix=".node.", suffix=".new", dir=destination.parent
        )
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "wb") as output:
                shutil.copyfileobj(stream, output)
                output.flush()
                os.fsync(output.fileno())
            temporary.chmod(0o755)
            os.chown(temporary, expected_uid, expected_gid)
            try:
                runtime.validate_elf_contract(temporary, contract, require_interpreter=True)
            except runtime.Invalid as error:
                raise ValueError("extracted Node executable validation failed") from error
            if sha(temporary) != contract["executableSha256"]:
                raise ValueError("extracted Node executable validation failed")
            os.replace(temporary, destination)
            published_identity = destination.lstat().st_dev, destination.lstat().st_ino
            try:
                runtime.validate_node_contract(config, root)
            except Exception:
                try:
                    current = destination.lstat()
                    if (current.st_dev, current.st_ino) == published_identity:
                        destination.unlink()
                except FileNotFoundError:
                    pass
                raise
        finally:
            temporary.unlink(missing_ok=True)
    print("nodeProvisioning=installed")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "operation",
        nargs="?",
        choices=(
            "dry-run",
            "apply",
            "status",
            "rollback",
            "repair-runner-access",
            "materialize",
            "provision-node",
        ),
        default="dry-run",
    )
    parser.add_argument("--root", type=Path, default=Path("/"))
    parser.add_argument("--revision", default=CURRENT_RUNNER_REVISION)
    parser.add_argument("--apply", action="store_true", help="authorize an explicit mutation")
    parser.add_argument("--runner-manifest-sha256")
    parser.add_argument("--asset-revision")
    parser.add_argument("--source", type=Path)
    parser.add_argument(
        "--repository-identity", default="https://github.com/democratizedspace/dspace.git"
    )
    parser.add_argument("--output", type=Path)
    parser.add_argument("--pnpm")
    parser.add_argument("--pnpm-version")
    parser.add_argument("--browser-bundle", type=Path)
    parser.add_argument("--browser-source-root", type=Path)
    parser.add_argument("--runner-snapshot", type=Path)
    parser.add_argument("--node-archive", type=Path)
    args = parser.parse_args()
    runtime = runtime_module()
    args.root = runtime.normalize_root(args.root)
    if args.operation == "status":
        return status(args.root)
    if args.operation == "provision-node":
        if args.node_archive is None:
            parser.error("provision-node requires --node-archive")
        return provision_node(args.node_archive.absolute(), args.root, args.apply)
    if args.operation == "repair-runner-access":
        if args.runner_manifest_sha256 is None or args.asset_revision is None:
            parser.error(
                "repair-runner-access requires --asset-revision and --runner-manifest-sha256"
            )
        return repair_runner_access(
            args.root,
            args.revision,
            args.asset_revision,
            args.runner_manifest_sha256,
            args.apply,
        )
    if args.operation == "materialize":
        if not all((args.source, args.output, args.pnpm, args.pnpm_version)):
            parser.error("materialize requires source, output, pnpm, and pnpm-version")
        materialize_config = runtime.load_config(ROOT / "config/dspace-chat-synthetic.json")
        browser_contract = materialize_config["browserContract"]
        node = runtime.validate_node_contract(materialize_config, args.root)
        if browser_contract["name"] == runtime.SYSTEM_CHROMIUM and args.browser_source_root is None:
            parser.error("system browser materialize requires --browser-source-root")
        materialize(
            args.source.resolve(),
            args.revision,
            args.repository_identity,
            args.output.resolve(),
            args.pnpm,
            args.pnpm_version,
            args.browser_bundle.resolve() if args.browser_bundle else None,
            browser_contract,
            args.browser_source_root if args.browser_source_root else Path("/"),
            node["executablePath"],
        )
        return 0
    if args.operation == "rollback":
        if not ASSET_REVISION.fullmatch(args.revision):
            raise ValueError("revision must be a lowercase hexadecimal asset revision")
        retained = args.root / "var/lib/sugarkube/dspace-chat-installations" / args.revision
        validate_retained_asset(retained)
        rollback_config = runtime.load_config(
            retained / "etc/sugarkube/dspace-chat-synthetic.json", retained=True
        )
        rollback_runner = rooted(args.root, rollback_config["runnerRoot"]) / (
            runtime.runner_storage_identity(rollback_config)
        )
        validate_snapshot(
            retained,
            rollback_runner,
            args.root,
            allow_legacy_missing=not args.apply,
            retained_asset=True,
        )
        validate_runner_access(rollback_config, rollback_runner, args.root)
        if not args.apply:
            print("validation=passed mutation=none rollback=authorization-required")
            return 0
        activate(retained, args.root, args.revision)
        return 0
    # The system contract is independent of the copied runner. Check it before
    # rendering assets (and therefore before any installation-side output).
    configured = runtime.load_config(ROOT / "config/dspace-chat-synthetic.json")
    if configured["browserContract"]["name"] == runtime.SYSTEM_CHROMIUM:
        runtime.validate_browser_contract(configured, Path("."), args.root)
    runtime.validate_node_contract(configured, args.root)
    with tempfile.TemporaryDirectory() as temporary:
        staged = Path(temporary)
        render(staged)
        validate_current_candidate(staged)
        if args.runner_snapshot is None:
            parser.error(f"{args.operation} requires --runner-snapshot")
        snapshot = args.runner_snapshot.absolute()
        validate_snapshot(staged, snapshot, args.root)
        if args.operation == "apply":
            asset_revision = hashlib.sha256((staged / "manifest.json").read_bytes()).hexdigest()
            apply_installation(staged, snapshot, args.root, asset_revision)
        else:
            print("validation=passed mutation=none")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
