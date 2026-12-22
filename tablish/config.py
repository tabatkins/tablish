"""Configuration model and pyproject.toml / tablish.kdl loader for tablish."""

from __future__ import annotations

import shlex
import tomllib
from dataclasses import dataclass
from pathlib import Path

import kdl

from . import t

_PYPROJECT_FILENAME: t.Final[str] = "pyproject.toml"
TABLISH_KDL_FILENAME: t.Final[str] = "tablish.kdl"
DEFAULT_TEST_PYPI_URL: t.Final[str] = "https://test.pypi.org/legacy/"
DEFAULT_SEMVER_FILE: t.Final[str] = "semver.txt"
DEFAULT_CHANGELOG_FILE: t.Final[str] = "CHANGELOG.md"
DEFAULT_SECRETS_FILE: t.Final[str] = "secrets.json"
DEFAULT_PYPI_SECRET_KEY: t.Final[str] = "pypi.org release key"  # noqa: S105
DEFAULT_TEST_PYPI_SECRET_KEY: t.Final[str] = "test.pypi.org release key"  # noqa: S105
DEFAULT_BUILD_DIRS: t.Final[tuple[str, ...]] = ("build", "dist")
DEFAULT_BUILD_TOOL: t.Final[t.BuildTool] = "build"
DEFAULT_CHECK_MANIFEST_ARGS: t.Final[tuple[str, ...]] = ("--no-build-isolation",)
DEFAULT_TAG_FORMAT: t.Final[str] = "v{version}"
DEFAULT_TAG_MESSAGE: t.Final[str] = "Release {version}"
DEFAULT_COMMIT_MESSAGE: t.Final[str] = "Bump semver to {version}"

_VALID_BUILD_TOOLS: t.Final[frozenset[str]] = frozenset({"auto", "uv", "build"})

_SCALAR_NON_EMPTY_STRING_KEYS: t.Final[frozenset[str]] = frozenset(
    {
        "semver-file",
        "secrets-file",
        "pypi-secret-key",
        "test-pypi-secret-key",
        "test-pypi-url",
        "build-tool",
        "tag-format",
        "tag-message",
        "commit-message",
    },
)
_SCALAR_OPTIONAL_STRING_KEYS: t.Final[frozenset[str]] = frozenset({"project-name", "pypi-url"})
_SCALAR_BOOL_KEYS: t.Final[frozenset[str]] = frozenset({"check-manifest", "tag"})
_STRING_LIST_KEYS: t.Final[frozenset[str]] = frozenset({"build-dirs", "check-manifest-args"})

# Derived from the per-kind key groups above so TOML validation and KDL dispatch cannot drift apart.
_KNOWN_CONFIG_KEYS: t.Final[frozenset[str]] = (
    _SCALAR_NON_EMPTY_STRING_KEYS
    | _SCALAR_OPTIONAL_STRING_KEYS
    | _SCALAR_BOOL_KEYS
    | _STRING_LIST_KEYS
    | frozenset({"lint-command", "changelog-file", "generated-files"})
)
_KNOWN_KDL_NODES: t.Final[frozenset[str]] = _KNOWN_CONFIG_KEYS | frozenset({"generated-file"})
_KNOWN_GENERATED_FILE_KEYS: t.Final[frozenset[str]] = frozenset({"path", "command", "template"})
_GENERATED_FILE_WRAPPER_NAMES: t.Final[frozenset[str]] = frozenset({"file", "generated-file", "-"})


class ReleaseError(Exception):
    """Expected, user-facing failure during release preflight or execution."""


class ConfigSourceEntry(t.NamedTuple):
    """Provenance pairing a config key name with its origin label."""

    key: str
    origin: str


class _LintCommandConfig(t.NamedTuple):
    """Parsed lint-command setting split into enabled flag and optional argv."""

    enabled: bool
    command: tuple[str, ...] | None


class _ChangelogFileConfig(t.NamedTuple):
    """Parsed changelog-file setting split into enabled flag and optional relative path."""

    enabled: bool
    path: Path | None


class _InferredSemverFile(t.NamedTuple):
    """Inferred semver file path and pyproject.toml provenance label."""

    path: Path
    origin: str


class _ExtractedTablishTable(t.NamedTuple):
    """Extracted [tool.tablish] mapping and presence flag."""

    table: dict[str, t.Any]
    present: bool


@dataclass(frozen=True, slots=True)
class GeneratedFileConfig:
    """Configuration for an extra file generated and committed during release."""

    path: Path
    command: tuple[str, ...] | None = None
    template: str | None = None


@dataclass(frozen=True, slots=True)
class TablishConfig:
    """Project-specific release settings loaded from pyproject.toml and/or tablish.kdl."""

    projectName: str | None = None
    semverFile: Path = Path(DEFAULT_SEMVER_FILE)
    secretsFile: Path = Path(DEFAULT_SECRETS_FILE)
    pypiSecretKey: str = DEFAULT_PYPI_SECRET_KEY
    testPypiSecretKey: str = DEFAULT_TEST_PYPI_SECRET_KEY
    pypiUrl: str | None = None
    testPypiUrl: str = DEFAULT_TEST_PYPI_URL
    buildDirs: tuple[str, ...] = DEFAULT_BUILD_DIRS
    buildTool: t.BuildTool = DEFAULT_BUILD_TOOL
    lintEnabled: bool = True
    lintCommand: tuple[str, ...] | None = None
    changelogEnabled: bool = True
    changelogFile: Path | None = None
    checkManifest: bool = True
    checkManifestArgs: tuple[str, ...] = DEFAULT_CHECK_MANIFEST_ARGS
    tag: bool = True
    tagFormat: str = DEFAULT_TAG_FORMAT
    tagMessage: str = DEFAULT_TAG_MESSAGE
    commitMessage: str = DEFAULT_COMMIT_MESSAGE
    generatedFiles: tuple[GeneratedFileConfig, ...] = ()
    hasPyproject: bool = True
    hasTablishTable: bool = False
    hasTablishKdl: bool = False
    explicitKeys: frozenset[str] = frozenset()
    explicitSources: tuple[ConfigSourceEntry, ...] = ()
    inferredSources: tuple[ConfigSourceEntry, ...] = ()

    def sourceOf(self, key: str) -> t.ConfigSource:
        """Return whether a config key was explicitly set, inferred, or defaulted."""
        if key in self.explicitKeys:
            return "explicit"
        if self.inferredOrigin(key) is not None:
            return "inferred"
        return "default"

    def explicitOrigin(self, key: str) -> str | None:
        """Return the config file origin ('tablish.kdl' or 'pyproject.toml') for an explicit key."""
        return next((entry.origin for entry in self.explicitSources if entry.key == key), None)

    def inferredOrigin(self, key: str) -> str | None:
        """Return the pyproject.toml origin string for an inferred config key, if any."""
        return next((entry.origin for entry in self.inferredSources if entry.key == key), None)

    def originOf(self, key: str) -> str | None:
        """Return the explicit or inferred origin label for key, if any."""
        return self.explicitOrigin(key) or self.inferredOrigin(key)


# ---------------------------------------------------------------------------
# Scalar & structured value validators
# ---------------------------------------------------------------------------


def _keyLabel(keyName: str, origin: str = _PYPROJECT_FILENAME) -> str:
    """Format a user-facing config key reference for error messages."""
    if origin == TABLISH_KDL_FILENAME:
        return f"{TABLISH_KDL_FILENAME}: {keyName}"
    return f"[tool.tablish].{keyName}"


def _validateRelativePath(rawPath: str, keyLabel: str) -> Path:
    """Validate that a config value is a non-empty relative path inside the project root."""
    stripped = rawPath.strip()
    if not stripped:
        msg = f"{keyLabel} must be a non-empty relative path."
        raise ReleaseError(msg)
    path = Path(stripped)
    if path.is_absolute() or ".." in path.parts or path == Path("."):
        msg = f"{keyLabel} must be a relative path within the project root (got {rawPath!r})."
        raise ReleaseError(msg)
    return path


def _parseNonEmptyString(raw: object, keyLabel: str) -> str:
    """Validate that a config value is a non-empty string."""
    if not isinstance(raw, str) or not raw.strip():
        msg = f"{keyLabel} must be a non-empty string."
        raise ReleaseError(msg)
    return raw.strip()


def _parseOptionalString(raw: object, keyLabel: str) -> str | None:
    """Validate that a config value is a string, treating empty strings as None."""
    if not isinstance(raw, str):
        msg = f"{keyLabel} must be a string."
        raise ReleaseError(msg)
    stripped = raw.strip()
    return stripped if stripped else None


def _parseBool(raw: object, keyLabel: str) -> bool:
    """Validate that a config value is a boolean."""
    if not isinstance(raw, bool):
        msg = f"{keyLabel} must be a boolean."
        raise ReleaseError(msg)
    return raw


def _parseStringList(raw: object, keyLabel: str, *, allowEmpty: bool = True) -> tuple[str, ...]:
    """Validate that a config value is a list of non-empty strings."""
    if not isinstance(raw, list) or not all(isinstance(item, str) for item in raw):
        msg = f"{keyLabel} must be a list of strings."
        raise ReleaseError(msg)
    if any(not item for item in raw):
        msg = f"{keyLabel} must not contain empty strings."
        raise ReleaseError(msg)
    if not allowEmpty and not raw:
        msg = f"{keyLabel} must not be empty."
        raise ReleaseError(msg)
    return tuple(raw)


def _parseCommand(raw: object, keyLabel: str) -> tuple[str, ...]:
    """Parse a command configured as either a string (shlex-split) or a list of strings."""
    if isinstance(raw, str):
        try:
            parts = tuple(shlex.split(raw))
        except ValueError as exc:
            msg = f"Invalid shell syntax in {keyLabel}: {exc}"
            raise ReleaseError(msg) from exc
        if not parts:
            msg = f"{keyLabel} must not be empty."
            raise ReleaseError(msg)
        return parts
    return _parseStringList(raw, keyLabel, allowEmpty=False)


def _validateVersionTemplate(template: str, keyLabel: str) -> str:
    """Verify that a format template only references valid placeholders like {version}."""
    try:
        template.format(version="0.0.0")
    except (KeyError, ValueError, IndexError) as exc:
        msg = f"Invalid format template in {keyLabel} ({template!r}): {exc}"
        raise ReleaseError(msg) from exc
    return template


def _parseLintCommand(raw: object, keyLabel: str) -> _LintCommandConfig:
    """Parse lint-command into _LintCommandConfig(enabled, command)."""
    if raw is False:
        return _LintCommandConfig(enabled=False, command=None)
    if raw is True:
        return _LintCommandConfig(enabled=True, command=None)
    if isinstance(raw, str):
        if not raw.strip():
            return _LintCommandConfig(enabled=False, command=None)
        return _LintCommandConfig(enabled=True, command=_parseCommand(raw, keyLabel))
    if isinstance(raw, list):
        if not raw:
            return _LintCommandConfig(enabled=False, command=None)
        return _LintCommandConfig(enabled=True, command=_parseStringList(raw, keyLabel, allowEmpty=False))
    msg = f"{keyLabel} must be a command string, list of strings, or false."
    raise ReleaseError(msg)


def _parseChangelogFile(raw: object, keyLabel: str) -> _ChangelogFileConfig:
    """Parse changelog-file into _ChangelogFileConfig(enabled, path)."""
    if raw is False:
        return _ChangelogFileConfig(enabled=False, path=None)
    if raw is True:
        return _ChangelogFileConfig(enabled=True, path=None)
    if isinstance(raw, str):
        if not raw.strip():
            return _ChangelogFileConfig(enabled=False, path=None)
        return _ChangelogFileConfig(enabled=True, path=_validateRelativePath(raw, keyLabel))
    msg = f"{keyLabel} must be a relative path string or false."
    raise ReleaseError(msg)


def _parseGeneratedFiles(raw: object, origin: str = _PYPROJECT_FILENAME) -> tuple[GeneratedFileConfig, ...]:
    """Parse generated-files entries from pyproject.toml or tablish.kdl."""
    if not isinstance(raw, list):
        msg = f"{_keyLabel('generated-files', origin)} must be an array of tables."
        raise ReleaseError(msg)

    entries: list[GeneratedFileConfig] = []
    for index, item in enumerate(raw):
        entryLabel = _keyLabel(f"generated-files[{index}]", origin)
        if not isinstance(item, dict):
            msg = f"{entryLabel} must be a table."
            raise ReleaseError(msg)

        unknownKeys = sorted(set(item) - _KNOWN_GENERATED_FILE_KEYS)
        if unknownKeys:
            msg = f"Unknown key(s) in {entryLabel}: {', '.join(unknownKeys)}"
            raise ReleaseError(msg)

        if "path" not in item or not isinstance(item["path"], str):
            msg = f"{entryLabel}.path must be a relative path string."
            raise ReleaseError(msg)
        path = _validateRelativePath(item["path"], f"{entryLabel}.path")

        hasCommand = "command" in item
        hasTemplate = "template" in item
        if hasCommand == hasTemplate:
            msg = f"{entryLabel} must specify exactly one of 'command' or 'template'."
            raise ReleaseError(msg)

        command: tuple[str, ...] | None = None
        template: str | None = None
        if hasCommand:
            command = _parseCommand(item["command"], f"{entryLabel}.command")
        else:
            rawTemplate = item["template"]
            if not isinstance(rawTemplate, str):
                msg = f"{entryLabel}.template must be a string."
                raise ReleaseError(msg)
            template = rawTemplate

        entries.append(GeneratedFileConfig(path=path, command=command, template=template))

    return tuple(entries)


# ---------------------------------------------------------------------------
# pyproject.toml metadata inference
# ---------------------------------------------------------------------------


def _getNestedMapping(data: t.Mapping[str, t.Any], *keys: str) -> t.Mapping[str, t.Any] | None:
    """Traverse nested mapping keys, returning None if any intermediate entry is missing or not a mapping."""
    current: object = data
    for key in keys:
        if not isinstance(current, t.Mapping):
            return None
        current = current.get(key)
    return current if isinstance(current, t.Mapping) else None


def _inferProjectName(pyprojectData: t.Mapping[str, t.Any]) -> str | None:
    """Infer the default project name from [project].name when present."""
    projectTable = _getNestedMapping(pyprojectData, "project")
    if projectTable is None:
        return None
    name = projectTable.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return None


def _parseBuildTool(raw: object, keyLabel: str) -> t.BuildTool:
    """Validate that build-tool is one of 'auto', 'uv', or 'build'."""
    value = _parseNonEmptyString(raw, keyLabel)
    if value == "auto":
        return "auto"
    if value == "uv":
        return "uv"
    if value == "build":
        return "build"
    allowed = ", ".join(sorted(_VALID_BUILD_TOOLS))
    msg = f"{keyLabel} must be one of: {allowed} (got {value!r})."
    raise ReleaseError(msg)


def _inferBuildBackend(pyprojectData: t.Mapping[str, t.Any]) -> str | None:
    """Return [build-system].build-backend when present and non-empty."""
    buildSystem = _getNestedMapping(pyprojectData, "build-system")
    if buildSystem is None:
        return None
    backend = buildSystem.get("build-backend")
    if isinstance(backend, str) and backend.strip():
        return backend.strip()
    return None


def _isSetuptoolsBackend(buildBackend: str) -> bool:
    """Return True if a PEP 517 build-backend string refers to setuptools."""
    return buildBackend == "setuptools" or buildBackend.startswith("setuptools.")


def _inferStaticPyprojectVersion(pyprojectData: t.Mapping[str, t.Any]) -> bool:
    """Return True if pyproject.toml defines a static [project].version string."""
    projectTable = _getNestedMapping(pyprojectData, "project")
    if projectTable is None:
        return False
    dynamicFields = projectTable.get("dynamic")
    if isinstance(dynamicFields, list) and "version" in dynamicFields:
        return False
    rawVersion = projectTable.get("version")
    return isinstance(rawVersion, str) and bool(rawVersion.strip())


def _inferSemverFile(pyprojectData: t.Mapping[str, t.Any]) -> _InferredSemverFile | None:
    """Infer the version file and origin from [project].version or setuptools dynamic version."""
    if _inferStaticPyprojectVersion(pyprojectData):
        return _InferredSemverFile(path=Path(_PYPROJECT_FILENAME), origin="[project].version")
    versionSpec = _getNestedMapping(pyprojectData, "tool", "setuptools", "dynamic", "version")
    if versionSpec is None:
        return None
    fileSpec = versionSpec.get("file")
    label = "[tool.setuptools.dynamic].version.file"
    if isinstance(fileSpec, str) and fileSpec.strip():
        return _InferredSemverFile(path=_validateRelativePath(fileSpec, label), origin=label)
    if isinstance(fileSpec, list) and len(fileSpec) == 1 and isinstance(fileSpec[0], str):
        return _InferredSemverFile(path=_validateRelativePath(fileSpec[0], label), origin=label)
    return None


def _extractPyprojectTablishTable(pyprojectData: t.Mapping[str, t.Any]) -> _ExtractedTablishTable:
    """Validate and extract the optional [tool.tablish] table from pyproject.toml data."""
    toolTable = pyprojectData.get("tool")
    if toolTable is not None and not isinstance(toolTable, t.Mapping):
        msg = "Invalid pyproject.toml: [tool] must be a table."
        raise ReleaseError(msg)

    rawTablish = toolTable.get("tablish") if isinstance(toolTable, t.Mapping) else None
    if rawTablish is None:
        return _ExtractedTablishTable(table={}, present=False)
    if not isinstance(rawTablish, t.Mapping):
        msg = "Invalid pyproject.toml: [tool.tablish] must be a table."
        raise ReleaseError(msg)

    table = dict(rawTablish)
    unknownKeys = sorted(set(table) - _KNOWN_CONFIG_KEYS)
    if unknownKeys:
        msg = f"Unknown key(s) in [tool.tablish]: {', '.join(unknownKeys)}"
        raise ReleaseError(msg)
    return _ExtractedTablishTable(table=table, present=True)


# ---------------------------------------------------------------------------
# tablish.kdl parsing
# ---------------------------------------------------------------------------


def _ensureNoNodeTag(node: kdl.Node, context: str) -> None:
    """Reject unexpected KDL type annotations on config nodes."""
    if node.tag is not None:
        msg = f"Unexpected type annotation '({node.tag})' in {context}."
        raise ReleaseError(msg)


def _parseKdlScalarArg(node: kdl.Node, keyLabel: str) -> object:
    """Extract a single positional argument from a scalar KDL config node."""
    _ensureNoNodeTag(node, keyLabel)
    if node.props or node.nodes:
        msg = f"{keyLabel} does not accept properties or child nodes."
        raise ReleaseError(msg)
    if len(node.args) != 1:
        msg = f"{keyLabel} expects exactly one argument."
        raise ReleaseError(msg)
    value: object = node.args[0]
    return value


def _parseKdlStringListNode(node: kdl.Node, keyLabel: str) -> list[object]:
    """Extract list items from either positional arguments or '-' child nodes in KDL."""
    _ensureNoNodeTag(node, keyLabel)
    if node.props:
        msg = f"{keyLabel} does not accept properties."
        raise ReleaseError(msg)
    if node.args and node.nodes:
        msg = f"{keyLabel} cannot specify both arguments and child nodes."
        raise ReleaseError(msg)
    if node.nodes:
        items: list[object] = []
        for child in node.nodes:
            _ensureNoNodeTag(child, keyLabel)
            if child.name != "-" or child.props or child.nodes or len(child.args) != 1:
                msg = f"Child nodes of {keyLabel} must be '-' nodes with a single string argument."
                raise ReleaseError(msg)
            items.append(child.args[0])
        return items
    return list(node.args)


def _parseKdlCommandNode(node: kdl.Node, keyLabel: str) -> object:
    """Extract a command value (scalar arg, argv list, or '-' children) from a KDL node."""
    items = _parseKdlStringListNode(node, keyLabel)
    # Unwrap a single positional argument so booleans, null, or shell-split strings work naturally.
    if not node.nodes and len(items) == 1:
        return items[0]
    return items


def _parseKdlGeneratedFileEntry(
    node: kdl.Node,
    *,
    implicitPath: str | None,
    entryLabel: str,
) -> dict[str, object]:
    """Convert a KDL generated-file node into a normalized dict for validation."""
    _ensureNoNodeTag(node, entryLabel)
    unknownProps = sorted(set(node.props) - _KNOWN_GENERATED_FILE_KEYS)
    if unknownProps:
        msg = f"Unknown key(s) in {entryLabel}: {', '.join(unknownProps)}"
        raise ReleaseError(msg)

    entry: dict[str, object] = {}
    if implicitPath is not None:
        if node.args:
            # A bare child node name doubles as an implicit path, so positional args usually mean a mistyped wrapper
            # keyword (e.g. `flie "a.txt"` instead of `file "a.txt"`).
            msg = (
                f"Unknown child node {node.name!r} in {_keyLabel('generated-files', TABLISH_KDL_FILENAME)} "
                + "(unexpected positional arguments)."
            )
            raise ReleaseError(msg)
        entry["path"] = implicitPath
    else:
        if len(node.args) > 1:
            msg = f"{entryLabel} expects at most one positional path argument."
            raise ReleaseError(msg)
        if len(node.args) == 1:
            entry["path"] = node.args[0]

    for propKey, propVal in node.props.items():
        if propKey in entry:
            msg = f"Duplicate '{propKey}' in {entryLabel}."
            raise ReleaseError(msg)
        entry[propKey] = propVal

    for child in node.nodes:
        childLabel = f"{entryLabel}.{child.name}"
        _ensureNoNodeTag(child, childLabel)
        if child.name not in _KNOWN_GENERATED_FILE_KEYS:
            msg = f"Unknown key(s) in {entryLabel}: {child.name}"
            raise ReleaseError(msg)
        if child.name in entry:
            msg = f"Duplicate '{child.name}' in {entryLabel}."
            raise ReleaseError(msg)
        if child.name == "command":
            entry["command"] = _parseKdlCommandNode(child, childLabel)
        else:
            entry[child.name] = _parseKdlScalarArg(child, childLabel)

    return entry


def _parseKdlGeneratedFilesBlock(node: kdl.Node, startIndex: int) -> list[dict[str, object]]:
    """Parse child entries inside a KDL `generated-files { ... }` block."""
    blockLabel = _keyLabel("generated-files", TABLISH_KDL_FILENAME)
    _ensureNoNodeTag(node, blockLabel)
    if node.args or node.props:
        msg = f"{blockLabel} does not accept arguments or properties; use child nodes."
        raise ReleaseError(msg)

    entries: list[dict[str, object]] = []
    for offset, child in enumerate(node.nodes):
        entryLabel = _keyLabel(f"generated-files[{startIndex + offset}]", TABLISH_KDL_FILENAME)
        implicitPath = None if child.name in _GENERATED_FILE_WRAPPER_NAMES else child.name
        entries.append(_parseKdlGeneratedFileEntry(child, implicitPath=implicitPath, entryLabel=entryLabel))
    return entries


def _parseKdlDocument(doc: kdl.Document) -> dict[str, t.Any]:
    """Convert a parsed tablish.kdl document into a validated raw config dictionary."""
    unknownNodes = sorted({node.name for node in doc.nodes} - _KNOWN_KDL_NODES)
    if unknownNodes:
        msg = f"Unknown key(s) in {TABLISH_KDL_FILENAME}: {', '.join(unknownNodes)}"
        raise ReleaseError(msg)

    kdlTable: dict[str, t.Any] = {}
    generatedEntries: list[dict[str, object]] = []
    hasGeneratedFiles = False

    for node in doc.nodes:
        if node.name == "generated-file":
            hasGeneratedFiles = True
            entryLabel = _keyLabel(f"generated-files[{len(generatedEntries)}]", TABLISH_KDL_FILENAME)
            generatedEntries.append(_parseKdlGeneratedFileEntry(node, implicitPath=None, entryLabel=entryLabel))
            continue

        if node.name == "generated-files":
            hasGeneratedFiles = True
            generatedEntries.extend(_parseKdlGeneratedFilesBlock(node, len(generatedEntries)))
            continue

        if node.name in kdlTable:
            msg = f"Duplicate key '{node.name}' in {TABLISH_KDL_FILENAME}."
            raise ReleaseError(msg)

        keyLabel = _keyLabel(node.name, TABLISH_KDL_FILENAME)
        if node.name in _SCALAR_NON_EMPTY_STRING_KEYS or node.name in _SCALAR_BOOL_KEYS:
            kdlTable[node.name] = _parseKdlScalarArg(node, keyLabel)
        elif node.name in _SCALAR_OPTIONAL_STRING_KEYS:
            optionalVal = _parseKdlScalarArg(node, keyLabel)
            kdlTable[node.name] = "" if optionalVal is None else optionalVal
        elif node.name in _STRING_LIST_KEYS:
            kdlTable[node.name] = _parseKdlStringListNode(node, keyLabel)
        elif node.name == "changelog-file":
            rawChangelog = _parseKdlScalarArg(node, keyLabel)
            kdlTable[node.name] = False if rawChangelog is None else rawChangelog
        else:
            assert node.name == "lint-command"
            rawLint = _parseKdlCommandNode(node, keyLabel)
            kdlTable[node.name] = False if rawLint is None else rawLint

    if hasGeneratedFiles:
        kdlTable["generated-files"] = generatedEntries

    return kdlTable


def _parseKdlInput(kdlData: kdl.Document | str) -> dict[str, t.Any]:
    """Parse a raw KDL string or pre-parsed Document into a config dictionary."""
    if isinstance(kdlData, str):
        try:
            kdlDoc = kdl.parse(kdlData)
        except kdl.ParseError as exc:
            msg = f"Error parsing {TABLISH_KDL_FILENAME}: {exc}"
            raise ReleaseError(msg) from exc
    else:
        kdlDoc = kdlData
    return _parseKdlDocument(kdlDoc)


# ---------------------------------------------------------------------------
# Public config parsing & disk loader
# ---------------------------------------------------------------------------


def parseConfigData(
    pyprojectData: t.Mapping[str, t.Any] | None = None,
    kdlData: kdl.Document | str | None = None,
) -> TablishConfig:
    """Parse decoded pyproject.toml and/or tablish.kdl data into a validated TablishConfig."""
    hasPyproject = pyprojectData is not None
    pyprojectMap: t.Mapping[str, t.Any] = pyprojectData if pyprojectData is not None else {}
    pyprojectTablishTable, hasTablishTable = _extractPyprojectTablishTable(pyprojectMap)

    hasTablishKdl = kdlData is not None
    kdlTable = _parseKdlInput(kdlData) if kdlData is not None else {}

    tablishTable: dict[str, t.Any] = dict(pyprojectTablishTable)
    keyOrigins: dict[str, str] = dict.fromkeys(pyprojectTablishTable, _PYPROJECT_FILENAME)
    for key, value in kdlTable.items():
        tablishTable[key] = value
        keyOrigins[key] = TABLISH_KDL_FILENAME

    inferredSources: list[ConfigSourceEntry] = []

    def _label(key: str) -> str:
        return _keyLabel(key, keyOrigins.get(key, _PYPROJECT_FILENAME))

    def _nonEmptyStr(key: str, default: str) -> str:
        return _parseNonEmptyString(tablishTable[key], _label(key)) if key in tablishTable else default

    def _optionalStr(key: str) -> str | None:
        return _parseOptionalString(tablishTable[key], _label(key)) if key in tablishTable else None

    def _bool(key: str, *, default: bool) -> bool:
        return _parseBool(tablishTable[key], _label(key)) if key in tablishTable else default

    def _versionTemplate(key: str, default: str) -> str:
        value = _nonEmptyStr(key, default)
        return _validateVersionTemplate(value, _label(key)) if key in tablishTable else value

    if "project-name" in tablishTable:
        projectName = _optionalStr("project-name")
    else:
        projectName = _inferProjectName(pyprojectMap)
        if projectName is not None:
            inferredSources.append(ConfigSourceEntry("project-name", "[project].name"))

    if "semver-file" in tablishTable:
        semverLabel = _label("semver-file")
        semverFile = _validateRelativePath(_parseNonEmptyString(tablishTable["semver-file"], semverLabel), semverLabel)
    else:
        inferredSemver = _inferSemverFile(pyprojectMap)
        if inferredSemver is not None:
            semverFile = inferredSemver.path
            inferredSources.append(ConfigSourceEntry("semver-file", inferredSemver.origin))
        else:
            semverFile = Path(DEFAULT_SEMVER_FILE)

    secretsFile = Path(_nonEmptyStr("secrets-file", DEFAULT_SECRETS_FILE))

    if "build-dirs" in tablishTable:
        buildDirsLabel = _label("build-dirs")
        rawBuildDirs = _parseStringList(tablishTable["build-dirs"], buildDirsLabel, allowEmpty=True)
        buildDirs = tuple(str(_validateRelativePath(dirName, buildDirsLabel)) for dirName in rawBuildDirs)
    else:
        buildDirs = DEFAULT_BUILD_DIRS

    buildBackend = _inferBuildBackend(pyprojectMap)
    if "build-tool" in tablishTable:
        buildTool = _parseBuildTool(tablishTable["build-tool"], _label("build-tool"))
    elif buildBackend == "uv_build":
        buildTool = "uv"
        inferredSources.append(ConfigSourceEntry("build-tool", "[build-system].build-backend"))
    elif _getNestedMapping(pyprojectMap, "tool", "uv") is not None:
        buildTool = "uv"
        inferredSources.append(ConfigSourceEntry("build-tool", "[tool.uv]"))
    else:
        buildTool = DEFAULT_BUILD_TOOL

    if "lint-command" in tablishTable:
        lintConfig = _parseLintCommand(tablishTable["lint-command"], _label("lint-command"))
    else:
        lintConfig = _LintCommandConfig(enabled=True, command=None)

    if "changelog-file" in tablishTable:
        changelogConfig = _parseChangelogFile(
            tablishTable["changelog-file"],
            _label("changelog-file"),
        )
    else:
        changelogConfig = _ChangelogFileConfig(enabled=True, path=None)

    if "check-manifest" in tablishTable:
        checkManifest = _parseBool(tablishTable["check-manifest"], _label("check-manifest"))
    elif buildBackend is not None and not _isSetuptoolsBackend(buildBackend):
        checkManifest = False
        inferredSources.append(ConfigSourceEntry("check-manifest", "[build-system].build-backend"))
    else:
        checkManifest = True

    checkManifestArgs = (
        _parseStringList(tablishTable["check-manifest-args"], _label("check-manifest-args"), allowEmpty=True)
        if "check-manifest-args" in tablishTable
        else DEFAULT_CHECK_MANIFEST_ARGS
    )

    generatedFiles = (
        _parseGeneratedFiles(tablishTable["generated-files"], keyOrigins["generated-files"])
        if "generated-files" in tablishTable
        else ()
    )

    return TablishConfig(
        projectName=projectName,
        semverFile=semverFile,
        secretsFile=secretsFile,
        pypiSecretKey=_nonEmptyStr("pypi-secret-key", DEFAULT_PYPI_SECRET_KEY),
        testPypiSecretKey=_nonEmptyStr("test-pypi-secret-key", DEFAULT_TEST_PYPI_SECRET_KEY),
        pypiUrl=_optionalStr("pypi-url"),
        testPypiUrl=_nonEmptyStr("test-pypi-url", DEFAULT_TEST_PYPI_URL),
        buildDirs=buildDirs,
        buildTool=buildTool,
        lintEnabled=lintConfig.enabled,
        lintCommand=lintConfig.command,
        changelogEnabled=changelogConfig.enabled,
        changelogFile=changelogConfig.path,
        checkManifest=checkManifest,
        checkManifestArgs=checkManifestArgs,
        tag=_bool("tag", default=True),
        tagFormat=_versionTemplate("tag-format", DEFAULT_TAG_FORMAT),
        tagMessage=_versionTemplate("tag-message", DEFAULT_TAG_MESSAGE),
        commitMessage=_versionTemplate("commit-message", DEFAULT_COMMIT_MESSAGE),
        generatedFiles=generatedFiles,
        hasPyproject=hasPyproject,
        hasTablishTable=hasTablishTable,
        hasTablishKdl=hasTablishKdl,
        explicitKeys=frozenset(tablishTable),
        explicitSources=tuple(ConfigSourceEntry(key, origin) for key, origin in sorted(keyOrigins.items())),
        inferredSources=tuple(inferredSources),
    )


def loadConfig(projectRoot: Path) -> TablishConfig:
    """Load and validate tablish configuration from pyproject.toml and/or tablish.kdl in projectRoot."""
    pyprojectPath = projectRoot / _PYPROJECT_FILENAME
    kdlPath = projectRoot / TABLISH_KDL_FILENAME
    hasPyproject = pyprojectPath.is_file()
    hasKdl = kdlPath.is_file()
    if not hasPyproject and not hasKdl:
        msg = f"Could not find {_PYPROJECT_FILENAME} or {TABLISH_KDL_FILENAME} in {projectRoot}."
        raise ReleaseError(msg)

    rawPyproject: dict[str, t.Any] | None = None
    if hasPyproject:
        try:
            rawPyproject = tomllib.loads(pyprojectPath.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            msg = f"Error loading {pyprojectPath}: {exc}"
            raise ReleaseError(msg) from exc

    rawKdl: kdl.Document | None = None
    if hasKdl:
        try:
            rawKdl = kdl.parse(kdlPath.read_text(encoding="utf-8"))
        except (OSError, kdl.ParseError) as exc:
            msg = f"Error loading {kdlPath}: {exc}"
            raise ReleaseError(msg) from exc

    return parseConfigData(rawPyproject, rawKdl)
