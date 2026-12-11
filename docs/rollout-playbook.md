# Rollout Playbook (multi-host deploys)

Lessons from the 2026-04-22 `expose:` migration. Treat a deploy session as
an end-to-end operation, not a sequence of per-host successes.

0. **Which tool.** Run every verb as `bay --fleet <path> <verb>`, or from
   inside the fleet directory. There is no consumer clone and no pin to bump:
   the CLI is installed once per machine, and `bay self update` moves it to a
   release. For one app, use `bay plan` then `bay up`.
   `bay up` for one project deploys only the boxes it needs, and a fleet-level change reaches
   the other boxes only with `bay up <env>`. So after a change of fleet files, plan the whole env
   first (`bay plan <env>` in the fleet directory). Use `bay deploy` and `bay provision` for rig work. Pull
   the fleet before you deploy: a stale clone reverts config.

1. **Before touching anything**, run `bay --fleet <path> validate` on each fleet
   and fix anything that fails. Vault gaps, stale refs, and same-stack
   link errors are easier to debug when they surface before the
   ansible-playbook output.

2. **Deploy order for multi-region stacks**: always deploy the region
   that owns the shared resource first (e.g. demo EU for postgres).
   Verify the resource is healthy on that region before touching peers.

3. **Port-binding drift is reconciled automatically.**
   [`bay_reconcile.planner`](../src/bay_reconcile/planner.py) compares
   `desired_port_tuples(spec.ports)` against live Docker `port_bindings` and
   triggers a rollback-safe `Recreate` on drift (the old Ansible
   `deploy_accessory.yml` loop was retired in v0.97.0).

4. **Post-deploy audit must hit user-facing URLs**, not just `docker ps`
   and `ss -tlnp`. `bay healthcheck <env>` ([`src/bay_cli/commands/healthcheck.py`](../src/bay_cli/commands/healthcheck.py))
   runs automatically after every `bay deploy` and `bay up` (unless
   `--skip-healthcheck` is passed). A 4xx/5xx means the service is broken
   *right now*, regardless of whether the breakage predates your work.

5. **Pre-existing unhealthy containers are still your problem during a
   rollout.** If a container is `Up N days (unhealthy)` when you finish
   deploying, `docker restart` it and verify it comes back. A silent
   Node death inside a container (nginx PID 1 stays alive, Node worker
   exits) does not trigger Docker's restart policy — the only way to
   recover is an explicit restart. If the restart doesn't fix it,
   *then* it's an investigation item, not before.

6. **Security-relevant verifications for data ports**
   (postgres/redis/mongo/etc.): after deploy, confirm the bind IP from
   the host itself:
   ```bash
   ssh debugbot@<host> "docker ps --filter name=postgres --format '{{.Ports}}'"  # expect <tailnet_ip>:5432 or 127.0.0.1:5432, never 0.0.0.0:5432
   ssh debugbot@<host> "curl --connect-timeout 3 -sS -o /dev/null -w 'exit=%{exitcode}\n' http://<host_public_ip>:5432"  # expect exit 7 (refused)
   ```
   External timeouts (exit 28) from a workstation prove only that
   upstream firewalls drop the SYN, not that Docker itself refuses —
   the on-host check is the one that matters.

7. **Separate your blast radius from others' pre-existing state in
   commit messages and reports.** Call out what you changed vs. what
   was already broken, with evidence (`docker inspect --format
   '{{.State.StartedAt}} Restarts={{.RestartCount}}'`). Don't hide
   pre-existing outages in a "mostly green" summary.

8. **OS package upgrades go through `bay host upgrade`, one box at a time.**
   Run `bay host upgrade <env> --box alpha`, read the checks, then do `beta`.
   It holds the deploy lock, so it never collides with a `bay up`, and it
   repairs the firewall when the nftables upgrade flushed it. See
   [host-upgrade.md](host-upgrade.md).
