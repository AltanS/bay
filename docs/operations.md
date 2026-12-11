# Operations & Multi-Region

Day-2 fleet operations: multi-region topologies, OS upgrades, rollout ordering, read-only debug access, and deploy performance.

## Multi-Region Deployments

A single fleet can manage boxes across multiple regions (e.g. `eu`, `eu2`, `na`, `infra`) using standard Ansible inventory groups and layered `group_vars/`:

```text
hosts/production                # [production:children] -> eu, na, infra
group_vars/
├── all/                        # fleet-wide defaults & compiled services.yml
├── production/                 # environment-wide domains, bayd, vaulted secrets
├── eu/                         # EU overrides (domain_base, region-specific vars)
└── na/                         # NA overrides
```

**Targeting one region:** Always pass the box environment (`production`) and narrow with `--limit`:

```bash
bay deploy production -- --limit eu
```

Never pass the group name as the environment (`bay deploy eu`), because that writes `/var/lib/bay/receipts/eu.json` instead of `production.json`, breaking `bay status` and `bay plan`.

A one-project `bay up` deploys only the boxes it needs; `bay up production` from the fleet deploys every box in the environment.

### Headscale Access Gateway in Multi-Region

Set `headscale_control_region` to the single region hosting the Headscale server (typically `infra` or your primary region). Other regions set `headscale_server: false` automatically and join the tailnet during deploy via SSH to the control box (or REST API when `headscale_register_via_api: true`). See [networking.md](networking.md) for split-DNS and ACL rules.

## Rollout Order

When rolling out framework updates, rig changes, or `bayd` upgrades across a multi-box fleet:

1. **Staging / sandbox box** first (prove config and zero unexpected restarts).
2. **Secondary application boxes** (e.g. `eu2`, `na`).
3. **Primary stateful application boxes** (e.g. `eu`).
4. **Infrastructure / control-plane box (`infra`)** last (Headscale, Zot, ingress).

Run `bay deploy production -- --check --diff` before any rig change, and verify with `bay status --json --env production` (or `bay v3 status production`) after each box.

## Host OS Upgrades (`bay host upgrade`)

Never run `apt upgrade` by hand on a Bay box. Use:

```bash
bay host upgrade production --box eu              # safe dist-upgrade + firewall check
bay host upgrade production --box eu --reboot     # reboot when kernel/libs require it
bay host upgrade production --box eu -- --check   # dry run
```

What `bay host upgrade` guarantees:

- Refuses immediately if a deploy is already active (exit `43`) and holds the box `.deploy.lock` while running so concurrent Ansible deploys (`deploy.yml` / `provision.yml` via [`roles/host_upgrade/tasks/guard.yml`](../roles/host_upgrade/tasks/guard.yml)) stop cleanly. *(Note: `bay v3 up` / `bayd /v1/apply` do not currently check `.deploy.lock`, so avoid running `bay v3 up` during an active OS upgrade.)*
- Runs `apt-get dist-upgrade` non-interactively in a detached systemd unit (survives SSH drops).
- Repairs and verifies `nftables` + CrowdSec bouncer rules immediately if `nftables` was upgraded (an `nftables` package reload can otherwise wipe active sets).
- Verifies Docker containers and core systemd units return healthy after reboot.

## Diagnostic Debug Account (`debugbot`)

Enable `debug_agent_enabled: true` to provision an unprivileged SSH account (`debugbot`, standard `/bin/bash` shell — not a sandbox) with passwordless `sudo` scoped strictly to argument-validating read-only wrappers (`bay-readlog`, `bay-journal`, `bay-systemctl-ro`, `bay-docker-ro`, read-only `cscli` subcommands, and `nft list ruleset`). Keep `debug_agent_docker_access: false` (the default): adding `debugbot` to the `docker` group makes it root-equivalent.

## Deploy Performance

- **`bayd` (Bay v3):** App deploys bypass Ansible/SSH task overhead entirely, completing in ~1–3 seconds per box.
- **Ansible (provisioning & rig):** Bay enables SSH ControlMaster multiplexing, pipelining, and Mitogen automatically when installed (set `BAY_NO_MITOGEN=1` to disable). Measure slow tasks with `bay deploy --profile production`.

## Health & Diagnostics

- `bay doctor` — local workstation & environment probes (fleet path, `vendor/`, SSH, vault password, DNS, box receipts).
- `bay validate` — static config, schema, inventory, and vault key checks.
- `bay v3 top <env>` / `bay v3 forensics <env>` — live Prometheus metrics and crash forensic bundles captured by `bayd`.
