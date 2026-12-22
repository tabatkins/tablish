"""Tests for optional Markdown changelog discovery, extraction, and release verification."""

from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tablish import (
    DEFAULT_CHANGELOG_FILE,
    ChangelogAppendResult,
    ChangelogPromoteResult,
    ChangelogReleaseEntry,
    ChangelogResult,
    ChangelogSection,
    ReleaseError,
    ReleaseOptions,
    appendUnreleasedChangelog,
    collectReleaseMetadata,
    createGithubReleaseWorkflow,
    createRelease,
    createStarterChangelog,
    extractChangelog,
    extractChangelogSection,
    extractLatestChangelogSection,
    extractTopChangelogSection,
    extractUnreleasedChangelogSection,
    findChangelogFile,
    main,
    promoteUnreleasedChangelog,
    release as releaseMod,
    renderAppendedChangelog,
    renderPromotedChangelog,
    renderStarterChangelog,
    resolveChangelogOutputPath,
    resumeRelease,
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


@pytest.mark.parametrize(
    ("rawPath", "expectedPath"),
    [
        ("CHANGELOG.md", Path("CHANGELOG.md")),
        ("docs/CHANGES.md", Path("docs/CHANGES.md")),
        ("  HISTORY.md  ", Path("HISTORY.md")),
    ],
)
def test_resolve_changelog_output_path(rawPath: str, expectedPath: Path) -> None:
    """Resolve valid relative changelog paths within the project root."""
    assert resolveChangelogOutputPath(rawPath) == expectedPath


@pytest.mark.parametrize(
    "badPath",
    [
        "",
        "   ",
        ".",
        "..",
        "../CHANGELOG.md",
        "docs/../../CHANGELOG.md",
        "/abs/CHANGELOG.md",
        r"docs\CHANGES.md",
        "CHANGELOG\n.md",
    ],
)
def test_resolve_changelog_output_path_rejects_invalid(badPath: str) -> None:
    """Reject empty, absolute, backslash, multiline, and parent-traversal changelog paths."""
    with pytest.raises(ReleaseError):
        resolveChangelogOutputPath(badPath)


def test_render_starter_changelog_minimal_and_seeded() -> None:
    """Render valid Keep a Changelog Markdown for both minimal and git-seeded modes."""
    minimal = renderStarterChangelog()
    assert not any(line.endswith(" ") for line in minimal.splitlines())
    assert minimal.startswith("# Changelog\n")
    assert "## [Unreleased]\n\n### Added\n\n- Initial release.\n" in minimal

    seeded = renderStarterChangelog(
        releases=(
            ChangelogReleaseEntry(version="1.1.0", date="2026-12-22", entries=("Add feature B", "Fix bug C")),
            ChangelogReleaseEntry(version="1.0.0", date="", entries=("Initial commit",)),
        ),
        unreleasedEntries=("Work in progress",),
    )
    assert not any(line.endswith(" ") for line in seeded.splitlines())
    assert "## [Unreleased]\n\n- Work in progress\n" in seeded
    section110 = extractChangelogSection(seeded, "1.1.0")
    assert section110 is not None
    assert section110.heading == "## [1.1.0] - 2026-12-22"
    assert section110.body == "- Add feature B\n- Fix bug C"
    section100 = extractChangelogSection(seeded, "1.0.0")
    assert section100 is not None
    assert section100.heading == "## [1.0.0]"
    assert section100.body == "- Initial commit"


def test_create_starter_changelog_minimal_overwrite_symlink_and_guards(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Support dry-run, creation, overwrite protection, symlink safety, option guards, and CLI exit codes."""
    repo, _ = _createRepoWithChangelog(tmp_path, name="minch")
    changelogPath = repo / "CHANGELOG.md"

    # Dry-run previews without creating CHANGELOG.md.
    dryMessages: list[str] = []
    dryResult = createStarterChangelog(projectRoot=repo, dryRun=True, onMessage=dryMessages.append)
    assert dryResult == ChangelogResult(
        path=Path("CHANGELOG.md"),
        content=renderStarterChangelog(),
        tagCount=0,
        dryRun=True,
        overwritten=False,
    )
    assert not changelogPath.exists()
    assert any("would create CHANGELOG.md" in msg and "no matching version tags" in msg for msg in dryMessages)

    # Real run succeeds even with uncommitted local edits.
    (repo / "wip.txt").write_text("wip", encoding="utf-8")
    createMessages: list[str] = []
    result = createStarterChangelog(projectRoot=repo, onMessage=createMessages.append)
    assert result.dryRun is False
    assert result.overwritten is False
    assert result.tagCount == 0
    assert changelogPath.read_text(encoding="utf-8") == renderStarterChangelog()
    assert any("Created CHANGELOG.md" in msg for msg in createMessages)

    # Existing changelog is protected unless --force is passed.
    changelogPath.write_text("# Custom\n", encoding="utf-8")
    with pytest.raises(ReleaseError, match="already exists"):
        createStarterChangelog(projectRoot=repo)
    assert changelogPath.read_text(encoding="utf-8") == "# Custom\n"

    # Dry-run on existing file warns without touching it.
    warnMessages: list[str] = []
    dryExisting = createStarterChangelog(projectRoot=repo, dryRun=True, onMessage=warnMessages.append)
    assert dryExisting.overwritten is True
    assert any("pass --force to overwrite" in msg for msg in warnMessages)
    assert changelogPath.read_text(encoding="utf-8") == "# Custom\n"

    # --force overwrites cleanly.
    forced = createStarterChangelog(projectRoot=repo, force=True)
    assert forced.overwritten is True
    assert changelogPath.read_text(encoding="utf-8") == renderStarterChangelog()
    changelogPath.unlink()

    # Case-insensitive existing changelog.md is detected and protected instead of creating a duplicate.
    lowerChangelog = repo / "changelog.md"
    lowerChangelog.write_text("# Existing lowercase\n", encoding="utf-8")
    with pytest.raises(ReleaseError, match=r"changelog\.md already exists"):
        createStarterChangelog(projectRoot=repo)
    lowerChangelog.unlink()

    # Directory target and broken symlink handling.
    changelogPath.mkdir()
    with pytest.raises(ReleaseError, match="is a directory"):
        createStarterChangelog(projectRoot=repo, force=True)
    changelogPath.rmdir()

    outsideTarget = tmp_path / "outside_changelog.md"
    changelogPath.symlink_to(outsideTarget)
    with pytest.raises(ReleaseError, match="already exists"):
        createStarterChangelog(projectRoot=repo)
    createStarterChangelog(projectRoot=repo, force=True)
    assert not changelogPath.is_symlink()
    assert not outsideTarget.exists()
    changelogPath.unlink()

    # Non-repo and conflicting arguments / option guards.
    notRepo = tmp_path / "notrepo"
    notRepo.mkdir()
    (notRepo / "pyproject.toml").write_text('[project]\nname = "notrepo"\n', encoding="utf-8")
    with pytest.raises(ReleaseError, match="project root folder"):
        createStarterChangelog(projectRoot=notRepo)
    with pytest.raises(ReleaseError, match="Cannot specify both"):
        createStarterChangelog(projectRoot=repo, changelogPath=Path("A.md"), filename="B.md")
    with pytest.raises(ReleaseError, match="createStarterChangelog"):
        createRelease(ReleaseOptions(changelog=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelogFilename"):
        createRelease(ReleaseOptions(bump="bugfix", changelogFilename="A.md"), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelog options"):
        resumeRelease(ReleaseOptions(resume=True, changelogFilename="A.md"), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelog options"):
        createGithubReleaseWorkflow(ReleaseOptions(githubWorkflow=True, changelog=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="extractChangelog"):
        createRelease(ReleaseOptions(extractChangelog=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelogTarget"):
        createRelease(ReleaseOptions(bump="bugfix", changelogTarget="1.2.3"), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelogUnreleased"):
        createRelease(ReleaseOptions(bump="bugfix", changelogUnreleased=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelogLatest"):
        createRelease(ReleaseOptions(bump="bugfix", changelogLatest=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelogRelease"):
        createRelease(ReleaseOptions(bump="bugfix", changelogRelease="break"), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelogAppend"):
        createRelease(ReleaseOptions(bump="bugfix", changelogAppend=("Add item.",)), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelog options"):
        resumeRelease(ReleaseOptions(resume=True, extractChangelog=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelog options"):
        resumeRelease(ReleaseOptions(resume=True, changelogRelease="break"), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelog options"):
        resumeRelease(ReleaseOptions(resume=True, changelogAppend=("Add item.",)), projectRoot=repo)
    with pytest.raises(ReleaseError, match="changelog options"):
        createGithubReleaseWorkflow(
            ReleaseOptions(githubWorkflow=True, changelogTarget="v1.2.3"),
            projectRoot=repo,
        )
    with pytest.raises(ReleaseError, match="changelog options"):
        createGithubReleaseWorkflow(
            ReleaseOptions(githubWorkflow=True, changelogRelease="v1.2.3"),
            projectRoot=repo,
        )
    with pytest.raises(ReleaseError, match="changelog options"):
        createGithubReleaseWorkflow(
            ReleaseOptions(githubWorkflow=True, changelogAppend=("Add item.",)),
            projectRoot=repo,
        )

    # CLI exit codes: --init dry-run, create, conflict, --force, -C before subcommand, invalid filename.
    assert main(["changelog", "--init", "--dry-run", "-C", str(repo)]) == 0
    assert "Dry run: would create CHANGELOG.md" in capsys.readouterr().out
    assert not changelogPath.exists()

    assert main(["-C", str(repo), "changelog", "--init"]) == 0
    assert "Created CHANGELOG.md" in capsys.readouterr().out
    assert changelogPath.is_file()

    assert main(["changelog", "--init", "-C", str(repo)]) == 1
    assert "already exists" in capsys.readouterr().err

    assert main(["changelog", "--init", "--force", "-C", str(repo)]) == 0
    assert "Updated CHANGELOG.md" in capsys.readouterr().out

    assert main(["changelog", "--init", "../bad.md", "-C", str(repo)]) == 1
    assert "relative path" in capsys.readouterr().err


def test_create_starter_changelog_seeded_from_git_tags_and_config(tmp_path: Path) -> None:
    """Seed version sections and Unreleased from git tags, filtering bump commits and respecting config."""
    repo, _ = _createRepoWithChangelog(tmp_path, name="seeded")

    # Tag initial commit as v1.0.0 (lightweight tag).
    _runGit(repo, "tag", "v1.0.0")

    # Non-matching tag should be ignored.
    _runGit(repo, "tag", "notes-snapshot")

    # Add feature commits + tablish bump commit and annotate v1.1.0.
    (repo / "a.txt").write_text("a\n", encoding="utf-8")
    _runGit(repo, "add", "a.txt")
    _runGit(repo, "commit", "-m", "Add alpha feature")

    (repo / "b.txt").write_text("b\n", encoding="utf-8")
    _runGit(repo, "add", "b.txt")
    _runGit(repo, "commit", "-m", "Fix beta bug")

    (repo / "semver.txt").write_text("1.1.0", encoding="utf-8")
    _runGit(repo, "add", "semver.txt")
    _runGit(repo, "commit", "-m", "Bump semver to 1.1.0")
    _runGit(repo, "tag", "-a", "v1.1.0", "-m", "Release 1.1.0")

    # Second tag on the exact same commit tests empty-range fallback ("- Release 1.1.1.").
    _runGit(repo, "tag", "-a", "v1.1.1", "-m", "Release 1.1.1")

    # Unreleased commit after latest tag.
    (repo / "c.txt").write_text("c\n", encoding="utf-8")
    _runGit(repo, "add", "c.txt")
    _runGit(repo, "commit", "-m", "Start upcoming gamma work")

    messages: list[str] = []
    result = createStarterChangelog(projectRoot=repo, onMessage=messages.append)
    assert result.tagCount == 3
    assert result.path == Path("CHANGELOG.md")
    assert any("seeded from 3 version tags" in msg for msg in messages)
    assert not any("Set `changelog-file" in msg for msg in messages)

    content = (repo / "CHANGELOG.md").read_text(encoding="utf-8")
    assert "## [Unreleased]\n\n- Start upcoming gamma work\n" in content
    assert "Bump semver to 1.1.0" not in content
    assert "notes-snapshot" not in content

    # Verify ordering (1.1.1 > 1.1.0 > 1.0.0) and that every generated section passes verifyChangelogEntry().
    assert content.index("## [1.1.1]") < content.index("## [1.1.0]") < content.index("## [1.0.0]")
    sec111 = verifyChangelogEntry(repo, "1.1.1")
    sec110 = verifyChangelogEntry(repo, "1.1.0")
    sec100 = verifyChangelogEntry(repo, "1.0.0")
    assert sec111 is not None and sec111.body == "- Release 1.1.1."
    assert sec110 is not None and sec110.body == "- Fix beta bug\n- Add alpha feature"
    assert sec100 is not None and sec100.body == "- Initial commit"

    # Custom filename override prints a helpful config note.
    overrideMessages: list[str] = []
    overrideResult = createStarterChangelog(
        projectRoot=repo,
        filename="docs/HISTORY.md",
        onMessage=overrideMessages.append,
    )
    assert overrideResult.path == Path("docs/HISTORY.md")
    assert (repo / "docs" / "HISTORY.md").is_file()
    assert any('changelog-file = "docs/HISTORY.md"' in msg for msg in overrideMessages)

    # Configured changelog-file + custom tag-format are respected without extra config note.
    _runGit(repo, "tag", "-a", "release-2.0.0", "-m", "Release 2.0.0")
    (repo / "tablish.kdl").write_text(
        'tag-format "release-{version}"\nchangelog-file "docs/CHANGES.md"\n',
        encoding="utf-8",
    )
    cfgMessages: list[str] = []
    cfgResult = createStarterChangelog(projectRoot=repo, onMessage=cfgMessages.append)
    assert cfgResult.path == Path("docs/CHANGES.md")
    assert cfgResult.tagCount == 1
    assert any("seeded from 1 version tag" in msg for msg in cfgMessages)
    assert not any("Set `changelog-file" in msg for msg in cfgMessages)
    assert "## [2.0.0]" in (repo / "docs" / "CHANGES.md").read_text(encoding="utf-8")

    # Disabled changelog-file emits warning.
    (repo / "tablish.kdl").write_text("changelog-file #false\n", encoding="utf-8")
    disabledMessages: list[str] = []
    createStarterChangelog(projectRoot=repo, dryRun=True, onMessage=disabledMessages.append)
    assert any("`changelog-file` is currently disabled" in msg for msg in disabledMessages)


def test_extract_latest_changelog_section() -> None:
    """Extract top, unreleased, or latest version H2 sections, ignoring code fences."""
    content = textwrap.dedent(
        """\
        # Changelog

        ## [Unreleased]

        ```md
        ## 9.9.9
        fake header inside fence
        ```

        - Upcoming work

        ## [1.4.0] - 2026-12-22

        ### Added
        - Shiny feature.

        ## [1.3.0] - 2026-12-01

        - Older release.
        """,
    )
    top = extractTopChangelogSection(content)
    assert top == ChangelogSection(
        path=Path(DEFAULT_CHANGELOG_FILE),
        version=None,
        heading="## [Unreleased]",
        body="```md\n## 9.9.9\nfake header inside fence\n```\n\n- Upcoming work",
    )
    assert extractUnreleasedChangelogSection(content) == top

    latest = extractLatestChangelogSection(content)
    assert latest == ChangelogSection(
        path=Path(DEFAULT_CHANGELOG_FILE),
        version="1.4.0",
        heading="## [1.4.0] - 2026-12-22",
        body="### Added\n- Shiny feature.",
    )

    # When Unreleased is absent, top section is the first version section.
    noUnreleased = "# Changelog\n\n## [1.4.0]\n- Only version.\n"
    assert extractTopChangelogSection(noUnreleased) == ChangelogSection(
        path=Path(DEFAULT_CHANGELOG_FILE),
        version="1.4.0",
        heading="## [1.4.0]",
        body="- Only version.",
    )
    assert extractUnreleasedChangelogSection(noUnreleased) is None
    assert extractLatestChangelogSection("# Changelog\n\n## [Unreleased]\n\n- WIP\n") is None


def test_extract_changelog_cli_stdout_file_targets_and_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Extract top, unreleased, latest, or targeted section to stdout or file with clear error handling."""
    # Works even in a plain directory without git or pyproject.toml/tablish.kdl.
    plainDir = tmp_path / "plain"
    plainDir.mkdir()
    (plainDir / "changelog.md").write_text(
        textwrap.dedent(
            """\
            # Changelog

            ## [Unreleased]
            - WIP

            ## [2.0.0] - 2026-12-22
            - Major release notes.

            ## [1.5.0] - 2026-11-01
            - Earlier release notes.

            ## [1.4.0] - 2026-10-01
            """,
        ),
        encoding="utf-8",
    )

    # Default `tablish changelog` (and explicit `--extract`) prints the top section (Unreleased here).
    assert main(["changelog", "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == "- WIP\n"

    assert main(["changelog", "--extract", "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == "- WIP\n"

    # Explicit `--unreleased` selects Unreleased; `--latest` selects first version after Unreleased (2.0.0).
    assert main(["changelog", "--extract", "--unreleased", "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == "- WIP\n"

    assert main(["changelog", "--extract", "--latest", "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == "- Major release notes.\n"

    assert main(["changelog", "--latest", "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == "- Major release notes.\n"

    # Default extract with --target works without explicit --extract too.
    assert main(["changelog", "--target", "1.5.0", "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == "- Earlier release notes.\n"

    # --extract with output file outside project root writes file and stays silent on stdout.
    outsideNotes = tmp_path / "runner_temp" / "release-notes.md"
    assert main(["changelog", "--extract", "--latest", str(outsideNotes), "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == ""
    assert outsideNotes.read_text(encoding="utf-8") == "- Major release notes.\n"

    # --target accepts both bare semver and tags matching tag-format.
    assert main(["changelog", "--extract", "--target", "1.5.0", "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == "- Earlier release notes.\n"
    assert main(["changelog", "--extract", "--target", "v1.5.0", "-C", str(plainDir)]) == 0
    assert capsys.readouterr().out == "- Earlier release notes.\n"

    # When no Unreleased heading exists, default extracts the top version section; --unreleased fails.
    noUnreleasedDir = tmp_path / "no_unreleased"
    noUnreleasedDir.mkdir()
    (noUnreleasedDir / "CHANGELOG.md").write_text("# Changelog\n\n## [3.0.0]\n- Direct release.\n", encoding="utf-8")
    assert main(["changelog", "-C", str(noUnreleasedDir)]) == 0
    assert capsys.readouterr().out == "- Direct release.\n"
    assert main(["changelog", "--extract", "--unreleased", "-C", str(noUnreleasedDir)]) == 1
    assert "No 'Unreleased' section found" in capsys.readouterr().err

    # Empty section, missing version, invalid target, mutually exclusive selectors, and directory output fail cleanly.
    assert main(["changelog", "--extract", "--target", "1.4.0", "-C", str(plainDir)]) == 1
    assert "is empty" in capsys.readouterr().err

    missingOut = tmp_path / "should_not_exist.md"
    assert main(["changelog", "--extract", "--target", "9.9.9", str(missingOut), "-C", str(plainDir)]) == 1
    assert "No section for version 9.9.9" in capsys.readouterr().err
    assert not missingOut.exists()

    assert main(["changelog", "--extract", "--target", "not-a-ver", "-C", str(plainDir)]) == 1
    assert "Invalid version or tag" in capsys.readouterr().err

    with pytest.raises(ReleaseError, match="Cannot combine more than one"):
        extractChangelog(projectRoot=plainDir, unreleased=True, latest=True)
    with pytest.raises(ReleaseError, match="Cannot combine more than one"):
        extractChangelog(projectRoot=plainDir, target="1.5.0", latest=True)

    outDir = tmp_path / "dir_out"
    outDir.mkdir()
    with pytest.raises(ReleaseError, match="is a directory"):
        extractChangelog(projectRoot=plainDir, outputPath=outDir)

    # Project with semver 1.2.3, custom tag-format, and custom changelog-file with empty Unreleased + 1.3.0.
    repo, _ = _createRepoWithChangelog(
        tmp_path,
        name="extractcfg",
        changelogContent="# Changelog\n\n## [Unreleased]\n\n## [1.3.0]\n- Ahead of semver.\n",
        changelogRelPath="docs/CHANGES.md",
        extraTablishToml='tag-format = "release-{version}"\nchangelog-file = "docs/CHANGES.md"\n',
    )
    # Top section is empty Unreleased -> default errors; --latest picks 1.3.0 (ahead of semver.txt's 1.2.3).
    with pytest.raises(ReleaseError, match="is empty"):
        extractChangelog(projectRoot=repo)
    assert extractChangelog(projectRoot=repo, latest=True).version == "1.3.0"
    assert extractChangelog(projectRoot=repo, target="release-1.3.0").body == "- Ahead of semver."

    # Missing changelog and disabled changelog fail with helpful messages.
    (repo / "docs" / "CHANGES.md").unlink()
    with pytest.raises(ReleaseError, match=r"Configured changelog-file 'docs/CHANGES\.md' was not found"):
        extractChangelog(projectRoot=repo)

    (repo / "tablish.kdl").write_text("changelog-file #false\n", encoding="utf-8")
    with pytest.raises(ReleaseError, match="Changelog is disabled"):
        extractChangelog(projectRoot=repo)

    emptyDir = tmp_path / "no_changelog"
    emptyDir.mkdir()
    with pytest.raises(ReleaseError, match=r"No CHANGELOG\.md found"):
        extractChangelog(projectRoot=emptyDir)


def test_render_promoted_changelog_styles_fences_and_crlf() -> None:
    """Promote Unreleased while preserving file heading style, fenced blocks, and CRLF endings."""
    fixedDate = datetime.date(2026, 12, 22)

    # Standard Keep a Changelog with fenced code blocks and CRLF.
    keepContent = textwrap.dedent(
        """\
        # Changelog

        ```md
        ## [Unreleased]
        ## [1.4.0]
        ```

        ## [Unreleased]

        ### Added
        - Cool feature.

        ## [1.3.0] - 2026-12-01

        - Old release.
        """,
    ).replace("\n", "\r\n")
    promotedResult = renderPromotedChangelog(keepContent, "1.4.0", releaseDate=fixedDate)
    assert promotedResult.heading == "## [1.4.0] - 2026-12-22"
    assert (
        "## [Unreleased]\r\n\r\n## [1.4.0] - 2026-12-22\r\n\r\n### Added\r\n- Cool feature.\r\n"
        in promotedResult.content
    )
    assert extractChangelogSection(promotedResult.content, "1.4.0") is not None

    # Unbracketed heading with v-prefixed existing version style.
    vContent = "# Changelog\n\n## Unreleased\n\n- Fix crash.\n\n## v1.3.0 - 2026-12-01\n- Prev.\n"
    vPromoted, vHeading = renderPromotedChangelog(vContent, "1.3.1", releaseDate=fixedDate)
    assert vHeading == "## v1.3.1 - 2026-12-22"
    assert "## Unreleased\n\n## v1.3.1 - 2026-12-22\n\n- Fix crash.\n" in vPromoted

    # Bracketed + v-prefixed existing version style.
    bvContent = "# Changelog\n\n## [Unreleased]\n- Thing.\n\n## [v1.0.0] - 2026-01-01\n- Init.\n"
    bvPromoted, bvHeading = renderPromotedChangelog(bvContent, "1.1.0", releaseDate=fixedDate)
    assert bvHeading == "## [v1.1.0] - 2026-12-22"
    assert "## [Unreleased]\n\n## [v1.1.0] - 2026-12-22\n- Thing.\n" in bvPromoted

    # Unbracketed without prior versions.
    plainContent = "# Changelog\n\n## Unreleased\n\n- Initial.\n"
    plainPromoted, plainHeading = renderPromotedChangelog(plainContent, "0.1.0", releaseDate=fixedDate)
    assert plainHeading == "## 0.1.0 - 2026-12-22"
    assert "## Unreleased\n\n## 0.1.0 - 2026-12-22\n\n- Initial.\n" in plainPromoted

    # Reject missing Unreleased, empty Unreleased, and duplicate version.
    with pytest.raises(ReleaseError, match="No 'Unreleased' section found"):
        renderPromotedChangelog("# Changelog\n\n## [1.0.0]\n- Init.\n", "1.1.0", releaseDate=fixedDate)
    with pytest.raises(ReleaseError, match="is empty"):
        renderPromotedChangelog(
            "# Changelog\n\n## [Unreleased]\n\n## [1.0.0]\n- Init.\n",
            "1.1.0",
            releaseDate=fixedDate,
        )
    with pytest.raises(ReleaseError, match=r"already has a section for version 1\.3\.0"):
        renderPromotedChangelog(keepContent, "1.3.0", releaseDate=fixedDate)


def test_promote_unreleased_changelog_targets_dry_run_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Promote Unreleased via bump types, explicit/v-prefixed versions, custom tags, dry-run, and CLI."""
    fixedDate = datetime.date(2026, 12, 22)
    initialChangelog = textwrap.dedent(
        """\
        # Changelog

        ## [Unreleased]

        - Breaking API improvement.

        ## [1.2.3] - 2026-12-01

        - Previous release.
        """,
    )
    repo, _ = _createRepoWithChangelog(tmp_path, name="promote", changelogContent=initialChangelog)

    # Dry-run with bump type (`break` -> 2.0.0 from semver.txt 1.2.3) previews without mutating file.
    dryMessages: list[str] = []
    dryResult = promoteUnreleasedChangelog(
        "break",
        projectRoot=repo,
        releaseDate=fixedDate,
        dryRun=True,
        onMessage=dryMessages.append,
    )
    assert dryResult == ChangelogPromoteResult(
        path=Path("CHANGELOG.md"),
        version="2.0.0",
        heading="## [2.0.0] - 2026-12-22",
        content=dryResult.content,
        dryRun=True,
    )
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == initialChangelog
    assert any("would promote Unreleased in CHANGELOG.md to '## [2.0.0] - 2026-12-22'" in m for m in dryMessages)

    # Verify other bump types and explicit/v-prefixed targets resolve properly in dry-run.
    assert (
        promoteUnreleasedChangelog("feature", projectRoot=repo, releaseDate=fixedDate, dryRun=True).version == "1.3.0"
    )
    assert promoteUnreleasedChangelog("bugfix", projectRoot=repo, releaseDate=fixedDate, dryRun=True).version == "1.2.4"
    assert promoteUnreleasedChangelog("v2.1.0", projectRoot=repo, releaseDate=fixedDate, dryRun=True).version == "2.1.0"
    assert promoteUnreleasedChangelog("2.1.0", projectRoot=repo, releaseDate=fixedDate, dryRun=True).version == "2.1.0"

    # Real CLI run with `--release=v2.1.0` writes file and integrates with verify + extract.
    assert main(["changelog", "--release=v2.1.0", "-C", str(repo)]) == 0
    cliOut = capsys.readouterr().out
    assert "promoted Unreleased to '## [2.1.0] - " in cliOut
    verified = verifyChangelogEntry(repo, "2.1.0")
    assert verified is not None
    assert verified.body == "- Breaking API improvement."
    assert extractChangelog(projectRoot=repo, latest=True).version == "2.1.0"

    # Running again immediately fails because the newly added Unreleased section is empty.
    assert main(["changelog", "--release=bugfix", "-C", str(repo)]) == 1
    assert "is empty" in capsys.readouterr().err

    # Custom tag-format and explicit filename override.
    customFile = repo / "docs" / "HISTORY.md"
    customFile.parent.mkdir()
    customFile.write_text("# History\n\n## [Unreleased]\n- Custom entry.\n", encoding="utf-8")
    (repo / "tablish.kdl").write_text('tag-format "release-{version}"\nchangelog-file #false\n', encoding="utf-8")

    # Disabled changelog-file without explicit filename raises error.
    with pytest.raises(ReleaseError, match="Changelog is disabled"):
        promoteUnreleasedChangelog("release-3.0.0", projectRoot=repo, releaseDate=fixedDate)

    # Explicit filename works even when changelog-file is disabled, and matches custom tag-format.
    customResult = promoteUnreleasedChangelog(
        "release-3.0.0",
        projectRoot=repo,
        filename="docs/HISTORY.md",
        releaseDate=fixedDate,
    )
    assert customResult.version == "3.0.0"
    assert "## [Unreleased]\n\n## [3.0.0] - 2026-12-22\n- Custom entry.\n" in customFile.read_text(encoding="utf-8")

    # Missing semver-file for bump target, invalid target, and missing changelog fail cleanly.
    (repo / "semver.txt").unlink()
    with pytest.raises(ReleaseError, match=r"Could not find semver\.txt"):
        promoteUnreleasedChangelog("feature", projectRoot=repo, filename="docs/HISTORY.md")
    with pytest.raises(ReleaseError, match="Invalid release target"):
        promoteUnreleasedChangelog("nonsense", projectRoot=repo, filename="docs/HISTORY.md")
    with pytest.raises(ReleaseError, match="was not found"):
        promoteUnreleasedChangelog("1.0.0", projectRoot=repo, filename="docs/MISSING.md")


def test_render_appended_changelog_variants() -> None:
    """Append bullets to existing lists or start fresh lists across Markdown structures and CRLF."""
    # 1. Existing `- ` bullet list appends immediately below last item.
    bulletContent = "# Changelog\n\n## [Unreleased]\n\n- First.\n- Second.\n\n## [1.0.0]\n- Init.\n"
    assert (
        renderAppendedChangelog(bulletContent, "Third.")
        == "# Changelog\n\n## [Unreleased]\n\n- First.\n- Second.\n- Third.\n\n## [1.0.0]\n- Init.\n"
    )

    # 2. Existing `* ` list preserves bullet marker, including after nested/continuation lines.
    starContent = "# Changelog\n\n## [Unreleased]\n\n* First\n  continued.\n  * Sub-item.\n\n## [1.0.0]\n- Init.\n"
    assert (
        renderAppendedChangelog(starContent, "Second.")
        == "# Changelog\n\n## [Unreleased]\n\n* First\n  continued.\n  * Sub-item.\n* Second.\n\n## [1.0.0]\n- Init.\n"
    )

    # 3. Last thing is a prose paragraph -> starts a fresh `- ` list after a blank line.
    proseContent = "# Changelog\n\n## [Unreleased]\n\n- Old bullet.\n\nSome prose note.\n\n## [1.0.0]\n- Init.\n"
    assert renderAppendedChangelog(proseContent, "Fresh bullet.") == (
        "# Changelog\n\n## [Unreleased]\n\n- Old bullet.\n\nSome prose note.\n\n- Fresh bullet.\n\n## [1.0.0]\n- Init.\n"
    )

    # 4. Last thing is an H3 heading or ordered list -> starts a fresh `- ` list.
    headingContent = "# Changelog\n\n## [Unreleased]\n\n### Added\n\n## [1.0.0]\n- Init.\n"
    assert (
        renderAppendedChangelog(headingContent, "New API.")
        == "# Changelog\n\n## [Unreleased]\n\n### Added\n\n- New API.\n\n## [1.0.0]\n- Init.\n"
    )
    orderedContent = "# Changelog\n\n## [Unreleased]\n\n1. Step one.\n\n## [1.0.0]\n- Init.\n"
    assert (
        renderAppendedChangelog(orderedContent, "Bullet note.")
        == "# Changelog\n\n## [Unreleased]\n\n1. Step one.\n\n- Bullet note.\n\n## [1.0.0]\n- Init.\n"
    )

    # 5. Last thing is a top-level fenced code block containing `- fake` -> starts a fresh list.
    fencedContent = (
        "# Changelog\n\n```md\n## [Unreleased]\n```\n\n## [Unreleased]\n\n```sh\n- not a bullet\n```\n\n## [1.0.0]\n"
    )
    assert renderAppendedChangelog(fencedContent, "Real bullet.") == (
        "# Changelog\n\n```md\n## [Unreleased]\n```\n\n## [Unreleased]\n\n"
        + "```sh\n- not a bullet\n```\n\n- Real bullet.\n\n## [1.0.0]\n"
    )

    # 6. Empty Unreleased (with blank line, without blank line, and at EOF without trailing newline).
    assert (
        renderAppendedChangelog("# Changelog\n\n## [Unreleased]\n\n## [1.0.0]\n", "First!")
        == "# Changelog\n\n## [Unreleased]\n\n- First!\n\n## [1.0.0]\n"
    )
    assert (
        renderAppendedChangelog("# Changelog\n\n## [Unreleased]\n## [1.0.0]\n", "First!")
        == "# Changelog\n\n## [Unreleased]\n\n- First!\n\n## [1.0.0]\n"
    )
    assert (
        renderAppendedChangelog("# Changelog\n\n## [Unreleased]", "First!")
        == "# Changelog\n\n## [Unreleased]\n\n- First!\n"
    )

    # 7. Multiline message indents continuation lines and CRLF endings are preserved.
    crlfContent = "# Changelog\r\n\r\n## [Unreleased]\r\n\r\n- Existing.\r\n"
    assert (
        renderAppendedChangelog(crlfContent, "Line one.\nLine two.")
        == "# Changelog\r\n\r\n## [Unreleased]\r\n\r\n- Existing.\r\n- Line one.\r\n  Line two.\r\n"
    )

    # 8. Errors on missing Unreleased or blank message.
    with pytest.raises(ReleaseError, match="No 'Unreleased' section found"):
        renderAppendedChangelog("# Changelog\n\n## [1.0.0]\n- Init.\n", "Hello.")
    with pytest.raises(ReleaseError, match="must be non-empty"):
        renderAppendedChangelog(bulletContent, "   \n  ")


def test_append_unreleased_changelog_cli_multiple_dry_run_and_promote(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Append via dry-run, single/repeated CLI --append, custom filename, and promote cleanly."""
    initialChangelog = "# Changelog\n\n## [Unreleased]\n\n## [1.2.3] - 2026-12-01\n\n- Initial.\n"
    repo, _ = _createRepoWithChangelog(tmp_path, name="appenddemo", changelogContent=initialChangelog)

    # Dry-run previews without touching CHANGELOG.md.
    dryMessages: list[str] = []
    dryResult = appendUnreleasedChangelog(
        "Preview entry.",
        projectRoot=repo,
        dryRun=True,
        onMessage=dryMessages.append,
    )
    assert dryResult == ChangelogAppendResult(
        path=Path("CHANGELOG.md"),
        entries=("Preview entry.",),
        content="# Changelog\n\n## [Unreleased]\n\n- Preview entry.\n\n## [1.2.3] - 2026-12-01\n\n- Initial.\n",
        dryRun=True,
    )
    assert (repo / "CHANGELOG.md").read_text(encoding="utf-8") == initialChangelog
    assert any("would append 1 entry" in msg for msg in dryMessages)

    # Single and repeated CLI `--append` flags work and compose cleanly.
    assert main(["changelog", "--append=First feature.", "-C", str(repo)]) == 0
    assert "appended 1 entry to Unreleased" in capsys.readouterr().out

    assert main(["changelog", "--append=Second feature.", "--append", "Third fix.", "-C", str(repo)]) == 0
    assert "appended 2 entries to Unreleased" in capsys.readouterr().out

    # Promoting and extracting the appended entries works seamlessly end-to-end.
    promoteUnreleasedChangelog("feature", projectRoot=repo, releaseDate=datetime.date(2026, 12, 22))
    extracted = extractChangelog(projectRoot=repo, latest=True)
    assert extracted.version == "1.3.0"
    assert extracted.body == "- First feature.\n- Second feature.\n- Third fix."

    # Empty message, disabled config, and explicit filename override.
    assert main(["changelog", "--append=   ", "-C", str(repo)]) == 1
    assert "must be non-empty" in capsys.readouterr().err

    customFile = repo / "docs" / "HISTORY.md"
    customFile.parent.mkdir()
    customFile.write_text("# History\n\n## [Unreleased]\n\nSome intro.\n", encoding="utf-8")
    (repo / "tablish.kdl").write_text("changelog-file #false\n", encoding="utf-8")
    with pytest.raises(ReleaseError, match="Changelog is disabled"):
        appendUnreleasedChangelog("Blocked.", projectRoot=repo)
    appendUnreleasedChangelog("Allowed via filename.", projectRoot=repo, filename="docs/HISTORY.md")
    assert customFile.read_text(encoding="utf-8") == (
        "# History\n\n## [Unreleased]\n\nSome intro.\n\n- Allowed via filename.\n"
    )
    with pytest.raises(ReleaseError, match="At least one"):
        appendUnreleasedChangelog([], projectRoot=repo, filename="docs/HISTORY.md")
