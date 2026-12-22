"""Optional Markdown changelog discovery, section extraction, and pre-release verification."""

from __future__ import annotations

import datetime
import re
import textwrap
from dataclasses import dataclass
from pathlib import Path

from . import git, t, version as versionMod
from .config import (
    DEFAULT_CHANGELOG_FILE,
    DEFAULT_COMMIT_MESSAGE,
    DEFAULT_TAG_FORMAT,
    TABLISH_KDL_FILENAME,
    ReleaseError,
    TablishConfig,
    loadConfig,
)

_FENCE_RE: t.Final[re.Pattern[str]] = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})(.*)$")
_SECTION_BOUNDARY_RE: t.Final[re.Pattern[str]] = re.compile(r"^#{1,2}(?:$|[ \t])")
_ANY_VERSION_HEADING_RE: t.Final[re.Pattern[str]] = re.compile(
    r"^##[ \t]+(?:\[[vV]?(?P<bracketed>[0-9]+\.[0-9]+\.[0-9]+)\](?:\([^)]*\))?"
    + r"|[vV]?(?P<plain>[0-9]+\.[0-9]+\.[0-9]+))(?:$|[ \t]|[:(\[,])",
)
_UNRELEASED_HEADING_RE: t.Final[re.Pattern[str]] = re.compile(
    r"^##[ \t]+(?P<bracketed>\[unreleased\](?:\([^)]*\))?|unreleased)(?:$|[ \t]|[:(\[,])",
    flags=re.IGNORECASE,
)
_VERSION_HEADING_STYLE_RE: t.Final[re.Pattern[str]] = re.compile(
    r"^##[ \t]+(?P<bracket>\[)?(?P<vprefix>[vV])?[0-9]+\.[0-9]+\.[0-9]+",
)
_TOP_LEVEL_BULLET_RE: t.Final[re.Pattern[str]] = re.compile(r"^(?P<marker>[-*+])[ \t]+\S")
_CHANGELOG_HEADER: t.Final[str] = textwrap.dedent(
    """\
    # Changelog

    All notable changes to this project will be documented in this file.

    The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
    and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
    """,
)


@dataclass(frozen=True, slots=True)
class ChangelogSection:
    """A matched version or Unreleased section extracted from a Markdown changelog."""

    path: Path
    version: str | None
    heading: str
    body: str


class _MatchedHeading(t.NamedTuple):
    """A matched H2 heading line and its optional semver string (None for Unreleased)."""

    heading: str
    version: str | None


@dataclass(frozen=True, slots=True)
class ChangelogReleaseEntry:
    """A release version section collected from git history for starter changelog generation."""

    version: str
    date: str
    entries: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ChangelogResult:
    """Summary of a generated (or dry-run) starter changelog file."""

    path: Path
    content: str
    tagCount: int
    dryRun: bool
    overwritten: bool


@dataclass(frozen=True, slots=True)
class ChangelogPromoteResult:
    """Summary of promoting an Unreleased changelog section to a dated release heading."""

    path: Path
    version: str
    heading: str
    content: str
    dryRun: bool


@dataclass(frozen=True, slots=True)
class ChangelogAppendResult:
    """Summary of appending one or more bulleted entries to the Unreleased changelog section."""

    path: Path
    entries: tuple[str, ...]
    content: str
    dryRun: bool


class _LoadedChangelog(t.NamedTuple):
    """Resolved project root, config, changelog path, and current UTF-8 content."""

    root: Path
    config: TablishConfig
    relPath: Path
    fullPath: Path
    content: str


class PromotedChangelog(t.NamedTuple):
    """Rendered changelog content and generated release heading from promoting Unreleased."""

    content: str
    heading: str


class GitChangelogEntries(t.NamedTuple):
    """Release sections and unreleased commit subjects collected from git history."""

    releases: tuple[ChangelogReleaseEntry, ...]
    unreleased: tuple[str, ...]


class _MatchedVersionTag(t.NamedTuple):
    """A git tag matched against tag-format with its parsed semver and creator date."""

    semver: t.Semver
    version: str
    tagName: str
    date: str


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
    matchHeading: t.Callable[[str], _MatchedHeading | None],
    *,
    path: Path = Path(DEFAULT_CHANGELOG_FILE),
) -> ChangelogSection | None:
    """Extract the first H2 Markdown section whose heading matches matchHeading, ignoring fenced code."""
    fenceChar: str | None = None
    fenceLen = 0
    matched: _MatchedHeading | None = None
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
            if matched is not None:
                bodyLines.append(line)
            continue

        if fenceMatch is not None and (fenceMatch.group(1)[0] != "`" or "`" not in fenceMatch.group(2)):
            fenceChar = fenceMatch.group(1)[0]
            fenceLen = len(fenceMatch.group(1))
            if matched is not None:
                bodyLines.append(line)
            continue

        if matched is None:
            found = matchHeading(line)
            if found is not None:
                matched = found
        elif _SECTION_BOUNDARY_RE.match(line):
            break
        else:
            bodyLines.append(line)

    if matched is None:
        return None

    return ChangelogSection(
        path=path,
        version=matched.version,
        heading=matched.heading,
        body="\n".join(bodyLines).strip(),
    )


def _matchAnyVersionHeading(line: str) -> _MatchedHeading | None:
    """Return _MatchedHeading if line is any semver H2 heading, else None."""
    match = _ANY_VERSION_HEADING_RE.match(line)
    if match is None:
        return None
    version = match.group("bracketed") or match.group("plain")
    return _MatchedHeading(heading=line.strip(), version=version)


def _matchUnreleasedHeading(line: str) -> _MatchedHeading | None:
    """Return _MatchedHeading if line is an Unreleased H2 heading, else None."""
    if _UNRELEASED_HEADING_RE.match(line) is None:
        return None
    return _MatchedHeading(heading=line.strip(), version=None)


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
        lambda line: _MatchedHeading(heading=line.strip(), version=version) if headingPattern.match(line) else None,
        path=path,
    )


def extractUnreleasedChangelogSection(
    content: str,
    *,
    path: Path = Path(DEFAULT_CHANGELOG_FILE),
) -> ChangelogSection | None:
    """Extract the Unreleased H2 section from content, ignoring headings inside code fences."""
    return _extractSectionMatching(content, _matchUnreleasedHeading, path=path)


def extractLatestChangelogSection(
    content: str,
    *,
    path: Path = Path(DEFAULT_CHANGELOG_FILE),
) -> ChangelogSection | None:
    """Extract the first H2 semver version section in content (skipping Unreleased and code fences)."""
    return _extractSectionMatching(content, _matchAnyVersionHeading, path=path)


def extractTopChangelogSection(
    content: str,
    *,
    path: Path = Path(DEFAULT_CHANGELOG_FILE),
) -> ChangelogSection | None:
    """Extract the first H2 section in content that is either Unreleased or a semver version."""
    return _extractSectionMatching(
        content,
        lambda line: _matchUnreleasedHeading(line) or _matchAnyVersionHeading(line),
        path=path,
    )


def _loadExistingChangelog(
    projectRoot: Path | None,
    *,
    config: TablishConfig | None,
    inputFilename: str | None,
) -> _LoadedChangelog:
    """Resolve config, locate an existing changelog file, and read its UTF-8 content."""
    root = (projectRoot or Path.cwd()).resolve()
    if config is not None:
        resolvedConfig = config
    elif (root / "pyproject.toml").is_file() or (root / TABLISH_KDL_FILENAME).is_file():
        resolvedConfig = loadConfig(root)
    else:
        resolvedConfig = TablishConfig(hasPyproject=False)

    if inputFilename is None and not resolvedConfig.changelogEnabled:
        msg = "Changelog is disabled in your tablish config (`changelog-file = false`)."
        raise ReleaseError(msg)

    if inputFilename is not None:
        explicitRelPath = resolveChangelogOutputPath(inputFilename)
        resolvedRelPath = findChangelogFile(root, explicitRelPath)
        missingLabel = explicitRelPath.as_posix()
    else:
        resolvedRelPath = findChangelogFile(root, resolvedConfig.changelogFile)
        missingLabel = (
            resolvedConfig.changelogFile.as_posix()
            if resolvedConfig.changelogFile is not None
            else DEFAULT_CHANGELOG_FILE
        )

    if resolvedRelPath is None:
        if inputFilename is not None:
            msg = f"Changelog file '{missingLabel}' was not found in {root}."
        elif resolvedConfig.changelogFile is not None:
            msg = f"Configured changelog-file '{missingLabel}' was not found in {root}."
        else:
            msg = f"No {DEFAULT_CHANGELOG_FILE} found in {root}."
        raise ReleaseError(msg)

    fullPath = root / resolvedRelPath
    relDisplay = resolvedRelPath.as_posix()
    try:
        content = fullPath.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"Error reading {relDisplay}: {exc}"
        raise ReleaseError(msg) from exc

    return _LoadedChangelog(
        root=root,
        config=resolvedConfig,
        relPath=resolvedRelPath,
        fullPath=fullPath,
        content=content,
    )


def extractChangelog(
    *,
    projectRoot: Path | None = None,
    config: TablishConfig | None = None,
    target: str | None = None,
    unreleased: bool = False,
    latest: bool = False,
    outputPath: Path | None = None,
) -> ChangelogSection:
    """Extract a non-empty section from the project's changelog (defaulting to the top section)."""
    selectorCount = sum(1 for selected in (target is not None, unreleased, latest) if selected)
    if selectorCount > 1:
        msg = "Cannot combine more than one of target, unreleased, and latest."
        raise ReleaseError(msg)

    loaded = _loadExistingChangelog(projectRoot, config=config, inputFilename=None)
    relDisplay = loaded.relPath.as_posix()

    if target is not None:
        version = versionMod.formatSemver(
            versionMod.parseVersionOrTag(target, tagFormat=loaded.config.tagFormat),
        )
        section = extractChangelogSection(loaded.content, version, path=loaded.relPath)
        if section is None:
            msg = f"No section for version {version} found in {relDisplay}."
            raise ReleaseError(msg)
    elif unreleased:
        section = extractUnreleasedChangelogSection(loaded.content, path=loaded.relPath)
        if section is None:
            msg = f"No 'Unreleased' section found in {relDisplay}."
            raise ReleaseError(msg)
    elif latest:
        section = extractLatestChangelogSection(loaded.content, path=loaded.relPath)
        if section is None:
            msg = f"No version section found in {relDisplay}."
            raise ReleaseError(msg)
    else:
        section = extractTopChangelogSection(loaded.content, path=loaded.relPath)
        if section is None:
            msg = f"No Unreleased or version section found in {relDisplay}."
            raise ReleaseError(msg)

    if not section.body:
        msg = f"Section '{section.heading}' in {relDisplay} is empty."
        raise ReleaseError(msg)

    if outputPath is not None:
        if outputPath.is_dir():
            msg = f"Cannot write extracted changelog notes: {outputPath} is a directory."
            raise ReleaseError(msg)
        outputPath.parent.mkdir(parents=True, exist_ok=True)
        outputPath.write_text(section.body + "\n", encoding="utf-8")

    return section


def renderPromotedChangelog(
    content: str,
    version: str,
    *,
    releaseDate: datetime.date | None = None,
    path: Path = Path(DEFAULT_CHANGELOG_FILE),
) -> PromotedChangelog:
    """Promote the Unreleased H2 section to version with date and insert a fresh Unreleased heading above it."""
    relDisplay = path.as_posix()
    existingSection = extractChangelogSection(content, version, path=path)
    if existingSection is not None:
        msg = f"{relDisplay} already has a section for version {version} ({existingSection.heading!r})."
        raise ReleaseError(msg)

    rawLines = content.splitlines(keepends=True)
    fenceChar: str | None = None
    fenceLen = 0
    unreleasedIdx: int | None = None
    unreleasedBracketed = True
    bodyLines: list[str] = []

    for idx, rawLine in enumerate(rawLines):
        lineBody = rawLine.rstrip("\r\n")
        fenceMatch = _FENCE_RE.match(lineBody)
        if fenceChar is not None:
            if (
                fenceMatch is not None
                and fenceMatch.group(1)[0] == fenceChar
                and len(fenceMatch.group(1)) >= fenceLen
                and not fenceMatch.group(2).strip()
            ):
                fenceChar = None
                fenceLen = 0
            if unreleasedIdx is not None:
                bodyLines.append(lineBody)
            continue

        if fenceMatch is not None and (fenceMatch.group(1)[0] != "`" or "`" not in fenceMatch.group(2)):
            fenceChar = fenceMatch.group(1)[0]
            fenceLen = len(fenceMatch.group(1))
            if unreleasedIdx is not None:
                bodyLines.append(lineBody)
            continue

        if unreleasedIdx is None:
            unreleasedMatch = _UNRELEASED_HEADING_RE.match(lineBody)
            if unreleasedMatch is not None:
                unreleasedIdx = idx
                unreleasedBracketed = unreleasedMatch.group("bracketed").startswith("[")
        elif _SECTION_BOUNDARY_RE.match(lineBody):
            break
        else:
            bodyLines.append(lineBody)

    if unreleasedIdx is None:
        msg = f"No 'Unreleased' section found in {relDisplay}."
        raise ReleaseError(msg)

    if not "\n".join(bodyLines).strip():
        msg = (
            f"The 'Unreleased' section in {relDisplay} is empty.\n"
            + "Add release notes under the Unreleased section before promoting it to a release."
        )
        raise ReleaseError(msg)

    useBrackets = unreleasedBracketed
    vPrefix = ""
    latestExisting = extractLatestChangelogSection(content, path=path)
    if latestExisting is not None:
        styleMatch = _VERSION_HEADING_STYLE_RE.match(latestExisting.heading)
        if styleMatch is not None:
            useBrackets = styleMatch.group("bracket") is not None
            vPrefix = styleMatch.group("vprefix") or ""

    dateStr = (releaseDate if releaseDate is not None else datetime.date.today()).isoformat()
    freshUnreleased = "## [Unreleased]" if unreleasedBracketed else "## Unreleased"
    versionToken = f"[{vPrefix}{version}]" if useBrackets else f"{vPrefix}{version}"
    newHeading = f"## {versionToken} - {dateStr}"

    matchedRaw = rawLines[unreleasedIdx]
    matchedBody = matchedRaw.rstrip("\r\n")
    eol = matchedRaw[len(matchedBody) :] or "\n"
    rawLines[unreleasedIdx] = f"{freshUnreleased}{eol}{eol}{newHeading}{eol}"
    return PromotedChangelog(content="".join(rawLines), heading=newHeading)


def promoteUnreleasedChangelog(
    target: str,
    *,
    projectRoot: Path | None = None,
    config: TablishConfig | None = None,
    filename: str | None = None,
    releaseDate: datetime.date | None = None,
    dryRun: bool = False,
    onMessage: t.MessageCallback | None = None,
) -> ChangelogPromoteResult:
    """Promote the Unreleased changelog section to the target release version and add a fresh Unreleased section."""
    loaded = _loadExistingChangelog(projectRoot, config=config, inputFilename=filename)
    newVersion = versionMod.resolveReleaseTargetVersion(
        target,
        semverPath=loaded.root / loaded.config.semverFile,
        isPyproject=versionMod.isPyprojectVersionFile(loaded.config.semverFile),
        tagFormat=loaded.config.tagFormat,
    )
    relDisplay = loaded.relPath.as_posix()
    updatedContent, newHeading = renderPromotedChangelog(
        loaded.content,
        newVersion,
        releaseDate=releaseDate,
        path=loaded.relPath,
    )

    if dryRun:
        _emit(onMessage, f"Dry run: would promote Unreleased in {relDisplay} to {newHeading!r}:\n")
        _emit(onMessage, updatedContent.rstrip("\n"))
        return ChangelogPromoteResult(
            path=loaded.relPath,
            version=newVersion,
            heading=newHeading,
            content=updatedContent,
            dryRun=True,
        )

    loaded.fullPath.write_text(updatedContent, encoding="utf-8")
    _emit(
        onMessage,
        f"Updated {relDisplay}: promoted Unreleased to {newHeading!r} and added a fresh Unreleased section.",
    )
    return ChangelogPromoteResult(
        path=loaded.relPath,
        version=newVersion,
        heading=newHeading,
        content=updatedContent,
        dryRun=False,
    )


def _formatBulletLines(message: str, *, marker: str, eol: str) -> list[str]:
    """Format a message into Markdown bullet list line(s) ending with eol."""
    cleaned = message.strip()
    if not cleaned:
        msg = "Changelog entry message must be non-empty."
        raise ReleaseError(msg)
    msgLines = cleaned.splitlines()
    formatted = [f"{marker} {msgLines[0].rstrip()}{eol}"]
    for extraLine in msgLines[1:]:
        formatted.append(f"  {extraLine.rstrip()}{eol}" if extraLine.strip() else eol)
    return formatted


def renderAppendedChangelog(
    content: str,
    message: str,
    *,
    path: Path = Path(DEFAULT_CHANGELOG_FILE),
) -> str:
    """Append a bulleted entry to the Unreleased section, starting a fresh bullet list if needed."""
    relDisplay = path.as_posix()
    rawLines = content.splitlines(keepends=True)

    fenceChar: str | None = None
    fenceLen = 0
    unreleasedIdx: int | None = None
    sectionEndIdx = len(rawLines)
    lastContentIdx: int | None = None
    inBulletList = False
    bulletMarker = "-"

    for idx, rawLine in enumerate(rawLines):
        lineBody = rawLine.rstrip("\r\n")
        fenceMatch = _FENCE_RE.match(lineBody)
        if fenceChar is not None:
            if (
                fenceMatch is not None
                and fenceMatch.group(1)[0] == fenceChar
                and len(fenceMatch.group(1)) >= fenceLen
                and not fenceMatch.group(2).strip()
            ):
                fenceChar = None
                fenceLen = 0
            if unreleasedIdx is not None:
                lastContentIdx = idx
            continue

        if fenceMatch is not None and (fenceMatch.group(1)[0] != "`" or "`" not in fenceMatch.group(2)):
            fenceChar = fenceMatch.group(1)[0]
            fenceLen = len(fenceMatch.group(1))
            if unreleasedIdx is not None:
                lastContentIdx = idx
                if not lineBody.startswith((" ", "\t")):
                    inBulletList = False
            continue

        if unreleasedIdx is None:
            if _UNRELEASED_HEADING_RE.match(lineBody) is not None:
                unreleasedIdx = idx
            continue

        if _SECTION_BOUNDARY_RE.match(lineBody) is not None:
            sectionEndIdx = idx
            break

        if not lineBody.strip():
            continue

        lastContentIdx = idx
        bulletMatch = _TOP_LEVEL_BULLET_RE.match(lineBody)
        if bulletMatch is not None:
            inBulletList = True
            bulletMarker = bulletMatch.group("marker")
        elif inBulletList and lineBody.startswith((" ", "\t")):
            pass
        else:
            inBulletList = False

    if unreleasedIdx is None:
        msg = f"No 'Unreleased' section found in {relDisplay}."
        raise ReleaseError(msg)

    unreleasedRaw = rawLines[unreleasedIdx]
    unreleasedBody = unreleasedRaw.rstrip("\r\n")
    eol = unreleasedRaw[len(unreleasedBody) :] or "\n"
    if not unreleasedRaw.endswith(("\n", "\r")):
        rawLines[unreleasedIdx] = unreleasedBody + eol

    entryLines = _formatBulletLines(message, marker=bulletMarker if inBulletList else "-", eol=eol)

    if lastContentIdx is None:
        replacement = [eol, *entryLines]
        if sectionEndIdx < len(rawLines):
            replacement.append(eol)
        rawLines[unreleasedIdx + 1 : sectionEndIdx] = replacement
        return "".join(rawLines)

    if not rawLines[lastContentIdx].endswith(("\n", "\r")):
        rawLines[lastContentIdx] = rawLines[lastContentIdx] + eol

    insertLines = entryLines if inBulletList else [eol, *entryLines]
    rawLines[lastContentIdx + 1 : lastContentIdx + 1] = insertLines
    return "".join(rawLines)


def appendUnreleasedChangelog(
    messages: str | t.Sequence[str],
    *,
    projectRoot: Path | None = None,
    config: TablishConfig | None = None,
    filename: str | None = None,
    dryRun: bool = False,
    onMessage: t.MessageCallback | None = None,
) -> ChangelogAppendResult:
    """Append one or more bulleted entries to the Unreleased section of the project's changelog."""
    entryList = [messages] if isinstance(messages, str) else list(messages)
    if not entryList:
        msg = "At least one changelog entry message is required."
        raise ReleaseError(msg)

    loaded = _loadExistingChangelog(projectRoot, config=config, inputFilename=filename)
    relDisplay = loaded.relPath.as_posix()

    updatedContent = loaded.content
    cleanedEntries: list[str] = []
    for entry in entryList:
        updatedContent = renderAppendedChangelog(updatedContent, entry, path=loaded.relPath)
        cleanedEntries.append(entry.strip())

    entriesTuple = tuple(cleanedEntries)
    countLabel = f"{len(entriesTuple)} {'entry' if len(entriesTuple) == 1 else 'entries'}"

    if dryRun:
        _emit(onMessage, f"Dry run: would append {countLabel} to Unreleased in {relDisplay}:\n")
        _emit(onMessage, updatedContent.rstrip("\n"))
        return ChangelogAppendResult(
            path=loaded.relPath,
            entries=entriesTuple,
            content=updatedContent,
            dryRun=True,
        )

    loaded.fullPath.write_text(updatedContent, encoding="utf-8")
    _emit(onMessage, f"Updated {relDisplay}: appended {countLabel} to Unreleased.")
    return ChangelogAppendResult(
        path=loaded.relPath,
        entries=entriesTuple,
        content=updatedContent,
        dryRun=False,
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


def resolveChangelogOutputPath(filename: str) -> Path:
    """Validate a user-supplied changelog path as a relative path within the project root."""
    cleaned = filename.strip()
    if not cleaned or "\n" in cleaned or "\r" in cleaned or "\\" in cleaned:
        msg = f"Changelog path must be a non-empty relative path within the project root (got {filename!r})."
        raise ReleaseError(msg)
    path = Path(cleaned)
    if path.is_absolute() or ".." in path.parts or path == Path("."):
        msg = f"Changelog path must be a relative path within the project root (got {filename!r})."
        raise ReleaseError(msg)
    return path


def collectGitChangelogEntries(
    projectRoot: Path,
    *,
    tagFormat: str = DEFAULT_TAG_FORMAT,
    commitMessage: str = DEFAULT_COMMIT_MESSAGE,
) -> GitChangelogEntries:
    """Collect version sections and unreleased commit subjects from git tags and history."""
    tagRegex = re.compile(versionMod.tagFormatToRegex(tagFormat))
    matchedTags: list[_MatchedVersionTag] = []
    for gitTag in git.listGitTags(projectRoot):
        match = tagRegex.fullmatch(gitTag.name)
        if match is None:
            continue
        versionStr = match.groupdict().get("version")
        if not versionStr:
            continue
        matchedTags.append(
            _MatchedVersionTag(
                semver=versionMod.parseSemver(versionStr),
                version=versionStr,
                tagName=gitTag.name,
                date=gitTag.date,
            ),
        )

    matchedTags.sort(key=lambda item: item.semver, reverse=True)
    if not matchedTags:
        return GitChangelogEntries(releases=(), unreleased=())

    releases: list[ChangelogReleaseEntry] = []
    for idx, tagInfo in enumerate(matchedTags):
        revRange = (
            f"{matchedTags[idx + 1].tagName}..{tagInfo.tagName}" if idx + 1 < len(matchedTags) else tagInfo.tagName
        )
        subjects = git.listCommitSubjects(projectRoot, revRange, includeMerges=False)
        if not subjects:
            subjects = git.listCommitSubjects(projectRoot, revRange, includeMerges=True)
        bumpSubject = commitMessage.format(version=tagInfo.version)
        nonBump = [subj for subj in subjects if subj != bumpSubject]
        entries = tuple(nonBump if nonBump else subjects) if subjects else (f"Release {tagInfo.version}.",)
        releases.append(ChangelogReleaseEntry(version=tagInfo.version, date=tagInfo.date, entries=entries))

    latestTag = matchedTags[0].tagName
    unreleased = git.listCommitSubjects(projectRoot, f"{latestTag}..HEAD", includeMerges=False)
    if not unreleased:
        unreleased = git.listCommitSubjects(projectRoot, f"{latestTag}..HEAD", includeMerges=True)
    return GitChangelogEntries(releases=tuple(releases), unreleased=tuple(unreleased))


def renderStarterChangelog(
    releases: t.Sequence[ChangelogReleaseEntry] = (),
    unreleasedEntries: t.Sequence[str] = (),
) -> str:
    """Render a Keep a Changelog Markdown document from collected releases or a minimal template."""
    blocks: list[str] = [_CHANGELOG_HEADER.rstrip("\n")]
    if not releases:
        blocks.append("## [Unreleased]\n\n### Added\n\n- Initial release.")
        return "\n\n".join(blocks) + "\n"

    if unreleasedEntries:
        unreleasedBullets = "\n".join(f"- {entry}" for entry in unreleasedEntries)
        blocks.append(f"## [Unreleased]\n\n{unreleasedBullets}")
    else:
        blocks.append("## [Unreleased]")

    for entry in releases:
        heading = f"## [{entry.version}] - {entry.date}" if entry.date else f"## [{entry.version}]"
        bullets = "\n".join(f"- {item}" for item in entry.entries)
        blocks.append(f"{heading}\n\n{bullets}")

    return "\n\n".join(blocks) + "\n"


def createStarterChangelog(
    *,
    projectRoot: Path | None = None,
    config: TablishConfig | None = None,
    changelogPath: Path | None = None,
    filename: str | None = None,
    dryRun: bool = False,
    force: bool = False,
    onMessage: t.MessageCallback | None = None,
) -> ChangelogResult:
    """Create (or preview with --dry-run) a starter changelog seeded from git tags and commits."""
    if changelogPath is not None and filename is not None:
        msg = "Cannot specify both changelogPath and filename."
        raise ReleaseError(msg)

    root = (projectRoot or Path.cwd()).resolve()
    resolvedConfig = config if config is not None else loadConfig(root)
    git.ensureInProjectRoot(root, resolvedConfig.projectName)

    if changelogPath is not None:
        relPath = resolveChangelogOutputPath(changelogPath.as_posix())
    elif filename is not None:
        relPath = resolveChangelogOutputPath(filename)
    elif resolvedConfig.changelogFile is not None:
        relPath = resolvedConfig.changelogFile
    else:
        relPath = findChangelogFile(root) or Path(DEFAULT_CHANGELOG_FILE)

    relDisplay = relPath.as_posix()
    targetPath = root / relPath
    if targetPath.is_dir():
        msg = f"Cannot write changelog file: {relDisplay} is a directory."
        raise ReleaseError(msg)

    if not resolvedConfig.changelogEnabled:
        _emit(
            onMessage,
            "Warning: `changelog-file` is currently disabled in your tablish config; "
            + "`tablish release` and `tablish github-workflow` will ignore this changelog unless you re-enable it.",
        )

    releases, unreleased = collectGitChangelogEntries(
        root,
        tagFormat=resolvedConfig.tagFormat,
        commitMessage=resolvedConfig.commitMessage,
    )
    content = renderStarterChangelog(releases, unreleased)
    tagCount = len(releases)
    alreadyExists = targetPath.exists() or targetPath.is_symlink()

    needsConfigNote = resolvedConfig.changelogEnabled and (
        (resolvedConfig.changelogFile is None and relDisplay.lower() != DEFAULT_CHANGELOG_FILE.lower())
        or (resolvedConfig.changelogFile is not None and resolvedConfig.changelogFile != relPath)
    )
    seedSummary = (
        f"seeded from {tagCount} {'version tag' if tagCount == 1 else 'version tags'}"
        if tagCount > 0
        else "starter template; no matching version tags found"
    )

    if dryRun:
        if alreadyExists and not force:
            _emit(onMessage, f"Warning: {relDisplay} already exists (pass --force to overwrite).")
        actionVerb = "overwrite" if alreadyExists else "create"
        _emit(onMessage, f"Dry run: would {actionVerb} {relDisplay} ({seedSummary}):\n")
        _emit(onMessage, content.rstrip("\n"))
        if needsConfigNote:
            _emit(
                onMessage,
                f'\nNote: Set `changelog-file = "{relDisplay}"` in pyproject.toml '
                + f'(or `changelog-file "{relDisplay}"` in tablish.kdl) '
                + "so `tablish release` and `tablish github-workflow` use this file.",
            )
        return ChangelogResult(
            path=relPath,
            content=content,
            tagCount=tagCount,
            dryRun=True,
            overwritten=alreadyExists,
        )

    overwritten = git.writeProjectFile(targetPath, relDisplay, content, force=force)
    verb = "Updated" if overwritten else "Created"
    _emit(onMessage, f"{verb} {relDisplay} ({seedSummary}).")
    if needsConfigNote:
        _emit(
            onMessage,
            f'Note: Set `changelog-file = "{relDisplay}"` in pyproject.toml '
            + f'(or `changelog-file "{relDisplay}"` in tablish.kdl) '
            + "so `tablish release` and `tablish github-workflow` use this file.",
        )
    _emit(onMessage, "Review, edit, and commit it to track release notes.")
    return ChangelogResult(
        path=relPath,
        content=content,
        tagCount=tagCount,
        dryRun=False,
        overwritten=overwritten,
    )
