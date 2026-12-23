# Server-Side Reconciler (`bay_reconcile`)

Shared functional-core / imperative-shell container reconciler used by both Ansible (`roles/container_lifecycle`) and `bayd` (`src/bayd/reconciler.py`). Source: [`src/bay_reconcile/`](../src/bay_reconcile/) (`mypy --strict`, stdlib + Docker SDK only).

```text
desired (ContainerSpec)  ┐
                         ├─ plan() ─→ Plan(tuple[Action]) ─→ execute() ─→ JSON report
observed (ContainerState)┘  (pure)                           (DockerClient)
```

## Planning & Hash Invariants

- **NoOp gate (`config_hash` + `image_id` + networks):** `plan()` ([`src/bay_reconcile/planner.py`](../src/bay_reconcile/planner.py)) emits `NoOp` only when `com.bay.config-hash` matches `bay_spec_hash(spec, env_digest=sha256(env_file))` **and** the container's running `image_id` matches what its image reference resolves to locally. A spec that wires networks (`wires_networks`: a second network or a fixed address) must also be attached as the spec says. A rebuilt or re-pulled image under an unchanged tag still redeploys.
- **Port-binding drift forces `Recreate`:** Even for `zero_downtime: true` services, host port drift falls back to `Recreate` because a canary container cannot share a bound host port.
- **Phased execution:** [`src/bay_reconcile/executor.py`](../src/bay_reconcile/executor.py) runs phases in order (`infra` → `accessory` → `service`). Within a phase, `CanarySwap` actions run one at a time (`max_workers=1`, to avoid adding up their memory peaks) and the other actions run concurrently. Orphan removals run last.
- **Orphan removal:** `remove_orphans` defaults to `container_lifecycle_cleanup` (`true`). A bundle that omits a managed container (`bay.managed=true`) removes it only when `remove_orphans` is enabled.

## Rollback & Canary Swap Safety

- **Zero-downtime `CanarySwap` fails closed:** Starts `<name>-new`, waits for its healthcheck, then swaps traffic and removes the old container. If the canary healthcheck fails (`_CanaryUnhealthy`), only `<name>-new` is removed — the live container stays untouched. Only if a rename/swap error occurs *after* stopping the old container does the executor recover: the old container is already gone or stopped, so it creates the container again from the new spec.
- **Non-zero-downtime `Recreate` uses rename-to-rollback:** The live container is stopped and renamed to `<name>-bay-rollback` before `create(spec)` runs. If `create()` or `start()` fails (including Docker `409 Conflict` cleanup), `<name>-bay-rollback` is renamed back to `<name>` and restarted automatically; it is removed only after the replacement starts cleanly.

## Operation & Check Mode (`-- --check --diff`)

Two Ansible operational knobs live in [`roles/container_lifecycle/defaults/main.yml`](../roles/container_lifecycle/defaults/main.yml):

| Variable | Default | Effect |
|---|---|---|
| `bay_reconciler_plan_only` | `false` | Render, observe, and print the plan without mutating Docker (`bay deploy <env> -- -e bay_reconciler_plan_only=true`). |
| `bay_reconciler_remove_orphans` | `container_lifecycle_cleanup` (`true`) | Remove managed containers absent from the desired bundle. |

Under `bay deploy <env> -- --check --diff` ([`roles/container_lifecycle/tasks/reconcile.yml`](../roles/container_lifecycle/tasks/reconcile.yml)):

- **Zero writes to `stack_dir`:** Check mode renders env files into a scratch directory (`/tmp/bay-env-check.*`), unpacks `bay_reconcile` into a temporary directory (`/tmp/bay-reconcile-check.*`), runs `python3 -m bay_reconcile <tmp>/bundle.json --plan-only`, and cleans both up in an `always:` block — including on boxes that have never had a prior deploy.
- **Named container plan output:** [`src/bay_reconcile/__main__.py`](../src/bay_reconcile/__main__.py) emits `"containers": [{name, action, reasons}, ...]` alongside action counts, and reports `changed` when any action is not `NoOp`.
- **Env/secret drift is detected:** Because env files are rendered into the scratch directory in check mode, undeployed secret and env changes change `env_digest` and show as `Recreate` / `CanarySwap`.
- **Systemd timer check-mode rule:** Tasks enabling/starting systemd timers skip in `--check` when their unit file was just reported `changed` (avoiding failures on hosts where the unit does not exist yet). This covers timers in `outbound_monitor` (outbound, disk, reboot, cert alerts), `backup` (backup, maintenance, freshness, PITR ship/base/maintenance), `git_deploy` (trigger watchdog), and `crowdsec` (data refresh). The `bay-job@*` timers of [`roles/deploy_stack/tasks/jobs.yml`](../roles/deploy_stack/tasks/jobs.yml) are not started in check mode. `log_archive` enables its `bay-logarchive@*` timers with a `command` task, which check mode skips.

**Dry-run limits:**
- **Images are read as they exist on the host now:** Check mode skips builds and image pulls, so a pending rebuild or new upstream image under the same tag shows as `NoOp` (exception: `bay-webhook` carries content hashes `com.bay.receiver-hash` and `com.bay.receiver-config-hash` so receiver edits show as `Recreate` before build).
- **No CLI hand-off:** The touched-container report is not written and `bay healthcheck` is skipped under `--check`.
