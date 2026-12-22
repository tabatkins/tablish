"""Tests for optional Markdown changelog discovery, extraction, and release verification."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tablish import (
    DEFAULT_CHANGELOG_FILE,
    ChangelogSection,
    ReleaseError,
    ReleaseOptions,
    collectReleaseMetadata,
    createRelease,
    extractChangelogSection,
    findChangelogFile,
    release as releaseMod,
    verifyChangelogEntry,
)


def _runGit(repo: Path, *args: str) -> str:
    """Run a git command inside repo and return stripped stdout."""
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


def _createRepoWithChangelog(
    tmpPath: Path,
    *,
    name: str = "chdemo",
    changelogContent: str | None = None,
    changelogRelPath: str = "CHANGELOG.md",
    extraTablishToml: str = "",
) -> tuple[Path, Path]:
    """Create a committed git repo with bare origin, optional changelog, and a lint marker script."""
    repo = tmpPath / name
    repo.mkdir()
    _runGit(repo, "init")
    for cfgKey, cfgVal in (
        ("user.email", "test@example.com"),
        ("user.name", "Test User"),
        ("core.excludesFile", os.devnull),
    ):
        _runGit(repo, "config", cfgKey, cfgVal)

    pyproject = f'[project]\nname = "{name}"\n\n[tool.tablish]\nproject-name = "{name}"\n{extraTablishToml}'
    (repo / "pyproject.toml").write_text(pyproject, encoding="utf-8")
    (repo / "semver.txt").write_text("1.2.3", encoding="utf-8")
    (repo / ".gitignore").write_text("secrets.json\nbuild/\ndist/\n", encoding="utf-8")

    lintMarker = tmpPath / f"{name}_lint_ran.txt"
    lintScript = repo / "lint"
    lintScript.write_text(
        f"#!/bin/sh\necho ran >> {lintMarker.as_posix()}\nexit 0\n",
        encoding="utf-8",
    )
    lintScript.chmod(0o755)

    if changelogContent is not None:
        changelogPath = repo / changelogRelPath
        changelogPath.parent.mkdir(parents=True, exist_ok=True)
        changelogPath.write_text(changelogContent, encoding="utf-8")

    _runGit(repo, "add", ".")
    _runGit(repo, "commit", "-m", "Initial commit")

    remoteRepo = tmpPath / f"{name}.git"
    subprocess.run(["git", "init", "--bare", str(remoteRepo)], check=True, capture_output=True)
    _runGit(repo, "remote", "add", "origin", str(remoteRepo))
    branch = _runGit(repo, "branch", "--show-current")
    _runGit(repo, "push", "-u", "origin", branch)
    return (repo, lintMarker)


def _installMinimalFakeTooling(monkeypatch: pytest.MonkeyPatch, tmpPath: Path) -> None:
    """Monkeypatch build and twine with lightweight local scripts."""
    fakeBuild = tmpPath / "fake_build_ch.py"
    fakeBuild.write_text(
        textwrap.dedent(
            """\
            import pathlib

            ver = pathlib.Path("semver.txt").read_text(encoding="utf-8").strip()
            dist = pathlib.Path("dist")
            dist.mkdir(exist_ok=True)
            (dist / f"chdemo-{ver}.tar.gz").write_text("sdist", encoding="utf-8")
            (dist / f"chdemo-{ver}-py3-none-any.whl").write_text("wheel", encoding="utf-8")
            """,
        ),
        encoding="utf-8",
    )
    fakeTwine = tmpPath / "fake_twine_ch.py"
    fakeTwine.write_text("import sys; sys.exit(0)\n", encoding="utf-8")
    toolMap = {
        "build": [sys.executable, str(fakeBuild)],
        "twine": [sys.executable, str(fakeTwine)],
    }
    monkeypatch.setattr(releaseMod, "findToolCommand", lambda moduleName, _exe: toolMap.get(moduleName))


@pytest.mark.parametrize(
    "heading",
    [
        "## [1.2.3]",
        "## [1.2.3] - 2026-12-22",
        "## [1.2.3](https://github.com/org/repo/compare/v1.2.2...v1.2.3) - 2026-12-22",
        "## [1.2.3][1.2.3]",
        "## [v1.2.3]",
        "## [v1.2.3] - 2026-12-22",
        "## [V1.2.3] (2026-12-22)",
        "## 1.2.3",
        "## 1.2.3 - 2026-12-22",
        "## 1.2.3 (2026-12-22)",
        "## 1.2.3: Highlights",
        "## 1.2.3, 2026-12-22",
        "## v1.2.3",
        "## v1.2.3 - 2026-12-22",
        "## 1.2.3 ##",
    ],
)
def test_extract_changelog_section_matching_headings(heading: str) -> None:
    """Match flexible H2 Markdown headings for a target version."""
    content = f"# Changelog\n\n{heading}\n\n- Added a feature.\n\n## 1.2.2\n\n- Old note.\n"
    section = extractChangelogSection(content, "1.2.3")
    assert section == ChangelogSection(
        path=Path(DEFAULT_CHANGELOG_FILE),
        version="1.2.3",
        heading=heading,
        body="- Added a feature.",
    )


@pytest.mark.parametrize(
    "heading",
    [
        "## 1.2.30",
        "## 1.2.3.4",
        "## 1.2.3-rc1",
        "## 1.2.3a1",
        "## 1.2.3+build1",
        "## [1.2.30]",
        "## [1.2.3-rc1]",
        "## v1.2.30",
        "## Unreleased",
        "# 1.2.3",
        "### 1.2.3",
        "## Release 1.2.3",
    ],
)
def test_extract_changelog_section_rejects_non_matching_headings(heading: str) -> None:
    """Avoid matching prefix versions, prereleases, non-H2 headings, or unrelated titles."""
    content = f"# Changelog\n\n{heading}\n\n- Some change.\n"
    assert extractChangelogSection(content, "1.2.3") is None


def test_extract_changelog_section_handles_subsections_fences_and_crlf() -> None:
    """Preserve H3 subsections and headings inside fenced code blocks, and ignore fenced fake headers."""
    content = textwrap.dedent(
        """\
        # Changelog

        ## Unreleased

        ```markdown
        ## 1.2.4
        Not a real heading!
        ```

        ## [1.2.4] - 2026-12-22

        ### Added
        - Support changelog checks.

        ~~~sh
        # Shell comment inside tilde fence
        ## Still inside tilde fence
        echo ok
        ~~~

        ### Fixed
        - Edge case fix.

        ## [1.2.3] - 2026-12-01
        - Previous release.
        """,
    ).replace("\n", "\r\n")
    section = extractChangelogSection(content, "1.2.4")
    assert section is not None
    assert section.heading == "## [1.2.4] - 2026-12-22"
    assert section.body == textwrap.dedent(
        """\
        ### Added
        - Support changelog checks.

        ~~~sh
        # Shell comment inside tilde fence
        ## Still inside tilde fence
        echo ok
        ~~~

        ### Fixed
        - Edge case fix.""",
    )


def test_find_changelog_file_auto_case_insensitive_and_explicit(tmp_path: Path) -> None:
    """Auto-detect CHANGELOG.md case-insensitively and honor explicit relative paths."""
    assert findChangelogFile(tmp_path) is None

    lowerFile = tmp_path / "changelog.md"
    lowerFile.write_text("# Changelog\n", encoding="utf-8")
    assert findChangelogFile(tmp_path) == Path("changelog.md")

    customFile = tmp_path / "docs" / "CHANGES.md"
    customFile.parent.mkdir()
    customFile.write_text("# Changes\n", encoding="utf-8")
    assert findChangelogFile(tmp_path, Path("docs/CHANGES.md")) == Path("docs/CHANGES.md")
    assert findChangelogFile(tmp_path, Path("docs/MISSING.md")) is None


def test_verify_changelog_entry_errors_and_warnings(tmp_path: Path) -> None:
    """Error on real releases and warn on dry-run/test when changelog section or file is invalid."""
    # No changelog file at all -> optional, returns None without error.
    assert verifyChangelogEntry(tmp_path, "1.2.4") is None

    # Explicit configured file missing -> error on real release, warning in warnOnlyMode.
    with pytest.raises(ReleaseError, match=r"Configured changelog-file 'docs/CHANGES\.md' was not found"):
        verifyChangelogEntry(tmp_path, "1.2.4", changelogFile=Path("docs/CHANGES.md"))
    warnings: list[str] = []
    assert (
        verifyChangelogEntry(
            tmp_path,
            "1.2.4",
            changelogFile=Path("docs/CHANGES.md"),
            warnOnlyMode="--dry-run",
            onMessage=warnings.append,
        )
        is None
    )
    assert any("Configured changelog-file 'docs/CHANGES.md' was not found" in msg for msg in warnings)

    # Changelog exists, but missing section -> error on real release, warning in warnOnlyMode.
    changelogPath = tmp_path / "CHANGELOG.md"
    changelogPath.write_text("# Changelog\n\n## [1.2.3]\n- Old\n", encoding="utf-8")
    with pytest.raises(
        ReleaseError,
        match=r"(?s)No section for version 1\.2\.4 found in CHANGELOG\.md.*--skip-changelog",
    ):
        verifyChangelogEntry(tmp_path, "1.2.4")
    warnings.clear()
    assert verifyChangelogEntry(tmp_path, "1.2.4", warnOnlyMode="--test", onMessage=warnings.append) is None
    assert any("No section for version 1.2.4 found" in msg and "--test" in msg for msg in warnings)

    # Disabled skips check even when section is missing.
    assert verifyChangelogEntry(tmp_path, "1.2.4", changelogEnabled=False) is None

    # Empty section -> error on real release, warning in warnOnlyMode.
    changelogPath.write_text("# Changelog\n\n## [1.2.4]\n\n## [1.2.3]\n- Old\n", encoding="utf-8")
    with pytest.raises(ReleaseError, match=r"Section '## \[1\.2\.4\]' in CHANGELOG\.md is empty"):
        verifyChangelogEntry(tmp_path, "1.2.4")
    warnings.clear()
    emptySection = verifyChangelogEntry(tmp_path, "1.2.4", warnOnlyMode="--dry-run", onMessage=warnings.append)
    assert emptySection is not None
    assert not emptySection.body
    assert any("is empty" in msg and "--dry-run" in msg for msg in warnings)


def test_release_enforces_changelog_before_lint_and_respects_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Block real release before lint on missing changelog entry; warn on dry-run/test; allow --skip-changelog."""
    repo, lintMarker = _createRepoWithChangelog(
        tmp_path,
        changelogContent="# Changelog\n\n## [1.2.3] - 2026-12-01\n- Initial.\n",
    )
    (repo / "secrets.json").write_text(
        json.dumps({"pypi.org release key": "pypi-live", "test.pypi.org release key": "pypi-test"}),
        encoding="utf-8",
    )
    _installMinimalFakeTooling(monkeypatch, tmp_path)

    # Real release fails immediately before lint runs.
    with pytest.raises(ReleaseError, match=r"No section for version 1\.2\.4 found in CHANGELOG\.md"):
        createRelease(ReleaseOptions(bump="bugfix"), projectRoot=repo)
    assert not lintMarker.exists()
    assert (repo / "semver.txt").read_text(encoding="utf-8") == "1.2.3"

    # --dry-run warns and continues.
    dryMessages: list[str] = []
    dryResult = createRelease(
        ReleaseOptions(bump="bugfix", dryRun=True),
        projectRoot=repo,
        onMessage=dryMessages.append,
    )
    assert dryResult.newVersion == "1.2.4"
    assert any("No section for version 1.2.4" in msg and "--dry-run" in msg for msg in dryMessages)

    # --test warns and continues.
    testMessages: list[str] = []
    testResult = createRelease(
        ReleaseOptions(bump="bugfix", test=True),
        projectRoot=repo,
        onMessage=testMessages.append,
    )
    assert testResult.newVersion == "1.2.4"
    assert any("No section for version 1.2.4" in msg and "--test" in msg for msg in testMessages)

    # --skip-changelog bypasses the check completely for real releases.
    skippedResult = createRelease(ReleaseOptions(bump="bugfix", skipChangelog=True), projectRoot=repo)
    assert skippedResult.newVersion == "1.2.4"

    # Adding a matching section for 1.2.5 lets both dry-run and real release succeed cleanly.
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.2.5] - 2026-12-22\n- Bug fix.\n\n## [1.2.3] - 2026-12-01\n- Initial.\n",
        encoding="utf-8",
    )
    _runGit(repo, "add", "CHANGELOG.md")
    _runGit(repo, "commit", "-m", "Add 1.2.5 changelog")

    okDryMessages: list[str] = []
    createRelease(ReleaseOptions(bump="bugfix", dryRun=True), projectRoot=repo, onMessage=okDryMessages.append)
    assert any("Verified changelog section '## [1.2.5] - 2026-12-22' in CHANGELOG.md" in msg for msg in okDryMessages)

    realResult = createRelease(ReleaseOptions(bump="bugfix"), projectRoot=repo)
    assert realResult.newVersion == "1.2.5"


def test_info_reports_changelog_status_variants(tmp_path: Path) -> None:
    """Report optional/found/missing/disabled changelog-file status in `tablish info`."""
    repo, _ = _createRepoWithChangelog(tmp_path, name="infodemo")

    # No CHANGELOG.md -> optional default.
    byKey = {item.key: item for item in collectReleaseMetadata(ReleaseOptions(info=True), projectRoot=repo).items}
    assert byKey["changelog-file"].value == "not found (optional)"
    assert byKey["changelog-file"].source == "default"
    assert byKey["changelog-file"].status is None

    # Auto-detected CHANGELOG.md -> found.
    (repo / "CHANGELOG.md").write_text("# Changelog\n", encoding="utf-8")
    byKeyFound = {item.key: item for item in collectReleaseMetadata(ReleaseOptions(info=True), projectRoot=repo).items}
    assert byKeyFound["changelog-file"].value == "CHANGELOG.md (found)"
    assert byKeyFound["changelog-file"].status == "ok"

    # CLI --skip-changelog overrides.
    byKeySkip = {
        item.key: item
        for item in collectReleaseMetadata(ReleaseOptions(info=True, skipChangelog=True), projectRoot=repo).items
    }
    assert byKeySkip["changelog-file"].value == "disabled"
    assert byKeySkip["changelog-file"].source == "cli"
    assert byKeySkip["changelog-file"].sourceDetail == "--skip-changelog"

    # Explicit missing changelog-file -> warning.
    (repo / "tablish.kdl").write_text('changelog-file "docs/CHANGES.md"\n', encoding="utf-8")
    byKeyMissing = {
        item.key: item for item in collectReleaseMetadata(ReleaseOptions(info=True), projectRoot=repo).items
    }
    assert byKeyMissing["changelog-file"].value == "docs/CHANGES.md (not found)"
    assert byKeyMissing["changelog-file"].source == "explicit"
    assert byKeyMissing["changelog-file"].status == "warning"

    # Explicit disabled changelog-file.
    (repo / "tablish.kdl").write_text("changelog-file #false\n", encoding="utf-8")
    byKeyDisabled = {
        item.key: item for item in collectReleaseMetadata(ReleaseOptions(info=True), projectRoot=repo).items
    }
    assert byKeyDisabled["changelog-file"].value == "disabled"
    assert byKeyDisabled["changelog-file"].source == "explicit"
