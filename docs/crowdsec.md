# CrowdSec IDS/IPS

CrowdSec is Bay's intrusion detection and prevention system. It reads Traefik access logs and SSH auth logs, detects attacks using scenario-based rules, and enforces bans via the nftables firewall bouncer. Full role variable defaults live in [`../roles/crowdsec/defaults/main.yml`](../roles/crowdsec/defaults/main.yml) (see [reference-roles.md](reference-roles.md)).

## Architecture

```
Traefik access.log ──┐
                      ├──► CrowdSec Agent ──► LAPI ──► Firewall Bouncer ──► nftables
/var/log/auth.log ───┘         │                              │
                               │                         ip crowdsec table
                          Hub scenarios                   priority -10
                          Custom scenarios                input + forward
                          CAPI (community)
```

**Chain priority order:**
- `-350`: `inet bay_prerouting` (nftables role, prerouting hook), runs before all input and forward chains
- `-10`: CrowdSec bouncer (`ip crowdsec` / `ip6 crowdsec6`), drops banned IPs
- `-5`: `inet bay_egress` (only for `egress` services)
- `-1`: `inet trellis_blocklist` (only with `crowdsec_nftables_blocklist: true`), drops every `ip_blocklist` entry, IPv4 and IPv6
- `0`: Base filter (`inet filter`) — port allowlist + default drop

The bouncer chains run **before** the base filter. A banned IP is dropped before SSH/HTTP allow rules are evaluated.

## Trusted Admin IPs (`crowdsec_trusted_ips`)

The bouncer receives ~22,000 community blocklist (CAPI) decisions. If your admin IP is in a CAPI range, you will be locked out of SSH.

**Always configure `crowdsec_trusted_ips` before provisioning CrowdSec:**

```yaml
# group_vars/all/security.yml
crowdsec_trusted_ips:
  - 203.0.113.20/32    # Company VPN exit IP
  - 2001:db8:20::/48   # IPv6 works too
```

The role keeps the CrowdSec allowlist `bay-trusted` equal to this list: it adds what is missing, removes what you deleted, and reads the list back to check it. Do not add entries to `bay-trusted` by hand, the next provision removes them. For an address on the list, CrowdSec (checked with 1.7.6 and 1.8.2):

- removes the bans that already exist, local and community,
- makes no new local ban and no alert,
- leaves the address out each time it downloads the community blocklist.

**Limit:** when the community blocklist bans a whole *range* and you trust only one address inside it, the range stays banned. Trust the range, and always keep a second way in (tailnet or provider console).

The role refuses an address that is also in `ip_blocklist`, and it stops on a CrowdSec without the `cscli allowlists` command (1.6.2 has none).

> [!IMPORTANT]
> Older Bay releases wrote `exclude_ips` into the bouncer config. No bouncer version reads that key, so `crowdsec_trusted_ips` protected nothing. Run `bay provision <env> --tags crowdsec` once on every box.

**Important:** The nftables bypass chain approach does **not** work: in nftables, `accept` in one base chain does not prevent `drop` in the next chain on the same hook. Only the CrowdSec allowlist is effective.

## Recovery from lockout

If you're locked out by CrowdSec:

1. **Reboot the server** (hosting provider console)
2. **Immediately SSH in** and run:
   ```bash
   sudo systemctl stop crowdsec-firewall-bouncer && sudo systemctl disable crowdsec-firewall-bouncer
   ```
3. **Re-provision** with `crowdsec_trusted_ips` set:
   ```bash
   bay provision production --tags nftables,crowdsec
   ```
4. **Re-enable the bouncer** (you disabled it in step 2, and provisioning does not undo that):
   ```bash
   sudo systemctl enable --now crowdsec-firewall-bouncer
   ```
5. **Verify** — decisions still being made, and your IP allowlisted:
   ```bash
   sudo cscli decisions list
   sudo cscli allowlists check <your-ip>          # must name bay-trusted
   sudo systemctl status crowdsec-firewall-bouncer
   ```
   Confirm your own IP does not show up in `cscli decisions list`, and that the bouncer service is `active (running)`, not just enabled.

## Requests refused by the VPN allowlist

A client outside the VPN that asks for a VPN path gets a `403` from Bay's `vpn-only` middleware. Traefik answers it, and no backend sees the request. The Hub HTTP scenarios cannot tell that `403` from an app's own `403`. For example, `crowdsecurity/http-admin-interface-probing` bans after three different admin paths answer `403` or `404`. An operator who tried `/admin`, `/Admin`, and `/ADMIN/x` from outside the VPN got a 24h ban; because the bouncer drops at priority `-10` before the SSH rule, SSH went too. `crowdsec_trusted_ips` prevents this only for an operator whose IP is fixed and on that list.

So the role installs a whitelist parser, `/etc/crowdsec/parsers/s02-enrich/bay-vpn-allowlist-refusals.yaml` ([`../roles/crowdsec/templates/parsers/vpn-refusals-whitelist.yaml.j2`](../roles/crowdsec/templates/parsers/vpn-refusals-whitelist.yaml.j2)). It drops an event before any scenario sees it when **all** of these are true:

- the status is `403`,
- no backend was reached (Traefik logs `-` as the server URL when a middleware answered),
- the router carries the VPN chain: `<svc>-vpn@docker` (a VPN service, or the `vpn_routes` router of a public service) or `<proxy>-tailnet@file` (`tailnet_proxies`).

Everything else is still detected: a `403` that the app itself sends, any other status, and every public router. A `<svc>-health@docker` router is not covered (it matches one exact path, so it cannot fill a scenario counting distinct paths). If you set `traefik_error_pages_enabled` and a service uses a custom chain, the `errors` middleware wraps `vpn-only`; that `403` may log the error-pages URL as its server URL and still count.

To make these `403`s count again, set `crowdsec_ignore_vpn_refusals: false` and run `bay provision <env> --tags crowdsec`.

**Operator rule:** test VPN paths only from a trusted host or from the tailnet. After a ban, the server drops your IP on every port, so unban through a jump host that is not banned (`-J` keeps auth and host-key checks on your own machine):

```bash
ssh -J <user>@<jump-host> <admin-user>@<server> 'sudo cscli decisions list --ip <your-ip>'
ssh -J <user>@<jump-host> <admin-user>@<server> 'sudo cscli decisions delete --ip <your-ip>'
```

## Collections & custom scenarios

Default collections (`crowdsec_collections`) and all 11 custom scenarios with tunable thresholds live directly in [`../roles/crowdsec/defaults/main.yml`](../roles/crowdsec/defaults/main.yml) (8 enabled by default; 3 opt-in).

> [!NOTE]
> Crawl detection (`crowdsec_scenario_aggressive_crawl`, `crowdsec_scenario_sustained_crawl`) is disabled by default because modern JS apps load 40+ asset chunks per page view and trigger false-positive bans on legitimate users. When enabling it, tune `crowdsec_scenario_aggressive_crawl_capacity` and `crowdsec_crawl_exclude_paths`. `crowdsec_scenario_cache_buster_probe` is also off by default. It matches any URL with one short parameter and a number of four or more digits, and an ordinary app URL such as `/orders?id=12345` has that form. Turn it on for a WordPress box.

## Log acquisition & custom parsers

- **File acquisition (`crowdsec_acquisition`):** The role default still reads nginx paths (`/srv/www/*/logs/*.log`, `/var/log/nginx/*.log`) plus `/var/log/auth.log`, so it does **not** read Traefik. Set it as [`../example/group_vars/all/security.yml`](../example/group_vars/all/security.yml) does, to read Traefik's single `access.log` (which covers all HTTP services) plus `auth.log`. `bay fleet init --scaffold` does not set it for you.
- **Docker datasource:** Use `source: docker` (with `container_name` or `container_name_regexp`) to tail a container's stdout/stderr across container recreates; the native agent reads the Docker socket as root (or set `docker_host` for a read-only socket proxy).
- **Custom parsers (`crowdsec_custom_parsers`):** Renders `/etc/crowdsec/parsers/<stage>/custom-<name>.yaml` (`s00-raw`, `s01-parse`, `s02-enrich`) and validates YAML before reload (one bad parser breaks loading for **all** parsers). Pair with a `type: trigger` entry in `crowdsec_custom_scenarios` to ban on an app's authoritative verdict marker (e.g., `bay#23` spoof detection) instead of brittle UA heuristics. Validate before deploy with `cscli explain --log '<sample line>' --type <label>`. Removing or renaming a scenario deletes its rendered file and flushes its decisions on the next `bay provision <env> --tags crowdsec`.

See [`../roles/crowdsec/defaults/main.yml`](../roles/crowdsec/defaults/main.yml) for the acquisition, parser, and scenario schemas.

## Hub data refresh (GeoLite2)

`crowdsecurity/geoip-enrich` populates `evt.Enriched.ASNumber` from `/var/lib/crowdsec/data/GeoLite2-ASN.mmdb` and `GeoLite2-City.mmdb`. The vendor's daily `crowdsec-hubupdate.timer` runs `cscli hub upgrade` without `--force`, and `cscli` 1.7 has no command that re-fetches present-but-stale data files — so mmdbs pin to provision-day snapshots and rot unless refreshed directly.

The role installs `/usr/local/bin/crowdsec-data-refresh.sh` with `crowdsec-data-refresh.service` and `crowdsec-data-refresh.timer` (weekly, `Sat *-*-* 05:00:00` + up to 1h jitter). It runs surgical conditional GETs (`curl -z`) only for parsers in `crowdsec_data_refresh_parsers` (default `[crowdsecurity/geoip-enrich]`, never disturbing tainted hub items), atomically replaces changed files, and reloads CrowdSec only when content changes and `crowdsec -t -error` passes. Note that upstream mirrors can lag too, in which case weekly runs are cheap conditional GETs transferring nothing. `crowdsec_data_refresh_enabled: false` stops and disables the timer on the next `bay provision <env> --tags crowdsec`.

```bash
sudo systemctl start crowdsec-data-refresh.service   # run manually
journalctl -u crowdsec-data-refresh                  # inspect refresh/reload logs
systemctl list-timers crowdsec-data-refresh.timer    # next scheduled run
```

## IP management

- **Parser whitelist (`ip_whitelist`):** Prevents CrowdSec from creating **local** decisions for listed ranges. The role default is `127.0.0.0/8` only; the example fleet sets `vpn_allowed_ips` + `127.0.0.0/8`. Does **not** stop CAPI decisions; use `crowdsec_trusted_ips` for that.
- **Manual bans (`ip_blocklist`):** Permanently bans listed IPs/CIDRs, IPv4 and IPv6 (`crowdsec_ip_blocklist_duration`, default `87600h`). The role stops before any change when an entry is not an IP or a CIDR, and `nft -c` checks the rendered file before it is written. `crowdsec_nftables_blocklist: true` deploys an nftables interval set for CIDR ranges (working around a CrowdSec firewall bouncer bug where sets lack the `interval` flag).

See [`../roles/crowdsec/defaults/main.yml`](../roles/crowdsec/defaults/main.yml) for variable defaults (and [`../roles/crowdsec_allowlist/tasks/main.yml`](../roles/crowdsec_allowlist/tasks/main.yml) for automatic inventory peer allowlisting). Server-side `cscli` commands:

```bash
sudo cscli decisions list                    # All active bans
sudo cscli decisions list -i 203.0.113.42    # Check specific IP
sudo cscli decisions delete --ip 203.0.113.42 # Unban an IP
sudo cscli decisions delete --all            # Remove all local bans
sudo cscli alerts list --limit 20            # Recent alerts
sudo cscli metrics                           # Processing stats
```

## Bouncer lifecycle & resource usage

The bouncer is bound to the CrowdSec agent via systemd `PartOf=` and `After=crowdsec.service`, so agent restarts/reloads automatically restart the bouncer (preventing empty nftables sets after OOM). On fresh install, the bouncer is stopped immediately after `apt` to prevent a double-start race.

Typical production footprint: CrowdSec agent ~0.3% CPU / ~280 MB RAM; firewall bouncer ~0.0% CPU / ~18 MB RAM; data directory ~130 MB.
