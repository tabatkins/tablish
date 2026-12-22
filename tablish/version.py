"""Version parsing, bumping, and surgical TOML / uv.lock updating helpers for tablish."""

from __future__ import annotations

import contextlib
import importlib.metadata
import json
import re
import string
import tomllib
from dataclasses import dataclass
from pathlib import Path

from . import git, t
from .config import ReleaseError

_PYPROJECT_NAME: t.Final[str] = "pyproject.toml"
_SEMVER_REGEX_PATTERN: t.Final[str] = r"[0-9]+\.[0-9]+\.[0-9]+"
BUMP_TYPES: t.Final[dict[str, t.BumpType]] = {
    "break": "break",
    "major": "major",
    "feature": "feature",
    "minor": "minor",
    "bugfix": "bugfix",
    "patch": "patch",
}
_ROOT_LOCK_SOURCES: t.Final[tuple[dict[str, str], ...]] = (
    {"editable": "."},
    {"virtual": "."},
    {"directory": "."},
)

_TABLE_HEADER_RE: t.Final[re.Pattern[str]] = re.compile(r"^\s*(\[\[?)([^\[\]#]+?)\]\]?\s*(?:#.*)?$")
_VERSION_ASSIGN_RE: t.Final[re.Pattern[str]] = re.compile(
    r'^(\s*version\s*=\s*)(["\'])([^"\'\r\n]*)\2(\s*(?:#.*)?)$',
)
_ROOT_SOURCE_RE: t.Final[re.Pattern[str]] = re.compile(
    r'^\s*source\s*=\s*\{\s*(?:editable|virtual|directory)\s*=\s*(["\'])\.\1\s*\}\s*(?:#.*)?$',
)


@dataclass(frozen=True, slots=True)
class VersionPlan:
    """Computed version transition and original semver file contents for rollback."""

    originalContent: str
    currentVersion: str
    newVersion: str
    releaseKind: str


class ParsedReleaseTarget(t.NamedTuple):
    """A parsed release target: either a bump type or an explicit semantic version."""

    bump: t.BumpType | None
    version: t.Semver | None


class TagFormatSegment(t.NamedTuple):
    """A literal text segment and optional placeholder name parsed from a tag-format template."""

    literal: str
    fieldName: str | None


class UvLockRootPackage(t.NamedTuple):
    """Name and version of the root '.' package entry in uv.lock."""

    name: str
    version: str


def parseSemver(s: str) -> t.Semver:
    """Parse a MAJOR.MINOR.PATCH version string into a 3-tuple of ints."""
    parts = s.strip().split(".")
    if len(parts) != 3:
        msg = f"Invalid semver '{s.strip()}': expected MAJOR.MINOR.PATCH."
        raise ReleaseError(msg)
    try:
        major, minor, patch = (int(part) for part in parts)
    except ValueError as exc:
        msg = f"Invalid semver '{s.strip()}': version components must be integers."
        raise ReleaseError(msg) from exc
    if major < 0 or minor < 0 or patch < 0:
        msg = f"Invalid semver '{s.strip()}': version components must be non-negative."
        raise ReleaseError(msg)
    return t.Semver(major, minor, patch)


def bumpSemver(semver: t.Semver, bumpType: t.BumpType) -> str:
    """Return the bumped semantic version string."""
    major, minor, patch = semver
    if bumpType in ("break", "major"):
        return f"{major + 1}.0.0"
    if bumpType in ("feature", "minor"):
        return f"{major}.{minor + 1}.0"
    if bumpType in ("bugfix", "patch"):
        return f"{major}.{minor}.{patch + 1}"
    msg = f"Unknown bump type: {bumpType}"
    raise ReleaseError(msg)


def formatSemver(semver: t.Semver) -> str:
    """Validate and format a Semver tuple as MAJOR.MINOR.PATCH."""
    major, minor, patch = semver
    if major < 0 or minor < 0 or patch < 0:
        msg = "Invalid version: version components must be non-negative."
        raise ReleaseError(msg)
    return f"{major}.{minor}.{patch}"


def parseVersionOrTag(raw: str, *, tagFormat: str | None = None) -> t.Semver:
    """Parse a MAJOR.MINOR.PATCH version, optional v-prefixed version, or tag matching tagFormat."""
    cleaned = raw.strip()
    if not cleaned:
        msg = "Version or tag must be a non-empty string."
        raise ReleaseError(msg)

    if tagFormat is not None:
        tagRegex = re.compile(tagFormatToRegex(tagFormat))
        tagMatch = tagRegex.fullmatch(cleaned)
        if tagMatch is not None:
            extracted = tagMatch.groupdict().get("version")
            if extracted:
                return parseSemver(extracted)

    semverCandidate = cleaned[1:] if cleaned[:1] in ("v", "V") else cleaned
    try:
        return parseSemver(semverCandidate)
    except ReleaseError:
        if tagFormat is not None:
            msg = f"Invalid version or tag {raw!r}: expected MAJOR.MINOR.PATCH or a tag matching {tagFormat!r}."
        else:
            msg = f"Invalid version {raw!r}: expected MAJOR.MINOR.PATCH."
        raise ReleaseError(msg) from None


def parseReleaseTarget(
    raw: str,
    *,
    tagFormat: str | None = None,
) -> ParsedReleaseTarget:
    """Parse a release target string into a ParsedReleaseTarget(bump, version)."""
    cleaned = raw.strip()
    if not cleaned:
        msg = "Release target must be a non-empty bump type, version, or tag."
        raise ReleaseError(msg)

    bumpType = BUMP_TYPES.get(cleaned)
    if bumpType is not None:
        return ParsedReleaseTarget(bump=bumpType, version=None)

    try:
        return ParsedReleaseTarget(bump=None, version=parseVersionOrTag(cleaned, tagFormat=tagFormat))
    except ReleaseError:
        expected = (
            "'break'/'major', 'feature'/'minor', 'bugfix'/'patch', "
            + f"a MAJOR.MINOR.PATCH version, or a tag matching {tagFormat!r}"
            if tagFormat is not None
            else "'break'/'major', 'feature'/'minor', 'bugfix'/'patch', or a MAJOR.MINOR.PATCH version"
        )
        msg = f"Invalid release target {raw!r}: expected {expected}."
        raise ReleaseError(msg) from None


def resolveReleaseTargetVersion(
    rawTarget: str,
    *,
    semverPath: Path,
    isPyproject: bool,
    tagFormat: str | None = None,
) -> str:
    """Resolve a release target (bump type, version, or tag) to a MAJOR.MINOR.PATCH string."""
    bump, explicitVersion = parseReleaseTarget(rawTarget, tagFormat=tagFormat)
    if explicitVersion is not None:
        return formatSemver(explicitVersion)
    assert bump is not None
    if not semverPath.is_file():
        msg = f"Could not find {semverPath.name} in {semverPath.parent} to compute '{rawTarget.strip()}' bump."
        raise ReleaseError(msg)
    currentVersion = readVersionFromFile(semverPath, isPyproject=isPyproject)
    return bumpSemver(parseSemver(currentVersion), bump)


def planReleaseVersion(
    semverPath: Path,
    *,
    isPyproject: bool,
    target: str | None = None,
    bump: t.BumpType | None = None,
    version: t.Semver | None = None,
    tagFormat: str | None = None,
) -> VersionPlan:
    """Read semverPath and compute the VersionPlan from a target string, bump type, or explicit version."""
    if target is not None:
        if bump is not None or version is not None:
            msg = "Cannot combine target with bump or version."
            raise ReleaseError(msg)
        bump, version = parseReleaseTarget(target, tagFormat=tagFormat)

    originalContent = semverPath.read_text(encoding="utf-8")
    currentVersion = readVersionFromContent(
        originalContent,
        isPyproject=isPyproject,
        sourceLabel=semverPath.name,
    )
    currentSemver = parseSemver(currentVersion)

    if version is not None:
        newVersion = formatSemver(version)
        releaseKind = "explicit"
    else:
        assert bump is not None
        newVersion = bumpSemver(currentSemver, bump)
        releaseKind = bump

    return VersionPlan(
        originalContent=originalContent,
        currentVersion=currentVersion,
        newVersion=newVersion,
        releaseKind=releaseKind,
    )


def parseTagFormat(tagFormat: str) -> list[TagFormatSegment]:
    """Validate a tablish tag-format template and return TagFormatSegment entries."""
    if not tagFormat or not tagFormat.strip():
        msg = "tag-format must be a non-empty string."
        raise ReleaseError(msg)
    if "\n" in tagFormat or "\r" in tagFormat:
        msg = f"Cannot use multiline tag-format {tagFormat!r}."
        raise ReleaseError(msg)

    try:
        parsed = list(string.Formatter().parse(tagFormat))
    except ValueError as exc:
        msg = f"Invalid tag-format template ({tagFormat!r}): {exc}"
        raise ReleaseError(msg) from exc

    segments: list[TagFormatSegment] = []
    for literalText, fieldName, formatSpec, conversion in parsed:
        if fieldName is not None:
            if fieldName != "version":
                msg = (
                    f"Unsupported placeholder '{{{fieldName}}}' in tag-format ({tagFormat!r}); expected '{{version}}'."
                )
                raise ReleaseError(msg)
            if formatSpec or conversion not in (None, "s"):
                msg = f"Unsupported format specifier in tag-format ({tagFormat!r}); use plain '{{version}}'."
                raise ReleaseError(msg)
        segments.append(TagFormatSegment(literal=literalText, fieldName=fieldName))
    return segments


def tagFormatToRegex(tagFormat: str) -> str:
    """Convert a tablish tag-format template into a full-match regex capturing (?P<version>...)."""
    segments = parseTagFormat(tagFormat)
    parts: list[str] = ["^"]
    seenVersion = False
    for literalText, fieldName in segments:
        if literalText:
            parts.append(re.escape(literalText))
        if fieldName == "version":
            if seenVersion:
                parts.append("(?P=version)")
            else:
                parts.append(f"(?P<version>{_SEMVER_REGEX_PATTERN})")
                seenVersion = True
    parts.append("$")
    return "".join(parts)


def isPyprojectVersionFile(semverFile: Path) -> bool:
    """Return True if semverFile points at the project root's pyproject.toml."""
    return semverFile.as_posix() == _PYPROJECT_NAME


def _readPyprojectVersion(content: str, sourceLabel: str) -> str:
    """Extract the static [project].version string from pyproject.toml content."""
    try:
        parsed = tomllib.loads(content)
    except tomllib.TOMLDecodeError as exc:
        msg = f"Error parsing {sourceLabel}: {exc}"
        raise ReleaseError(msg) from exc
    projectTable = parsed.get("project")
    if not isinstance(projectTable, dict):
        msg = f"Could not find [project] table in {sourceLabel}."
        raise ReleaseError(msg)
    rawVersion = projectTable.get("version")
    if not isinstance(rawVersion, str) or not rawVersion.strip():
        msg = f"Could not find static [project].version string in {sourceLabel}."
        raise ReleaseError(msg)
    return rawVersion.strip()


def readVersionFromContent(content: str, *, isPyproject: bool, sourceLabel: str = _PYPROJECT_NAME) -> str:
    """Read the version string from either pyproject.toml or a plain-text semver file."""
    if isPyproject:
        return _readPyprojectVersion(content, sourceLabel)
    return content.strip()


def readVersionFromFile(versionPath: Path, *, isPyproject: bool | None = None) -> str:
    """Read the version string from a file on disk (pyproject.toml or plain-text semver file)."""
    pyprojectMode = (versionPath.name == _PYPROJECT_NAME) if isPyproject is None else isPyproject
    content = versionPath.read_text(encoding="utf-8")
    return readVersionFromContent(content, isPyproject=pyprojectMode, sourceLabel=versionPath.name)


def _advanceMultilineString(line: str, activeQuote: str | None) -> str | None:
    """Track TOML multiline string delimiters (''' or \"\"\") across a single line."""
    idx = 0
    length = len(line)
    inSingleLineQuote: str | None = None
    while idx < length:
        ch = line[idx]
        if activeQuote is not None:
            if activeQuote == '"""' and ch == "\\":
                idx += 2
                continue
            if line.startswith(activeQuote, idx):
                activeQuote = None
                idx += 3
                continue
            idx += 1
            continue

        if inSingleLineQuote is not None:
            if inSingleLineQuote == '"' and ch == "\\":
                idx += 2
                continue
            if ch == inSingleLineQuote:
                inSingleLineQuote = None
            idx += 1
            continue

        if ch == "#":
            break
        if line.startswith('"""', idx):
            activeQuote = '"""'
            idx += 3
            continue
        if line.startswith("'''", idx):
            activeQuote = "'''"
            idx += 3
            continue
        if ch in ('"', "'"):
            inSingleLineQuote = ch
        idx += 1
    return activeQuote


def _updatePyprojectVersion(originalContent: str, newVersion: str) -> str:
    """Surgically update [project].version in pyproject.toml while preserving comments and formatting."""
    lines = originalContent.splitlines(keepends=True)
    updatedLines: list[str] = []
    inProjectSection = False
    replacedCount = 0
    activeMultiline: str | None = None

    for line in lines:
        if activeMultiline is not None:
            updatedLines.append(line)
            activeMultiline = _advanceMultilineString(line, activeMultiline)
            continue

        lineBody = line.rstrip("\r\n")
        lineEnding = line[len(lineBody) :]

        headerMatch = _TABLE_HEADER_RE.match(lineBody)
        if headerMatch is not None:
            bracket = headerMatch.group(1)
            tableName = headerMatch.group(2).strip()
            inProjectSection = bracket == "[" and tableName == "project"
            updatedLines.append(line)
            continue

        if inProjectSection:
            versionMatch = _VERSION_ASSIGN_RE.match(lineBody)
            if versionMatch is not None:
                prefix, quote, _, suffix = versionMatch.groups()
                updatedLines.append(f"{prefix}{quote}{newVersion}{quote}{suffix}{lineEnding}")
                replacedCount += 1
                continue

        updatedLines.append(line)
        activeMultiline = _advanceMultilineString(lineBody, None)

    if replacedCount != 1:
        msg = (
            f'Could not uniquely locate a static `version = "..."` line under [project] in {_PYPROJECT_NAME} '
            + f"(found {replacedCount})."
        )
        raise ReleaseError(msg)

    updatedContent = "".join(updatedLines)
    verified = _readPyprojectVersion(updatedContent, _PYPROJECT_NAME)
    if verified != newVersion:
        msg = f"Updated {_PYPROJECT_NAME}, but verified [project].version was {verified!r} instead of {newVersion!r}."
        raise ReleaseError(msg)
    return updatedContent


def renderUpdatedVersionContent(originalContent: str, newVersion: str, *, isPyproject: bool) -> str:
    """Render updated file content for either pyproject.toml or a plain-text semver file."""
    if isPyproject:
        return _updatePyprojectVersion(originalContent, newVersion)
    return newVersion


def findUvLockRootPackage(lockContent: str) -> UvLockRootPackage | None:
    """Return UvLockRootPackage(name, version) for the root '.' package in uv.lock, or None if not present."""
    try:
        parsed = tomllib.loads(lockContent)
    except tomllib.TOMLDecodeError as exc:
        msg = f"Error parsing uv.lock: {exc}"
        raise ReleaseError(msg) from exc

    packages = parsed.get("package")
    if not isinstance(packages, list):
        return None
    for pkg in packages:
        if not isinstance(pkg, dict):
            continue
        source = pkg.get("source")
        if source in _ROOT_LOCK_SOURCES:
            name = pkg.get("name")
            version = pkg.get("version")
            if isinstance(name, str) and isinstance(version, str):
                return UvLockRootPackage(name=name, version=version)
    return None


def renderUpdatedUvLock(lockContent: str, newVersion: str) -> str | None:
    """Surgically update the root '.' package version in uv.lock without altering any URLs."""
    rootPkg = findUvLockRootPackage(lockContent)
    if rootPkg is None:
        return None
    rootName, _ = rootPkg

    lines = lockContent.splitlines(keepends=True)
    # Split lines into slices delimited by `[[package]]` headers so we edit only the root package block.
    blockStarts: list[int] = [idx for idx, line in enumerate(lines) if line.strip() == "[[package]]"]
    if not blockStarts:
        return None

    targetVersionLineIdx: int | None = None
    for pos, startIdx in enumerate(blockStarts):
        endIdx = blockStarts[pos + 1] if pos + 1 < len(blockStarts) else len(lines)
        hasRootSource = False
        versionIdx: int | None = None
        for idx in range(startIdx + 1, endIdx):
            body = lines[idx].rstrip("\r\n")
            if body.startswith("[") and body.strip() != "[[package]]":
                # Reached a nested subtable such as [package.metadata]; stop inspecting top-level keys.
                break
            if _ROOT_SOURCE_RE.match(body):
                hasRootSource = True
            elif _VERSION_ASSIGN_RE.match(body):
                versionIdx = idx
        if hasRootSource and versionIdx is not None:
            if targetVersionLineIdx is not None:
                msg = "Found multiple root '.' package entries in uv.lock; cannot update automatically."
                raise ReleaseError(msg)
            targetVersionLineIdx = versionIdx

    if targetVersionLineIdx is None:
        msg = f"Could not locate version line for root package {rootName!r} in uv.lock."
        raise ReleaseError(msg)

    origLine = lines[targetVersionLineIdx]
    origBody = origLine.rstrip("\r\n")
    origEnding = origLine[len(origBody) :]
    match = _VERSION_ASSIGN_RE.match(origBody)
    assert match is not None
    prefix, quote, _, suffix = match.groups()
    lines[targetVersionLineIdx] = f"{prefix}{quote}{newVersion}{quote}{suffix}{origEnding}"
    updated = "".join(lines)

    verified = findUvLockRootPackage(updated)
    if verified != (rootName, newVersion):
        msg = f"Updated uv.lock, but verified root package version was {verified!r} instead of {(rootName, newVersion)!r}."
        raise ReleaseError(msg)
    return updated


def _readDirectUrl(dist: importlib.metadata.Distribution) -> dict[str, object] | None:
    """Parse PEP 610 direct_url.json from an installed distribution, if present."""
    rawText = dist.read_text("direct_url.json")
    if not rawText:
        return None
    try:
        parsed = json.loads(rawText)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _appendDevSuffix(version: str, repoRoot: Path) -> str:
    """Append `-dev` (plus `+<short-sha>` when inside a git repo) to a local version string."""
    headSha = git.gitCommitHash(repoRoot, "HEAD")
    if headSha:
        return f"{version}-dev+{headSha[:7]}"
    return f"{version}-dev"


def getPackageVersion(repoRoot: Path | None = None) -> str:
    """Return tablish's version, reading live pyproject.toml and appending `-dev+<sha>` for editable installs."""
    resolvedRoot = repoRoot if repoRoot is not None else Path(__file__).resolve().parent.parent
    try:
        dist = importlib.metadata.distribution("tablish")
    except importlib.metadata.PackageNotFoundError:
        pyprojectFile = resolvedRoot / _PYPROJECT_NAME
        if pyprojectFile.is_file():
            try:
                liveVersion = readVersionFromFile(pyprojectFile, isPyproject=True)
            except ReleaseError:
                return "0.0.0"
            return _appendDevSuffix(liveVersion, resolvedRoot)
        semverFile = resolvedRoot / "semver.txt"
        if semverFile.is_file():
            return semverFile.read_text(encoding="utf-8").strip()
        return "0.0.0"

    version = dist.version
    directUrl = _readDirectUrl(dist)
    if directUrl is not None:
        dirInfo = directUrl.get("dir_info")
        vcsInfo = directUrl.get("vcs_info")
        if isinstance(dirInfo, dict) and dirInfo.get("editable"):
            pyprojectFile = resolvedRoot / _PYPROJECT_NAME
            if pyprojectFile.is_file():
                with contextlib.suppress(ReleaseError):
                    version = readVersionFromFile(pyprojectFile, isPyproject=True)
            return _appendDevSuffix(version, resolvedRoot)
        if isinstance(vcsInfo, dict) and isinstance(commitId := vcsInfo.get("commit_id"), str) and commitId:
            return f"{version}+git.{commitId[:7]}"
    return version
