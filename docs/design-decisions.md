# Design Decisions

Explicit architectural choices and non-goals, recorded so we do not re-litigate settled trade-offs.

## DD-1: Keep Ansible for Host Provisioning, Add `bayd` for the App Control Plane

**Decision:** Bay v3 does **not** replace Ansible for OS hardening, `nftables`, CrowdSec, Headscale, or systemd rig setup. Instead, Ansible provisions hosts and installs `bayd`, while `bayd` owns fast, signed app reconciliation, status, crash forensics, and webhooks.

**Why:** Ansible excels at idempotent Linux host configuration and package/firewall management; it is slow and coarse for 2-second app deploys, streaming telemetry, and per-box cryptographic verification. Splitting host rig (Ansible) from app lifecycle (`bayd`) gives both layers their best fit.

## DD-2: Per-Workstation Multi-Signer Ed25519 Keys Over Shared Fleet Signing Key

**Decision:** Every operator workstation generates its own local Ed25519 keypair (`.bay-keys/signers/<host>.ed25519.key`, never copied between machines). Only public keys are committed in `bay.v3.keys.json` and deployed into `[auth.authorized_signers]` on each box.

**Why:** Losing or retiring a laptop revokes one public key (`bay v3 keys revoke-signer <name>`) without rotating every other workstation or re-signing secrets. Receipts record `verified_signer` for clean auditability.

## DD-3: Self-Hosted Headscale Over External Tailscale.com Control Server

**Decision:** Self-hosted Headscale is the primary `access_gateway`; first-class Tailscale.com integration is not prioritized (users with an existing Tailscale account can use `access_gateway: wireguard` with `vpn_allowed_ips: [100.64.0.0/10]`).

**Why:** Headscale's `extra_records` hot-reloaded split-DNS lets VPN clients reach `app.example.com` directly through the tunnel with zero `/etc/hosts` hacks — a capability Tailscale.com still does not expose ([tailscale/tailscale#1543](https://github.com/tailscale/tailscale/issues/1543)). Running one auto-managed container is negligible overhead for a self-hosted stack.

## DD-4: Custom Domain Required

**Decision:** Domain-free operation with self-signed certificates is not supported.

**Why:** Automatic Let's Encrypt HTTPS (HTTP-01 / DNS-01), Traefik `Host()` routing, Headscale enrollment (`hs.example.com`), and GitHub webhooks all depend on a real `domain_base`. A domain costs a few dollars per year and eliminates self-signed certificate friction everywhere.

## ADRs

- [ADR-001: `docker run` over Docker Compose](adr/001-docker-run-over-compose.md)
- [ADR-002: Host-side cursor-based log archival](adr/002-log-archival.md)
