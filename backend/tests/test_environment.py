# Author: Ching Kao
# Student ID: 85768427
"""Workspace-local dependency preparation and package validation."""

import asyncio
import json
from pathlib import Path

import pytest

from ai_coder.workspaces.environment import (
    BROWSER_TEST_PACKAGES,
    PackageInstallError,
    missing_npm_package, install_approved_packages, package_reply,
)


def test_missing_package_classification():
    assert missing_npm_package("Error: Cannot find module './add.cjs'") is None
    assert missing_npm_package("Error: Cannot find package 'jsdom' imported from test.js") == "jsdom"
    assert missing_npm_package("Error: Cannot find module '@scope/dom'") == "@scope/dom"


def test_browser_test_package_uses_dev_dependencies(tmp_path, monkeypatch):
    async def npm(*_args, **_kwargs):
        pipe = asyncio.StreamReader()
        pipe.feed_eof()

        async def wait():
            return 0

        from types import SimpleNamespace
        return SimpleNamespace(stdout=pipe, wait=wait, returncode=0)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", npm)
    asyncio.run(install_approved_packages(tmp_path, {"extra": "1.2.3"}, test_packages=BROWSER_TEST_PACKAGES))
    manifest = json.loads((tmp_path / "package.json").read_text())
    assert manifest["dependencies"] == {"extra": "1.2.3"}
    assert manifest["devDependencies"] == BROWSER_TEST_PACKAGES


def test_approval_requires_the_requested_name_and_a_pinned_version():
    assert package_reply("@scope/dom", "approve @scope/dom@1.2.3") == "1.2.3"
    assert package_reply("@scope/dom", "decline @scope/dom") is None
    for answer in ("yes", "approve dom@1.2.3", "approve @scope/dom@^1.2.3"):
        with pytest.raises(ValueError, match="Reply with approve"):
            package_reply("@scope/dom", answer)


def test_approval_cannot_pull_in_unapproved_manifest_dependencies(tmp_path):
    manifest = tmp_path / "package.json"
    original = '{"dependencies":{"other":"1.0.0"}}'
    manifest.write_text(original)
    with pytest.raises(PackageInstallError, match="unapproved dependency"):
        asyncio.run(install_approved_packages(tmp_path, {"jsdom": "26.1.0"}))
    assert manifest.read_text() == original


def test_workspace_dependencies_install_once_and_reinstall_on_manifest_change(tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(
        "#!/bin/sh\n"
        "test \"$npm_config_userconfig\" != \"$npm_config_globalconfig\" || exit 17\n"
        "test -f \"$npm_config_userconfig\" && test -f \"$npm_config_globalconfig\" || exit 18\n"
        "printf '%s\\n' \"$1\" >> setup-calls.txt\n"
        "if [ \"$1\" = install ]; then printf '{}\\n' > package-lock.json; "
        "else mkdir -p node_modules/jsdom; fi\n"
    )
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + ":/usr/bin:/bin")

    first = asyncio.run(install_approved_packages(project, {"jsdom": "26.1.0"}))
    assert first == "Workspace npm dependencies installed."
    assert json.loads((project / "package.json").read_text())["dependencies"] == {"jsdom": "26.1.0"}
    assert (project / "node_modules").is_dir()
    assert (project / "setup-calls.txt").read_text().splitlines() == ["install", "ci"]
    assert asyncio.run(install_approved_packages(project, {"jsdom": "26.1.0"})) == "Workspace npm dependencies are ready."
    assert (project / "setup-calls.txt").read_text().splitlines() == ["install", "ci"]

    manifest = json.loads((project / "package.json").read_text())
    manifest["description"] = "Updated meta"
    (project / "package.json").write_text(json.dumps(manifest))
    asyncio.run(install_approved_packages(project, {"jsdom": "26.1.0"}))
    assert (project / "setup-calls.txt").read_text().splitlines() == ["install", "ci", "install", "ci"]

    (project / "node_modules" / "jsdom").rmdir()
    asyncio.run(install_approved_packages(project, {"jsdom": "26.1.0"}))
    assert (project / "setup-calls.txt").read_text().splitlines() == ["install", "ci"] * 3


@pytest.mark.parametrize("package,version", [("bad/name", "1.0.0"), ("jsdom", "file:../shared"), ("jsdom", "https://example.com/pkg")])
def test_environment_rejects_non_registry_dependencies(tmp_path: Path, package, version):
    with pytest.raises(PackageInstallError, match="Unsupported npm dependency"):
        asyncio.run(install_approved_packages(tmp_path, {package: version}))


@pytest.mark.parametrize("diagnostic", ["npm error code ETARGET", "npm error code ENOTFOUND", "Exit prior to config file resolving"])
def test_npm_errors_are_reported_safely(tmp_path, monkeypatch, diagnostic):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    npm = bin_dir / "npm"
    npm.write_text(f"#!/bin/sh\necho '{diagnostic}'\nexit 1\n")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir) + ":/usr/bin:/bin")
    with pytest.raises(PackageInstallError) as failure:
        asyncio.run(install_approved_packages(tmp_path, {"jsdom": "26.1.0"}))
    assert "npm install failed" in str(failure.value)


def test_install_timeout_includes_wait_after_output_closes(tmp_path, monkeypatch):
    npm = tmp_path / "npm"
    npm.write_text("#!/bin/sh\nexec 1>&- 2>&-\nexec /bin/sleep 5\n")
    npm.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    with pytest.raises(PackageInstallError, match="exceeded the environment setup timeout"):
        asyncio.run(asyncio.wait_for(install_approved_packages(tmp_path, {"example": "1.0.0"}, timeout_seconds=.1), 2))
