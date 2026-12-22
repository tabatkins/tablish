# tablish

A typed Python 3.12+ CLI tool for releasing Python packages to PyPI, configured via `tablish.kdl` and/or `[tool.tablish]` in `pyproject.toml`.

## What it does

### `tablish release BUMP` 

Publishes your project to PyPi, ensuring your repo is in the correct state beforehand:

1. Verifies you are at the root of the expected git repository with a clean working tree.
2. Reads and bumps your version (`[project].version` in `pyproject.toml`, or a plain-text semver file) via `break`/`major`, `feature`/`minor`, `bugfix`/`patch`, an explicit `MAJOR.MINOR.PATCH` / `vMAJOR.MINOR.PATCH` version, or a tag matching `tag-format`, and keeps the root package version in `uv.lock` in sync when present.
3. If a `CHANGELOG.md` (or configured `changelog-file`) exists, verifies that it contains a non-empty `##` section for the target version (erroring on real releases, warning on `--dry-run` / `--test`; bypass with `--skip-changelog`).
4. Runs your project's lint/test command (or `check-manifest` for setuptools projects when `--skip-lint` is passed) and verifies it leaves the working tree clean.
5. Optionally generates extra version/metadata files (and rolls them back automatically on `--dry-run`, `--test`, or failure).
6. Builds sdist and wheel (`uv build` for `uv`/`uv_build` projects, or `build` for traditional setuptools projects) and validates them with `twine check`.
7. Uploads to PyPI (or `test.pypi.org` with `--test`) using a token from `secrets.json` or `TWINE_PASSWORD`.
8. Commits the updated version file(s) (including `uv.lock` when present), creates an annotated git tag, and pushes with `--follow-tags`.

### `tablish resume`

If the last `tablish release` was interrupted for whatever reason, this resumes from where it left off. Should intelligently handle a release interrupted at any point.

### `tablish info`

Shows all the related information that `tablish` extracts from your repo and will use, flagging anything that will prevent `tablish release` from succeeding.

### `tablish changelog`

A bunch of commands related to your `CHANGELOG.md` file. By default, prints out your top-most CHANGELOG section (usually "Unreleased").

* `--init` creates an initial `CHANGELOG.md` file, populating it from your existing git tags + commit messages, if present.
* `--extract` prints a particular CHANGELOG section; you can use `--unreleased`, `--latest`, or `--target=SYMVER` to pull out a particular section.
* `--append=MESSAGE` adds a new bulleted-list entry to your Unreleased section. You can pass it multiple times to add multiple entries in one call.
* `--release=BUMP` promotes your Unreleased sectiond into a properly-tagged release section, according to what the given BUMP would do.

### `tablish github-workflow`

Creates a release workflow file for GitHub, which will automatically create a GitHub release whenever you push a properly-formatted tag (which `tablish release` automatically makes).

## Installation

```sh
uv tool install tablish
```

(Or with `pip` / `pipx`: `pip install tablish`.)

Or install locally in editable mode:

```sh
uv tool install --editable /path/to/tablish
```

Requires Python 3.12+.

## Full Usage Notes

Run `tablish` from your project's root directory (or pass `-C PATH`):

```sh
tablish release bugfix                  # bump patch version (or `patch`) and publish to pypi.org
tablish release feature --dry-run       # bump minor version (or `minor`) without uploading or committing
tablish release break --test            # bump major version (or `major`), upload to test.pypi.org, and roll back
tablish release 2.0.0                   # release an explicit version (also accepts `v2.0.0` or configured tag-format)
tablish release bugfix --skip-lint      # skip lint command (still runs check-manifest if enabled)
tablish release bugfix --skip-changelog # skip verifying a matching section in CHANGELOG.md
tablish release bugfix --no-tag         # skip creating/pushing a git tag
tablish release bugfix --verbose-pypi   # show verbose output and error details from PyPI upload
tablish info                            # display resolved publish metadata (explicit vs defaulted)
tablish resume                          # finish remaining upload and/or git steps after a failure
tablish github-workflow [FILE]          # create .github/workflows/release.yml (or FILE) for GitHub Releases
tablish changelog [FILE]                # extract top changelog section (to FILE or stdout; same as `--extract`)
tablish changelog --latest [FILE]       # extract latest version section after Unreleased (or `--unreleased` / `--target`)
tablish changelog --init [FILE]         # create a starter CHANGELOG.md seeded from git history
tablish changelog --append="MESSAGE"    # append a bulleted entry to the Unreleased section
tablish changelog --release=TARGET      # promote Unreleased to TARGET (e.g. break, v2.1.0) + fresh Unreleased
```

### `tablish info`

Prints the resolved metadata and preflight status that `tablish` would use to publish—including project paths, current version, target repository, credential and gitignore status (without printing any token), lint/build settings, required tools, and git release settings. Each entry shows whether it was set explicitly in `tablish.kdl` or `[tool.tablish]` in `pyproject.toml`, inferred from `pyproject.toml`, defaulted, or overridden by CLI flags (such as `--test`, `--skip-lint`, `--skip-changelog`, `--no-tag`, `--verbose-pypi`, or `-C`), using terminal color when supported.

### `tablish resume`

Continues an interrupted release after an irreversible PyPI upload has already started or completed, without rebuilding or re-uploading already-published files. If `twine upload` fails partway through uploading distribution files, `tablish resume` uploads only the remaining file(s) with `--skip-existing` (supporting `--verbose-pypi`) and cleans up build artifacts; if a post-upload git step (`add`, `commit`, `tag`, or `push`) fails, it skips steps already completed and finishes the rest. Supports `--dry-run` to preview remaining actions and `--no-tag` to skip tagging.

### `tablish github-workflow [FILENAME]`

Creates `.github/workflows/release.yml` (or `.github/workflows/<FILENAME>` if an optional filename is provided, appending `.yml` if omitted) to automatically publish a GitHub Release whenever a matching version tag is pushed (using GitHub Actions' built-in `GITHUB_TOKEN` and `gh release create`, with no extra tokens or third-party release actions to maintain). The workflow's `on.push.tags` filter pattern is derived directly from your configured `tag-format` with `{version}` expanded to `[0-9]+.[0-9]+.[0-9]+` (so the default `v{version}` produces `'v[0-9]+.[0-9]+.[0-9]+'`, matching semver tags strictly instead of any `v*` tag). Unless `changelog-file = false` is configured, the workflow checks out the tagged commit and runs `uvx tablish changelog --extract --target "$GITHUB_REF_NAME" "$NOTES_FILE"` to populate the release notes from your changelog, falling back to `--generate-notes` when no matching changelog section is present. Supports `--dry-run` to preview the generated YAML and `--force` to overwrite an existing workflow file.

### `tablish changelog [FILENAME]`

By default (or explicitly with `--extract`), extracts release notes from the existing changelog—writing to `[FILENAME]` if provided or printing to stdout otherwise. Without a selector flag, it extracts the top section of the changelog (whether `Unreleased` or a version); pass one of the mutually exclusive selectors `--unreleased` (explicitly select `Unreleased`), `--latest` (first version section after `Unreleased`, even if ahead of your current `semver-file`), or `--target VERSION_OR_TAG` (specific semver version or tag matching `tag-format`).

Pass `--init [FILENAME]` to create a starter Keep a Changelog file (defaulting to your configured `changelog-file` or `CHANGELOG.md`, or a custom relative path if `[FILENAME]` is provided). If the repository already has git tags matching `tag-format`, it seeds `## [Unreleased]` and dated `## [X.Y.Z] - YYYY-MM-DD` sections with commit subjects between tags (filtering out tablish's version-bump commits); otherwise it generates a minimal Keep a Changelog template. Supports `--dry-run` to preview without writing and `--force` to overwrite an existing changelog.

Pass `--append="MESSAGE"` (repeatable) to append a new bulleted entry to the `Unreleased` section (continuing the trailing bulleted list, or starting a fresh one after a blank line if the last block in `Unreleased` isn't a bulleted list; supports `--dry-run`).

Pass `--release=TARGET` (where `TARGET` is a bump type like `break`/`major`/`feature`/`minor`/`bugfix`/`patch`, an explicit `MAJOR.MINOR.PATCH` version, a `v`-prefixed version like `v2.1.0`, or a tag matching `tag-format`) to promote the current `Unreleased` section to a dated version heading and insert a fresh `Unreleased` section above it (supporting `--dry-run` to preview).

## PyPI Credentials

By default, `tablish` reads a JSON file at `secrets.json` (gitignored!) in your project root:

```json
{
  "pypi.org release key": "pypi-...",
  "test.pypi.org release key": "pypi-..."
}
```

If the secrets file is inside the repository (including the default `secrets.json`), `tablish` verifies that it is untracked and gitignored and refuses to run if it is not. If the secrets file is absent, `tablish` falls back to the `TWINE_PASSWORD` environment variable (and `TWINE_USERNAME`, defaulting to `__token__`). You can also point `secrets-file` to a shared path outside the repository such as `~/.config/tablish/secrets.json`.

## Configuration (`pyproject.toml` and `tablish.kdl`)

`tablish` can be configured via `[tool.tablish]` in `pyproject.toml`, via a `tablish.kdl` file at the project root, or both. When `tablish.kdl` is present alongside `pyproject.toml`, any keys defined in `tablish.kdl` override the corresponding values from `pyproject.toml` (while unset keys still fall back to `[tool.tablish]`, inferred `pyproject.toml` metadata, and defaults). A standalone `tablish.kdl` without `pyproject.toml` is also supported.

### `pyproject.toml`

All keys under `[tool.tablish]` are optional; sensible defaults are inferred from `pyproject.toml`.

```toml
[tool.tablish]
project-name = "myproject"          # defaults to [project].name (set "" to disable remote/dir match)
semver-file = "pyproject.toml"      # defaults to [project].version, [tool.setuptools.dynamic].version.file, or "semver.txt"
secrets-file = "secrets.json"       # relative to project root, or absolute / ~-expanded path
pypi-secret-key = "pypi.org release key"
test-pypi-secret-key = "test.pypi.org release key"
pypi-url = ""                       # optional custom repository URL for production uploads
test-pypi-url = "https://test.pypi.org/legacy/"
build-dirs = ["build", "dist"]
build-tool = "auto"                 # "uv", "build", or "auto" (inferred from uv_build / [tool.uv] / uv.lock)
lint-command = ["sh", "lint"]       # list of args, shell string, or false to disable (defaults to ./lint)
changelog-file = "CHANGELOG.md"     # relative path, true (auto-detect CHANGELOG.md if present), or false to disable
check-manifest = true               # defaults to false for non-setuptools backends (like uv_build); runs when lint is skipped/disabled
check-manifest-args = ["--no-build-isolation"]
tag = true                          # create and push an annotated git tag (overridden by --no-tag)
tag-format = "v{version}"
tag-message = "Release {version}"
commit-message = "Bump semver to {version}"
```

### `tablish.kdl`

Top-level nodes in `tablish.kdl` use the same key names as `[tool.tablish]` (using KDL 2 syntax; KDL 1 is also accepted):

```kdl
project-name myproject              // set "" or #null to disable remote/dir match
semver-file pyproject.toml
secrets-file secrets.json
pypi-secret-key "pypi.org release key"
test-pypi-secret-key "test.pypi.org release key"
pypi-url #null                      // optional custom repository URL (or "" / #null for default PyPI)
test-pypi-url "https://test.pypi.org/legacy/"
build-dirs build dist               // positional args, child `- dir` nodes, or empty for []
build-tool auto                     // uv, build, or auto
lint-command sh lint                // argv args, single shell string, or #false / #null to disable
changelog-file CHANGELOG.md         // relative path, #true (auto-detect CHANGELOG.md if present), or #false / #null to disable
check-manifest #true
check-manifest-args --no-build-isolation
tag #true
tag-format "v{version}"
tag-message "Release {version}"
commit-message "Bump semver to {version}"
```

### Extra generated files

Projects that also maintain generated version/build info files can declare `[[tool.tablish.generated-files]]` entries in `pyproject.toml` (or `generated-file` / `generated-files` nodes in `tablish.kdl`). Each entry takes a relative `path` and either a `command` (whose stripped stdout is written to `path`) or a `template` string (with `{version}` replaced):

```toml
[[tool.tablish.generated-files]]
path = "mypkg/version-info.txt"
command = ["git", "log", "-1", "--format=mypkg version %h, updated %cd"]

[[tool.tablish.generated-files]]
path = "mypkg/_version.py"
template = '__version__ = "{version}"\n'
```

In `tablish.kdl`, generated files can be written as repeated top-level `generated-file` nodes and/or inside a `generated-files { ... }` block (using `file`, `generated-file`, `-`, or the path itself as the child node name):

```kdl
generated-file "mypkg/version-info.txt" {
    command git log "-1" "--format=mypkg version %h, updated %cd"
}
generated-file "mypkg/_version.py" template="__version__ = \"{version}\"\n"

// Or grouped in a block (use an empty `generated-files {}` to clear entries from pyproject.toml):
generated-files {
    file "mypkg/version-info.txt" {
        command git log "-1" "--format=mypkg version %h, updated %cd"
    }
    "mypkg/_version.py" template="__version__ = \"{version}\"\n"
}
```

Generated files are written alongside `semver-file` before building, staged and committed on real releases, and automatically rolled back (or deleted if newly created) on `--dry-run`, `--test`, or errors.

## Development

```sh
uv sync
./lint      # runs ruff, black, mypy, pylint (10/10), and pytest
```

See [CONTRIBUTING.md](CONTRIBUTING.md) for coding conventions.

## License

MIT License — see [LICENSE](LICENSE).
