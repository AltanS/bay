# Contributing to Bay

Thanks for your interest in contributing. This document covers how to set up a
development environment, the checks your change needs to pass, and the
conventions the codebase follows.

## Code of Conduct

This project follows the [Contributor Covenant](CODE_OF_CONDUCT.md). By
participating, you are expected to uphold it.

## License

Bay is licensed under the [MIT License](LICENSE). By submitting a
contribution, you agree that it is accepted and distributed under the same
license.

## Setting up a development environment

Bay is a Python + Ansible project managed with [uv](https://docs.astral.sh/uv/).

1. Install uv if you don't already have it:

   ```bash
   curl -LsSf https://astral.sh/uv/install.sh | sh
   ```

2. Clone the repo and install dependencies (Python deps via `uv sync`, plus
   Galaxy roles/collections):

   ```bash
   git clone git@github.com:AltanS/bay.git
   cd bay
   uv sync
   make install
   ```

   `make install` also wires up git hooks (`core.hooksPath = .githooks`), so
   do this once per clone even if you already ran `uv sync` manually.

3. To try a change without a release, make a fleet with `bay fleet init <name>`,
   or point any command at one with `bay --fleet <path> <command>`. Run the
   tests with `make test`.

## Running tests, lint, and doc checks

All dev targets live in [`Makefile`](Makefile) (`make test`, `make lint`, `make lint-cli`, `make typecheck`, `make docs`, `make docs-check`, `make toc`). Run `make test`, `make lint`, and `make docs-check` before opening a pull request. CI runs the targets as separate steps (see [CI must be green before merge](#ci-must-be-green-before-merge)). It does not call `make docs-check` or `make lint-cli`, but the Python tests check the generated docs and TOCs.

## Commit convention

Commits follow [Conventional Commits](https://www.conventionalcommits.org/):

- `feat:` — a new feature
- `fix:` — a bug fix
- `chore:` — maintenance work with no user-facing behavior change
- `refactor:` — code change that neither fixes a bug nor adds a feature
- `docs:` — documentation only

Keep the summary line short and imperative (e.g. `fix: correct traefik label
for vpn-only services`).

## Ansible conventions

Ansible style rules (FQCN modules, `lowercase_underscore` names, `.yml` extension, task names) are enforced mechanically by `make lint` via [`.ansible-lint`](.ansible-lint).

## CLI start-up performance

`bay_cli.cli` imports every command module eagerly, so heavy top-level imports under `src/bay_cli/` slow down every invocation (including `bay --help`). Keep `requests` and `ruamel.yaml` imported inside call sites rather than at module scope; [`tests/test_cli_import_time.py`](tests/test_cli_import_time.py) enforces this (set `BAY_SKIP_PERF_ASSERTS=1` to skip the wall-clock bound on loaded machines).

## Opening an issue

Bug reports and feature requests are welcome via GitHub issues. Please
include:

- What you expected to happen and what happened instead
- Steps to reproduce (Bay version, fleet config shape if relevant)
- Relevant logs or error output

Do not include real credentials, IP addresses, hostnames, or other
identifying infrastructure details in an issue — use placeholder values
(e.g. RFC 5737 addresses like `203.0.113.0/24`, or `example.com`).

If you have found a security vulnerability, do not open a public issue — see
[SECURITY.md](SECURITY.md) instead.

## Opening a pull request

1. Fork the repo and create a branch off `main`.
2. Make your change, following the conventions above.
3. Add or update tests as appropriate.
4. Run `make test` and `make lint` locally.
5. Open a pull request describing the change and why it's needed.

## CI must be green before merge

Every pull request runs through CI (`.github/workflows/ci.yml`), which must
pass before merge:

- **Tests** — `make test-python`, `make test-framework` (with
  `SKIP_ANSIBLE_LINT=1`) and `make test-bootstrap`
- **Lint & typecheck** — `make typecheck` (mypy + ruff) and `ansible-lint`
- **Identity leak scan** — a guard that fails the build if real operator
  IPs, fleet names, or private hostnames are reintroduced into the
  framework repo. Use RFC 5737 addresses and `example.com` in any docs or
  test fixtures you add.

A failing job in any of these blocks merge — please fix the underlying issue
rather than skip or silence the check.

## Cutting a release (maintainers only)

Machines move between releases with `bay self update`, which only sees git
tags, so an untagged commit is invisible to them. Releases go out through one command:

1. Land your change on `main`.
2. Add a `## [X.Y.Z] — <date>` section to `CHANGELOG.md` and commit it.
   `make release` refuses to tag a version that has no entry — the changelog
   is how a user learns what a version bump brings. Add an **Upgrade
   notes** subsection for anything manual.
3. Run:

   ```bash
   make release VERSION=X.Y.Z
   ```

   Patch for fixes and docs, minor for features, major for breaking changes.

`make release` bumps `version.yml` and `pyproject.toml`, stages them with
`uv.lock`, commits, tags and pushes in one step.
Never run `git tag` or `git push` by hand for a release: `version.yml` would
drift from the tags, which breaks the framework's minimum-version checks.
