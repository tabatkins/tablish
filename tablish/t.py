"""Shared type aliases and typing re-exports for tablish."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, Literal, NamedTuple, Protocol

type BuildTool = Literal["auto", "uv", "build"]
type BumpType = Literal["break", "feature", "bugfix", "major", "minor", "patch"]
type ConfigSource = Literal["explicit", "inferred", "default"]
type MetadataSource = Literal["explicit", "inferred", "default", "cli", "derived"]
type MetadataStatus = Literal["ok", "warning", "error"]
type ResumeStage = Literal["upload", "git"]
type MessageCallback = Callable[[str], None]


class Semver(NamedTuple):
    """Parsed MAJOR.MINOR.PATCH semantic version."""

    major: int
    minor: int
    patch: int


class SupportsIsatty(Protocol):
    """Minimal stream protocol for terminal TTY detection."""

    def isatty(self) -> bool:
        """Return True if the stream is connected to an interactive terminal."""


__all__ = [
    "Any",
    "BuildTool",
    "BumpType",
    "Callable",
    "ConfigSource",
    "Final",
    "Literal",
    "Mapping",
    "MessageCallback",
    "MetadataSource",
    "MetadataStatus",
    "NamedTuple",
    "Protocol",
    "ResumeStage",
    "Semver",
    "Sequence",
    "SupportsIsatty",
]
