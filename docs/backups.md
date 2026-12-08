# Backups & Disaster Recovery

Bay runs encrypted, deduplicated [restic](https://restic.net/) backups to S3-compatible object storage via per-target systemd timers (`bay-backup@<target>.timer`), with one isolated restic repository per host and target.

## Configuration

Enable backups in `group_vars/<env>/backups.yml` (credentials in `group_vars/<env>/secrets.yml`):

```yaml
backup_enabled: true
backup_s3_endpoint: "s3.example.com"
backup_s3_bucket: "my-fleet-backups"
backup_retain: 30
```

Required vault secrets (`lowercase` role vars): `backup_s3_access_key_id`, `backup_s3_secret_access_key`, `backup_restic_password` (falls back to `S3_ACCESS_KEY_ID` / `S3_SECRET_ACCESS_KEY` if set).

**Auto-detection:** Bay automatically configures backup targets for:

- **PostgreSQL** (`pg_dump`, `plain` SQL by default or `format: custom`, streamed via `restic backup --stdin-from-command` so dump failures never store truncated snapshots)
- **MySQL / MariaDB** (`mysqldump` with `MYSQL_PWD` passed via `docker exec -e`, streamed via `restic backup --stdin-from-command`)
- **Redis** (non-blocking `BGSAVE` + `LASTSAVE` poll, then `docker cp` RDB archive)
- **Named volumes** (`[[mounts]]` with `backup = true`, default)
- **Headscale** (SQLite database + noise private key on the control host)

## Daily Commands

Run `bay backup --help` for full options:

```bash
bay backup status --env production           # timer health, last good run, restore-test state
bay backup list <target> --env production    # list restic snapshots
bay backup run [target] --env production     # run bay-backup@<target>.service now
bay backup check <target> --env production   # verify restic repository integrity
```

`bay-backup-freshness.timer` runs every 6 hours on each box (reading local status files only — zero S3 calls) and alerts on missing (`backup.missing`) or stale (`backup.stale`) targets.

## Restore & Verification

### PostgreSQL: Scratch by Default

`bay backup restore <env> <target>` restores into an isolated **scratch** container (`bay-restore-test-*`, `--network none`) by default so live data is never touched. It verifies every leaf table against the live database and keeps the scratch container for inspection (auto-removed after `restore_keep_hours`, default 24h).

### Automated Restore Test

```bash
bay backup restore-test production <target>
```

Runs a non-interactive scratch restore, compares exact `count(*)` per leaf table inside a single `READ ONLY REPEATABLE READ` transaction on live, removes the scratch container, and writes `<backup_dir>/status/<target>.restore-test.json`. Exit codes: `0` pass, `1` failed/empty/loss exceeded threshold, `3` `unverified` (live DB unreachable). Thresholds are controlled by `restore_test_max_loss_pct` (default `1.0`), `restore_test_max_loss_rows` (default `1000`), and `restore_test_count_timeout` (default `120`s).

### Live Restore (`--into live`)

```bash
bay backup restore production <target> --into live --yes-stop-clients
```

Safety gates for a live Postgres restore:

1. Stops client containers bound to that database (and restarts them on completion or failure).
2. Refuses if external client sessions remain open (override with `--terminate-connections`).
3. Takes a `pre-restore` snapshot first.
4. Acquires `<backup_lock_dir>/restore-<target>.lock` so deploys, webhook rebuilds, and nightly `docker system prune` refuse to interfere.
5. Restores inside a single transaction (`--single-transaction --exit-on-error`) with `lock_timeout=30s`.

> **Never run `bay provision` or `bay deploy --rig` during a live restore** — nftables reloads can restart Docker and wake stopped client containers.

### Optional Postgres Continuous WAL Archiving (PITR)

On boxes running `bayd`, set `bayd_pitr_wal_enabled: true`, `bayd_pitr_wal_bucket`, and `bayd_pitr_wal_prefix` to install `/usr/local/bin/bay-pg-wal-archive.sh` (for Postgres `archive_command`) and `/usr/local/bin/bay-pg-pitr-restore.sh` (isolated staging PITR restore).
