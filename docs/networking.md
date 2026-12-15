# Networking, Access Gateways & Tailnet Ingress

Bay enforces service access across three layers — kernel firewall (`nftables`), intrusion prevention (`CrowdSec`), and reverse proxy (`Traefik` running with `network_mode: host` to preserve real client IPs).

## Access Modes

| `bay.toml` `access.mode` | Compiled `services.yml` `access` | Behavior |
|---|---|---|
| `public` | `public` | Internet-reachable with automatic Let's Encrypt HTTPS. Optional `locked` paths require the VPN. |
| `tailnet` | `vpn` | Restricted to VPN clients via Traefik `IPAllowList` (403 for outsiders). Optional `open` paths stay public. |
| `internal` | *(accessory)* | No external route; reachable only on the shared Docker bridge network by dependent services. |

`tailnet_hosts` (in `[deploy.<env>]`) adds extra hostnames served exclusively on the box's tailnet IP, guarded at `nftables` prerouting by `nftables_tailnet_ip_guard: true` (drops packets destined for the tailnet IP arriving on non-tailnet interfaces).

## Access Gateways

Configure `access_gateway` in `group_vars/all/access_gateway.yml` (deep reference: [access-gateways.md](access-gateways.md)):

| Mode | When to use | Split-DNS | Management |
|---|---|---|---|
| `headscale` *(recommended)* | Self-hosted Tailscale coordination server with mobile clients, OIDC, embedded DERP, and automatic split-DNS. | Automatic (`extra-records.json`, hot-reloaded) | `bay gateway --help` |
| `wireguard` | Minimal static peer VPN or manual integration with an external Tailscale account (`vpn_allowed_ips: [100.64.0.0/10]`). | Manual | `group_vars/` |
| `none` | Public-only hosts without private routes. | None | — |

### Self-Hosted Headscale & Automatic Split-DNS

When `access_gateway: headscale`, Bay runs Headscale as a managed rig container and generates `extra-records.json` directly from the fleet's compiled `services.yml`. Enrolled VPN clients resolve `app.example.com` straight to the server's tailnet IP (`100.64.x.x`), passing Traefik's `IPAllowList` transparently while external requests receive HTTP 403.

### Multi-region Headscale

In a multi-region fleet, set `headscale_control_region` to the single region that runs the Headscale coordination server (e.g. `infra` or `eu`). Every other region runs only the `tailscaled` client and registers against the control region automatically during deploy (via SSH into the control box, or over the Headscale REST API when `headscale_register_via_api: true`).

## Tailnet HTTPS Ingress (DNS-01 Wildcard)

Tailnet-only apps and non-Bay devices (laptops, NAS boxes) can get trusted HTTPS certificates without exposing port 80 publicly by configuring a `[tailnet]` block in `bay.fleet.toml` with a Cloudflare DNS-01 token for `*.ts.example.com` (deep reference: [tailnet-ingress.md](tailnet-ingress.md)):

- Managed via `bay route add`, `bay route ls`, `bay route rm` (and legacy `bay route import`).
- `tailnet_identity_enabled` + `identity = true` on a `[tailnet.routes.<name>]` entry (compiled to `identity_inject: true` in `services.yml`) attaches the `tailnet-identity` ForwardAuth middleware to that route, injecting the verified calling device's `given_name` into `X-Tailnet-Device` (only on opted-in `tailnet_proxies` routes — there is no global Traefik header-stripping middleware on unrelated routes; see [`roles/traefik/templates/dynamic/tailnet-proxies.yml.j2`](../roles/traefik/templates/dynamic/tailnet-proxies.yml.j2)).
- `expose = "tailnet"` binds directly to the box's tailnet IP (never `0.0.0.0`).

## Headscale Naming & ACL Rules (Critical)

Headscale uses **three distinct name layers** — never confuse them:

1. **User** — enrollment owner (e.g. `alice`, or OIDC identity).
2. **`given_name`** — the node's MagicDNS display name (`headscale nodes list`). **Load-bearing** under `tailnet_identity`: this exact string is injected into `X-Tailnet-Device`.
3. **ACL Tags (`tag:*`)** — authorization classes (`tag:servers`, `tag:admin`, `tag:build`), not hostnames.

**Operational invariants:**

- **Enrolling a node does not grant access.** Under a default-deny `headscale_acl_policy`, an unlisted node cannot see or reach any peer.
- **Rules are directional and accept-only.** Failures are silent — an unauthorized peer simply disappears from `tailscale status`.
- **Verify before and after edits:** `bay gateway acl audit` (live nodes vs policy) or Bay v3's static declarative `bay v3 acl compile` / `bay v3 acl audit` (reads `bay.fleet.toml` and optional `bay.acl.toml`; see [`src/bay_spec/acl.py`](../src/bay_spec/acl.py)).
- **Naming & hybrid tag pattern:** See [tailnet-ingress.md#locking-the-upstream-headscale-acl-headscale_acl_policy](tailnet-ingress.md#locking-the-upstream-headscale-acl-headscale_acl_policy).
- **Rollback:** Always `git revert` an ACL file change and redeploy; never delete the ACL file (deleting it can widen access to allow-all).
- **sshd is an independent gate:** `AllowUsers` and `ListenAddress` apply even when the tailnet ACL allows port 22.

## ForwardAuth Pattern

Bay does not bundle an opinionated SSO server into the framework. In Bay v3, Traefik ForwardAuth (including `passkey_auth` and custom middlewares) is compiled directly by [`src/bay_spec/traefik.py`](../src/bay_spec/traefik.py) (`compile_traefik_dynamic_config`); for tailnet device identity on v2/v3 routes, use the `tailnet_identity` sidecar ([`roles/tailnet_identity/`](../roles/tailnet_identity/)).
