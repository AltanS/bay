# Bay Features

Bay is a framework and control plane for running hardened Docker infrastructure across one or many Linux servers — combining Ansible host provisioning with **Bay v3's signed, direct-to-box `bayd` daemon**.

## Architecture at a Glance

- **Single source of truth:** Each app declares its runtime in `bay.toml`; the fleet repo holds boxes, shared resources, domains, and locks (`bay.fleet.toml`, `projects/<name>/bay.lock`).
- **Dual-layer engine:** Ansible handles host provisioning, firewall (`nftables`), CrowdSec, Headscale, backups, and rig roles (`bay provision` / `bay deploy --rig`). **`bayd`** handles fast, cryptographically verified app reconciliation, status, crash forensics, webhooks, and live metrics directly on each box.
- **Deterministic idempotency:** `bay_reconcile` computes `com.bay.config-hash` + container `image_id` so unchanged services stay untouched (`NoOp`, zero restarts) and failed deploys roll back automatically.

## Security & Access Control

- **Multi-signer Ed25519 manifests:** Each operator workstation signs `HostManifest` payloads with its own local Ed25519 key; `bayd` verifies fail-closed against `[auth.authorized_signers]` and records `verified_signer` in the audit receipt.
- **Per-box sealed secrets:** Secrets are encrypted per target box with X25519 + HKDF-SHA256 + AES-256-GCM bound to `box_name` in AAD — compromising one box cannot decrypt another box's secrets.
- **VPN-aware routing:** `access.mode` (`public`, `tailnet` → compiled `vpn`, or `internal`) enforced across `nftables`, CrowdSec, and Traefik `IPAllowList`, with path-level `open` / `locked` overrides and `tailnet_hosts`.
- **Self-hosted Headscale + automatic split-DNS:** Generates `extra-records.json` automatically from fleet config, with multi-region coordination (`headscale_control_region`), OIDC enrollment, and declarative ACL auditing.
- **Host hardening:** Traefik with `network_mode: host` (real client IPs), CrowdSec IDS/IPS with nftables bouncer, `nftables_prerouting_rules` + `nftables_tailnet_ip_guard`, SSH hardening, MPTCP disabled (`common_mptcp_enabled: false`), kernel module blocklist (`sctp`), swap provisioning, and container memory caps (`mem_limit` == `memswap_limit`).

## Developer & Operator Experience

- **`bay plan` / `bay approve` / `bay up`** — diff WANTED vs PINNED vs RUNNING with risk verdicts and approvals; a one-project `bay up` deploys only the boxes it needs (`bay up <env>` deploys the whole environment).
- **`bay v3`** — direct-to-box `plan`, `up`, `status`, `top`, `rollback`, `forensics`, `keys`, and `acl` commands talking straight to `bayd`.
- **`bay dev` & `bay preview`** — local Docker Compose generation from `bay.toml` and isolated per-PR preview environments.
- **`bay mcp`** — stdio JSON-RPC 2.0 MCP server exposing fleet inspection, planning, and guarded operations to coding agents.
- **`bay validate`** — static pre-deploy checks: YAML syntax, `services.yml` schema, inventory, vault key presence, and webhook health (`--check-webhook-health`).
- **`bay doctor`** — environment probes: fleet selection, installed CLI and `vendor/` roles, SSH connectivity, vault password, DNS resolution, box receipts, and app repos.
- **`bay backup`** — per-target encrypted restic backups to S3, automated scratch `restore-test` with exact row-count verification, freshness alerting, and optional Postgres WAL PITR.
- **`bay alerts`** — pluggable fail-open alerting (`alert_recipients`: Telegram and declarative webhooks for Campfire/Slack/raw) backed by `alerts/registry.yml`.
- **`bay host upgrade`** — lock-aware OS package upgrades with post-upgrade `nftables` + CrowdSec repair.
- **`bay skill`** — installs and updates `SKILL.md` across Claude Code, Codex, OpenCode, and Pi.

See [architecture.md](architecture.md) for system diagrams and [security.md](security.md) for the trust model.
