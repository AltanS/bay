# Bay

[![CI](https://github.com/AltanS/bay/actions/workflows/ci.yml/badge.svg)](https://github.com/AltanS/bay/actions/workflows/ci.yml)

Hardened Docker fleet management combining **Ansible host provisioning** with **Bay v3's signed, direct-to-box control plane (`bayd`)**.

- **Declarative apps:** Each app defines its runtime in `bay.toml`; one git-backed fleet repo holds boxes, domains, locks, and secrets.
- **Fast, signed v3 deploys (`bayd`):** Workstations sign `HostManifest` payloads with independent local **Ed25519** keys and seal secrets per target box with **X25519 + AES-256-GCM**. With `bayd_require_signed_manifests: true`, `bayd` verifies fail-closed and reconciles containers in ~1–3 seconds with zero-downtime canary swaps and automatic rollback.
- **Hardened out of the box:** Traefik (host networking), self-hosted Headscale with automatic split-DNS, `nftables` + CrowdSec IDS/IPS, encrypted restic backups with automated scratch restore testing, and fail-open alerting.
- **Agent-native:** Built-in `bay mcp` (stdio MCP server: skill and docs over MCP, read-only by default, plan-gated deploy tools with `--mode deploy`, client setup with `bay mcp --print-config`), `bay skill install` (`SKILL.md` for Claude Code, Codex, Cursor, Gemini CLI, OpenCode, Pi, Windsurf, and `~/.agents`), JSON Schemas and `llms-full.txt` published on the docs site (`schemas/latest/`), and `--json` output across inspection and deploy commands (see [docs/reference-v3.md](docs/reference-v3.md)).

**Website & Docs:** [https://bay.sprqvntrs.com](https://bay.sprqvntrs.com) · **Local index:** [docs/README.md](docs/README.md) · **Glossary:** [docs/glossary.md](docs/glossary.md)

## Architecture

```mermaid
flowchart LR
  Op["bay CLI / bay mcp<br/>(Local Ed25519 Signer)"]
  Fleet["Fleet Repo<br/>bay.fleet.toml · bay.lock · Vault"]
  Box["Target Box<br/>bayd (:9443) → bay_reconcile → Docker"]
  Rig["Host Rig (Ansible)<br/>Traefik · Headscale · CrowdSec · nftables · restic"]

  Op <--> Fleet
  Op -- "Signed HostManifest + X25519 Secrets" --> Box
  Op -. "bay provision / bay deploy --rig" .-> Rig
```

See [docs/architecture.md](docs/architecture.md) and [docs/security.md](docs/security.md) for full details.

## Quick Start

```bash
# 1. Install Bay once per machine (requires git + uv)
git clone https://github.com/AltanS/bay ~/.local/share/bay/framework
~/.local/share/bay/framework/bootstrap.sh

# 2. Create (or clone) a fleet, then fill in real host IPs, domains, and users.yml
bay fleet init prod --scaffold --domain example.com --email ops@example.com
cd ~/.config/bay/fleets/prod

# 3. Verify machine + fleet, then provision and deploy host infrastructure
bay doctor
bay provision production
bay deploy --rig production

# 4. Register and ship an app from its repo
cd my-app
bay init --fleet prod
bay plan
bay up
```

## Key Commands

| Workflow | Commands |
|---|---|
| Daily app deploys | `bay show`, `bay plan`, `bay approve`, `bay up`, `bay rollback` |
| Bay v3 direct control plane | `bay v3 plan`, `bay v3 up`, `bay v3 status`, `bay v3 top`, `bay v3 forensics`, `bay v3 keys`, `bay v3 acl` |
| Local dev, previews & MCP | `bay dev`, `bay preview`, `bay mcp` |
| Host rig & OS maintenance | `bay provision`, `bay deploy --rig`, `bay host upgrade`, `bay doctor`, `bay validate` |
| Backups, VPN & alerts | `bay backup status/restore/restore-test`, `bay gateway enroll/acl`, `bay alerts list/test` |

Run `bay --help` or `bay <cmd> --help` for the live flag reference, or `bay --skill` for the full compiled agent orientation.

## Framework Development & Releases

### Test suites

Run `make install` once in a fresh clone to populate `vendor/` roles and enable git hooks (`core.hooksPath`).

| Command | What it runs |
|---|---|
| `make install` | Install Galaxy `vendor/` roles/collections and set `core.hooksPath` |
| `make lint` | `mypy` (`--strict` on `bay_reconcile`/`bay_spec`/`bayd`), `ruff`, and `ansible-lint` |
| `make test` | Python, framework, and bootstrap test suites |
| `make docs` | Regenerate alert registry table, reference docs, `SKILL.md`, and TOCs |
| `make docs-check` | Check that all generated docs and TOCs are up to date (CI runs the same checks through the Python tests) |

Releases are cut exclusively via `make release VERSION=X.Y.Z` (never tag manually: it bumps `version.yml` and `pyproject.toml`, stages `uv.lock`, and requires a `CHANGELOG.md` entry). See [CONTRIBUTING.md](CONTRIBUTING.md) for guidelines and [SECURITY.md](SECURITY.md) for reporting vulnerabilities.

## License

[MIT](LICENSE)
