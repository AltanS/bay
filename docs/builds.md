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

1. **Webhook ingress:** `bay-webhook` ([`roles/git_deploy/files/webhook/app.py`](../roles/git_deploy/files/webhook/app.py)) validates the GitHub HMAC-SHA256 signature at `POST /webhook/<service>`, filters `build.watch` / `build.ignore` paths, deduplicates pushes, and runs sibling fan-out. *(Note: `bayd` also exposes `POST /v1/webhook/github`, but `bayd.__main__` does not yet wire a live buildx runner or `watch`/`ignore` filtering.)*
2. **Release hook:** If `release` is defined in `bay.toml`, it runs once in a one-shot container of the new image before traffic moves. A failure aborts the swap.
3. **Container swap:** Delegated to [`bay_reconcile.swap`](../src/bay_reconcile/swap.py) (canary overlap when `zero_downtime = true`, rename-to-rollback recreate when `false`).
4. **Cross-region fan-out (`remote` strategy):** The builder pushes to Zot and posts `POST /webhook/pull-image` (with `X-Bay-Pull-Signal: 1` and HMAC signature) to `bay-webhook` on target boxes; a box already running the exact image ID exits 0 as a no-op.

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
- **Severity ladder:** Shared with [alerting.md](alerting.md) (`debug < info < warn < critical`). See [`tests/test_observability_contract.py`](../tests/test_observability_contract.py) and [`tests/fixtures/rebuild_exit_paths.md`](../tests/fixtures/rebuild_exit_paths.md) for the CI-enforced exit-path assertions.

## Remote BuildKit Pairing & Registry Tuning

All `git_deploy_*`, `zot_*` (including `zot_storage_driver: s3` and retention GC), and `traefik_*_read_timeout` knobs are compiled in [reference-roles.md](reference-roles.md) ([`roles/git_deploy/defaults/main.yml`](../roles/git_deploy/defaults/main.yml), [`roles/zot/defaults/main.yml`](../roles/zot/defaults/main.yml), [`roles/traefik/defaults/main.yml`](../roles/traefik/defaults/main.yml)).

To offload heavy `docker buildx` compiles from a small build box to a tailnet workstation or dedicated BuildKit host (resolved by [`roles/git_deploy/templates/select-builder.sh.j2`](../roles/git_deploy/templates/select-builder.sh.j2)):

1. Run rootless BuildKit bound **only** to the remote host's tailnet IP with mTLS (`--tlscacert` + server cert containing the tailnet IP SAN, readable by uid `1000`):
   ```bash
   docker run -d --name buildkitd --restart unless-stopped \
     --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
     -p 100.64.0.8:1234:1234 \
     -v /etc/buildkit/certs:/certs:ro \
     -v /etc/buildkit/buildkitd.toml:/home/user/.config/buildkit/buildkitd.toml:ro \
     -v buildkit-state:/home/user/.local/share/buildkit \
     moby/buildkit:rootless --oci-worker-no-process-sandbox \
     --addr tcp://0.0.0.0:1234 --tlscacert /certs/ca.pem --tlscert /certs/cert.pem --tlskey /certs/key.pem
   ```
2. Configure GC on the remote host in `buildkitd.toml` (`[worker.oci] gc = true`, `gckeepstorage = "20GB"`), since Bay's cron prune touches only local builders.
3. Add a directional Headscale ACL rule allowing the build box (`src`) to reach `<remote-tailnet-ip>:1234`, and set `git_deploy_remote_builder_endpoint` + client certs in vault. Large image pushes to Zot may require raising `traefik_public_read_timeout` / `zot_http_read_timeout`.
