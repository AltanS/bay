# Bay v3 Architecture

Bay splits infrastructure into two clean layers: **Ansible** provisions and hardens Linux hosts (OS packages, `nftables`, CrowdSec, Headscale, backups, Traefik, and the `bayd` unit), while **Bay v3 (`bay_spec` + `bayd`)** runs a fast, cryptographically verified app control plane directly on each box.

## System Topology

```mermaid
flowchart LR
  subgraph Workstation["Operator Workstation / Coding Agent"]
    CLI["bay CLI / bay mcp"]
    TOML["bay.toml + bay.fleet.toml"]
    SignKey["Local Ed25519 Key<br/>.bay-keys/signers/&lt;host&gt;.ed25519.key"]
  end

  subgraph Git["Git Repositories"]
    AppRepo["App Repo (bay.toml)"]
    FleetRepo["Fleet Repo<br/>bay.fleet.toml · bay.lock<br/>bay.v3.keys.json · Vault"]
  end

  subgraph Box["Target Linux Box (127.0.0.1:9443 or Tailnet)"]
    Bayd["bayd.service<br/>Ed25519 Verify · X25519 Unseal"]
    Rec["bay_reconcile<br/>Functional Plan · Canary Swap"]
    Docker["Docker Engine<br/>com.bay.config-hash"]
    Traefik["Traefik (host net)<br/>HTTP/S + Tailnet Ingress"]
    Receipts["/var/lib/bay/receipts/&lt;env&gt;.json<br/>/var/lib/bay/forensics/"]
  end

  TOML --> CLI
  SignKey --> CLI
  CLI <--> FleetRepo
  AppRepo --> CLI
  CLI -- "Signed HostManifest<br/>+ X25519 Sealed Secrets<br/>(Bearer auth)" --> Bayd
  CLI -. "Provision & Rig roles<br/>(Ansible over SSH)" .-> Box
  Bayd --> Rec
  Rec --> Docker
  Bayd --> Receipts
  Docker <--> Traefik
```

## Layer Split: Ansible vs `bayd`

| Responsibility | Owner | Why |
|---|---|---|
| OS hardening, SSH, `nftables`, CrowdSec, kernel blocklist, swap | **Ansible** (`bay provision`) | Idempotent system-level package & kernel config |
| Rig services (Traefik, Headscale, Zot, Watchtower, restic timers, `bayd.service`) | **Ansible** (`bay deploy --rig`) | Host infrastructure changes rarely and requires root orchestration |
| App container reconciliation (`plan`, `apply`, `rollback`) | **`bayd`** + `bay_reconcile` | ~1–3s deploys, Ed25519 signature gate, zero SSH/Ansible overhead |
| Live telemetry, Prometheus `/metrics`, crash forensics, streaming logs | **`bayd`** | Always-on host visibility without polling over SSH |
| GitHub push webhooks & pull signals | **`bayd`** (`/v1/webhook/*`) or `bay-webhook` | HMAC-verified, circuit-broken, deduplicated |

## Core Packages (`src/`)

- **`bay_spec`** (`mypy --strict`): Pure, zero-I/O specification layer. Defines immutable `HostManifest`, `ContainerSpec`, `PolicySpec`, `TraefikDynamicConfig`, declarative Headscale ACL compiler, canonical JSON Ed25519 signing (`signing.py`), and per-box X25519+HKDF-SHA256+AES-256-GCM secret sealing (`secrets.py`).
- **`bayd`** (`mypy --strict`): Lightweight Python HTTP host daemon (`systemd` unit `bayd.service`), installed into `/opt/<stack>/.bayd/` with config in `/etc/bay/bayd.toml` (`0600`).
- **`bay_reconcile`**: Shared functional-core / imperative-shell container reconciler used by both Ansible app deploys and `bayd`. Computes deterministic diffs (`NoOp`, `Create`, `Recreate`, `CanarySwap`, `Remove`) using `com.bay.config-hash` and container `image_id`.
- **`bay_cli`**: Unified CLI (`bay plan/up`, `bay v3`, `bay dev`, `bay preview`, `bay mcp`, `bay backup`, `bay gateway`, `bay alerts`, `bay doctor`).

## Request & Reconciliation Flow

```mermaid
sequenceDiagram
  participant Op as bay v3 up (Workstation)
  participant D as bayd (Box :9443)
  participant R as bay_reconcile
  participant E as Docker Engine

  Op->>Op: Compile HostManifest + seal per-box secrets (X25519)
  Op->>Op: Sign canonical JSON with local Ed25519 key
  Op->>D: POST /v1/apply (Bearer + signed HostManifest)
  D->>D: Verify Bearer token (constant-time)
  D->>D: Verify Ed25519 signature against [auth.authorized_signers]
  D->>D: Decrypt env envelope with box X25519 key (AAD = box_name)
  D->>R: Compute plan against live Docker labels & image IDs
  R->>E: Run release hook (if any) → CanarySwap or Recreate
  E-->>R: Container healthy (or automatic rollback on failure)
  D->>D: Atomically write /var/lib/bay/receipts/{env}.json (flock)
  D-->>Op: Apply receipt (verified_signer, actions, duration)
```

## `bayd` HTTP API Surface

`bayd` binds to `gateway_bind_ip` (the box's tailnet IP) when set, or `127.0.0.1` on `bayd_port: 9443` otherwise (never `0.0.0.0`). Every endpoint except `GET /v1/health` (unauthenticated liveness) and `POST /v1/webhook/github` (HMAC-SHA256 verified) requires auth (`Bearer` token or allowed `X-Tailnet-Device`); manifest endpoints (`POST /v1/plan`, `POST /v1/apply`) enforce fail-closed Ed25519 verification when `require_signed_manifests = true`.

| Method & Path | Purpose |
|---|---|
| `GET /v1/health` | Liveness check (`ok`, `status`, `version`, `box`) |
| `GET /v1/status` | Live containers, last deploy receipt (`receipt_version: 1`), `verified_signer` |
| `GET /metrics` | Prometheus text exposition (container states, reconcile durations, breaker state) |
| `GET /v1/traefik/config` | Optional dynamic Traefik v3 HTTP provider JSON |
| `GET /v1/forensics` & `/v1/forensics/<id>` | Crash forensic bundles captured on container failures |
| `GET /v1/logs/<container>` | Bounded tail of container logs (`max_log_lines`) |
| `POST /v1/plan` | Dry-run reconcile plan against live Docker state |
| `POST /v1/apply` | Verify signature, unseal secrets, reconcile containers, write receipt (supports `application/x-ndjson` streaming) |
| `POST /v1/rollback` | Revert box to its previous healthy manifest |
| `POST /v1/webhook/github` | HMAC-SHA256 verified push build & swap |
| `POST /v1/webhook/pull-image` | Cross-region pull signal from remote builder |

## Container Identity & Receipts

- **Config-hash gate (`com.bay.config-hash`):** SHA-256 over the normalized container spec plus a digest of its rendered `.env` file. If container name, hash, and resolved `image_id` match, the reconciler emits `NoOp` — zero restarts.
- **Zero-downtime swaps:** Services with `zero_downtime = true` start `<name>-new` alongside the live container, wait for its container health check, then stop the old container (failing closed if the canary never turns healthy). Services with `zero_downtime = false` rename the old container aside before starting the new one so a failed health check restores the previous container automatically.
- **Versioned receipts (`/var/lib/bay/receipts/<env>.json`):** Written atomically under `flock` with `<env>.prev.json` rotation in `receipt_version: 1` format, readable by `bay status --json`, `bay plan --remote`, and `bay v3 status`.

## Host Files Owned by `bayd`

| Path | Mode | Purpose |
|---|---|---|
| `/opt/<stack>/.bayd/` | `0750` | Version-stamped `bay_spec`, `bayd`, `bay_reconcile` runtime |
| `/etc/bay/bayd.toml` | `0600` | Daemon config, `[auth.authorized_signers]`, bearer token, box X25519 key |
| `/etc/bay/env/` | `0700` | Rendered per-service environment files (`0600`) |
| `/var/lib/bay/bayd/` | `0700` | Manifest history (`current` / `previous`) & circuit-breaker state |
| `/var/lib/bay/receipts/` | `0755` | Version-1 deploy receipts (`<env>.json`, `<env>.prev.json`) |
| `/var/lib/bay/forensics/` | `0750` | Automatic crash forensic snapshots |
