# Alerting

Bay fans operational alerts — container crashes, build/deploy failures, disk pressure, pending reboots, certificate expiry, and backup failures — out to any number of configured recipients. Every alert has a stable ID in `alerts/registry.yml`, and delivery is **fail-open by design** (a dead recipient never fails a deploy, build, or backup).

## Quick Start

```bash
bay alerts list                 # every alert ID and effective per-recipient routing
bay alerts doctor               # duplicate targets, dead config, active mutes
bay alerts disable 'log.*' --for 24h
bay alerts test deploy.failed   # dry-run routing check
```

## Recipients

Configure `alert_recipients` in `group_vars/all/alerts.yml` (credentials in `group_vars/<env>/secrets.yml`):

```yaml
alert_recipients:
  - name: chat
    adapter: webhook
    min_level: info
    config:
      url: "{{ secrets.alert_webhook_url }}"
      format: campfire          # campfire | slack | raw

  - name: oncall
    adapter: webhook
    min_level: critical
    config:
      url: "{{ secrets.pagerduty_url }}"
      format: raw

  - name: ops-telegram
    adapter: telegram
    min_level: warn
    config:
      bot_token: "{{ secrets.telegram_bot_token }}"
      chat_id: "{{ secrets.telegram_chat_id }}"
```

> **Vault key casing is load-bearing:** `lowercase` keys (`alert_webhook_url`, `telegram_bot_token`, `telegram_chat_id`) are Ansible role variables; `UPPERCASE` keys are container env vars.

Custom HTTP endpoints (e.g. `ntfy`, Discord, Matrix bridges) need no framework code — use `adapter: webhook` with explicit `method`, `content_type`, `transform` (`html | mrkdwn | mrkdwn_json | json | text`), and `headers`.

## Severity Ladder & Default-Off `info` Alerts

```text
debug  <  info  <  warn  <  critical
```

- There is deliberately no `error` tier — four levels prevent taxonomy drift.
- Escalation is modeled as a second alert ID (`build.failed` at `warn` → `build.circuit_breaker_open` at `critical`), never a mutating level.
- All `info` alerts (except `alerts.test`) ship **`enabled_by_default: false`** so success chatter does not bury actionable warnings. Opt in per ID via `alerts_enabled`:

```yaml
alerts_enabled:
  - deploy.complete
  - host.disk_recovered
  - container.recovered
```

## Muting & Guarantees

- **Persistent mutes:** Add literal alert IDs to `alerts_disabled` in `group_vars/all/alerts.yml`.
- **CLI mutes (with globs & TTL):** `bay alerts disable '<glob>' --for 24h` expands matching IDs in `group_vars/all/alerts.yml`; apply to hosts via `bay deploy --tags alert_policy <env>` (or `bay provision --tags alert_policy <env>`), which renders `/etc/bay/alert-overrides` (parsed safely, never shell-sourced).
- **Credentials on host:** Rendered into `/etc/bay/alert.env` (`0600`) for `bay_notify`.
- **Delivery logs:** Delivery attempts and adapter errors log to stderr / the systemd journal (`journalctl -u <unit>`), with optional file logging via `BAY_ALERT_FAILURE_LOG`, without blocking callers.

## Alert Registry

Generated from `alerts/registry.yml` via `make docs-alerts` (where an alert mentions `bay up`, a one-project `bay up` deploys only the boxes it needs):

<!-- BEGIN GENERATED ALERT TABLE -->

| Alert ID | Level | Default | Source | Summary |
|---|---|---|---|---|
| `alerts.test` | `info` | on | `alert_channel/bay alerts test` | A synthetic alert emitted by `bay alerts test` to prove delivery. |
| `backup.failed` | `critical` | on | `backup/backup.sh.j2` | A backup run failed — dump, restic, or a pre-flight check. |
| `backup.integrity_check_failed` | `critical` | on | `backup/maintenance.sh.j2` | A restic integrity check failed — the repository may be damaged. |
| `backup.missing` | `critical` | on | `backup/bay-backup-freshness.sh.j2` | A backup target of the host has no script or no enabled, active timer, so nothing backs it up. |
| `backup.prune_warning` | `warn` | on | `backup/backup.sh.j2` | Retention prune failed; it will be retried on the next run. |
| `backup.restore_test_failed` | `warn` | on | `restore.yml` | A restore test (bay backup restore-test) failed or was unverified (the live database could not be read, nothing compared); the live database was not touched. |
| `backup.stale` | `critical` | on | `backup/bay-backup-freshness.sh.j2` | A backup target had no successful run for its max_age_hours (default 30). |
| `backup.warning` | `warn` | on | `backup/backup.sh.j2` | A backup completed with a non-fatal problem. |
| `build.circuit_breaker_open` | `critical` | on | `git_deploy/rebuild.sh.j2` | Consecutive failures tripped the circuit breaker; auto-builds are off. |
| `build.failed` | `warn` | on | `git_deploy/rebuild.sh.j2` | A build, image pull, or webhook deploy failed; retries remain. |
| `build.fanout_failed` | `warn` | on | `git_deploy/rebuild.sh.j2` | Notifying a peer to pull the new image failed. |
| `build.health_check_failed` | `critical` | on | `git_deploy/rebuild.sh.j2` | The new container failed its health check and no rollback was available. |
| `build.held` | `warn` | on | `git_deploy/rebuild.sh.j2` | A push built its commit image but did not deploy it (config changed, track = pin, or frozen); run bay up. |
| `build.killed` | `warn` | on | `git_deploy/build-alert.sh.j2` | A build was timed out or killed by systemd (timeout, OOM, signal). |
| `build.lock_timeout` | `warn` | on | `git_deploy/rebuild.sh.j2` | A concurrent build held the build lock past the timeout. |
| `build.pipeline_stalled` | `warn` | on | `git_deploy/bay-trigger-watchdog.sh.j2` | Build triggers are older than the stall threshold — the pipeline is stuck. |
| `build.push_blocked` | `warn` | on | `git_deploy/rebuild.sh.j2` | A push was rejected because the circuit breaker is open. |
| `build.remote_complete` | `info` | **off** | `git_deploy/rebuild.sh.j2` | A remote build finished and deployment servers were notified to pull. |
| `build.remote_fallback` | `debug` | **off** | `git_deploy/rebuild.sh.j2` | The remote BuildKit builder dropped out mid-build; the build is retried once on the local builder. |
| `build.rollback_failed` | `critical` | on | `git_deploy/rebuild.sh.j2` | Rollback failed — the previous image would not start or was unhealthy. |
| `build.rolled_back` | `warn` | on | `git_deploy/rebuild.sh.j2` | Health check failed; the service was rolled back to the previous image. |
| `build.unknown_service` | `warn` | on | `git_deploy/rebuild.sh.j2` | A build trigger fired for a service not declared in services.yml. |
| `container.crash` | `warn` | on | `docker_monitor/docker-monitor.py.j2` | A container exited with a non-zero status. |
| `container.health_check_failed` | `warn` | on | `docker_monitor/docker-monitor.py.j2` | A container's Docker health check reported unhealthy. |
| `container.recovered` | `info` | **off** | `docker_monitor/docker-monitor.py.j2` | A previously crashed container started again. |
| `container.restart_loop` | `critical` | on | `docker_monitor/docker-monitor.py.j2` | A container restarted repeatedly inside the detection window. |
| `deploy.complete` | `info` | **off** | `deploy_stack/main.yml` | A deploy finished successfully. |
| `deploy.failed` | `critical` | on | `deploy_stack/main.yml` | A deploy failed. |
| `deploy.pull_complete` | `info` | **off** | `git_deploy/rebuild.sh.j2` | A pull-only or remote-pull deploy finished successfully. |
| `deploy.webhook_complete` | `info` | **off** | `git_deploy/rebuild.sh.j2` | A webhook-triggered build and deploy finished successfully. |
| `host.cert_expiry_page` | `critical` | on | `outbound_monitor/bay-cert-alert.sh.j2` | A certificate Traefik holds expires in under cert_alert_page_days (7) days. |
| `host.cert_expiry_warn` | `warn` | on | `outbound_monitor/bay-cert-alert.sh.j2` | A certificate Traefik holds expires in under cert_alert_warn_days (21) days. |
| `host.disk_page` | `critical` | on | `outbound_monitor/bay-disk-alert.sh.j2` | Disk usage crossed the page threshold. |
| `host.disk_recovered` | `info` | **off** | `outbound_monitor/bay-disk-alert.sh.j2` | Disk usage fell back below the warn threshold. |
| `host.disk_warn` | `warn` | on | `outbound_monitor/bay-disk-alert.sh.j2` | Disk usage crossed the warn threshold. |
| `host.outbound_lost` | `critical` | on | `outbound_monitor/bay-outbound-check.j2` | The host lost outbound internet while remaining reachable over Tailscale. |
| `host.outbound_restored` | `info` | **off** | `outbound_monitor/bay-outbound-check.j2` | Outbound internet came back. |
| `host.reboot_pending` | `warn` | on | `outbound_monitor/bay-reboot-alert.sh.j2` | A reboot has been pending (/var/run/reboot-required) longer than the threshold. |
| `log.retention_prune` | `info` | **off** | `log_archive/rotate-logs.sh.j2` | Log retention removed archived files (age or size threshold). |
| `restore.completed` | `info` | **off** | `restore.yml` | A restore finished and the accessory was validated. |
| `restore.failed` | `critical` | on | `restore.yml` | A restore failed — the pre-restore backup is the way back. |
| `webhook.fanout_failed` | `warn` | on | `git_deploy/webhook/app.py` | Forwarding a webhook to a peer region failed. |
| `webhook.image_pull_signal_received` | `info` | **off** | `git_deploy/webhook/app.py` | A registry image-pull signal arrived and triggered pulls. |
| `webhook.pull_signal_received` | `info` | **off** | `git_deploy/webhook/app.py` | A peer signalled that a new image is ready to pull. |
| `webhook.received` | `info` | **off** | `git_deploy/webhook/app.py` | A push webhook arrived and a build was triggered. |

<!-- END GENERATED ALERT TABLE -->
