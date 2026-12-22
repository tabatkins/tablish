"""Optional Markdown changelog discovery, section extraction, and pre-release verification."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from . import t
from .config import DEFAULT_CHANGELOG_FILE, ReleaseError

_FENCE_RE: t.Final[re.Pattern[str]] = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_SECTION_BOUNDARY_RE: t.Final[re.Pattern[str]] = re.compile(r"^#{1,2}(?:$|[ \t])")


@dataclass(frozen=True, slots=True)
class ChangelogSection:
    """A matched version section extracted from a Markdown changelog."""

    path: Path
    version: str
    heading: str
    body: str


def _emit(onMessage: t.MessageCallback | None, message: str) -> None:
    """Forward a status message to the optional output callback."""
    if onMessage is not None:
        onMessage(message)


def findChangelogFile(projectRoot: Path, configuredFile: Path | None = None) -> Path | None:
    """Locate the changelog relative path in projectRoot, or None if not present."""
    if configuredFile is not None:
        return configuredFile if (projectRoot / configuredFile).is_file() else None

    defaultPath = projectRoot / DEFAULT_CHANGELOG_FILE
    if defaultPath.is_file():
        return Path(DEFAULT_CHANGELOG_FILE)

    targetLower = DEFAULT_CHANGELOG_FILE.lower()
    try:
        entries = sorted(projectRoot.iterdir(), key=lambda entry: entry.name)
    except OSError:
        return None
    for entry in entries:
        if entry.is_file() and entry.name.lower() == targetLower:
            return Path(entry.name)
    return None


def buildVersionHeadingPattern(version: str) -> re.Pattern[str]:
    """Build a regex matching H2 Markdown headings for a semver version string."""
    escaped = re.escape(version)
    return re.compile(
        rf"^##[ \t]+(?:\[[vV]?{escaped}\](?:\([^)]*\))?|[vV]?{escaped})(?:$|[ \t]|[:(\[,])",
    )


def _extractSectionMatching(
    content: str,
    matchHeading: t.Callable[[str], str | None],
    *,
    path: Path = Path(DEFAULT_CHANGELOG_FILE),
) -> ChangelogSection | None:
    """Extract the first H2 Markdown section whose heading matches matchHeading, ignoring fenced code."""
    fenceChar: str | None = None
    fenceLen = 0
    matchedHeading: str | None = None
    matchedVersion: str | None = None
    bodyLines: list[str] = []

    for line in content.splitlines():
        fenceMatch = _FENCE_RE.match(line)
        if fenceChar is not None:
            if (
                fenceMatch is not None
                and fenceMatch.group(1)[0] == fenceChar
                and len(fenceMatch.group(1)) >= fenceLen
                and not fenceMatch.group(2).strip()
            ):
                fenceChar = None
                fenceLen = 0
            if matchedHeading is not None:
                bodyLines.append(line)
            continue

        if fenceMatch is not None and (fenceMatch.group(1)[0] != "`" or "`" not in fenceMatch.group(2)):
            fenceChar = fenceMatch.group(1)[0]
            fenceLen = len(fenceMatch.group(1))
            if matchedHeading is not None:
                bodyLines.append(line)
            continue

        if matchedHeading is None:
            version = matchHeading(line)
            if version is not None:
                matchedHeading = line.strip()
                matchedVersion = version
        elif _SECTION_BOUNDARY_RE.match(line):
            break
        else:
            bodyLines.append(line)

    if matchedHeading is None or matchedVersion is None:
        return None

    return ChangelogSection(
        path=path,
        version=matchedVersion,
        heading=matchedHeading,
        body="\n".join(bodyLines).strip(),
    )


def extractChangelogSection(
    content: str,
    version: str,
    *,
    path: Path = Path(DEFAULT_CHANGELOG_FILE),
) -> ChangelogSection | None:
    """Extract the H2 Markdown section matching version, ignoring headings inside code fences."""
    headingPattern = buildVersionHeadingPattern(version)
    return _extractSectionMatching(
        content,
        lambda line: version if headingPattern.match(line) else None,
        path=path,
    )


def verifyChangelogEntry(
    projectRoot: Path,
    version: str,
    *,
    changelogEnabled: bool = True,
    changelogFile: Path | None = None,
    warnOnlyMode: str | None = None,
    onMessage: t.MessageCallback | None = None,
) -> ChangelogSection | None:
    """Verify that an existing changelog contains a non-empty section for version."""
    if not changelogEnabled:
        return None

    resolvedRelPath = findChangelogFile(projectRoot, changelogFile)
    if resolvedRelPath is None:
        if changelogFile is None:
            return None
        displayPath = changelogFile.as_posix()
        if warnOnlyMode is not None:
            _emit(
                onMessage,
                f"Warning: Configured changelog-file '{displayPath}' was not found "
                + f"(continuing because {warnOnlyMode} was passed).",
            )
            return None
        msg = (
            f"Configured changelog-file '{displayPath}' was not found in {projectRoot}.\n"
            + "Create it, pass --skip-changelog to bypass, or update changelog-file in your tablish config."
        )
        raise ReleaseError(msg)

    fullPath = projectRoot / resolvedRelPath
    relDisplay = resolvedRelPath.as_posix()
    try:
        content = fullPath.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Error reading {relDisplay}: {exc}"
        raise ReleaseError(msg) from exc

    section = extractChangelogSection(content, version, path=resolvedRelPath)
    if section is None:
        if warnOnlyMode is not None:
            _emit(
                onMessage,
                f"Warning: No section for version {version} found in {relDisplay} "
                + f"(continuing because {warnOnlyMode} was passed).",
            )
            return None
        msg = (
            f"No section for version {version} found in {relDisplay}.\n"
            + f"Add a heading such as `## [{version}]` or `## {version}` "
            + f"(with optional `v` prefix and date) to {relDisplay} before releasing, "
            + "or pass --skip-changelog to bypass."
        )
        raise ReleaseError(msg)

    if not section.body:
        if warnOnlyMode is not None:
            _emit(
                onMessage,
                f"Warning: Section '{section.heading}' in {relDisplay} is empty "
                + f"(continuing because {warnOnlyMode} was passed).",
            )
            return section
        msg = (
            f"Section '{section.heading}' in {relDisplay} is empty.\n"
            + f"Add release notes under '{section.heading}' before releasing, "
            + "or pass --skip-changelog to bypass."
        )
        raise ReleaseError(msg)

    return section
