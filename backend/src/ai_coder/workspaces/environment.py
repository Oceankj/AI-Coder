# Author: Ching Kao
# Student ID: 85768427
"""Prepare npm dependencies in one workspace without running package scripts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
from pathlib import Path

from ai_coder.config import DEFAULT_SETUP_TIMEOUT_SECONDS
from ai_coder.workspaces.checks import OutputTail

PACKAGE_NAME = re.compile(r"^(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*$")
REGISTRY_VERSION = re.compile(r"^\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?$")
NPM_ERROR_CODE = re.compile(r"(?:npm error code|npm ERR! code) ([A-Z][A-Z0-9_]+)")
MISSING_PACKAGE = re.compile(r"Cannot find (?:module|package) ['\"]([^'\"]+)['\"]")
INSTALL_MARKER = ".ai-coder-install.json"
BROWSER_TEST_PACKAGES = {"jsdom": "27.4.0"}


class PackageInstallError(Exception):
    """A safe npm diagnostic for the run report."""


class PackageRequested(Exception):
    def __init__(self, package: str):
        super().__init__(package)
        self.package = package


def missing_npm_package(check_log: str) -> str | None:
    """Recognize bare npm imports, including package subpaths."""
    for specifier in MISSING_PACKAGE.findall(check_log):
        parts = specifier.split("/")
        name = "/".join(parts[:2]) if specifier.startswith("@") else parts[0]
        if PACKAGE_NAME.fullmatch(name):
            return name
    return None


def package_reply(package: str, message: str) -> str | None:
    """Accept only the exact approval or decline for the requested package."""
    answer = message.strip()
    if answer == f"decline {package}":
        return None
    prefix = f"approve {package}@"
    if answer.startswith(prefix) and REGISTRY_VERSION.fullmatch(version := answer[len(prefix):]):
        return version
    raise ValueError(f"Reply with approve {package}@<version> or decline {package}.")


async def install_approved_packages(
    project: Path, packages: dict[str, str], *, test_packages: dict[str, str] | None = None,
    timeout_seconds: float = DEFAULT_SETUP_TIMEOUT_SECONDS,
) -> str:
    """Install the workspace's approved packages and fixed test dependencies."""
    test_packages = test_packages or {}
    packages = {**test_packages, **packages}
    manifest_path = project / "package.json"
    for name in ("package.json", "package-lock.json", "node_modules", ".npm-home", ".npm-cache", INSTALL_MARKER):
        if (project / name).is_symlink():
            raise PackageInstallError(f"Cannot prepare an environment with a symlinked {name}.")
    if not packages:
        return "No npm dependencies approved."
    for name, version in packages.items():
        if not PACKAGE_NAME.fullmatch(name) or not REGISTRY_VERSION.fullmatch(version):
            raise PackageInstallError(f"Unsupported npm dependency {name!r}; use a registry package with an exact semver version.")
    if any((project / name).exists() or (project / name).is_symlink()
           for name in (".npmrc", "npm-shrinkwrap.json")):
        raise PackageInstallError("Remove project .npmrc or npm-shrinkwrap.json before installing approved packages.")
    try:
        manifest = json.loads(manifest_path.read_text()) if manifest_path.exists() else {
            "name": "ai-coder-workspace", "version": "1.0.0", "private": True,
        }
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise PackageInstallError("package.json is not readable JSON.") from error
    if not isinstance(manifest, dict):
        raise PackageInstallError("package.json must be a JSON object.")
    if "workspaces" in manifest or "overrides" in manifest:
        raise PackageInstallError("Workspace package.json cannot use npm workspaces or overrides.")
    if any(manifest.get(field) for field in ("optionalDependencies", "peerDependencies", "bundledDependencies", "bundleDependencies")):
        raise PackageInstallError("Workspace package.json supports dependencies and devDependencies only.")

    regular = manifest.get("dependencies", {})
    development = manifest.get("devDependencies", {})
    if not isinstance(regular, dict) or not isinstance(development, dict):
        raise PackageInstallError("package.json dependency fields must be JSON objects.")
    if (regular.keys() - packages.keys()
            or any(packages.get(name) != version for name, version in development.items())):
        raise PackageInstallError("Remove unapproved dependency declarations from package.json before retrying.")
    # Existing declarations retain their dependency group.
    dev_names = development.keys() | (test_packages.keys() - regular.keys())
    dev_dependencies = {name: packages[name] for name in sorted(dev_names)}
    dependencies = {name: version for name, version in packages.items() if name not in dev_names}
    if dependencies != regular:
        manifest["dependencies"] = dependencies
    if dev_dependencies != development:
        manifest["devDependencies"] = dev_dependencies
    if dependencies != regular or dev_dependencies != development:
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")

    lock_path = project / "package-lock.json"
    def fingerprint() -> str:
        digest = hashlib.sha256(manifest_path.read_bytes())
        if lock_path.is_file():
            digest.update(lock_path.read_bytes())
        return digest.hexdigest()

    marker = project / INSTALL_MARKER
    if marker.is_file() and (project / "node_modules").is_dir():
        try:
            installed = all(
                (project / "node_modules" / name).exists() for name in packages
            )
            if installed and json.loads(marker.read_text()).get("manifestSha256") == fingerprint():
                return "Workspace npm dependencies are ready."
        except (OSError, json.JSONDecodeError):
            pass

    (project / ".npm-home").mkdir(exist_ok=True)
    (project / ".npm-cache").mkdir(exist_ok=True)
    user_config = project / ".npm-home" / "user.npmrc"
    global_config = project / ".npm-home" / "global.npmrc"
    for config in (user_config, global_config):
        if config.is_symlink():
            raise PackageInstallError(f"Cannot use a symlinked npm config file: {config.name}.")
        config.touch(exist_ok=True)
    environment = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": str(project / ".npm-home"),
        "npm_config_cache": str(project / ".npm-cache"),
        "npm_config_userconfig": str(user_config),
        "npm_config_globalconfig": str(global_config),
    }
    for command in (
        ("install", "--package-lock-only"),
        ("ci",),
    ):
        args = ("npm", *command, "--ignore-scripts", "--no-audit", "--no-fund", "--no-progress")
        try:
            process = await asyncio.create_subprocess_exec(
                *args, cwd=project, env=environment,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            )
        except FileNotFoundError as error:
            raise PackageInstallError("npm was not found on PATH; install Node.js and npm on the backend host.") from error
        output = OutputTail(2000)
        try:
            async with asyncio.timeout(timeout_seconds):
                await output.collect(process.stdout)
                code = await process.wait()
        except asyncio.TimeoutError as error:
            raise PackageInstallError(f"npm {command[0]} exceeded the environment setup timeout.") from error
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        if code:
            if "Exit prior to config file resolving" in output.text():
                raise PackageInstallError(f"npm {command[0]} failed (exit {code}); npm configuration could not load.")
            match = NPM_ERROR_CODE.search(output.text())
            reason = f", {match.group(1)}" if match else ""
            dependency_error = bool(match and match.group(1) in {"E404", "ETARGET", "ERESOLVE", "EJSONPARSE", "EINVALIDPACKAGENAME"})
            action = "check package.json dependency declarations" if dependency_error else "check the backend host's npm configuration and registry access"
            raise PackageInstallError(f"npm {command[0]} failed (exit {code}{reason}); {action}.")
    marker.write_text(json.dumps({"manifestSha256": fingerprint()}) + "\n")
    return "Workspace npm dependencies installed."
