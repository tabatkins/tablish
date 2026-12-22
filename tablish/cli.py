"""Command-line interface for tablish."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

from . import t
from .changelog import (
    appendUnreleasedChangelog,
    createStarterChangelog,
    extractChangelog,
    promoteUnreleasedChangelog,
)
from .config import ReleaseError
from .info import MetadataItem, ReleaseMetadata, collectReleaseMetadata
from .release import ReleaseOptions, createRelease, resumeRelease
from .version import getPackageVersion
from .workflow import createGithubReleaseWorkflow

_VALUE_COLUMN_WIDTH: t.Final[int] = 38

_ANSI_RESET: t.Final[str] = "\033[0m"
_ANSI_BOLD: t.Final[str] = "\033[1m"
_ANSI_DIM: t.Final[str] = "\033[2m"
_ANSI_RED_BOLD: t.Final[str] = "\033[1;31m"
_ANSI_GREEN: t.Final[str] = "\033[32m"
_ANSI_GREEN_BOLD: t.Final[str] = "\033[1;32m"
_ANSI_YELLOW: t.Final[str] = "\033[33m"
_ANSI_MAGENTA_BOLD: t.Final[str] = "\033[1;35m"
_ANSI_CYAN: t.Final[str] = "\033[36m"
_ANSI_CYAN_BOLD: t.Final[str] = "\033[1;36m"


class _BadgeStyle(t.NamedTuple):
    """Formatted badge text and ANSI color escape code."""

    text: str
    color: str


class ParsedArgs(t.NamedTuple):
    """Parsed CLI release options and optional target project directory."""

    options: ReleaseOptions
    projectDir: Path | None


_SOURCE_BADGE_STYLES: t.Final[dict[t.MetadataSource, _BadgeStyle]] = {
    "explicit": _BadgeStyle("explicit", _ANSI_GREEN_BOLD),
    "cli": _BadgeStyle("cli", _ANSI_MAGENTA_BOLD),
    "inferred": _BadgeStyle("default", _ANSI_CYAN),
    "default": _BadgeStyle("default", _ANSI_DIM),
}
_STATUS_BADGE_STYLES: t.Final[dict[t.MetadataStatus, _BadgeStyle]] = {
    "error": _BadgeStyle("error", _ANSI_RED_BOLD),
    "warning": _BadgeStyle("warning", _ANSI_YELLOW),
    "ok": _BadgeStyle("ok", _ANSI_GREEN),
}


def supportsColor(stream: t.SupportsIsatty | None = None) -> bool:
    """Return True if ANSI color output is supported for stream."""
    if os.environ.get("NO_COLOR"):
        return False
    for envVar in ("FORCE_COLOR", "CLICOLOR_FORCE"):
        forceVal = os.environ.get(envVar)
        if forceVal and forceVal != "0":
            return True
    if os.environ.get("CLICOLOR") == "0":
        return False
    if os.environ.get("TERM", "") == "dumb":
        return False
    targetStream: t.SupportsIsatty = sys.stdout if stream is None else stream
    try:
        if not targetStream.isatty():
            return False
    except OSError:
        return False
    if sys.platform == "win32":
        return (
            any(key in os.environ for key in ("WT_SESSION", "ANSICON", "TERM"))
            or os.environ.get("TERM_PROGRAM") == "vscode"
        )
    return True


def _paint(text: str, code: str, *, useColor: bool) -> str:
    """Wrap text in ANSI escape codes when useColor is enabled."""
    if not useColor or not code:
        return text
    return f"{code}{text}{_ANSI_RESET}"


def _badgeLabel(kind: str, detail: str | None) -> str:
    """Format a bracketed badge label with optional detail suffix."""
    return f"[{kind}: {detail}]" if detail else f"[{kind}]"


def _formatBadge(item: MetadataItem) -> _BadgeStyle:
    """Return _BadgeStyle(text, color) for a metadata item's provenance or status."""
    sourceStyle = _SOURCE_BADGE_STYLES.get(item.source)
    if sourceStyle is not None:
        return _BadgeStyle(_badgeLabel(sourceStyle.text, item.sourceDetail), sourceStyle.color)
    if item.status is not None:
        statusStyle = _STATUS_BADGE_STYLES[item.status]
        return _BadgeStyle(_badgeLabel(statusStyle.text, item.sourceDetail), statusStyle.color)
    if item.sourceDetail:
        return _BadgeStyle(f"[{item.sourceDetail}]", _ANSI_CYAN)
    return _BadgeStyle("", "")


def formatReleaseMetadata(metadata: ReleaseMetadata, *, useColor: bool = False) -> str:
    """Format resolved publish metadata into aligned, optionally colored sections."""
    keyWidth = max((len(item.key) for item in metadata.items), default=0) + 2

    lines: list[str] = []
    currentSection: str | None = None
    for item in metadata.items:
        if item.section != currentSection:
            if currentSection is not None:
                lines.append("")
            lines.append(_paint(item.section, _ANSI_CYAN_BOLD, useColor=useColor))
            currentSection = item.section

        paddedKey = item.key.ljust(keyWidth)
        styledKey = (
            _paint(paddedKey, _ANSI_BOLD, useColor=useColor) if item.source in ("explicit", "cli") else paddedKey
        )

        valueColor = ""
        if item.status == "error":
            valueColor = _ANSI_RED_BOLD
        elif item.status == "warning":
            valueColor = _ANSI_YELLOW
        styledValue = _paint(item.value, valueColor, useColor=useColor)

        badgeText, badgeColor = _formatBadge(item)
        if badgeText:
            padSpaces = max(2, _VALUE_COLUMN_WIDTH - len(item.value))
            styledBadge = _paint(badgeText, badgeColor, useColor=useColor)
            lines.append(f"  {styledKey}{styledValue}{' ' * padSpaces}{styledBadge}")
        else:
            lines.append(f"  {styledKey}{styledValue}")

        for detail in item.details:
            lines.append(f"  {' ' * keyWidth}- {detail}")

    return "\n".join(lines)


def _buildArgParser() -> argparse.ArgumentParser:
    """Create the CLI argument parser for tablish."""
    commonParser = argparse.ArgumentParser(add_help=False)
    commonParser.add_argument(
        "-C",
        "--project-dir",
        dest="project_dir",
        type=Path,
        default=argparse.SUPPRESS,
        help="Path to the target project root directory (defaults to current working directory).",
    )

    parser = argparse.ArgumentParser(
        prog="tablish",
        parents=[commonParser],
        description="Release a Python project to PyPI using tablish.kdl and/or [tool.tablish] in pyproject.toml.",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {getPackageVersion()}",
    )

    subparsers = parser.add_subparsers(
        dest="command",
        required=True,
        title="commands",
    )

    releaseParser = subparsers.add_parser(
        "release",
        parents=[commonParser],
        help="Bump version, build, upload to PyPI, commit, tag, and push.",
        description="Bump the project version, build distributions, upload to PyPI, and commit/tag/push.",
    )
    releaseParser.add_argument(
        "target",
        metavar="{break,feature,bugfix,major,minor,patch,MAJOR.MINOR.PATCH}",
        help="Bump type (break/major, feature/minor, bugfix/patch), explicit MAJOR.MINOR.PATCH version, or tag matching tag-format.",
    )
    releaseParser.add_argument(
        "--test",
        dest="test",
        action="store_true",
        help="Upload to test.pypi.org instead (rolls back version files and skips git commit/tag/push).",
    )
    releaseParser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview release actions without uploading or pushing to git.",
    )
    releaseParser.add_argument(
        "--skip-lint",
        dest="skip_lint",
        action="store_true",
        help="Skip running the configured lint command before building (still runs check-manifest if enabled).",
    )
    releaseParser.add_argument(
        "--skip-changelog",
        dest="skip_changelog",
        action="store_true",
        help="Skip verifying that the changelog contains a section for the target version.",
    )
    releaseParser.add_argument(
        "--no-tag",
        dest="no_tag",
        action="store_true",
        help="Skip creating and pushing the git release tag.",
    )
    releaseParser.add_argument(
        "--verbose-pypi",
        dest="verbose_pypi",
        action="store_true",
        help="Pass --verbose to `twine upload` for full PyPI responses and error messages.",
    )

    infoParser = subparsers.add_parser(
        "info",
        parents=[commonParser],
        help="Display resolved publish metadata and preflight status.",
        description="Inspect resolved publish metadata, provenance, and preflight status without mutating the repo.",
    )
    infoParser.add_argument(
        "--test",
        dest="test",
        action="store_true",
        help="Preview publish metadata for uploading to test.pypi.org.",
    )
    infoParser.add_argument(
        "--skip-lint",
        dest="skip_lint",
        action="store_true",
        help="Preview publish metadata with the configured lint command skipped.",
    )
    infoParser.add_argument(
        "--skip-changelog",
        dest="skip_changelog",
        action="store_true",
        help="Preview publish metadata with changelog verification skipped.",
    )
    infoParser.add_argument(
        "--no-tag",
        dest="no_tag",
        action="store_true",
        help="Preview publish metadata with git tagging disabled.",
    )
    infoParser.add_argument(
        "--verbose-pypi",
        dest="verbose_pypi",
        action="store_true",
        help="Preview publish metadata with verbose PyPI upload enabled.",
    )

    resumeParser = subparsers.add_parser(
        "resume",
        parents=[commonParser],
        help="Finish an interrupted PyPI upload or git release.",
        description="Continue an interrupted release after a PyPI upload has already started or completed.",
    )
    resumeParser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview remaining upload and git actions without uploading or pushing.",
    )
    resumeParser.add_argument(
        "--no-tag",
        dest="no_tag",
        action="store_true",
        help="Skip creating and pushing the git release tag.",
    )
    resumeParser.add_argument(
        "--verbose-pypi",
        dest="verbose_pypi",
        action="store_true",
        help="Pass --verbose to `twine upload` for full PyPI responses and error messages.",
    )

    workflowParser = subparsers.add_parser(
        "github-workflow",
        parents=[commonParser],
        help="Create a GitHub Actions release workflow.",
        description="Create a GitHub Actions workflow under .github/workflows/ matching your configured tag-format.",
    )
    workflowParser.add_argument(
        "filename",
        nargs="?",
        default=None,
        help="Optional workflow filename under .github/workflows/ (defaults to release.yml).",
    )
    workflowParser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview the generated workflow without writing any files.",
    )
    workflowParser.add_argument(
        "--force",
        dest="force",
        action="store_true",
        help="Overwrite an existing workflow file.",
    )

    changelogParser = subparsers.add_parser(
        "changelog",
        parents=[commonParser],
        help="Extract release notes (default), initialize a starter changelog, or update Unreleased.",
        description=(
            "Extract the top section from the changelog (default, or --extract), "
            + "pass --init to create a starter Keep a Changelog file seeded from git history, "
            + "pass --append to add a bullet to Unreleased, or pass --release to promote Unreleased "
            + "to a dated version heading."
        ),
    )
    changelogParser.add_argument(
        "filename",
        nargs="?",
        default=None,
        help=(
            "Optional output file path when extracting (prints to stdout if omitted), "
            + "or relative changelog path for --init/--append/--release (defaults to configured changelog-file "
            + "or CHANGELOG.md)."
        ),
    )
    changelogParser.add_argument(
        "--init",
        dest="init",
        action="store_true",
        help="Create a starter Keep a Changelog file seeded from existing version tags and commits.",
    )
    changelogParser.add_argument(
        "--append",
        dest="append_messages",
        action="append",
        default=None,
        metavar="MESSAGE",
        help="Append MESSAGE as a bulleted entry in the Unreleased section (may be repeated).",
    )
    changelogParser.add_argument(
        "--release",
        dest="release_target",
        default=None,
        metavar="TARGET",
        help=(
            "Promote the Unreleased section to a dated version heading "
            + "(break/major, feature/minor, bugfix/patch, MAJOR.MINOR.PATCH, or tag) "
            + "and add a fresh Unreleased section above it."
        ),
    )
    changelogParser.add_argument(
        "--extract",
        dest="extract",
        action="store_true",
        help=(
            "Extract release notes from the changelog "
            + "(default behavior; defaults to the top section, whether Unreleased or a version)."
        ),
    )
    selectorGroup = changelogParser.add_mutually_exclusive_group()
    selectorGroup.add_argument(
        "--unreleased",
        dest="unreleased",
        action="store_true",
        help="Explicitly extract the Unreleased section (default or --extract).",
    )
    selectorGroup.add_argument(
        "--latest",
        dest="latest",
        action="store_true",
        help="Explicitly extract the latest version section after Unreleased (default or --extract).",
    )
    selectorGroup.add_argument(
        "--target",
        dest="target",
        default=None,
        metavar="VERSION_OR_TAG",
        help="Version (MAJOR.MINOR.PATCH) or tag matching tag-format to extract (default or --extract).",
    )
    changelogParser.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Preview changelog changes without writing any files (for --init, --append, or --release).",
    )
    changelogParser.add_argument(
        "--force",
        dest="force",
        action="store_true",
        help="Overwrite an existing changelog file when running --init.",
    )

    return parser


def parseArgs(argv: t.Sequence[str] | None = None) -> ParsedArgs:
    """Parse CLI arguments into ParsedArgs(options, projectDir)."""
    parser = _buildArgParser()
    args = parser.parse_args(argv)
    projectDir: Path | None = getattr(args, "project_dir", None)

    if args.command == "release":
        rawTarget: str = args.target
        return ParsedArgs(
            options=ReleaseOptions(
                target=rawTarget,
                test=bool(args.test),
                dryRun=bool(args.dry_run),
                skipLint=bool(args.skip_lint),
                skipChangelog=bool(args.skip_changelog),
                noTag=bool(args.no_tag),
                verbosePypi=bool(args.verbose_pypi),
            ),
            projectDir=projectDir,
        )
    if args.command == "info":
        return ParsedArgs(
            options=ReleaseOptions(
                info=True,
                test=bool(args.test),
                skipLint=bool(args.skip_lint),
                skipChangelog=bool(args.skip_changelog),
                noTag=bool(args.no_tag),
                verbosePypi=bool(args.verbose_pypi),
            ),
            projectDir=projectDir,
        )
    if args.command == "resume":
        return ParsedArgs(
            options=ReleaseOptions(
                resume=True,
                dryRun=bool(args.dry_run),
                noTag=bool(args.no_tag),
                verbosePypi=bool(args.verbose_pypi),
            ),
            projectDir=projectDir,
        )
    if args.command == "github-workflow":
        workflowFilename: str | None = args.filename
        return ParsedArgs(
            options=ReleaseOptions(
                githubWorkflow=True,
                workflowFilename=workflowFilename,
                dryRun=bool(args.dry_run),
                force=bool(args.force),
            ),
            projectDir=projectDir,
        )
    assert args.command == "changelog"
    isInit = bool(args.init)
    isExplicitExtract = bool(args.extract)
    isUnreleased = bool(args.unreleased)
    isLatest = bool(args.latest)
    changelogTarget: str | None = args.target
    changelogRelease: str | None = args.release_target
    rawAppend: list[str] | None = args.append_messages
    changelogAppend: tuple[str, ...] = tuple(rawAppend) if rawAppend is not None else ()
    activeModes = [
        flag
        for flag, isActive in (
            ("--init", isInit),
            ("--append", bool(changelogAppend)),
            ("--release", changelogRelease is not None),
            ("--extract", isExplicitExtract),
        )
        if isActive
    ]
    if len(activeModes) > 1:
        parser.error(f"cannot combine {' and '.join(activeModes)}.")
    isExtract = isExplicitExtract or not activeModes
    selectedExtractFlags = [
        flag
        for flag, isSet in (
            ("--unreleased", isUnreleased),
            ("--latest", isLatest),
            ("--target", changelogTarget is not None),
        )
        if isSet
    ]
    if selectedExtractFlags and not isExtract:
        parser.error(f"{', '.join(selectedExtractFlags)} can only be used when extracting (default or --extract).")
    if args.force and not isInit:
        parser.error("--force can only be used with --init.")
    if args.dry_run and isExtract:
        parser.error("--dry-run can only be used with --init, --append, or --release.")
    changelogFilename: str | None = args.filename
    return ParsedArgs(
        options=ReleaseOptions(
            changelog=True,
            changelogFilename=changelogFilename,
            initChangelog=isInit,
            extractChangelog=isExtract,
            changelogTarget=changelogTarget,
            changelogUnreleased=isUnreleased,
            changelogLatest=isLatest,
            changelogRelease=changelogRelease,
            changelogAppend=changelogAppend,
            dryRun=bool(args.dry_run),
            force=bool(args.force),
        ),
        projectDir=projectDir,
    )


def main(argv: t.Sequence[str] | None = None) -> int:
    """Entry point for the tablish CLI."""
    try:
        options, projectDir = parseArgs(argv)
        if options.info:
            metadata = collectReleaseMetadata(options, projectRoot=projectDir)
            print(formatReleaseMetadata(metadata, useColor=supportsColor(sys.stdout)))
            return 0
        if options.resume:
            resumeRelease(options, projectRoot=projectDir, onMessage=print)
            return 0
        if options.githubWorkflow:
            createGithubReleaseWorkflow(options, projectRoot=projectDir, onMessage=print)
            return 0
        if options.changelog:
            if options.initChangelog:
                createStarterChangelog(
                    projectRoot=projectDir,
                    filename=options.changelogFilename,
                    dryRun=options.dryRun,
                    force=options.force,
                    onMessage=print,
                )
                return 0
            if options.changelogRelease is not None:
                promoteUnreleasedChangelog(
                    options.changelogRelease,
                    projectRoot=projectDir,
                    filename=options.changelogFilename,
                    dryRun=options.dryRun,
                    onMessage=print,
                )
                return 0
            if options.changelogAppend:
                appendUnreleasedChangelog(
                    options.changelogAppend,
                    projectRoot=projectDir,
                    filename=options.changelogFilename,
                    dryRun=options.dryRun,
                    onMessage=print,
                )
                return 0
            outputPath = Path(options.changelogFilename) if options.changelogFilename is not None else None
            section = extractChangelog(
                projectRoot=projectDir,
                target=options.changelogTarget,
                unreleased=options.changelogUnreleased,
                latest=options.changelogLatest,
                outputPath=outputPath,
            )
            if outputPath is None:
                print(section.body)
            return 0
        createRelease(options, projectRoot=projectDir, onMessage=print)
    except ReleaseError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as exc:
        print(f"Error: Command failed with exit code {exc.returncode}.", file=sys.stderr)
        return exc.returncode or 1
    except KeyboardInterrupt:
        print("\nRelease cancelled.", file=sys.stderr)
        return 130
    return 0
