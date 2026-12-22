"""Tests for tablish GitHub Actions release workflow generation."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tablish import (
    DEFAULT_GITHUB_WORKFLOW_PATH,
    ReleaseError,
    ReleaseOptions,
    WorkflowResult,
    collectReleaseMetadata,
    createGithubReleaseWorkflow,
    createRelease,
    main,
    renderGithubReleaseWorkflow,
    resolveWorkflowPath,
    resumeRelease,
    tagFormatToGithubPattern,
    tagFormatToRegex,
)


def _initProject(tmpPath: Path, *, name: str = "demo", pyprojectBody: str | None = None) -> Path:
    """Create a minimal git repository root configured for tablish."""
    repo = tmpPath / name
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    body = pyprojectBody if pyprojectBody is not None else f'[project]\nname = "{name}"\n'
    (repo / "pyproject.toml").write_text(body, encoding="utf-8")
    return repo


@pytest.mark.parametrize(
    ("tagFormat", "expectedPattern"),
    [
        ("v{version}", "v[0-9]+.[0-9]+.[0-9]+"),
        ("{version}", "[0-9]+.[0-9]+.[0-9]+"),
        ("release-{version}", "release-[0-9]+.[0-9]+.[0-9]+"),
        ("pkg/v{version}", "pkg/v[0-9]+.[0-9]+.[0-9]+"),
        ("v{version}+build", r"v[0-9]+.[0-9]+.[0-9]+\+build"),
        ("v[rel]*?-{version}", r"v\[rel\]\*\?-[0-9]+.[0-9]+.[0-9]+"),
        ("!v{version}", r"\!v[0-9]+.[0-9]+.[0-9]+"),
        ("v!{version}", "v![0-9]+.[0-9]+.[0-9]+"),
        ("v{{lit}}-{version}", "v{lit}-[0-9]+.[0-9]+.[0-9]+"),
        ("v{version!s}", "v[0-9]+.[0-9]+.[0-9]+"),
    ],
)
def test_tag_format_to_github_pattern(tagFormat: str, expectedPattern: str) -> None:
    """Convert tag-format templates into strict GitHub Actions semver tag filter patterns."""
    assert tagFormatToGithubPattern(tagFormat) == expectedPattern


@pytest.mark.parametrize(
    "badFormat",
    [
        "",
        "   ",
        "v{version}\n",
        "v{version}\r",
        "v{other}",
        "v{version:>10}",
        "v{version!r}",
        "v{unclosed",
    ],
)
def test_tag_format_to_github_pattern_rejects_invalid(badFormat: str) -> None:
    """Reject empty, multiline, or unsupported tag-format templates."""
    with pytest.raises(ReleaseError):
        tagFormatToGithubPattern(badFormat)


@pytest.mark.parametrize(
    ("rawFilename", "expectedRelPath"),
    [
        ("release.yml", Path(".github/workflows/release.yml")),
        ("publish.yaml", Path(".github/workflows/publish.yaml")),
        ("gh-release", Path(".github/workflows/gh-release.yml")),
        ("  my.release.yml  ", Path(".github/workflows/my.release.yml")),
    ],
)
def test_resolve_workflow_path(rawFilename: str, expectedRelPath: Path) -> None:
    """Resolve valid workflow filenames under .github/workflows/, appending .yml if omitted."""
    assert resolveWorkflowPath(rawFilename) == expectedRelPath


@pytest.mark.parametrize(
    "badFilename",
    [
        "",
        "   ",
        "sub/release.yml",
        ".github/workflows/release.yml",
        r"sub\release.yml",
        ".",
        "..",
        ".yml",
        ".hidden.yml",
        "release.txt",
        "release.YML",
        "release\n.yml",
    ],
)
def test_resolve_workflow_path_rejects_invalid(badFilename: str) -> None:
    """Reject paths, hidden names, empty strings, and non-YAML extensions."""
    with pytest.raises(ReleaseError):
        resolveWorkflowPath(badFilename)


def _extractReleaseRunBlock(workflowYaml: str) -> str:
    """Extract the shell `run: |` block from the Create GitHub Release step."""
    match = re.search(r"run: \|\n((?:[ ]{10}.*\n?)+)", workflowYaml)
    assert match is not None
    return textwrap.dedent(match.group(1))


@pytest.mark.parametrize(
    ("tagFormat", "sampleTag", "expectedVersion"),
    [
        ("v{version}", "v1.2.3", "1.2.3"),
        ("{version}", "2.0.0", "2.0.0"),
        ("release-{version}", "release-0.9.1", "0.9.1"),
        ("pkg/v{version}", "pkg/v3.4.5", "3.4.5"),
        ("v{version}+build", "v1.0.0+build", "1.0.0"),
        ("v'{version}", "v'1.2.3", "1.2.3"),
    ],
)
def test_tag_format_to_regex(tagFormat: str, sampleTag: str, expectedVersion: str) -> None:
    """Convert tag-format templates into full-match regexes capturing the semver version."""
    pattern = tagFormatToRegex(tagFormat)
    match = re.fullmatch(pattern, sampleTag)
    assert match is not None
    assert match.group("version") == expectedVersion
    assert re.fullmatch(pattern, f"{sampleTag}-extra") is None


def test_render_github_release_workflow_default_and_custom() -> None:
    """Render least-privilege GitHub Actions YAML delegating changelog extraction to `uvx tablish`."""
    rendered = renderGithubReleaseWorkflow()
    assert not any(line.endswith(" ") for line in rendered.splitlines())
    assert "      - 'v[0-9]+.[0-9]+.[0-9]+'\n" in rendered
    assert "permissions: {}\n" in rendered
    assert "      contents: write\n" in rendered
    assert "uses: actions/checkout@v7\n" in rendered
    assert "persist-credentials: false\n" in rendered
    assert "GH_TOKEN: ${{ secrets.GITHUB_TOKEN }}\n" in rendered
    assert "GH_REPO: ${{ github.repository }}\n" in rendered
    assert 'if uvx tablish changelog --extract --target "$GITHUB_REF_NAME" "$NOTES_FILE"; then\n' in rendered
    assert 'gh release create "$GITHUB_REF_NAME" --verify-tag --notes-file "$NOTES_FILE"\n' in rendered
    assert 'gh release create "$GITHUB_REF_NAME" --verify-tag --generate-notes\n' in rendered

    quotedRendered = renderGithubReleaseWorkflow("v'{version}")
    assert "      - 'v''[0-9]+.[0-9]+.[0-9]+'\n" in quotedRendered

    noChangelogRendered = renderGithubReleaseWorkflow(changelogEnabled=False)
    assert "actions/checkout" not in noChangelogRendered
    assert "uvx tablish" not in noChangelogRendered
    assert 'run: gh release create "$GITHUB_REF_NAME" --verify-tag --generate-notes\n' in noChangelogRendered


def test_workflow_release_step_uses_extracted_notes_or_falls_back(tmp_path: Path) -> None:
    """Run the rendered workflow shell block with shims for `uvx` and `gh` to verify notes and fallback."""
    binDir = tmp_path / "bin"
    binDir.mkdir()
    ghLog = tmp_path / "gh_calls.txt"

    # Shim `uvx tablish ...` -> `sys.executable -m tablish ...` using this checkout.
    repoSourceRoot = Path(__file__).resolve().parent.parent
    uvxShim = binDir / "uvx"
    uvxShim.write_text(
        f'#!/bin/sh\nshift\nPYTHONPATH="{repoSourceRoot}" exec "{sys.executable}" -m tablish "$@"\n',
        encoding="utf-8",
    )
    uvxShim.chmod(0o755)

    ghShim = binDir / "gh"
    ghShim.write_text(
        f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{ghLog}"\n',
        encoding="utf-8",
    )
    ghShim.chmod(0o755)

    runBlock = _extractReleaseRunBlock(renderGithubReleaseWorkflow())
    repo = _initProject(tmp_path, name="wfexec")
    notesFile = tmp_path / "release-notes.md"
    baseEnv = {
        **os.environ,
        "PATH": f"{binDir}{os.pathsep}{os.environ.get('PATH', '')}",
        "NOTES_FILE": str(notesFile),
    }

    # 1. No CHANGELOG.md -> falls back to --generate-notes.
    proc = subprocess.run(
        ["sh", "-c", runBlock],
        cwd=repo,
        env={**baseEnv, "GITHUB_REF_NAME": "v1.2.3"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.returncode == 0
    assert ghLog.read_text(encoding="utf-8").strip() == "release create v1.2.3 --verify-tag --generate-notes"
    assert not notesFile.exists()

    # 2. Matching CHANGELOG.md section -> passes --notes-file with extracted body.
    ghLog.unlink()
    (repo / "CHANGELOG.md").write_text(
        "# Changelog\n\n## [1.2.3] - 2026-12-22\n\n- Added feature X.\n\n## [1.2.2]\n- Old.\n",
        encoding="utf-8",
    )
    subprocess.run(
        ["sh", "-c", runBlock],
        cwd=repo,
        env={**baseEnv, "GITHUB_REF_NAME": "v1.2.3"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert ghLog.read_text(encoding="utf-8").strip() == f"release create v1.2.3 --verify-tag --notes-file {notesFile}"
    assert notesFile.read_text(encoding="utf-8") == "- Added feature X.\n"

    # 3. Missing version in CHANGELOG.md -> falls back to --generate-notes instead of reusing older notes.
    ghLog.unlink()
    notesFile.unlink()
    subprocess.run(
        ["sh", "-c", runBlock],
        cwd=repo,
        env={**baseEnv, "GITHUB_REF_NAME": "v9.9.9"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert ghLog.read_text(encoding="utf-8").strip() == "release create v9.9.9 --verify-tag --generate-notes"
    assert not notesFile.exists()


def test_create_github_workflow_dry_run_create_force_and_info(tmp_path: Path) -> None:
    """Support dry-run preview, creation, overwrite protection, --force, and `tablish info` reporting."""
    repo = _initProject(tmp_path)
    workflowFile = repo / DEFAULT_GITHUB_WORKFLOW_PATH

    infoBefore = {item.key: item for item in collectReleaseMetadata(ReleaseOptions(info=True), projectRoot=repo).items}
    assert infoBefore["github-workflow"].value == "not found"
    assert infoBefore["github-workflow"].status is None

    # Dry-run previews without creating the file.
    dryMessages: list[str] = []
    dryResult = createGithubReleaseWorkflow(
        ReleaseOptions(githubWorkflow=True, dryRun=True),
        projectRoot=repo,
        onMessage=dryMessages.append,
    )
    assert dryResult == WorkflowResult(
        path=DEFAULT_GITHUB_WORKFLOW_PATH,
        tagPattern="v[0-9]+.[0-9]+.[0-9]+",
        content=renderGithubReleaseWorkflow(),
        dryRun=True,
        overwritten=False,
    )
    assert not workflowFile.exists()
    assert any("would create .github/workflows/release.yml" in msg for msg in dryMessages)

    # Real run succeeds even with uncommitted local edits.
    (repo / "notes.txt").write_text("wip", encoding="utf-8")
    createMessages: list[str] = []
    result = createGithubReleaseWorkflow(
        ReleaseOptions(githubWorkflow=True),
        projectRoot=repo,
        onMessage=createMessages.append,
    )
    assert result.dryRun is False
    assert result.overwritten is False
    assert result.path == DEFAULT_GITHUB_WORKFLOW_PATH
    assert workflowFile.read_text(encoding="utf-8") == renderGithubReleaseWorkflow()
    assert any("Created .github/workflows/release.yml" in msg for msg in createMessages)

    infoAfter = {item.key: item for item in collectReleaseMetadata(ReleaseOptions(info=True), projectRoot=repo).items}
    assert infoAfter["github-workflow"].value == ".github/workflows/release.yml"
    assert infoAfter["github-workflow"].status == "ok"

    # Existing workflow is protected unless --force is passed.
    workflowFile.write_text("# custom workflow\n", encoding="utf-8")
    with pytest.raises(ReleaseError, match="already exists"):
        createGithubReleaseWorkflow(ReleaseOptions(githubWorkflow=True), projectRoot=repo)
    assert workflowFile.read_text(encoding="utf-8") == "# custom workflow\n"

    # Dry-run on existing file warns and previews without touching the file.
    warnMessages: list[str] = []
    existingDry = createGithubReleaseWorkflow(
        ReleaseOptions(githubWorkflow=True, dryRun=True),
        projectRoot=repo,
        onMessage=warnMessages.append,
    )
    assert existingDry.dryRun is True
    assert existingDry.overwritten is True
    assert any("pass --force to overwrite" in msg for msg in warnMessages)
    assert workflowFile.read_text(encoding="utf-8") == "# custom workflow\n"

    # --force overwrites cleanly.
    forceMessages: list[str] = []
    forced = createGithubReleaseWorkflow(
        ReleaseOptions(githubWorkflow=True, force=True),
        projectRoot=repo,
        onMessage=forceMessages.append,
    )
    assert forced.dryRun is False
    assert forced.overwritten is True
    assert workflowFile.read_text(encoding="utf-8") == renderGithubReleaseWorkflow()
    assert any("Updated .github/workflows/release.yml" in msg for msg in forceMessages)


def test_create_github_workflow_custom_tag_format_kdl_and_tag_disabled(tmp_path: Path) -> None:
    """Derive tag filter and changelog settings from tablish.kdl and warn when tagging is disabled."""
    repo = _initProject(tmp_path, name="customtags")
    (repo / "tablish.kdl").write_text(
        'tag #false\ntag-format "release-{version}"\nchangelog-file "docs/CHANGES.md"\n',
        encoding="utf-8",
    )

    messages: list[str] = []
    result = createGithubReleaseWorkflow(
        ReleaseOptions(githubWorkflow=True),
        projectRoot=repo,
        onMessage=messages.append,
    )
    assert result.tagPattern == "release-[0-9]+.[0-9]+.[0-9]+"
    assert "      - 'release-[0-9]+.[0-9]+.[0-9]+'\n" in result.content
    assert 'uvx tablish changelog --extract --target "$GITHUB_REF_NAME" "$NOTES_FILE"' in result.content
    assert any("`tag` is currently disabled" in msg for msg in messages)

    (repo / "tablish.kdl").write_text("changelog-file #false\n", encoding="utf-8")
    noChangelog = createGithubReleaseWorkflow(
        ReleaseOptions(githubWorkflow=True, force=True),
        projectRoot=repo,
    )
    assert "actions/checkout" not in noChangelog.content
    assert 'run: gh release create "$GITHUB_REF_NAME" --verify-tag --generate-notes\n' in noChangelog.content


def test_create_github_workflow_validation_symlink_and_cli(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Validate repo root, target path safety, broken symlinks, option guards, and CLI exit codes."""
    repo = _initProject(tmp_path, name="clicheck")

    notRepo = tmp_path / "notrepo"
    notRepo.mkdir()
    (notRepo / "pyproject.toml").write_text('[project]\nname = "notrepo"\n', encoding="utf-8")
    with pytest.raises(ReleaseError, match="project root folder"):
        createGithubReleaseWorkflow(ReleaseOptions(githubWorkflow=True), projectRoot=notRepo)

    # Option guards on createRelease / resumeRelease / createGithubReleaseWorkflow.
    with pytest.raises(ReleaseError, match="createGithubReleaseWorkflow"):
        createRelease(ReleaseOptions(githubWorkflow=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="workflowFilename"):
        createRelease(ReleaseOptions(bump="bugfix", workflowFilename="custom.yml"), projectRoot=repo)
    with pytest.raises(ReleaseError, match="--force"):
        createRelease(ReleaseOptions(bump="bugfix", force=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="workflow filename"):
        resumeRelease(ReleaseOptions(resume=True, workflowFilename="custom.yml"), projectRoot=repo)
    with pytest.raises(ReleaseError, match="--force"):
        resumeRelease(ReleaseOptions(resume=True, force=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="Cannot combine 'github-workflow'"):
        createGithubReleaseWorkflow(ReleaseOptions(githubWorkflow=True, test=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="Cannot combine 'github-workflow'"):
        createGithubReleaseWorkflow(ReleaseOptions(githubWorkflow=True, skipChangelog=True), projectRoot=repo)
    with pytest.raises(ReleaseError, match="Cannot specify both"):
        createGithubReleaseWorkflow(
            ReleaseOptions(githubWorkflow=True, workflowFilename="custom.yml"),
            projectRoot=repo,
            workflowPath=Path(".github/workflows/other.yml"),
        )

    # Path traversal / absolute path / directory target rejected.
    for badPath in (Path("../release.yml"), Path("/abs/release.yml"), Path(".")):
        with pytest.raises(ReleaseError, match="relative path"):
            createGithubReleaseWorkflow(
                ReleaseOptions(githubWorkflow=True),
                projectRoot=repo,
                workflowPath=badPath,
            )

    workflowFile = repo / DEFAULT_GITHUB_WORKFLOW_PATH
    workflowFile.mkdir(parents=True)
    with pytest.raises(ReleaseError, match="is a directory"):
        createGithubReleaseWorkflow(ReleaseOptions(githubWorkflow=True, force=True), projectRoot=repo)
    workflowFile.rmdir()

    # Broken symlink is treated as existing and unlinked on --force instead of writing outside repo.
    outsideTarget = tmp_path / "outside.yml"
    workflowFile.symlink_to(outsideTarget)
    with pytest.raises(ReleaseError, match="already exists"):
        createGithubReleaseWorkflow(ReleaseOptions(githubWorkflow=True), projectRoot=repo)
    createGithubReleaseWorkflow(ReleaseOptions(githubWorkflow=True, force=True), projectRoot=repo)
    assert not workflowFile.is_symlink()
    assert not outsideTarget.exists()
    assert workflowFile.read_text(encoding="utf-8") == renderGithubReleaseWorkflow()
    workflowFile.unlink()

    # CLI exit codes: dry-run, create, conflict without --force, overwrite with --force.
    assert main(["github-workflow", "--dry-run", "-C", str(repo)]) == 0
    dryOut = capsys.readouterr().out
    assert "'v[0-9]+.[0-9]+.[0-9]+'" in dryOut
    assert not workflowFile.exists()

    assert main(["github-workflow", "-C", str(repo)]) == 0
    createOut = capsys.readouterr().out
    assert "Created .github/workflows/release.yml" in createOut
    assert workflowFile.is_file()

    assert main(["github-workflow", "-C", str(repo)]) == 1
    errOut = capsys.readouterr().err
    assert "already exists" in errOut

    assert main(["github-workflow", "--force", "-C", str(repo)]) == 0
    forceOut = capsys.readouterr().out
    assert "Updated .github/workflows/release.yml" in forceOut

    # Custom workflow filename via CLI (both explicit .yaml and extensionless -> .yml) and `tablish info` detection.
    workflowFile.unlink()
    assert main(["github-workflow", "gh-release.yaml", "-C", str(repo)]) == 0
    customOut = capsys.readouterr().out
    customFile = repo / ".github/workflows/gh-release.yaml"
    assert "Created .github/workflows/gh-release.yaml" in customOut
    assert customFile.read_text(encoding="utf-8") == renderGithubReleaseWorkflow()

    infoCustom = {item.key: item for item in collectReleaseMetadata(ReleaseOptions(info=True), projectRoot=repo).items}
    assert infoCustom["github-workflow"].value == ".github/workflows/gh-release.yaml"
    assert infoCustom["github-workflow"].status == "ok"

    assert main(["github-workflow", "publish", "-C", str(repo)]) == 0
    publishOut = capsys.readouterr().out
    assert "Created .github/workflows/publish.yml" in publishOut
    assert (repo / ".github/workflows/publish.yml").is_file()

    assert main(["github-workflow", "bad.txt", "-C", str(repo)]) == 1
    badOut = capsys.readouterr().err
    assert ".yml" in badOut
