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

**Post-rollout checks:**

- **Data-port bind verification (from the host itself):** Confirm database/cache ports never bind `0.0.0.0` (expect `<tailnet_ip>:5432` or `127.0.0.1:5432`) and test from the box with `curl --connect-timeout 3 -sS -o /dev/null -w 'exit=%{exitcode}\n' http://<host_public_ip>:5432` (expect exit `7` connection refused; an external exit `28` timeout proves only that an upstream firewall dropped SYN, not that Docker itself refused).
- **Pre-existing unhealthy containers:** If a container is `Up N days (unhealthy)` after a rollout (e.g. nginx PID 1 stayed alive while a Node worker died), `docker restart` it first before opening an investigation.

## Host OS Upgrades (`bay host upgrade`)

Never run `apt upgrade` by hand on a Bay box. Use:

```bash
bay host upgrade production --box alpha              # safe dist-upgrade + firewall check
bay host upgrade production --box alpha --reboot     # reboot when kernel/libs require it
bay host upgrade production --box alpha -- --check   # dry run
```

What `bay host upgrade` guarantees:

- Refuses immediately if a deploy is already active (exit `43`) and holds the box `.deploy.lock` while running so concurrent Ansible deploys (`deploy.yml` / `provision.yml` via [`roles/host_upgrade/tasks/guard.yml`](../roles/host_upgrade/tasks/guard.yml)) stop cleanly. *(Note: `bay v3 up` / `bayd /v1/apply` do not currently check `.deploy.lock`, so avoid running `bay v3 up` during an active OS upgrade.)*
- Runs `apt-get dist-upgrade` non-interactively in a detached systemd unit (survives SSH drops).
- Repairs and verifies `nftables` + CrowdSec bouncer rules immediately if `nftables` was upgraded (an `nftables` package reload can otherwise wipe active sets).
- Verifies Docker containers and core systemd units return healthy after reboot.

## Diagnostic Debug Account (`debugbot`)

Enable `debug_agent_enabled: true` in `group_vars/all/security.yml` (`debug_agent_github_users` or `debug_agent_keys`) and run `bay provision <env> --tags users,agent-debug`. This provisions an unprivileged SSH account (`debugbot`, standard `/bin/bash` shell — **not** a sandbox) with passwordless `sudo` scoped strictly to argument-validating read-only wrappers in `/usr/local/bin/` (`bay-readlog`, `bay-journal`, `bay-systemctl-ro`, `bay-docker-ro`, read-only `cscli` subcommands, and `nft list ruleset`). Full role vars & wrapper allowlists: [`roles/debug_agent/defaults/main.yml`](../roles/debug_agent/defaults/main.yml) and [`roles/debug_agent/templates/`](../roles/debug_agent/templates/).

**Security boundaries & gotchas:**

- **Keep `debug_agent_docker_access: false` (the default):** Adding `debugbot` to the `docker` group makes it root-equivalent (bind-mounting `/` reads everything, including secrets). Setting `false` also actively removes any existing `docker` group membership via `gpasswd -d`.
- **Wrappers only in sudoers:** Never add bare binaries like `/usr/bin/cat` to `debug_agent_sudoers_commands` (sudoers matches commands, not arguments). Both `bay-journal` and `bay-systemctl-ro` force `--no-pager` because `less` accepts `!sh`.
- **`bay-readlog` reads one path per call:** The path is the last argument and must resolve inside `debug_agent_readable_paths`. Before it, the wrapper accepts only the flags of that operation, digits as a flag's count (`tail -n 200`), and one `grep` pattern. It refuses any other argument, because the tool would open it as a second file, as root. For a pattern that starts with `-`, use `grep -e -pattern <file>` or `grep -- -pattern <file>`.
- **Inspect vs logs:** `bay-docker-ro inspect` enforces a format allowlist that excludes `.Config.Env`/`.Config.Cmd`, but any secret an app logs to stdout/stderr is still visible via `sudo bay-docker-ro logs`. Always call wrappers via `sudo` (e.g. `sudo bay-docker-ro ps`, `sudo bay-docker-ro logs --tail 50 <name>`, `sudo bay-journal -u docker -n 100`).
- **Optional Claude Code `PreToolUse` hook:** Copy [`files/hooks/validate-ssh.sh`](../files/hooks/validate-ssh.sh) into `.claude/hooks/` and register it on the `Bash` tool in `.claude/settings.json` to keep local agents from reaching for `root@` or chaining shell commands around `ssh`. Treat the hook as a convenience guard, not a security boundary — sshd `AllowGroups`, account privileges, and sudoers are the real boundary.

## Deploy Performance

- **`bayd` (Bay v3):** App deploys bypass Ansible/SSH task overhead entirely, completing in ~1–3 seconds per box.
- **Ansible (provisioning & rig):** Bay enables SSH ControlMaster multiplexing, SSH pipelining (`Defaults !requiretty` required in sudoers — fix `sudo: sorry, you must have a tty` with `visudo`), parallel image pulls, narrow `gather_subset: ["!all"]`, and Mitogen automatically (prints `strategy: mitogen_linear`). Set `BAY_NO_MITOGEN=1` for one run when debugging suspected Mitogen `become`/hang issues. Measure slow tasks with `bay deploy --profile production`.
- **Validate probe cache:** Successful `git ls-remote` / `skopeo inspect` probes cache in `<fleet>/.bay-cache/.validate-probe-cache` (`0600`, 1h TTL, credentials stripped, failures never cached). Force a fresh probe with `bay validate --no-probe-cache`.

## Health & Diagnostics

- `bay host upgrade`: see [host-upgrade.md](host-upgrade.md) for apt-repair, firewall recovery, and `.deploy.lock` details.
- `bay doctor` — local workstation & environment probes (fleet path, `vendor/`, SSH, vault password, DNS, box receipts).
- `bay validate` — static config, schema, inventory, and vault key checks.
- `bay v3 top <env>` / `bay v3 forensics <env>` — live Prometheus metrics and crash forensic bundles captured by `bayd`.
