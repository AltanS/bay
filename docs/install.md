# Install Bay

Bay is installed once per machine from a single git checkout, never vendored inside an app or fleet repository.

## Prerequisites

- `git`
- [`uv`](https://docs.astral.sh/uv/getting-started/installation/)

## Install

```bash
git clone https://github.com/AltanS/bay ~/.local/share/bay/framework
~/.local/share/bay/framework/bootstrap.sh
```

`bootstrap.sh` is idempotent and performs three steps:

1. `uv sync` inside the framework checkout (Python packages + `ansible-core`).
2. `ansible-galaxy install` for roles and collections in `requirements.yml` into `vendor/`.
3. `uv tool install --editable` so `bay` runs directly from the checkout.

If your shell cannot find `bay`, run `uv tool update-shell` and open a new shell.

> **Why editable?** `bay` reads Ansible roles, templates, and `vendor/` directly from the checkout on disk. `uv tool install --editable` alone is not enough on a fresh clone — run `bootstrap.sh`, `make install`, or `bay self update` so `vendor/` is populated.

## Update & Version

```bash
bay self update              # checkout newest semver tag, sync deps & vendor, update agent skills
bay self update --to v3.1.0  # pin a specific release tag
bay self version             # show installed version and checkout path
```

After `bay self update`, run `bay up <env>` (no `--project`) per box environment so every box receives the updated framework. A one-project `bay up` deploys only the boxes it needs.

## Fleets

A **fleet** is the git repository holding your boxes, domains, secrets, and per-project locks (stored under `~/.config/bay/fleets/<name>` by default):

```bash
bay fleet init prod                      # create a new fleet (add --scaffold for starter files)
bay fleet init prod --from <git-url>     # clone an existing fleet
bay fleet link /path/to/my-fleet         # register an existing local checkout
bay fleet ls                             # list registered fleets
```

**Fleet resolution order** (first match wins):

1. `bay --fleet <path>`
2. `BAY_FLEET=<path>`
3. `fleet = "<name>"` in `./bay.toml`
4. `BAY_FLEET_NAME=<name>`
5. Current directory (if it contains `bay.fleet.toml`)
6. Sole nearby fleet in the current or parent directory

## Coding Agents & MCP

- **Agent skills:** `bay skill install` installs `SKILL.md` for Claude Code, Codex, OpenCode, and Pi (`bay skill status` / `bay skill update`). `bay self update` keeps installed skills synced automatically.
- **MCP server (Bay v3):** Run `bay mcp` (stdio JSON-RPC 2.0) to expose read-only fleet inspection, planning, status, forensics, and guarded apply tools to MCP-compatible clients.

## Local Dev & PR Previews (Bay v3)

- `bay dev` compiles your repo's `bay.toml` into a local Docker Compose file (with local Postgres/Redis equivalents) so local development mirrors production topology.
- `bay preview` builds and tears down isolated per-PR environments (`pr-<n>.preview.<domain>`) directly via `bayd`.

## Verify Machine Readiness

```bash
bay doctor    # probes fleet selection, CLI/vendor state, SSH, vault password, DNS, and box receipts
```
