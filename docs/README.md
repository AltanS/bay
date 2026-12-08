# Bay Documentation

Bay is an infrastructure framework and **v3 signed host control plane** (`bayd`) for running hardened Docker fleets across one or many Linux servers.

> New here? Start with **[install.md](install.md)** and **[onboarding.md](onboarding.md)**, or jump straight to **[architecture.md](architecture.md)** to see how Bay v3 works. Release notes live in [CHANGELOG.md on GitHub](https://github.com/AltanS/bay/blob/main/CHANGELOG.md).

## Start Here

| Doc | What it covers |
|---|---|
| [architecture.md](architecture.md) | Bay v3 system architecture, Mermaid diagrams, Ansible vs `bayd` split, HTTP API, receipts, and container identity. |
| [security.md](security.md) | Multi-signer Ed25519 manifests, per-box X25519 sealed secrets, host hardening, CrowdSec, and lockout recovery. |
| [features.md](features.md) | Concise overview of Bay's capabilities across v3, security, networking, and DX. |
| [install.md](install.md) | Install `bay` once per machine, manage fleets, `bay skill`, `bay dev`/`preview`, and `bay mcp`. |
| [onboarding.md](onboarding.md) | Stand up a fleet, provision your first server, and ship your first app. |

## Configuration & Deploys

| Doc | What it covers |
|---|---|
| [bay-toml.md](bay-toml.md) | `bay.toml` schema v3 rules, behavior rulings, canonical example, and `bay toml validate`. |
| [deploy-workflow.md](deploy-workflow.md) | Daily `bay plan` / `approve` / `up` / `rollback` loop, `bay v3` direct control plane, and multi-machine fleet sync. |
| [builds.md](builds.md) | Build strategies (registry, remote, local), GitHub push webhook pipeline, track/hold/freeze, and circuit-breaker observability. |

## Networking & Operations

| Doc | What it covers |
|---|---|
| [networking.md](networking.md) | Access modes, self-hosted Headscale & split-DNS, Tailnet HTTPS ingress, ACL/naming rules, and ForwardAuth. |
| [backups.md](backups.md) | Restic S3 backups, auto-detected DB/volume/Headscale targets, scratch & live restores, `restore-test`, and Postgres WAL PITR. |
| [alerting.md](alerting.md) | `alert_recipients` (Telegram & declarative webhooks), severity ladder, default-off `info`, muting, and the generated alert registry. |
| [operations.md](operations.md) | Multi-region deploys, rollout order, `bay host upgrade`, `debugbot`, performance/Mitogen, and `bay doctor`. |

## Decisions & ADRs

| Doc | What it covers |
|---|---|
| [design-decisions.md](design-decisions.md) | Settled architectural choices and non-goals (Ansible + `bayd` split, multi-signer keys, Headscale, custom domain). |
| [adr/001-docker-run-over-compose.md](adr/001-docker-run-over-compose.md) | ADR — why container lifecycle uses `docker run` over Docker Compose. |
| [adr/002-log-archival.md](adr/002-log-archival.md) | ADR — host-side per-service log archival via cursor-based `docker logs --since`. |
