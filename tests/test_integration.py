"""End-to-end integration tests exercising real uv, build, check-manifest, and twine."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tablish import (
    ReleaseOptions,
    collectReleaseMetadata,
    createRelease,
    findUvCommand,
    release as releaseMod,
    renderUpdatedUvLock,
    renderUpdatedVersionContent,
)


def _git(repo: Path, *args: str) -> str:
    """Run a git command inside repo and return stripped stdout."""
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def _initCleanGitRepo(repo: Path) -> None:
    """Initialize a committed git repository with isolated gitignore settings."""
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "core.excludesFile", os.devnull)
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial commit")


def test_real_uv_build_dry_run_and_lock_check(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run real `uv build` and `twine check` on a uv_build repo and validate surgical uv.lock updates."""
    uvCmd = findUvCommand()
    assert uvCmd is not None, "uv must be installed on PATH for uv_build integration tests"

    repo = tmp_path / "uvdemo"
    pkgDir = repo / "uvdemo"
    pkgDir.mkdir(parents=True)

    pyprojectText = textwrap.dedent(
        """\
        [build-system]
        requires = ["uv_build>=0.14.0,<0.15.0"]
        build-backend = "uv_build"

        [project]
        name = "uvdemo"
        version = "0.1.0"
        description = "Minimal uv_build integration fixture"
        readme = "README.md"
        requires-python = ">=3.12"
        license = "MIT"
        license-files = ["LICENSE"]
        dependencies = []

        [tool.uv.build-backend]
        module-root = ""
        """,
    )
    (repo / "pyproject.toml").write_text(pyprojectText, encoding="utf-8")
    (repo / "README.md").write_text("# uvdemo\n", encoding="utf-8")
    (repo / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    (repo / ".gitignore").write_text("dist/\nsecrets.json\n", encoding="utf-8")
    (pkgDir / "__init__.py").write_text('"""Demo package."""\n', encoding="utf-8")

    # Generate a genuine uv.lock completely offline (zero external dependencies).
    subprocess.run([*uvCmd, "lock", "--offline"], cwd=repo, check=True, capture_output=True, text=True)
    originalLockText = (repo / "uv.lock").read_text(encoding="utf-8")
    _initCleanGitRepo(repo)
    monkeypatch.delenv("TWINE_PASSWORD", raising=False)

    # Confirm `tablish info` detects uv_build, pyproject.toml version, uv.lock, and real tools.
    infoByKey = {
        item.key: item
        for item in collectReleaseMetadata(ReleaseOptions(info=True, skipLint=True), projectRoot=repo).items
    }
    assert infoByKey["semver-file"].value == "pyproject.toml"
    assert infoByKey["current-version"].value == "0.1.0"
    assert infoByKey["check-manifest"].value == "false"
    assert infoByKey["build-tool"].value == "uv"
    assert infoByKey["uv.lock"].status == "ok"
    assert infoByKey["tools"].status == "ok"

    # Full dry-run with real `uv build` and real `twine check` (must ignore dist/.gitignore).
    result = createRelease(ReleaseOptions(bump="bugfix", dryRun=True, skipLint=True), projectRoot=repo)
    assert result.previousVersion == "0.1.0"
    assert result.newVersion == "0.1.1"
    assert result.builtFiles == (Path("dist/uvdemo-0.1.1-py3-none-any.whl"), Path("dist/uvdemo-0.1.1.tar.gz"))
    assert not (repo / "dist").exists()
    assert (repo / "pyproject.toml").read_text(encoding="utf-8") == pyprojectText
    assert (repo / "uv.lock").read_text(encoding="utf-8") == originalLockText
    assert _git(repo, "status", "--porcelain") == ""

    # Confirm `uv lock --check --offline` accepts our surgical pyproject.toml + uv.lock version bump.
    bumpedPyproject = renderUpdatedVersionContent(pyprojectText, "0.2.0", isPyproject=True)
    bumpedLock = renderUpdatedUvLock(originalLockText, "0.2.0")
    assert bumpedLock is not None
    (repo / "pyproject.toml").write_text(bumpedPyproject, encoding="utf-8")
    (repo / "uv.lock").write_text(bumpedLock, encoding="utf-8")
    subprocess.run([*uvCmd, "lock", "--check", "--offline"], cwd=repo, check=True, capture_output=True, text=True)


def test_real_setuptools_dry_run_with_check_manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run real `check-manifest`, `python -m build`, and `twine check` on a setuptools repo."""
    repo = tmp_path / "stdemo"
    pkgDir = repo / "stdemo"
    pkgDir.mkdir(parents=True)

    pyprojectText = textwrap.dedent(
        """\
        [build-system]
        requires = ["setuptools>=61.0"]
        build-backend = "setuptools.build_meta"

        [project]
        name = "stdemo"
        dynamic = ["version"]
        description = "Minimal setuptools integration fixture"
        readme = "README.md"
        requires-python = ">=3.12"
        license = "MIT"
        license-files = ["LICENSE"]
        dependencies = []

        [tool.setuptools.dynamic]
        version = {file = "semver.txt"}

        [tool.setuptools.packages.find]
        where = ["."]
        include = ["stdemo*"]
        """,
    )
    (repo / "pyproject.toml").write_text(pyprojectText, encoding="utf-8")
    (repo / "semver.txt").write_text("0.1.0", encoding="utf-8")
    (repo / "README.md").write_text("# stdemo\n", encoding="utf-8")
    (repo / "LICENSE").write_text("MIT License\n", encoding="utf-8")
    (repo / "MANIFEST.in").write_text("include README.md LICENSE semver.txt\ngraft stdemo\n", encoding="utf-8")
    (repo / ".gitignore").write_text("build/\ndist/\n*.egg-info/\nsecrets.json\n", encoding="utf-8")
    (pkgDir / "__init__.py").write_text('"""Demo setuptools package."""\n', encoding="utf-8")
    _initCleanGitRepo(repo)
    monkeypatch.delenv("TWINE_PASSWORD", raising=False)

    # Use `--no-isolation` on `python -m build` so this test stays fast and offline-safe while exercising
    # the real `build`, `setuptools.build_meta`, `check-manifest`, and `twine` implementations.
    realFindTool = releaseMod.findToolCommand

    def _offlineBuildFindTool(moduleName: str, executableName: str) -> list[str] | None:
        cmd = realFindTool(moduleName, executableName)
        if moduleName == "build" and cmd is not None:
            return [*cmd, "--no-isolation"]
        return cmd

    monkeypatch.setattr(releaseMod, "findToolCommand", _offlineBuildFindTool)

    infoByKey = {
        item.key: item
        for item in collectReleaseMetadata(ReleaseOptions(info=True, skipLint=True), projectRoot=repo).items
    }
    assert infoByKey["semver-file"].value == "semver.txt"
    assert infoByKey["current-version"].value == "0.1.0"
    assert infoByKey["check-manifest"].value == "true"
    assert infoByKey["build-tool"].value == "build"
    assert "check-manifest: ok" in infoByKey["tools"].value

    result = createRelease(ReleaseOptions(bump="minor", dryRun=True, skipLint=True), projectRoot=repo)
    assert result.previousVersion == "0.1.0"
    assert result.newVersion == "0.2.0"
    assert result.builtFiles == (Path("dist/stdemo-0.2.0-py3-none-any.whl"), Path("dist/stdemo-0.2.0.tar.gz"))
    assert (repo / "semver.txt").read_text(encoding="utf-8") == "0.1.0"
    assert not (repo / "dist").exists()
    assert not (repo / "build").exists()
    # Ensure check-manifest and build left no tracked changes behind.
    assert _git(repo, "status", "--porcelain") == ""

    # Sanity check that `sys.executable -m build` was actually available in this environment.
    assert realFindTool("build", "pyproject-build") == [sys.executable, "-m", "build"]
