# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [2.0.0] - 2026-12-22

- Update GitHub Release workflow to extract changelog notes.
- Update 'github-workflow' to extract changelog release notes via tablish.
- Add 'changelog' subcommand to generate starter changelogs and extract release notes.
- Verify matching changelog section before releasing.
- Move the release commands to a 'release' subcommand.
- For dev installs, look up the live version locally and append the commit hash.
- Made sure all uses of versions/tags parsed the same way.
- Added 'changelog --release', which promotes the current Unreleased section to a versioned section, according to the bump you provide.
- Added 'changelog --append', to add a new bulleted item to the Unreleased section.
- Moved changelog initialization to '--init', and made the default be '--extract' instead.
- Make --extract default to the top section regardless of type, and added explicit --unreleased and --latest flags to complement --target

## [1.3.0] - 2026-12-21

- use the right full semver for astral
- Add CI tests
- Switch tablish to uv for running and building, and support uv in its publication workflow.

## [1.2.2] - 2026-12-01

- Use multiline strings rather than a bunch of singles.

## [1.2.1] - 2026-12-01

- Add the workflow

## [1.2.0] - 2026-12-01

- Add github-workflow subcommand, creating a release-publication workflow file for you automatically, that triggers when you publish a versioned tag (like what tablish emits)

## [1.1.1] - 2026-11-26

- readability pass
- Allow config to be specified via a bespoke tablish.kdl (in addition to pyproject.toml)

## [1.1.0] - 2026-11-26

- Add 'tablish resume' that can intelligently resume from an interrupted upload.

## [1.0.0] - 2026-11-25

- initial commit
