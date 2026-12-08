# Build Strategies & Push Pipeline

Bay supports three ways to deliver container images to your boxes, configurable per fleet or per app in `bay.toml` (`[build]`).

## Choosing a Build Strategy

| Strategy | Where image builds | Best for |
|---|---|---|
| `registry` | External CI (GitHub Actions, etc.) pushes to GHCR/Docker Hub/Zot; box pulls. | Production teams with existing CI; zero build CPU on app boxes. |
| `remote` | Dedicated builder box builds & pushes to private Zot registry, then fans out pull signals over the tailnet. | Multi-box fleets that want `git push` deploys without burdening production app boxes. |
| `local` | Target box builds locally on `git push` or `bay up`. | Single-box fleets with spare RAM/CPU. |

## Push Webhook Pipeline

A `git push` builds and deploys application code **without moving `bay.lock`**:

1. **Webhook ingress:** `bayd` (`POST /v1/webhook/github`) or `bay-webhook` validates the GitHub HMAC-SHA256 signature, filters `build.watch` / `build.ignore` paths, deduplicates pushes, and runs sibling fan-out.
2. **Release hook:** If `release` is defined in `bay.toml`, it runs once in a one-shot container of the new image before traffic moves. A failure aborts the swap.
3. **Container swap:** Delegated to `bay_reconcile.swap` (canary overlap when `zero_downtime = true`, rename-to-rollback recreate when `false`).
4. **Cross-region fan-out (`remote` strategy):** The builder pushes to Zot and triggers `POST /v1/webhook/pull-image` (or pull triggers) on target boxes; a box already running the exact image ID exits 0 as a no-op.

Wire or repair GitHub webhooks automatically with:

```bash
bay service add-webhook <project>           # uses `gh` login first, else vault `github_admin_token`
bay validate --check-webhook-health         # audit every project's hook
bay service prune-webhooks <owner/repo>     # detect/remove orphan hooks
```

## Track, Hold, and Freeze Semantics

- **Normal (`track = "branch"`):** Code pushes matching `deploy.<env>.branch` rebuild and deploy automatically.
- **Held push:** A push that modifies `bay.toml` or a mounted config file (`from = ...`) is **held** rather than silently applied, because topology/secret changes require `bay up` (which deploys only the boxes it needs for one project). `bay show` reports `behind`.
- **Frozen (`bay rollback` or `track = "pin"`):** Push webhooks are ignored until unpinned via `bay up`.

## Circuit Breaker & Observability Contract

`rebuild.sh` and `bayd` enforce a strict observability invariant: **no terminal exit path may silently swallow a push**.

- **Circuit breakers:**
  - `rebuild.sh` trips after `git_deploy_cb_max_failures` consecutive failures (default `5`), emits `build.circuit_breaker_open` (`critical`), and stays open until reset via `bay build reset <service>`.
  - `bayd` trips after `bayd_circuit_breaker_threshold` failures (default `3`) and auto-closes after `bayd_circuit_breaker_cooldown_seconds` (`900s`).
- **Safety preflights before recreate:** Recreates are refused (keeping the previous container alive) if a live Postgres restore lock (`restore-<target>.lock`) is active, `cpus` exceeds `nproc`, or `tailnet_domains` lacks the live `nftables` prerouting guard.
- **External failure channels:** `bay-build-alert@.service` catches systemd-level kills (`timeout`, `oom-kill`, `signal`) via `OnFailure=`, and `bay-trigger-watchdog.service` alerts on stuck trigger files.
- **Severity ladder:** Shared with [alerting.md](alerting.md) (`debug < info < warn < critical`). See `tests/test_observability_contract.py` and `tests/fixtures/rebuild_exit_paths.md` for the CI-enforced exit-path assertions.
