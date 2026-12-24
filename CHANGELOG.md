# Changelog

Notable changes to Bay, newest first.

Machines move between releases with `bay self update`. Read the entries
between your installed version and the latest before upgrading. Anything
needing manual action is called out under **Upgrade notes**. Entries for
1.x and older describe the earlier model: a clone of Bay in `.bay/` and a
`bin/bay` wrapper, which 2.0 removes.

## [3.5.3] - 2026-12-24

### Changed
- **Public website links (`README.md`, `docs/README.md`, `scripts/leak-scan.sh`).** Linked `README.md` and `docs/README.md` directly to the new docs website at `https://bay.sprqvntrs.com`, and allowlisted that exact host in `scripts/leak-scan.sh` (with regression tests ensuring subdomains and the apex remain blocked).

### Upgrade notes
- No host or fleet action required.

## [3.5.2] - 2026-12-24

### Removed
- **Retired the in-repo GitHub Pages site (`website/`, `scripts/build_docs_site.py`, `tests/test_docs_site.py`, `.github/workflows/docs.yml`).** The standalone docs site is now hosted outside this repository; all Markdown docs, `docs/glossary.md`, `SKILL.md`, and `schemas/` remain in-repo for `bay mcp`, `bay skill`, and downstream docs builds.

### Fixed
- **Changelog hygiene (`CHANGELOG.md`, `scripts/leak-scan.sh`).** Replaced an example workstation hostname in the `v3.1.0` upgrade note with `workstation-2`, updated `README.md` to point to `docs/README.md` and `docs/glossary.md`, and removed the retired `website/` entries from the leak-scan domain allowlist.

### Upgrade notes
- No host or fleet action required.

## [3.5.1] - 2026-12-24

### Fixed
- **Netplan `/32` default route race (`roles/netplan/templates/51-static.yaml.j2`).** Added `on-link: true` (`GatewayOnLink=true`) to the `default` route so `systemd-networkd` no longer races installing `0.0.0.0/0` against the `/32` link route and failing with `Nexthop has invalid gateway. Network is unreachable` (`eth0: routable (failed)` and dropped IPv4 default routing) on `netplan apply` or reboot.
- **CI test isolation (`tests/test_first_image_role.py`).** Pass `ANSIBLE_COLLECTIONS_PATH` pointing at `vendor/collections` inside `World.run()` so `community.docker.docker_login` resolves under the isolated temporary `HOME`.

### Upgrade notes
- **Hosts with `netplan_enabled: true`:** run `bay provision <env> --tags netplan` so `/etc/netplan/51-static.yaml` picks up `on-link: true` and `systemd-networkd` marks `eth0` `routable (configured)`.

## [3.5.0] - 2026-12-23

### Added
- **A new Bay website and glossary (`website/`, `docs/glossary.md`, `scripts/build_docs_site.py`).** Adds the landing page, `/how-it-works/`, `/compare/`, `/docs/`, `/glossary/` (feeding `bay://glossary` in `bay mcp`), 50 custom icons, three animated architecture graphics, light/dark themes, and build-time link/asset checks while keeping `llms.txt`, `llms-full.txt`, raw markdown, and JSON Schema publishing; `.github/workflows/docs.yml` reads the Pages URL via `actions/configure-pages`.
- **A new MCP server behind `bay mcp` (`src/bay_cli/mcp/`), with no new dependency.** It speaks protocol versions `2025-11-25`, `2025-06-18` and `2024-11-05`, and has three modes: `--mode knowledge`, `read-only` (default) and `deploy`. See [`docs/install.md`](docs/install.md#the-mcp-server).
- **Skill and docs over MCP, with or without a fleet.** `bay://` resources (skill, docs, glossary, JSON Schemas, alert registry), the Skills extension (`skill://bay/`, `skills/list`, `skills/get`), ranked (BM25) doc search and three static prompts (`bay_deploy`, `bay_debug`, `bay_author_toml`). The glossary comes from `docs/glossary.md`, else from `docs/README.md`.
- **15 tools.** `knowledge`: `bay_context`, `bay_docs_search`, `bay_docs_read`, `bay_check`. `read-only` adds `bay_status`, `bay_plan`, `bay_v3_plan`, `bay_logs`, `bay_forensics`, `bay_op_status`. `deploy` adds `bay_up`, `bay_rollback`, `bay_deploy`, `bay_restart`, `bay_op_cancel`.
- **Long commands run as detached operations.** A change to a box goes on when the client closes the server. Each operation holds an `flock` while it runs and writes a `0600` log that is scrubbed line by line. A cancel sends `SIGINT` first, so Bay can clean up its run lock.
- `bay mcp --print-config [client]` and `bay mcp --log-file <path>`.
- `bay build status --json`. Exit 1 means that a host could not be read (see `errors`).
- `python -m bay_cli`.

### Changed
- `bay mcp` keeps the protocol on private copies of stdin and stdout, so output of Bay or of a child process cannot corrupt it.
- `bay_cli.v3_mcp.serve_mcp_stdio` now starts the new server.
- **`bay migrate` picks the fleet like every other command** (`--fleet`, `BAY_FLEET`, `bay.toml`, `BAY_FLEET_NAME`, the fleet folder). It could change a different fleet than the one it printed.
- **`bay plan` rates more changes as risky.** A wider exposure or a removed backup is `shared`. A WANTED commit that is older than PINNED, or on another branch, is `destructive`.
- **Canary swaps take longer** on a container with no Docker healthcheck, because the canary no longer passes at once. A zero-downtime service with a host port is now recreated, with a short stop.
- **The `cache-buster-probe` CrowdSec scenario is off by default.** It banned clients of ordinary URLs such as `/orders?id=12345`.

### Fixed
- **Plan, up and fleet state.** A tailnet allowlist change, a config change on a skipped box, a shared resource or route that leaves a box, and a sibling env's missing secrets now show in the plan. `--force-code` works for a whole env. A move between box envs shows as busy on both (`claimed_boxes`). `bay remove --env` keeps the project folder, `bay rollback --data keep` works, and a failed claim check no longer undoes a pushed claim.
- **Compiler and validation.** `bay toml validate` and `bay compile` now refuse values that only failed at deploy time, such as variable collisions, a host port published twice or a domain of another project. `bay import` flags a shared volume. Bay reads `group_vars` in Ansible's order. `strategy: registry` deploys.
- **Ops commands report what happened.** `logs --scrub`, `build reset`, `backup run` and `check`, gateway verbs, `healthcheck <env>`, `prune`, `self update`, and `server` and `region` add now fail or refuse where they reported success, ran on the wrong hosts or overwrote a file. `--json` output is one JSON document. `bay alerts disable --for` ends by itself. Two `bay vault set` runs at once keep both secrets.
- **Reconciler.** A container whose first start failed is retried, a leftover `<name>-new` no longer blocks swaps, orphans stay when their replacement fails, and a crash just after the start is a failure.
- **`bayd`.** It refuses a manifest made for another box, keeps the last good state for rollback, finishes a streamed apply when the client disconnects, and waits for a running apply before a restart. Webhooks match `owner/name`, a branch delete deploys nothing, a redelivery retries a failed build, a new fleet commit no longer promotes every held build, and the circuit breaker opens again. Without a build runner or host hooks it now reports builds as `unsupported`, and jobs, backups, egress rules and log archives as skipped, not as done.
- **`bayd` returned no container logs.** `SdkDockerClient` now has `logs()` and `inspect_raw()`, which `GET /v1/logs/<service>` and crash forensics use.
- **An empty `PolicySpec` list fell back to the default.** `auto_allowed_risks = []` now means that no risk level is auto-allowed, and `require_human_approval = []` stays empty.
- **Webhook builds (`rebuild.sh`).** An apostrophe in a label broke the script for every service. `$` in a secret arrived as `$$` in release, fallback and job containers. A restart loop counted as healthy, a rollback ran the old release command, and a build that queued for the lock was killed and lost. A pulled image is no longer tagged with a commit that it does not hold.
- **Restore and backup.** A `file` restore changed nothing, a Redis restore with AOF brought the old data back, and the safety backup could prune the snapshot under restore. Cron schedules with steps, lists or ranges ran at the wrong times.
- **Log archive.** One NUL byte made `bay logs --scrub` empty a log. On Debian 12 and Ubuntu 22.04 (`mawk`) every line went to `.malformed/`.
- **Host roles.** A disabled CrowdSec allowlist ended the whole play and skipped Docker and later roles. A failed run could leave `nftables`, Headscale or `bayd` changes on disk but not active. Disabled monitor timers failed the provision. Alerts that no sink took are sent again.
- The test suite wrote into the real `~/.config/bay` and agent skill folders.

### Security
- **`bay-readlog` could read any file as root.** Only the last path was checked, so an allowed path after `/etc/shadow` printed both. It now takes one path and only known flags.
- **`open` paths opened more than they named.** `/api` also opened `/api-admin` without VPN or password. A `locked` path below an `open` path of a non-public app is now an error. Rate and concurrency limits shared one bucket for all clients.
- **Host protection that did not work.** `crowdsec_trusted_ips` had no effect. One IPv6 entry or typo in `ip_blocklist` left a box without its firewall after a reboot. A cloud image could turn SSH password logins on again. Removed SSH keys and users stayed. An identity route without the sidecar trusted any `X-Tailnet-Device`.
- **Bay v3 no longer fails open.** Unclear access rules, an unreadable vault or a box without a public key stop the apply. `bay preview down --apply` removed every managed container; it now refuses. `bay v3 up` refuses an apply that would drop volumes, routes or other apps.
- **Keys, secrets and images.** `keys init`, `migrate prepare` and `add-signer` no longer overwrite keys. A pull signal can only deploy an image repository that the signed manifest names. A service named `x-1` could get the secrets of `x`. Log scrubbing in `bayd` and `bay mcp` catches many more secret forms.
- **Approvals check every authorized signer.** A fleet with `authorized_signers` now requires a signed approval record for a plan that needs approval; `direct_up(require_signed=True)` also refuses a fleet without any signer key. An approval is bound to the compiled content, and a v3 approval expires after 24 hours.
- **Shell and Jinja injection closed.** `bay logs`, `bay restart`, gateway and backup verbs, and the MySQL restore check or quote their values. `bay logs --since` is validated. The SSH bridge of Bay v3 and `bay admin-shell` pass the target after `--`. `bay secret --hash` keeps the password off the command line.
- **`bay init` and `bay adopt` committed the token** of an `https://user:token@` origin into `bay.lock`. They now strip it.
- **MCP tools accept registered fleet names, never fleet paths or `bayd` URLs,** and check every value before it reaches a `bay` command, so it cannot act as a flag.
- **Publish gates.** The pre-push hook and `leak-scan.sh` now fail closed, and also scan commit and tag messages, file names, ref names and new identities.

### Upgrade notes

**Do first**
- **Security, `bay-readlog`:** run `bay provision <env> --tags users,agent-debug` on every box with `debug_agent_enabled: true`. Check the sudo log for `bay-readlog` calls with more than one path. Rotate secrets if the account was shared.
- **Old tokens in locks:** run `git -C <fleet> grep -nE 'https?://[^/@]+@' -- 'projects/**'`. Revoke each token that it finds; git history keeps it.
- **Run `bay alerts doctor`.** An old `disable --for` mute never ends. Run `bay alerts enable <id>` for each ID that it names, then a full deploy.

**Breaking changes**
- **`bay mcp` now starts in `--mode read-only`, and `bay_apply` is gone.** For deploy tools add `--mode deploy` to the client settings. They deploy from a saved plan; no MCP tool applies a Bay v3 manifest.
  - `bay_plan` is now the pinned `bay plan`. The `bayd` plan is `bay_v3_plan`.
  - `bay_fleet_status` is now `bay_status`, `bay_forensics_list` and `bay_forensics_get` are `bay_forensics`, and `bay_acl_audit` is `bay_check` with `kind="acl"`.
  - Tools take `fleet` (a registered name) instead of `fleet_dir`. The server no longer finds a fleet through the working directory: register it with `bay fleet link <path>`, or pass `--fleet`.
  - `bay_op_cancel` works in `read-only` mode for operations that change nothing. Others need `deploy` mode.
  - A live `bay_deploy` needs a check run less than 60 minutes old, with the same infrastructure-role choice.
- **`open` / `public_routes` match on a segment boundary.** `/api` no longer opens `/api-v2` or `/api-admin`; list each path that must stay open.
- **`limits` (`rate`, `burst`, `concurrent`) now count per client IP.**
- **Saved plans and approvals become stale once** (`wanted.services_sha256`). Plan and approve again. A v3 approval is valid for 24 hours.
- **Boxes without `group`** now compile to `regions: [<box env>]`, so the first plan shows `changed: regions`. Boxes that share an env each need a `group`.
- **`bay v3 up` refuses** a fleet that uses settings v3 cannot apply, or a plan that would change volumes, drop Traefik labels or leave out containers. Use `bay up` there.
- **Fleets with `authorized_signers`:** `bay v3 up` refuses a bare `sha256:` digest as `--approval-token`. It needs an Ed25519-signed approval record, and no `bay` command creates one yet. Plans that `PolicySpec` auto-approves apply as before.
- **`bay preview up --apply`** needs a dedicated `env = "preview"` box with no other managed containers. `preview down --apply` refuses and prints what to remove by hand.
- **`bay logs --since`** accepts only a duration (`30m`, `1h30m`) or an RFC 3339 date or time.

**`bay provision <env>`** (one full run covers all of these)
- `sshd_hardening` writes `00-bay-hardening.conf`. Password logins that worked by accident stop: check key access first and keep one session open.
- `users`: `keys: []` now removes all keys. Name past removals in `users_removed`.
- `crowdsec_trusted_ips` protected nothing until now (`--tags crowdsec`). Keep a second way in (tailnet or console).
- `nftables` checks with `nft -c` and records `/run/bay/nftables.loaded`; the first run reloads once. If a box already has a bad blocklist file, run `--tags crowdsec` first.
- `crowdsec_allowlist` no longer skips later roles. On boxes with `crowdsec_enabled: false`, also run `bay deploy --rig <env>` once to get the skipped roles.
- `outbound_monitor` (`--tags outbound_monitor`): alerts are sent again after a failed send.
- WordPress boxes that want `cache-buster-probe` must set `crowdsec_scenario_cache_buster_probe: true`.

**`bay deploy --rig <env>`, before the next live restore**
- Ships the `file` and Redis restore fixes and the safety-backup pruning. An earlier `file` restore probably changed nothing: look for a nested `<path>/<name>` folder.
- Backup schedules with steps, lists or ranges now run as written, so S3 cost can rise. A schedule with both day of month and day of week stops the deploy.
- Also ships the `headscale` ACL flush, the fail-closed identity check (the deploy stops for an identity route with `tailnet_identity_enabled` off) and `bayd` `TimeoutStopSec=960`.

**`bay deploy <env>`**
- **`rebuild.sh`:** quoted labels, `$` un-doubled, rollback with `--skip-release`, restart-loop detection. The build unit limit is now build plus lock timeout (`4800` s by default). Remove any `$` workaround for jobs.
- **Recreated once:** services with `open` or `limits`, `bay-webhook`, databases that set a health `timeout` or `start_period`, and services with `/` in a database password.
- On a build server, a pull-only service starts to follow new images.
- **`log_archive`:** do not run `bay logs --scrub` before this deploy. On Debian 12 and Ubuntu 22.04, check `logs/services/*/.malformed/` for large duplicates. With `compress: false`, expired logs are deleted at the next rotation.
- **`bayd`:** run `bay deploy <env> --tags bayd` for each box env that runs it (the tag runs the role even where `bayd_enabled` is false). Do this before you set an empty `PolicySpec` list, or rely on the box name check or `owner/name` webhook matching. An older `bayd` reads `[]` as the default, so the signature no longer matches. The role now needs Python 3.11 or newer. This rollout also turns on container logs and crash-bundle log tails.

**Contributors to Bay**
- The pre-push hook refuses a new author or committer identity. If it may be public, run `git config --add bay.publicIdentity 'Name <email>'`.

## [3.4.1] - 2026-12-12

### Added
- **Agent-first documentation codegen (`scripts/gen_reference_docs.py`, `make docs-ref`, `make docs-check`).** Compiles [`docs/reference-roles.md`](docs/reference-roles.md) directly from all 6 top-level playbooks and all 33 `roles/*/defaults/main.yml`, compiles [`docs/reference-v3.md`](docs/reference-v3.md) from `src/bayd/server.py` (HTTP routes), `src/bayd/telemetry.py` (Prometheus metrics), `src/bay_cli/v3_mcp.py` (7 native MCP tools), and `src/bay_cli/cli.py` (per-command `--json` support matrix), and generates schema reference tables directly into `bay-toml.md`, `services.md`, `plan.md`, and `deploy-receipt.md`.
- **Agent-ready GitHub Pages bundle (`scripts/build_docs_site.py`).** Static docs builds now emit `llms.txt`, `llms-full.txt`, raw `.md` mirrors (`raw/*.md`, `raw/SKILL.md`), publish all 7 Draft 2020-12 JSON Schemas under `schemas/vX.Y.Z/` and `schemas/latest/`, and rewrite + validate relative repo code links (`../src/...`, `../roles/...`) into GitHub `blob/main/` and `tree/main/` URLs.
- **Read-only `--check` mode on `scripts/gen_alert_docs.py`** and unified `.githooks/pre-commit` sync for alert docs, generated references, `SKILL.md`, and TOC blocks.

### Changed
- **Agent-first documentation overhaul (~9,200 net lines removed).** Deleted 4 obsolete/duplicate docs (`docs/build-strategies.md`, `docs/multi-region.md`, `docs/features.md`, `docs/forward-auth.md`), condensed deep reference pages (`plan.md`, `services.md`, `layout-scenarios.md`, `bay-toml.md`, `build-pipeline.md`, `access-gateways.md`, `tailnet-ingress.md`, `tailnet-naming.md`, `crowdsec.md`, `backups.md`, `alerting.md`) to invariants + direct code links + generated tables, and fixed verified doc-vs-code inconsistencies across `README.md`, `SKILL.md`, `architecture.md`, `security.md`, `v3-migration.md`, `deploy-workflow.md`, `builds.md`, `networking.md`, `reconciler.md`, `rollout-playbook.md`, `host-upgrade.md`, `operations.md`, `debug-agent.md`, `install.md`, `onboarding.md`, `CONTRIBUTING.md`, `SECURITY.md`, and `adr/002-log-archival.md`.

### Fixed
- **Fresh-fleet Debian 13 provisioning defaults.** Added missing fallback defaults for `apt_cache_valid_time` (`3600` in `provision.yml`), `apt_package_state` (`present` in `roles/common/defaults/main.yml` and `roles/nftables/tasks/main.yml`), and `firewall_allowed_tcp_ports` (`[22, 80, 443]`) / `firewall_allowed_udp_ports` (`[]`) in `roles/nftables/defaults/main.yml`.
- **Debian 13 minimal cloud image `cron` dependency.** `roles/cronjobs` now ensures the `cron` package is installed before managing crontabs.
- **CrowdSec firewall bouncer v0.0.38 verification on fresh hosts.** Updated `roles/crowdsec/tasks/main.yml` to accept `chain|set` in the bouncer nftables table check, since v0.0.38 creates chains immediately and sets lazily on first ban.
- **`bay deploy --rig` before `services.yml` exists.** Defaulted `services | default({})` in `roles/git_deploy/tasks/render_image_map.yml`.
- **Bay v3 default Docker network & token env parity.** Changed `bay_spec.compiler` default network from `bay-services` to `services` (matching v2 so `POST /v1/adopt` achieves zero-restart adoption and `bayd` starts containers on the shared bridge network), and added `BAYD_BEARER_TOKEN` / `BAYD_TAILNET_DEVICE` env fallbacks in `bay_cli.v3_control` to match `bay migrate`.

### Upgrade notes
- No breaking changes for existing fleets.
- Run `bay self update` (and `bay skill update` on editable dev checkouts) to refresh local `SKILL.md` copies.

## [3.4.0] - 2026-12-11

### Added
- **Per-release JSON Schema publishing.** Every release now attaches `bay_toml.schema.json` and `bay_fleet.schema.json` to the GitHub Release (`scripts/release.sh`), and the GitHub Pages docs builder (`scripts/build_docs_site.py`, `.github/workflows/docs.yml`) publishes both schemas plus a SHA-256 `manifest.json` under `schemas/vX.Y.Z/` and `schemas/latest/`.
- **Standalone `bay fleet validate [path] [--json]`.** Validates a single `bay.fleet.toml` file with no fleet checkout, inventory, vault, or network access. Exits 0 silently on valid files, prints one `<path>: <message>` line per violation (exit 1) on invalid files, and emits `{"ok", "violations": [{"path", "message", ...}]}` with `--json`. Checks `bay_fleet.schema.json`, `format <= 2`, `default_box`, `resources.*.box`/`port`, and `tailnet.ingress_box`/`cert_domain`.
- **Single-file `unsupported` detection in `bay toml validate --json`.** `bay toml validate --json` now includes `"unsupported": [{"path", "feature"}]`, surfacing single-file schema-valid features that Bay cannot deploy yet before a fleet exists (schema-valid files still return `ok: true` and exit 0).

### Changed
- **Structured violation metadata in `--json` validation.** `bay toml validate --json` and `bay fleet validate --json` now include optional `validator`, `allowed`, and `expected` fields on violations alongside `path` and `message`, so agents and external generators can fix config errors on the first try.

### Upgrade notes
- No breaking changes for existing fleets or human output (`bay toml validate` remains silent on valid files).
- After releasing from a local `main` checkout, run `bay skill update` on operator machines so installed `SKILL.md` files include `bay fleet validate`.

## [3.3.0] - 2026-12-09

### Added
- **Postgres point-in-time restore (PITR).** `[services.<name>.backup]` in bay.toml has four new optional keys: `pitr = "<N>d"` (restore window, 1 to 35 days), `pitr_base_hour` (UTC hour of the daily base backup, default 1), `pitr_owner` (`"uid:gid"` of the spool volume, default `"999:999"`, `"70:70"` for an alpine image) and `pitr_user` (Postgres user of the base backup and the archiver check, default `POSTGRES_USER` from `[env]`, else `postgres`). `pitr` needs `method = "pg_dump"`; the dump backup stays.
- Compile: a service with `pitr` gets a managed volume `<project>-walspool` at `/bay-wal` (no backup of its own) and three server settings appended to its command: `archive_mode=on`, `archive_timeout=300` and `archive_command=cp %p /bay-wal/.%f.tmp && sync /bay-wal/.%f.tmp && mv -f /bay-wal/.%f.tmp /bay-wal/%f && sync /bay-wal`. The command compiles to a list, so the archive command reaches Postgres as one argument.
- Validation refuses `pitr` with another method, on a second service of the project, with a command that does not start Postgres or that sets the archive settings or `wal_level=minimal`, and with a mount that uses `/bay-wal` or the volume name `walspool`.
- **`pitr` needs `backup_enabled: true` on the box env.** Without the backup role nothing ships the WAL and the spool fills the disk. `bay validate` reports an error, `bay plan` stops with a blocker, and the deploy fails before the Postgres container changes.
- `bay plan`: adding or removing `pitr` is its own container step, risk shared, verdict `approve` (Postgres restarts once). Fewer `pitr` days is a shared backup step whose reason says how many days of restore history the next base run deletes. More days or a new base hour stay safe. When `pitr` goes, the unmounted spool volume is a safe step: it stays on the box.
- Backup role, per PITR target, all root-owned:
  - `bay-pitr-ship@<target>.timer`, every 5 minutes: ships the finished WAL files of the spool in restic snapshots of at most 64 files (tag `wal`), deletes each batch only after its own snapshot, retries once after a lock error (after `restic unlock`), and stops starting batches after 20 minutes. Each snapshot carries `cur:<WAL file>@<epoch>`: the WAL file of the last byte Postgres had written at the start of the run. A run with nothing to ship stores a tiny proof snapshot (tag `walproof`) once an hour. A WAL file that stays open from one run to the next (an idle database) is switched out with `pg_switch_wal()`. A failed read of Postgres fails the run. `.tmp` files older than an hour go. The state file has the spool size and the free disk share.
  - `bay-pitr-base@<target>.timer`, daily: `pg_basebackup -Ft -X none -c spread --max-rate 50M --no-manifest` through `restic --stdin-from-command` (tags `base`, `image:`, `pg:`, `walseg:`), under `timeout` inside the container below the unit limit. It then forgets bases older than the window plus one day and WAL older than the window plus two days. The deploy that switches `pitr` on starts the first base at once.
  - `bay-pitr-maintenance@<target>.timer`, weekly prune and check.
  - Repo: `<prefix>/<hostname>/<target>-pitr`, same restic password. S3 key: `backup_pitr_s3_access_key_id` and `backup_pitr_s3_secret_access_key`, default the backup key.
- `bay backup pitr-restore <project> [env] --to <UTC time> [--keep] [--counts]`: proves coverage by WAL position (the first `cur:` tag read at least 10 seconds after `--to` names the last WAL file needed), restores the base and the WAL up to that file into two scratch volumes, checks a gap-free chain on one timeline, and replays it in a scratch Postgres from the image of the base (`recovery_target_timeline=current`), with no network and no port. It checks that the replay ended in the proven WAL file, and warns when the image runs another major version than the base. It checks disk (base, WAL bytes, 2 GiB) and memory first, uses its own restic cache, prints the replay LSN and time (tables and rows with `--counts`), then removes everything unless `--keep`. It never touches the live container, its volumes or the spool.
- Alerts: `backup.pitr_stale` (warn; also for less than 10 % free disk where the spool lies), `backup.pitr_archive_failed` (critical), `backup.pitr_base_failed` (critical). The freshness check watches the three PITR timers and alerts on a base older than 30 hours and on a last good prune older than 9 days; it removes expired scratch volumes.

### Changed
- **`bay approve` ignores run blockers.** A plan that only a dirty fleet, a claim or an older Bay holds can be approved; `bay up` still checks those blockers (exit 41 for a dirty fleet unless `--allow-dirty`).
- **S3 lookup of the backup role.** `secrets.backup_s3_*` first, then a top-level `S3_*` variable, then the shared `secrets.S3_*` (the order of earlier releases); `bay validate` accepts the shared secrets.
- A scratch restore (`bay backup restore --into scratch`, `restore-test`) of a database with `pitr` starts the scratch server with `archive_mode=off`.
- A deploy also waits for a running PITR base backup.
- A deploy that does not run the backup role (a plain `bay deploy`, no `--rig`, no `--tags backup`) fails before the containers change when a `pitr` database has no active `bay-pitr-ship@<target>.timer`: run `bay up` or `bay deploy --rig` first.
- The restic helpers of `backup.sh` moved into a shared include (`_restic_backup.sh.j2`), which also takes more tags (`RESTIC_MORE_TAGS`).

### Removed
- The host-side Postgres WAL helpers of `bayd` (`bayd_pitr_wal_*`, `/usr/local/bin/bay-pg-wal-archive.sh`, `/usr/local/bin/bay-pg-pitr-restore.sh`). They ran `archive_command` on the host, which a Postgres in a container cannot call, so they never worked. The `bayd` role now removes the two scripts from a box.

### Upgrade notes
- Nothing changes for a project without `pitr`.
- To turn it on: set `backup_enabled: true` (with the S3 settings) for the box env, set `pitr` in the `[services.<name>.backup]` table, run `bay plan`, approve the step (Postgres restarts once), then `bay up`. The first base backup starts right after the deploy.
- The shipping run calls `pg_switch_wal()` when Postgres still writes the same WAL file as at the last run (an idle database), so a restore to the latest time works. That needs the `pitr_user` to be a superuser or to have `GRANT EXECUTE ON FUNCTION pg_switch_wal()`; without it the run records `switch_error` in its state file and an idle database cannot be restored to its latest minutes.
- The base backup user (`pitr_user`, else `POSTGRES_USER` from `[env]`, else `postgres`) must be a superuser or have `REPLICATION`. Set `pitr_user` when `POSTGRES_USER` comes from a secret.
- A restore follows one timeline: a promote between the base and `--to` stops it with a clear message.
- Cost: with `pitr = "7d"` a write-heavy database stores about 50 to 80 GB (about 2 to 3 USD a month); each full restore test reads it from S3 once (about 0.09 USD per GB egress). Recovery point: about 10 minutes.
- The `pitr_wal_enabled` and `wal_archive_bucket` fields of the v3 manifest stay, unused, so a `bayd` on a running box still reads its manifests.
- Every machine that runs `bay up` for a project with `pitr` needs this release. An older CLI refuses the keys.
- Removing `pitr` keeps the restic repo `<target>-pitr` and the spool volume. Remove them by hand.

## [3.2.0] - 2026-12-08

### Added
- bay.toml: new optional key `egress_ports = [80, 443, 8080, 8443]` on a `[services.<name>]` with `egress = "public"`. The container may then open new connections only to those tcp ports on public addresses, plus udp and tcp port 53 to the addresses in its own `dns` list. Every other connection from it is logged with the prefix `bay-egress-port: ` (10 a minute). A new tcp connection gets a reset at once, so a page resource on an unlisted port fails fast instead of waiting for a timeout. All other udp (QUIC on 443 too) and icmp are dropped and counted. Do not list port 53: it opens tcp 53 to every public address, and DNS needs no entry. Established traffic stays accepted. The blocked ranges and the `egress_fleet` accepts come first, so private, tailnet and box addresses stay closed. The key is refused without `egress = "public"`, and it is never inherited. The list must hold at least one unique port from 1 to 65535.
- `bay plan`: adding, changing or removing `egress_ports` gives its own `container` step with risk `shared`, so the verdict is `approve`. The step says that `bay up` changes only the box firewall.
- Docs: the egress part of `docs/bay-toml.md` has a new subsection `egress_ports` with the key, the DNS exception, the QUIC note and a probe recipe (with a DNS check) to verify the firewall from inside the container. `docs/plan.md` and `docs/services.md` list the new plan step and the compiled `ports` key.

### Docs
- **Deep reference docs are back.** The docs overhaul that followed the 3.1.0 release deleted long pages and cut the rest to short summaries. These 18 are restored from the 3.1.0 tree under their old paths: `docs/services.md`, `docs/plan.md`, `docs/tailnet-ingress.md`, `docs/tailnet-naming.md`, `docs/access-gateways.md`, `docs/build-pipeline.md`, `docs/build-strategies.md`, `docs/deploy-receipt.md`, `docs/reconciler.md`, `docs/rollout-playbook.md`, `docs/multi-region.md`, `docs/host-upgrade.md`, `docs/crowdsec.md`, `docs/forward-auth.md`, `docs/debug-agent.md`, `docs/performance.md`, `docs/layout-scenarios.md` and `docs/v3-migration.md`.
- The pages that the overhaul shrank (restored from the same tree) (`bay-toml.md` with its full key reference, `backups.md`, `alerting.md`, `install.md`, `onboarding.md`, `features.md`, `design-decisions.md` and both ADRs) have their full text again. The Bay v3 facts that only the short versions held are merged in: `bayd`, multi-signer keys (DD-3 and DD-4), the Postgres WAL PITR helpers, `bay dev`, `bay preview` and `bay mcp`, and the v3 fleet files.
- The new short overview pages (`architecture.md`, `security.md`, `networking.md`, `operations.md`, `builds.md`, `deploy-workflow.md`) and the GitHub Pages site from the overhaul stay. `docs/README.md` lists the short pages first, then a "Deep reference" section with every restored page, then the ADRs. `SKILL.md` is regenerated from it.
- Still removed on purpose: the external Tailscale research and plan (in git history), the rename map, the blind-reader report, and the observability contract page (its exit-path map is `tests/fixtures/rebuild_exit_paths.md`).
- The docs workflow (`.github/workflows/docs.yml`) now runs `scripts/leak-scan.sh` before the site is built, so a leak can never publish to GitHub Pages.

### Upgrade notes
- A box with no `egress_ports` renders the same `bay-egress.conf` as before, byte for byte. Nothing changes for it.
- To turn it on, set `egress_ports` on the egress service, run `bay plan`, approve the step, then run `bay up`. Only the box firewall changes. Bay does not recreate the container, because the key stays out of the container config hash.
- Run the probe from `docs/bay-toml.md` once after the first `bay up`. It includes a DNS check.
- Every machine that runs `bay up` for a project with `egress_ports` needs this release. An older CLI refuses the key as unknown, and it cannot read the compiled `egress.ports`.

## [3.1.0] - 2026-12-07

Adds per-operator multi-signer support (`authorized_signers`) for Bay v3 so each operator workstation keeps its own local Ed25519 signing key without copying private keys across machines.

### Added
- **Multi-signer manifest verification (`bay_spec.signing.verify_manifest_any`):** Verifies signed `HostManifest` payloads against an `authorized_signers` map (`signer_id -> ed25519_public_key_b64`) with automatic fallback to legacy single-key `signing_public_key_b64`.
- **`bayd` multi-signer config & audit trail:** `bayd` loads `[auth.authorized_signers]` from `/etc/bay/bayd.toml`, verifies manifests against all authorized signers, and records `verified_signer` in `plan`, `apply`, `adopt`, and state history. `roles/bayd` renders `bayd_authorized_signers` cleanly into `bayd.toml`.
- **Operator signer key CLI:** Added `bay v3 keys add-signer <name> [--pub <b64> | --generate]`, `bay v3 keys revoke-signer <name>`, and `bay v3 keys list`. Local per-operator private keys live under `.bay-keys/signers/<name>.ed25519.key` (`0600`, automatically added to `.gitignore`), while only public keys are stored in `bay.v3.keys.json`.

### Upgrade notes
- Fully backward-compatible with `v3.0.0` single-key `bayd` installations.
- To enroll a second workstation (e.g. `workstation-2`), generate its key locally on that host, register its public key via `bay v3 keys add-signer workstation-2 --pub <b64>`, and redeploy `--tags bayd` (zero container restarts).

## [3.0.0] - 2026-12-07

Introduces the opt-in **Bay v3** direct-to-box architecture (`bay_spec` typed IR, `bayd` host reconciliation daemon, Ed25519 manifest signing, per-box X25519+AES-256-GCM secrets, declarative Headscale ACL compilation, `bay dev`/`bay preview`, native `bay mcp` server, and a zero-downtime reversible v2-to-v3 box-by-box migration path). Existing Bay v2 fleets remain 100% compatible with zero breaking changes.

### Added
- **Typed IR, Signing, Per-Box Secrets, HA Traefik & Declarative ACLs (`src/bay_spec/`, `mypy --strict`):**
  - Frozen `HostManifest` IR with canonical JSON digests and Ed25519 signing/verification (`bay_spec.signing`).
  - Per-box sealed secret envelopes using X25519 + HKDF-SHA256 + AES-256-GCM bound to box AAD, plus `DualWindowRotation` (`bay_spec.secrets`).
  - Multi-box HA Traefik v3 HTTP dynamic provider compiler supporting `boxes = [...]` and `replicas >= 2` (`bay_spec.traefik`).
  - Declarative Headscale HuJSON ACL compiler and bidirectional half-listing auditor (`bay_spec.acl`).
  - `compile_spec_hash` matching v2 `bay_spec_hash` so running v2 containers adopt with `NoOp` (zero restarts).
- **Host Reconciliation Daemon (`src/bayd/`, `bayd` entrypoint, `mypy --strict`):**
  - Serves `/v1/health`, `/v1/status`, `/v1/plan` (sub-second live dry-run), `/v1/apply` (JSON & NDJSON streaming), `/v1/rollback`, `/v1/adopt`, `/v1/traefik/config`, `/v1/webhook/github`, `/v1/webhook/pull-image` (solving the held-build race via build epochs + circuit breakers + `bay_reconcile.swap`), `/v1/forensics`, `/v1/logs/<service>?scrub=1`, and Prometheus `/metrics` with fail-closed Tailnet/bearer auth.
  - Captures crash `ForensicBundle` diagnostics automatically on failed actions and writes v2-compatible `/var/lib/bay/receipts/<env>.json`.
- **Direct Control Plane, Developer Tooling & Native MCP Server:**
  - `bay v3 plan|up|status|top|rollback|forensics|keys|acl` talking directly to `bayd` (with multiplexed SSH `ControlMaster` fallback).
  - `bay dev` (local compose twin generated from `bay.toml`) and `bay preview up|down <pr>` (ephemeral PR preview manifests with isolated DB/schema and TTL teardown).
  - `bay mcp` — zero-dependency Model Context Protocol JSON-RPC 2.0 stdio server exposing read-only diagnostics and strictly policy-gated `bay_apply`.
- **Zero-Downtime Reversible v2-to-v3 Server Migration (`roles/bayd/`, `bay migrate`, `docs/v3-migration.md`):**
  - Opt-in `roles/bayd` (`bayd_enabled: false` by default) wired into `deploy.yml` with optional Phase-2 Traefik HTTP provider and Postgres continuous WAL PITR scripts; setting `bayd_enabled: false` stops/disables `bayd` cleanly with zero container restarts.
  - `bay migrate preflight|prepare|verify|cutover|rollback|status` proving 100% zero-restart container adoption via read-only `POST /v1/adopt` before allowing box-by-box cutover.

### Upgrade notes
- **Zero breaking changes for existing Bay v2 fleets:** `bayd_enabled` defaults to `false`, so normal `bay up` / `bay deploy` runs behave identically to `v2.30.0`.
- To migrate an existing box to Bay v3 without container downtime, follow `docs/v3-migration.md` (`bay migrate preflight` -> `prepare` -> `bay deploy <env> --tags bayd` -> `bay migrate verify` -> `cutover`).
- After releasing from a local `main` checkout, run `bay skill update` on operator machines so installed agent `SKILL.md` files include the new `bay v3`, `bay migrate`, `bay dev`, `bay preview`, and `bay mcp` verbs.

## [2.30.0] - 2026-12-07

Hardens container swaps, secret rendering, firewall reloads, webhook deploy parity, CLI `--json`/performance consistency, and open-source onboarding.

### Fixed
- **Fail-closed canary swaps (`bay_reconcile`):** `_canary_swap` no longer catches `_CanaryUnhealthy` in its rescue fallback to replace the healthy live container with an unhealthy image. A failed canary now tears down only the canary, keeps the live container serving, and fails the action with status/health diagnostics.
- **Safe `Recreate` with rename-to-rollback (`bay_reconcile`):** Non-canary recreates now stop the running container, rename it to `<name>-bay-rollback`, and restore + start it automatically if `docker create` fails, eliminating the remove-before-create outage window.
- **Locked deploy receipts (`bay_reconcile.receipt`):** Serialized `write_receipt` and `stamp_main` with an exclusive `flock` on `<receipt_dir>/.<env>.lock` to prevent concurrent webhook builds and deploys from losing stamps.
- **Full `run_release` wiring & thread-safe Docker client (`bay_reconcile`):** Release/migration containers now inherit secondary egress networks, DNS, resource limits, and hardening flags; `SdkDockerClient` uses thread-local Docker clients across parallel workers.
- **Webhook rebuild container parity & zero-downtime swaps (`git_deploy`, `container_lifecycle`):** Deploys now persist non-secret service specs to `<stack_dir>/.reconcile-specs/<svc>.json` (`0640`), and `rebuild.sh` delegates both pull and local swaps to `python3 -m bay_reconcile.swap`. Webhook deploys now preserve `cap_drop`, `read_only`, `user`, `entrypoint`, `healthcheck`, `log_driver`/`log_options`, and honor `zero_downtime: true` canary swaps with graceful fallback.
- **Secret exposure & backup hygiene:** Added `no_log: true` to `deploy_stack` service/accessory `.env` renders, `backup` script/repo tasks, and `rebuild.sh` renders; moved Restic/S3 credentials out of `backup.sh`/`maintenance.sh` into shell-quoted `0600` `restic.env`; shell-quoted `BUILD_SECRETS`/`BUILD_ARGS` and moved build secret temp files into `0700` `.secrets/`; added `--single-transaction --quick --routines --triggers` to `mysqldump`.
- **Atomic `nftables` reload:** Replaced `systemd reload nftables` + `systemctl restart docker` + blanket `docker start` of exited containers with atomic `nft -f /etc/nftables.conf`, preserving Docker chains without host-wide container restarts.
- **Exclusive SSH keys (`users`):** `authorized_key` now manages each user's key set exclusively so removed SSH keys are revoked on reprovision.
- **Filter deduplication:** Moved `bay_log_rotation_spec` into top-level `filter_plugins/bay_filters.py` and replaced the 901-line drifted role-local duplicate under `roles/container_lifecycle/filter_plugins/bay_filters.py` with a re-export shim.
- **`bay doctor` webhook probe:** Fixed the 5-argument call to `_probe_webhook_health` (which dropped `services_data` in 2.28.0) so `bay doctor` runs webhook checks cleanly.
- **CI & release hardening:** Fixed `test_framework.sh` silent-pass bug on `ansible-lint` crashes and expanded role checks dynamically to all roles; added full `bay_cli` submodule import check to `test_bootstrap.sh`; updated CI `leak-scan` to scan full PR commit ranges; added `git fetch` behind-check, portable version bumping, and `uv lock --no-upgrade` to `scripts/release.sh`.

### Added
- **Unified `--json` contract:** `bay --json <cmd>` and `bay <cmd> --json` now behave consistently across all verbs; added `--json` to `bay approve`, `bay compile`, `bay import`, and `bay validate`, and standardized `ok: false` on JSON error envelopes.
- **Control-plane speedups & multi-machine improvements:** Eliminated double fleet compilation in `bay up`, cached JSON Schema validators, consolidated `fleetsync.state()` git calls, parallelized multi-env `bay status`, added `mkstemp`+`fsync` atomic file writes, scoped `env_busy` per box while preserving `take_over`, added cross-platform dead-claim detection, fixed `_mitogen_env()` lookup for `uv tool` installs, and added fleet sync checks to `bay vault`.
- **Open-source onboarding improvements:** Added `bay fleet init --scaffold`, a schema-valid v2 `example/bay.fleet.toml` + `example/projects/whoami/bay.toml`, `bay service catalog <id> --toml`, `bay init --local` for local git repos without `origin`, `bay doctor` Galaxy `vendor/` check, and `--version`/`--edge` + `--no-dev --locked` in `bootstrap.sh`.

### Upgrade notes
- Run `bay --fleet <path> deploy <env>` on existing boxes to ship the updated `bay_reconcile` package, `.reconcile-specs/<svc>.json`, and `rebuild.sh` swap delegation. No containers are restarted by this upgrade.
- Boxes with `backup_enabled: true` should run `bay --fleet <path> deploy --rig <env> --tags backup` so `restic.env` is tightened to `0600` and `backup.sh`/`maintenance.sh` drop embedded credentials.

## [2.29.2] - 2026-12-07

### Fixed
- Headscale moves from 0.29.7 to 0.29.8. Headscale 0.29.7 sent every peer in a node's map with the capability version of the receiving node, not the peer's own. Tailscale 1.106 and newer use that version to pick a hybrid WireGuard handshake, so a 1.106 client (seen on Android) could not open a tunnel to any older peer: disco pings answered, no WireGuard handshake completed, and no traffic passed. 0.29.8 sends each peer its own version (headscale PR 3724). No config, route or database change.

### Upgrade notes
- Run `bay --fleet <path> deploy production --tags headscale` on the fleet that hosts Headscale. It recreates only the headscale container. Then reconnect affected 1.106 clients.

## [2.29.1] - 2026-12-02

### Fixed
- `bay plan --remote` was blocked on a box that gets its first log archive (`logs` in `bay.toml`): the plan runs the deploy in check mode, the `group` task there only predicts the `argo-logreaders` group, and the next task failed with `Group argo-logreaders does not exist`. In check mode that task is now skipped while the group is still new; the real deploy creates the group and adds the app user as before. Seen live on the first `logs = "14d"` rollout.

## [2.29.0] - 2026-12-02

The log archive of a service with `logs = "<duration>"` now survives a container recreate, runs once a minute, and has a size cap.

### Fixed
- The archiver timer ran every second (`log_archive_timer_oncalendar: "*:*:0/1"`), so `bay-logarchive@<svc>` started about every 5 seconds and wrote about 70,000 journal lines a day for each service. The default is now `*:*:00`: once a minute, as `docs/services.md` said.
- Lines written after the last archiver run were lost when a deploy removed the container. Every path that removes a container with a log archive now runs the archiver once first, after it stops the container and before it removes it: the reconciler (`bay up`, `bay deploy`), `rebuild.sh` (push deploy, local and pull path, and the rollback of a failed build) and the Ansible deploy. A flush is best effort and never fails the deploy. Its 30 second limit (`log_archive_flush_timeout`) is real and applies to each service on its own, so a deploy that removes several archived containers can wait up to 30 seconds for each of them: the app user cannot kill a root `sudo` child, so the reconciler and `rebuild.sh` queue the archiver (`systemctl start --no-block`) and poll the unit state until it has run or the time is gone. A failure logs one line.
- A push deploy (`rebuild.sh`) now writes the `--- bay: container <name> recreated ... ---` marker into `live.log`, as the Ansible deploy already did. It writes none on the first deploy of a service, when there was no old container.
- The `--- bay: container <name> recreated ... ---` marker of the Ansible deploy never reached `live.log`. The two container id maps used `regex_replace(..., '\\1')`, which gives the text `\1` on ansible-core 2.21, so every map was `{"\1": "\1"}` and the marker task skipped every container. The maps are built without a back-reference now.
- A container with `logs` and no `log_rotation` failed `bay deploy` and `bay plan --remote` in the "Validate log_retention driver compatibility" check (`object of type 'dict' has no attribute 'log_rotation'`). Only containers that set `log_rotation` passed it, so no fleet had met it.

### Added
- `logs_max_size = "<size>"`, a top-level `bay.toml` key. It sets the size cap of the log archive of each container of the project (top level only). `bay validate`, `bay plan`, `bay remove` and `bay up` refuse it when neither the file nor the fleet defaults set `logs`; `bay toml validate` on one file cannot see the fleet and accepts it.
- `logs` now always compiles `max_total_size` into `log_retention`: `"1g"` unless `logs_max_size` says otherwise. Before, there was no cap, and the disk budget check counted only services that set one. The cap is per container; see the upgrade notes for the disk budget.
- The `log_archive` role writes `/etc/sudoers.d/bay-logarchive`: one exact line per archived service that lets the app user run `systemctl start --no-block bay-logarchive@<svc>.service` and nothing else. The flush uses it, because the app user cannot run the archiver script itself. The file is checked with `visudo` before it is installed.

### Upgrade notes
- Move every machine that deploys to 2.29.0. An older CLI compiles `services.yml` without the `max_total_size` cap, and the next `bay up` from that machine would write the capless file back.
- The `log_archive` role does not remove the timers (`bay-logarchive@<svc>.timer`, `bay-logrotate@<svc>.timer`) or the archive directory of a service that left the fleet. After `bay remove` or after dropping `logs`, run `sudo systemctl disable --now bay-logarchive@<svc>.timer bay-logrotate@<svc>.timer` on the box, and delete the directory under `<stack_dir>/logs/services/` when the archive is no longer needed. A timer left on logs `container absent after retry` every minute.
- The sum of the caps of every archived container on a box must stay under `log_retention_budget_fraction` (default 0.30) times `log_retention_disk_bytes`, and a box with any archived container must set `log_retention_disk_bytes` in its group vars (this was already required). With the new 1g default, a box with few archived services and a small `log_retention_disk_bytes` can now fail the check at deploy time: set `logs_max_size` on the project, or raise `log_retention_disk_bytes`. A cap change recreates no container.
- Run `bay deploy <env>` (or `bay up`) on each box with archived services. The deploy re-renders the timer and the sudoers file; the `log_archive` role is in `deploy.yml`, so `bay provision` is not needed. A box that has not had this deploy still archives, but the flush logs `log flush for <svc> failed` and the old behaviour (lines since the last run are lost) applies.
- `bay import` now keeps a legacy `max_total_size` as `logs_max_size` (lower-case size such as `500m`), so a custom cap is not reset to 1g.

## [2.28.0] - 2026-11-28

Plain `bay rollback` no longer moves pushed code back without a word, `bay remove` works for a project with backups or jobs, and the webhook verbs use your `gh` login.

### Changed
- Plain `bay rollback` checks the target image before anything moves. When `<image>:<commit12>` is not on the box and the code would move, it stops and lists the commit tags on the box. Before, it kept the code, moved the config pin back and froze the environment.
- Plain `bay rollback` stops when the box runs code that a push deployed after the last `bay up`. The plan shows a destructive `image` step with the running commit and the target commit. `--force --reason` or `bay approve` goes on. To undo only the last push, use `bay rollback --to <commit>`.
- `bay service add-webhook`, `bay service prune-webhooks` and `bay validate --check-webhook-health` take the GitHub token from the local `gh` login first, then from `github_admin_token` in the vault. The output names the source. Bay never stores the token.
- `bay validate --check-webhook-health` and `bay service prune-webhooks` use the same hook targets as `add-webhook`: the `[webhook]` table and each box's `webhook_domain` in `bay.fleet.toml`.

### Fixed
- `bay remove` no longer blocks on the removed project's own volume backup, database backup or scheduled jobs. Their steps are in the plan, and the deploy removes their timers. The restic repos stay.
- `bay remove` of a project with `tailnet_hosts` still blocks, and now says what clears it: remove `tailnet_hosts`, run `bay up`, then run `bay remove` again.
- `bay validate --check-webhook-health` skipped on every fleet that keeps its webhook settings in `bay.fleet.toml`. It now checks each hook.
- `bay service prune-webhooks --json` printed a table into its JSON output.
- `bay service prune-webhooks --json` deleted the orphan hooks without `--yes`. With `--json` it cannot ask, so it now deletes only with `--yes`, and else stops with exit 1 before any delete.

### Upgrade notes
- Move every machine that deploys to 2.28.0.
- `bay validate --check-webhook-health` can now fail where it skipped before, for a hook that is really missing or broken.
- Run `bay service prune-webhooks <owner>/<repo> --dry-run` first and read the list. A hook of a container on another domain of the fleet now counts as an orphan.
- A script that runs `bay --json service prune-webhooks` to delete hooks must now add `--yes`.
- The `gh` login needs admin rights on the repo to write hooks. If `GH_TOKEN` is set in the shell, `gh` returns that token.
- A script that relied on plain `bay rollback` going on with a missing image must now use `bay rollback --to <commit>`.

## [2.27.0] - 2026-11-27

The first `bay up` of a new build app now works in one run, and a push of code no longer asks for a `bay up`.

### Added
- `bay up` builds the first image of a new build container before it creates the container. The plan shows it as a step of kind `image`, action `create`, risk `safe`. A `remote` build runs on the build server, a `local` build on the box. Bay builds the pinned commit. When the registry already has the moving tag, Bay only adds the image of the pinned commit and does not move the tag.
- `bay service add-webhook <project>` creates or repairs the GitHub push hook, then pings it and reports the answer of the receiver. `--check` only reports. It needs `github_admin_token` in the vault, with write access to webhooks.
- `bay show` has a new status word, `building`: a push is not on the box yet, and no `bay up` is needed.

### Changed
- A new role and database are made before the containers start, when their postgres already runs. A new app no longer starts into auth error 28P01.
- `bay show` judges a pin that is older than WANTED by the settings. After a push that changed code only, it says `building`, then `ok`. `behind` now means that something waits for `bay up`. `bay show --json` has a new key `same_settings`.
- `bay plan` adds a note when a push changed no settings: `bay up` is not needed.
- A pull signal for the image that the container already runs leaves the container alone and logs it. A new image, or a stopped or restarting container, recreates as before.
- `bay up` exits 40 only when it could not build the first image: a `registry` build, or a deploy key that the git host does not know.

### Upgrade notes
- Move every machine that deploys to 2.27.0.
- The build server must have had one full `bay deploy <env>` before `bay up` can build a first image on it.
- A first `bay up` of a build app now lasts as long as a build.
- Run `bay service add-webhook <project>` once per build project that has no push hook. Check that `github_admin_token` can write webhooks: a classic token needs `admin:repo_hook`.
- `bay rollback` is unchanged. Since pushes need no `bay up`, plain rollback returns to the state before the last settings change, and its code can be older than the last good push. To undo only a bad push, use `bay rollback --to <good commit>`.
- The new pull rule reaches a box with the next `bay up` or `bay deploy` of that box, which writes the new build script.

## [2.26.0] - 2026-11-26

Bay now sets the owner of a volume, and `bay init` registers a repo that already has a `bay.toml`.

### Added
- The mount option `owner = "uid"` or `"uid:gid"` of a volume mount is now deployed. On every `bay up` and `bay deploy`, Bay sets the owner of the volume on the box, before the containers start and once more after. It looks at the top directory of the volume. If that has the owner, Bay changes nothing. If not, Bay changes the owner of every file in the volume. It never follows a symbolic link. No hand `chown` on the box is needed for an image that does not run as root.
- The compiled `services.yml` has a new top-level key `volume_owners`. A change of an owner recreates no container.
- `bay plan` shows an owner as a `volume` step. A new volume is `safe`. An owner added or changed on a volume that a container already mounts is `destructive` and needs `bay approve`. A removed owner is `safe`, and Bay leaves the files as they are.
- `bay init` in an app repo that already has a valid `bay.toml` registers the app and leaves the file as it is. The name and the fleet come from the file. The JSON result has a new key `drafted`.

### Changed
- `bay plan` no longer lists a volume `owner` as unsupported.
- Two mounts of one volume with different owners are a compile error. An owner number above 4294967294 is a validation error.

### Upgrade notes
- Move every machine that deploys to 2.26.0 before a `bay.toml` uses `owner`. An older CLI does not know `volume_owners`.
- For an existing volume, add `owner` to the mount, run `bay plan`, approve the `destructive` step, then run `bay up`. Bay changes the owner of every file once. `bay rollback` does not change it back.
- Docker copies the owner of the image path onto an empty volume each time it creates a container. If the image holds the path with another owner, Bay corrects it after the start and prints a warning. Make the image create that path with the same owner, or not at all.
- Not supported: Docker with user namespace remapping, rootless Docker, and volume drivers other than `local`. The deploy stops with an error there.

## [2.25.1] - 2026-11-20

The zot scrub is now a switch, and it is off by default on the s3 driver.

### Changed
- New role variables `zot_scrub_enabled` and `zot_scrub_interval` (default `24h`). The zot config used to hard-code `"scrub": {"enable": true, "interval": "24h"}`, with no way to turn it off. Scrub re-reads every layer of every tag. On the s3 driver each nightly run downloads the whole registry from the bucket, which is paid data-out (one fleet measured 314 GB in 7.4 days, about 90% of its S3 egress cost).
- `zot_scrub_enabled` defaults to `zot_storage_driver != 's3'`: on for the filesystem driver, off for s3. A filesystem fleet sees no change in `config.json`.

### Upgrade notes
- A fleet on the s3 driver loses the scrub on its next deploy of the zot role. Run `bay --fleet <path> deploy production --tags zot`. The config changes, so zot restarts and answers 502 for about a minute while it reads its repositories from S3.
- To keep the scrub on s3, set `zot_scrub_enabled: true` (and `zot_scrub_interval` if you want another interval).

## [2.25.0] - 2026-11-18

Bay now stops the kernel from loading the SCTP module on every box.

### Added
- New provision role `kernel_module_blocklist`. It writes `/etc/modprobe.d/bay-blocklist.conf` (root, mode 0644) with `install <module> /bin/false` and `blacklist <module>` for each module in `kernel_module_blocklist` (default `[sctp]`). With the `install` line, modprobe runs `/bin/false`, so an autoload on `socket()` fails too, also from inside a container. The nginx2root chain (published 2026-11-18) uses nginx RCEs and an unpatched SCTP use-after-free (since kernel v4.15) to get host root. No Bay role needs SCTP.
- The role never unloads a module. If a listed module is already loaded (`/sys/module/<module>` exists), the run prints a warning and does not fail. The module stays loaded until a reboot.
- An empty list removes the file. The role has its own tag, `kernel_module_blocklist`, and also runs with `security`.

### Upgrade notes
- The role is in `provision.yml`, so `bay deploy` does not run it. Apply it on each fleet with `bay --fleet <path> provision production --tags kernel_module_blocklist`. It restarts no service and no container.
- Check a box with `sudo modprobe -n -v sctp`: it prints `install /bin/false`. `lsmod | grep sctp` must print nothing.
- A host that needs SCTP sets `kernel_module_blocklist: []`, or a list without `sctp`.

## [2.24.2] - 2026-11-18

The container monitor no longer sends `container.crash` when a deploy stops a container.

### Fixed
- A deploy stops the old container with SIGTERM. Docker logs `kill signal=15`, `stop` and `die`, and many apps (Node apps often) exit 1 on SIGTERM, so every deploy and every webhook rebuild sent `container.crash` (eu, 2026-11-18). The monitor now also watches the `kill`, `stop` and `oom` events and records each stop request by container id: a `kill` with any signal except a reload signal (SIGHUP, SIGUSR1, SIGUSR2, SIGWINCH), so a custom `STOPSIGNAL` such as SIGQUIT counts too, or a `stop`. A later start of the same id clears the request, so a restarted container that crashes on boot still alerts. A non-zero `die` of the same id within `docker_monitor_planned_stop_grace_seconds` (new, default 30) is a planned stop. It sends no alert, writes no crash row (so no `container.recovered` follows) and logs `Planned stop: <name> (exit N) after <signal>, no alert`.
- An OOM kill is a crash even after a stop request: the `oom` event, or `State.OOMKilled` from `docker inspect` for exit 137. Before, exit 137 never alerted, an OOM kill included.
- A container that exits on its own, with no stop request, alerts as before. Restart-loop detection is unchanged.

### Upgrade notes
- The monitor is a host script from `deploy.yml`. Re-render and restart it on each box with `bay --fleet <path> deploy production --tags monitoring`. No app container is recreated.
- Set `docker_monitor_planned_stop_grace_seconds: 0` to keep the old behaviour. A fleet that raised `container_lifecycle_stop_timeout` above 30 should raise the grace to match.

## [2.24.1] - 2026-11-17

`bay backup restore-test` now compares exact row counts with exact row counts, so it catches a partial loss and no longer flags estimate noise.

### Fixed
- The restore test compared the restored EXACT row counts with the live database's planner ESTIMATES (`pg_class.reltuples`, `n_live_tup`). It caught only an empty or missing table. In production on 2026-11-17, 29 of 137 tables "differed" by estimate noise (a partition with 4,771,855 rows restored against an estimate of 4,175,470), and a partitioned parent showed an estimate of 0 against 82 million restored. The total also counted a partitioned parent and its partitions both. Now each leaf table (regular tables and partitions, not partitioned parents, not views) is counted exactly on both sides. The live side runs after the restore, in one read-only session (`BEGIN READ ONLY ISOLATION LEVEL REPEATABLE READ`, `SET LOCAL statement_timeout`, `ROLLBACK`), one table at a time, never in parallel. A table whose live count times out (`restore_test_count_timeout`, 120 s) falls back to its estimate and is marked `estimate`; a timeout never fails the test by itself.
- Verdict per table: `fail` when the table is missing from the restore, empty there while live has rows, or short of live by more than BOTH `restore_test_max_loss_pct` (1.0) percent AND `restore_test_max_loss_rows` (1000) rows, because rows written after the snapshot explain small gaps. `info` when restored has more rows than live (rows deleted since) or a table is gone from the live database. The test fails when any table fails. An estimate can fail a table only when it is missing or empty in the restore. A partitioned parent is reported as the sum of its partitions, with no verdict of its own, and stays out of the total.
- The report (and `--json`) lists every non-ok table with restored, live, delta and method (`exact` or `estimate`), and carries the snapshot time and the live count time (`live_counted_at`, `live_count_seconds`). The keys `live_estimates` and `empty_but_live_has_rows` are replaced by `live_counts`, `failures`, `non_ok`, `estimated` and `parents`. If the live database cannot be read, the verdict is `unverified` (see Added).

### Added
- A restore test that compared nothing is no longer a pass. When the live database cannot be read, the verdict is `unverified`: `bay backup restore-test` prints a warning and exits `3` (`0` passed, `1` failed, `3` unverified; `--json` has `"ok": false`, `verdict` and `exit_code`). The play still ends well, but it sends the alert `backup.restore_test_failed` (warn) with "unverified" in the text, and `bay backup status` shows the target as `restore_unverified` (or `restore_failed` after a failed test) with the new exit code `4`. Missing, stale and no answer (`1` to `3`) win over it. A new passing test clears it. A kept `bay backup restore --into scratch` does not count.
- The limits are fleet variables with defaults in the backup role: `restore_test_max_loss_pct`, `restore_test_max_loss_rows` and `restore_test_count_timeout`. `bay backup restore-test` takes `--max-loss-pct`, `--max-loss-rows` and `--count-timeout` for one run.

### Upgrade notes
- Nothing to deploy: the playbook runs from the framework checkout. The safety rules of the scratch container are unchanged (no network, name guard, removal, `--no-cache`, expiry labels, alert `backup.restore_test_failed`), and only counts and table names leave the box.
- The test now runs one exact `count(*)` per leaf table on the live database. A table of 82 million rows takes some seconds. The repeatable-read snapshot stays open for the count run and holds back vacuum meanwhile, so run the test off peak on a large database.
- `bay backup status` can now exit `4`. A script that treats any non-zero exit as one problem is unaffected; one that matches the codes `1` to `3` should handle `4`.
- A test that passed before can now fail on a real partial loss. Read the listed tables before you change a limit.

## [2.24.0] - 2026-11-17

A project can back up its own Postgres with `pg_dump`, prove the backup restores in a scratch container, and every box alerts when a backup target stops running. `bay backup status` now says what each box should back up, not only what it has.

### Added
- `[services.<name>.backup]` in `bay.toml`: a `pg_dump` backup of an internal service (`method`, `databases`, `hour`, `keep`, `format`, `max_age_hours`). It compiles to the accessory's `backup:` block, with the schedule in UTC and `clients` (the other containers of the project, which a live restore stops). The default `format` is `custom` (`pg_dump -Fc -Z 0`, file `<name>-<db>.dump`, also with one database): `pg_restore` can then restore with `--clean`, without the production roles, and restic dedups the uncompressed dump. A routed or egress service with a backup is refused. A fleet resource takes `databases`, `format` and `max_age_hours` too (its default `format` stays `plain`). Every pg_dump snapshot carries the restic tag `db:<database>`, and a restore goes into the database the snapshot holds (its tag or its file name), never into `POSTGRES_DB` by default. An older snapshot that records neither holds an unknown database: `latest` never takes it, and it restores only with `--snapshot <id> --database <name>`, with a warning that Bay cannot verify the content.
- `bay backup restore` on a `pg_dump` target restores into a scratch container by default: a new Postgres with the accessory's image, `mem_limit`, `shm_size` and `command`, no network and no port; the rows counted per table and compared with the live estimates. For a plain dump the roles of the live server are made `NOLOGIN` there first, so `OWNER TO` and `GRANT` lines restore. The container is kept for you to read and expires after `restore_keep_hours` (24). Every scratch container carries the label `bay.restore_test.expires`, and the 6-hourly freshness run removes an expired one with its own volume, also after an interrupted test or a reboot. A transient systemd timer still removes a kept one at the exact time. The live database is never touched, no pre-restore backup runs, and the box must have the live database size plus a quarter (at least 1 GiB) free.
- `--into live` restores into the running database and always needs `--yes-stop-clients`. It stops only the clients of the restored database that run on the restore host (and starts them again, also on failure), and names them in the refusal and in the prompt. Client sessions still open after that (autovacuum and extension workers do not count) stop the restore with their names, unless `--terminate-connections` ends them; the restore runs with a `lock_timeout` of 30 s. The pre-restore backup runs only after the clients stopped and the session check passed, so it holds every write up to the restore, and a refused attempt runs no backup. While the clients are stopped, `restore-<target>.lock` in the backup lock dir makes the nightly docker prune skip, a deploy stop and a webhook rebuild refuse the recreate. A live custom-format restore runs `pg_restore --clean --if-exists --single-transaction --exit-on-error`. It puts back the objects of the dump only: an object made after the snapshot stays, while a migrations table goes back to the snapshot. The command says so before its prompt. The lock covers only a live pg_dump restore, not a file or Redis restore, `bay provision` or `bay deploy --rig`. `--database <name>` picks the database of a target that dumps several and must match the database of `--snapshot`; one database stored as `.sql` and later as `.dump` restores from the newest snapshot.
- `bay backup restore-test <env> <target>`: the scratch restore with no prompt, the container always removed, a report of tables and rows (also on the box in `status/<target>.restore-test.json`), exit 0 or 1, `--json`. One test reads the snapshot from S3 once; it is never scheduled. A failed test, and a failed `restore --into scratch`, sends the new alert `backup.restore_test_failed` (warn), not `restore.failed`.
- Freshness check: `bay-backup-freshness.timer` every 6 hours on each box with backups. It sends `backup.missing` (a target has no script or no enabled, active timer) and `backup.stale` (no good run for `max_age_hours`; default 1.25 times the longest gap of the schedule, at least 30), once when the problem starts and then at most once per 24 hours. It reads only local files, systemd and one `docker ps`: no restic and no S3, and it never starts a backup. It also removes expired scratch containers of `bay backup restore`. New alert IDs in `alerts/registry.yml`.
- Each good backup run writes `status/<target>.json` (time, bytes, snapshot ids). The backup role writes `targets.json`, the list of the targets it installed.
- A plan step of kind `backup` for a database backup that is added, changed or removed. A change of only the `backup` block of an accessory is no longer shown as a container `update` (it never recreated the container).
- `shm_size` on a service (size string like `memory`): Docker's `/dev/shm` size (`HostConfig.ShmSize`). A Postgres with the default 64 MB failed queries with SQLSTATE 53100. A service without it keeps its spec hash, so no container is recreated by the upgrade.

### Changed
- `bay backup status` takes the targets each box should have from the fleet config, with the backup role's own rules (`backup-status.yml`), and one read-only probe per box reports script, timer, last good run and next run. A target that was never installed shows as `missing`. Exit codes: 0 fine, 1 missing, 2 stale, 3 a box did not answer. `--json` and `--deep` (the snapshots of every target, one S3 list each) are new.
- `bay backup list <target>` exits 1 when the target is configured but no box has it.
- The backup role removes the timer, script and status files of a target it installed that left the config (a volume set to `backup = false`, a removed backup table). It only removes names its own `targets.json` recorded. The restic repo stays.
- `restore.yml` picks the snapshot by its file: with several databases in one repo, `latest` without `--database` is refused, because the newest snapshot may hold another database.
- The alert host label reads `ansible_facts.hostname` instead of the injected `ansible_hostname`, which ansible-core 2.20 deprecates (the warning showed in every backup script render).

### Fixed
- `bay backup status` showed 0 snapshots and broken rows on a box with good backups. It parsed the coloured ad-hoc output of the whole env: the colour codes pushed the `<host> | CHANGED | rc=0 >>` lines past its filter, so they became rows, every target name kept a colour code (restic then opened a repo that does not exist and counted 0), and every target was asked on every box. `bay backup list` was right all along.
- `bay backup run` ran the backup script as root over `ansible --become`. When that run came first, it left a root-owned restic cache, and every timer run after it (the app user) logged "permission denied" and read the repository index from S3 again, with no cache. Now `bay backup run` starts `bay-backup@<target>.service`, the same unit as the timer, and prints its log. The backup role gives a root-owned cache back to the app user on the next `bay up`.
- Every restic call of `restore.yml` runs with `--no-cache`. They run as root, and the cache under the scripts dir became root-owned.
- Removing a target now also removes its restic cache under the scripts dir and its restore-test report. Before, teardown only removed the cache path of old releases.

### Upgrade notes
- Run `bay up` for each box environment with backups. It installs the freshness timer, writes `targets.json` and starts the status files. Until a box has run the 2.24.0 role, `bay backup status` shows its targets as `no_record` (with `--deep`, the newest snapshot counts as the last good run).
- The first freshness check after the upgrade does not alert stale: with no status file, the clock starts at the later of the timer install and the new `targets.json`. Each target writes its first status file at its next run.
- A database target compiled from `[services.<name>.backup]` is new: its first `bay up` installs the timer, and the first run is at the next scheduled hour, not at once. Run `bay backup run <target> --env <env>` for an earlier first snapshot, then `bay backup restore-test <env> <target>`.
- `bay backup restore` on a `pg_dump` target no longer restores into the live database unless you pass `--into live --yes-stop-clients`. Scripts that call it for a live restore must add both.
- The nightly docker prune learns to skip during a live restore only after `bay deploy <env> --tags cronjobs` (`bay up` does not run that role). Until then, do not run a live restore near the prune hour.
- A pg_dump snapshot made before 2.24.0 with no `-<db>` in its file name has no `db:` tag, so Bay does not know its database. `latest` skips it (the newest 2.24.0 snapshot wins; with none yet, the command names the old ones). Restore one with `--snapshot <id> --database <name>`. Run `bay backup run` once after the upgrade so `latest` has a tagged snapshot.
- Before a live restore, check that nothing else runs that restarts Docker or starts containers (`bay provision`, `bay deploy --rig`): the restore lock does not guard against them.
- Every machine that deploys a fleet should run the same release, as before.

## [2.23.2] - 2026-11-17

Backup targets that were configured but never installed are now installed by the next `bay up`, and a deploy fails when one is still missing. A PostgreSQL restore now restores.

### Fixed
- `bay up` ran the backup role only when its plan had a `backup` step. That step appears once, when a volume backup is added or changed, and `bay up` commits `services.yml` before it touches the box. When that first `bay up` failed, every later plan saw no change, so no later `bay up` installed the backup script or timer. A fleet resource with `backup` (for example a shared postgres) that got a new box never made a step at all. Who was hit: a production box whose first project deploy failed got its volume backups and the shared postgres backup configured but never installed; nothing ran and nothing alerted for almost two weeks. `bay up` now runs the `backup` tag on every run (`UP_DEPLOY_TAGS` is `deploy_stack,backup`). The role is idempotent, does nothing while `backup_enabled` is false, and costs one `restic cat config` per target (one S3 read) and a few seconds per box. A failed `bay up` no longer prints a `bay deploy --tags ...,backup` retry: a second `bay up` is the retry.
- New check after the roles of the deploy (`roles/backup/tasks/verify.yml`, tags `deploy_stack` and `backup`): every backup target of the host must have its script and a timer `bay-backup@<target>.timer` that is enabled and active. A target in `services.yml` that is not installed fails the run with `Backup targets of <host> are configured but not installed: <target> (no script, timer not enabled)`. It runs on `bay up`, a plain `bay deploy`, `--tags deploy_stack` and `--tags backup`. It only reads (`stat` and the systemd unit status), no restic and no S3. In check mode (`bay plan --remote`, `-- --check`) it only warns. The target list comes from the same tasks as the install (`roles/backup/tasks/resolve.yml`, moved out of `main.yml`), so the check and the install cannot disagree.
- `bay backup restore` could not run at all: it started `restore.yml` without the fleet, so Ansible found no group_vars and stopped at the first task (`'app_user' is undefined`). It now passes the fleet like `bay deploy` does.
- A `pg_dump` restore restored nothing. The playbook piped the dump into `docker exec <accessory> psql` without `-i`, so Docker gave psql no input. On a test box the task then failed with exit 141 (restic got a broken pipe) and left a stale restic lock behind, which made the next backup wait 15 minutes for its prune; when the dump fit in the pipe before Docker closed it, psql ran an empty script, exited 0, and the table check after it passed on the untouched database. It now runs `docker exec -i ... psql -X -v ON_ERROR_STOP=1 --single-transaction`. The first failing statement stops the restore and rolls it back, so a restore never leaves a half-applied dump. A plain `pg_dump` has no `DROP` statements: restore into a database that does not hold the dumped objects (an empty accessory, or after you drop the lost tables). Over a database that still holds them, the restore stops at `already exists` and changes nothing. MySQL and Redis restores were not affected.
- `bay backup restore` listed snapshots and ran `restore.yml` on every host of the env. A host without the target failed "Verify snapshot exists" and sent `restore.failed`; a target on several hosts was restored from one host's snapshot id on all of them. The restore now runs only on the host that has the target (`-l <host>`). When several hosts back it up, it stops and lists them; pick one with the new `--host <host>`. A target that no host has stops the command before anything runs.

### Upgrade notes
- The next `bay up` of each box environment runs the backup role on the boxes in scope. It rewrites backup scripts that an older release wrote and installs every configured target that has no timer yet. To see it first: `bay --fleet <path> deploy <env> --tags backup -- --check --diff --log /tmp/backup-check.log`.
- A box with a backup target that is configured but not installed now fails a plain `bay deploy <env>` and a `--tags deploy_stack` run until the target is installed. `bay up` installs it in the same run. Or run `bay --fleet <path> deploy <env> --tags backup`.
- If you ever ran `bay backup restore` for a `pg_dump` target, that restore did nothing. Check the data it was meant to bring back. A failed old restore can leave a stale restic lock; `restic unlock` on the box removes it.
- Every machine that deploys a fleet should run the same release, as before.

## [2.23.1] - 2026-11-17

Traefik now restarts for a new static config after the containers get their new labels, as the 2.23.0 upgrade notes said it did.

### Fixed
- The 2.23.0 upgrade notes and `docs/tailnet-ingress.md` said that `--tags deploy_stack`, `bay up` and a full deploy restart Traefik after the labels change. That was false. The Traefik restart was a handler, and the `log_archive` role runs `meta: flush_handlers` before `deploy_stack` (it needs `daemon-reload` before it starts its timers). A flush runs every pending handler of the play, so Traefik restarted with the new config before the reconciler recreated the containers. Who was hit: a deploy that turned on `traefik_split_entrypoints`. Traefik listened on the tailnet address at once, but no router had `websecure_tailnet` yet, so tailnet clients got 404 for about 20 seconds, until the containers with the new labels came up. Public traffic was not hit. Other static changes (for example `traefik_public_read_timeout`) also restarted early, but with no effect on routing.
- The `traefik` role now marks the restart as pending (`traefik_restart_pending`) instead of notifying a handler. `deploy_stack` restarts Traefik right after the container pass. A run without `deploy_stack` (`--tags traefik`) restarts it at the end of the "Deploy services" play. When the container pass recreated Traefik in the same run (its own labels changed), the new container already has the new config and the restart is skipped, so Traefik restarts once, not twice. A fresh box still gets no restart: `deploy_stack` creates Traefik with the new config. The `log_archive` flush stays, so its systemd units load as before. A test runs `ansible-playbook --list-tasks` for a full run, `--tags deploy_stack` and `--tags traefik` and checks the order, and a play-order check fails when a handler that restarts Traefik can fire at an early flush.

### Upgrade notes
- Nothing to do. The next deploy that changes the Traefik static config restarts Traefik after the container pass.

## [2.23.0] - 2026-11-16

This release adds host names that only the tailnet reaches (`tailnet_hosts`), a firewall guard for the tailnet address, a CPU limit per container (`cpus`) and a certificate expiry alert. It also fixes webhook rebuilds on split hosts, which built other Traefik labels than the deploy.

### Added
- bay.toml: new key `[deploy.<env>] tailnet_hosts`, a list of host names. The main container answers them only on the box's tailnet listener (`websecure_tailnet`); the public listener has no router for them and answers 404. Headscale split DNS sends each name to the box's tailnet address. The router `<service>-tailnet` has the vpn allowlist and gets its certificate with HTTP-01 on the public port 80, so each name needs a public A record to the box. The compile writes the names to `tailnet_domains` in `services.yml`. A name may appear once in the fleet. `mode = "internal"` refuses the key. See `docs/bay-toml.md` and `docs/tailnet-ingress.md` ("Tailnet-only names").
- A tailnet host fails closed at three points. The compile and `bay plan` read the box's plain group_vars and refuse the key unless `traefik_split_entrypoints` and `nftables_tailnet_ip_guard` are a literal true and the box has a `tailnet_ip` in `bay.fleet.toml`. The label filter refuses to build the router without the tailnet listener or the guard flag. The deploy checks the resolved variables and reads the live firewall: it needs `ip daddr <gateway_bind_ip> jump tailnet_dst` in chain `prerouting` and a drop in chain `tailnet_dst`. A guard that is not loaded or protects another address stops it. This check runs first in `git_deploy`, before `rebuild.sh` is rendered, so a failed run never leaves a webhook script that serves a tailnet host with no guard. `bay plan` does not read box facts, but `bay plan --remote` runs the check in check mode, so its box check fails and the plan is blocked.
- Webhook rebuilds make the same live check before the release and before `docker rm` (`sudo -n nft list table inet bay_prerouting`, allowed by one sudoers rule, `/etc/sudoers.d/bay-nft-guard-read`, that the nftables role writes when the guard is on). A missing guard is a failed build (`build.failed`, the circuit breaker counts it), and the old container keeps running. A build server never starts a tailnet service of another box.
- `bay plan`: a new step kind `tailnet_host` (`tailnet_host_added`, `tailnet_host_removed`, the host in `resource`), risk `shared`, so the verdict is `approve`. `bay up` then also deploys the `headscale` and `traefik` tags, and the scope holds `[tailnet] ingress_box` (scope rule 3). Without an `ingress_box` the run deploys every box of the environment. `bay validate` counts tailnet hosts in its duplicate-domain check. The health check after `bay up` lists each tailnet host as skipped and never probes it.
- nftables: an opt-in tailnet address guard, `nftables_tailnet_ip_guard` (default `false`). It adds the chain `tailnet_dst` to `table inet bay_prerouting`: a packet to the box's tailnet address (`gateway_bind_ip`, or `nftables_tailnet_guard_ip`) is dropped unless it comes in on the tailnet interface, `lo` or a Docker bridge (`docker*`, `br-*`, `veth*`). The tailnet interface is `tailscale0` when `access_gateway` is `headscale`; with another gateway, set `nftables_tailnet_guard_iifname` (for example `wg0`), or the role refuses the guard. The role also refuses to turn the guard off, or to move it to another address, while a service of the host has `tailnet_domains`. `--tags nftables` reloads the table when the live guard is missing or protects another address, even when the file did not change. The table reloads alone, with no Docker restart. With the guard off the file is the same, byte for byte.
- Traefik: on a split host with a tailnet address, a new entrypoint `web_tailnet` on port 80 of the tailnet address. It only redirects `http://` to `https://` on `websecure_tailnet`. HTTP-01 challenges still use `web` on the public address. The deploy refuses a container that publishes port 80 or 443 on the tailnet address (`expose` tailnet or gateway) on such a host.
- bay.toml: new key `cpus`, a CPU limit per container, next to `memory`: a number or a plain decimal string (`2`, `1.5`, `"0.5"`), from 0.01 (the Docker minimum) up to 64. It is accepted at the top level, in `[services.<name>]`, in `[deploy.<env>]` (replaces the top-level value, like `memory`) and on a `[resources.*]` entry of `bay.fleet.toml`. Jobs do not take it. The compile writes `cpus` to the entry in `services.yml` (absent when unset). The reconciler sets docker `NanoCpus` (cpus times 1e9) and reads it back, so a change recreates the container with the reason `cpus: 0 -> 2`. Webhook rebuilds pass `--cpus` too. The deploy and a webhook rebuild refuse a value above the box's CPU count (`nproc`) before the old container is removed. `bay plan` shows `changed: cpus`, risk `safe`, like memory. The spec hash of a container without `cpus` is unchanged, so the upgrade recreates nothing.
- Alerts: a daily certificate expiry check on every box (`bay-cert-alert` timer in the `outbound_monitor` role). It reads the certificates in Traefik's ACME stores (`acme.json`, `acme-dns.json`; domain names and the chain only, never the private key) and alerts per certificate: `host.cert_expiry_warn` (warn) under 21 days left, `host.cert_expiry_page` (critical) under 7 days. At most one alert per certificate per day. Only a certificate that a live router serves alerts: Traefik keeps a certificate after its last router is gone and never renews it. The check reads the `Host(...)` rules and `tls.domains` labels of the running containers and the `Host(...)` rules of the Traefik dynamic files (`cert_alert_dynamic_dir`), only when a certificate is due. A due certificate that no router serves goes to the journal, not to an alert. When docker cannot be read, every due certificate alerts. A certificate more than 7 days past its end date is muted for good (usually an orphan). A store that cannot be parsed fails the unit and sends nothing. Variables: `cert_alert_enabled`, `cert_alert_warn_days`, `cert_alert_page_days`, `cert_alert_expired_days`, `cert_alert_acme_files`, `cert_alert_dynamic_dir`. One run reads two local files (plus one `docker ps`, one `docker inspect` and the dynamic files when a certificate is due) and makes no network call except the alert itself.

### Changed
- Traefik labels: on a split host, one predicate (`bay_split_dns_domains`) decides which routers bind `websecure_tailnet`: every router of a service whose names split DNS sends to the tailnet address (`access: vpn`, `vpn_routes`, `tailnet_domains`). The Headscale templates render their records from the same filter, and a test checks that both agree. `vpn_entrypoints` is no longer needed for this; a fleet that sets it renders the same labels. Before, a public service with `vpn_routes` on a split host was sent to the tailnet address by split DNS but had no router there. Measured on a production fleet: the deploy labels of every container on every box are the same, and the Headscale files are the same.

### Fixed
- Webhook rebuilds (`rebuild.sh`) built Traefik labels from their own copy of the config, which had no entrypoint keys. On a split host a rebuilt container lost `websecure_tailnet`, so tailnet clients got 404 until the next deploy. The copy now holds every key of the deploy's `_traefik_config`, and a test keeps them in step. No live box was hit: the only split host had no built service.

### Upgrade notes
- **Every machine that deploys needs 2.23.0** before a fleet uses `tailnet_hosts` or `cpus`. An older CLI refuses the unknown key.
- **Traefik restarts once on a split host** at its next deploy that runs the `traefik` role, to listen on port 80 of the tailnet address (`web_tailnet`). No container is recreated, and the labels do not change. Public sites on that host are down for about one second.
- **To serve a tailnet host**, in this order: (1) create the public A record of the name to the box; (2) set `traefik_split_entrypoints: true`, `traefik_public_bind_ip: "<public IP>"` and `nftables_tailnet_ip_guard: true` in the box's group_vars and commit; (3) `bay deploy <env> --region <box> --tags nftables` and check that `sudo nft list table inet bay_prerouting` has `ip daddr <tailnet IP> jump tailnet_dst` in chain `prerouting`; (4) `bay deploy <env> --region <box> --tags deploy_stack`, which renders the split Traefik config, recreates the containers whose labels change and restarts Traefik last; (5) add `tailnet_hosts`, then `bay plan`, `bay approve`, `bay up --plan-id`.
- **Never turn on `traefik_split_entrypoints` with `--tags traefik` alone** on a box that serves split names. Traefik would listen on the tailnet address before the routers bind it, and tailnet clients get 404 until the next deploy. `--tags deploy_stack`, `bay up` and a full deploy restart Traefik after the labels change, which is safe: a Traefik that does not have `websecure_tailnet` yet keeps the router on `websecure` and logs `EntryPoint doesn't exist`.
- **Split mode does not serve IPv6.** The public entrypoints bind one IPv4 address, so a split host does not answer on its IPv6 address. Remove the AAAA records of its domains before you turn the split on. The deploy prints a warning (not a failure) when the host has a global IPv6 address.
- **The guard needs the tailnet interface.** With `access_gateway: headscale` it is `tailscale0`. With another gateway, set `nftables_tailnet_guard_iifname` in the box's group_vars, or the nftables role refuses the guard.
- **The guard drops tailnet-address traffic from a Docker network with another bridge name** (the Bay egress networks). Those already cannot reach the tailnet.
- **The certificate alert needs a provision run.** The role is in `provision.yml`: run `bay provision <env> --tags outbound_monitor` on each env. Until then nothing changes.
- **`cpus` is opt-in.** Nothing changes until a `bay.toml` sets it; then `bay up` recreates that container once.
- **The app must not trust `Forwarded`.** Traefik overwrites `X-Forwarded-*` and `X-Real-Ip` on every entrypoint, but passes the RFC 7239 `Forwarded` header through as the client sent it.

## [2.22.0] - 2026-11-13

This release lets an egress container load the fleet's own public websites.

### Added
- bay.toml: new key `egress_fleet = "web"` on a `[services.<name>]` with `egress = "public"`. The egress container may then also open new tcp connections to ports 80 and 443 of the public address of every fleet box, its own box too. The addresses are the `ansible_host` (or the inventory name when it is an address) and the `netplan_address` of every inventory host, the same list that feeds the blocked set. Every other port (SSH too), UDP, IPv6, the tailnet, the private ranges, the gateway and the other containers stay closed. The validator refuses the key on a service without `egress`, any value but `"web"`, and the key at the top level or in `[deploy.<env>]`. It is never inherited.
- Compile: the egress entry in `services.yml` gets `fleet: web`. The key is absent when unset, so every compiled `services.yml` stays the same, byte for byte.
- Firewall (`roles/container_lifecycle`): `/etc/nftables.d/bay-egress.conf` gets two accept rules for each flagged container. Chain `from_egress` opens the other boxes (forward hook). Chain `egress_to_host` opens this box's own address (input hook). Both match the container's bridge and its own address, so a client on the same egress network gains nothing. Both run before every drop. The rule for other boxes never sends the request out through the tailnet interface (`tailscale*`), where it would carry a tailnet address that `vpn` routes trust. Only a single public IPv4 address opens. A host name, a network, and a tailnet, private or reserved address are skipped. An address in `bay_egress_blocked_extra` stays closed: the block wins. Without the key the file is the same, byte for byte.
- `bay plan`: adding `egress_fleet` gives a second `container` step with risk `shared`. Its reason names the container and says that it may open tcp 80 and 443 on the public address of every fleet box. So the plan needs `bay approve`. Removing the key gives the same step with risk `safe`. `docs/plan.md` has both rows in the risk table.
- Docs: `docs/bay-toml.md` has a new section "`egress_fleet`: the fleet's own websites": what opens, what stays closed, two side effects to check first, and the verify commands. `docs/services.md` describes `fleet: web`.

### Upgrade notes
- **Nothing changes until a service sets the key.** The compiled `services.yml` and the egress firewall file stay the same, so the upgrade reloads no firewall and recreates no container.
- **To turn it on**, add `egress_fleet = "web"` to the egress service and run `bay plan`, then `bay approve <plan-id> --reason "<why>"`, then `bay up`. The plan shows `changed: egress` and the step `egress_fleet = "web" added: <container> may open tcp 80 and 443 on the public address of every fleet box, its own box too; bay up opens the box firewall for it, without a recreate`. `bay up` loads the new rules. The container is not recreated.
- **Check two side effects first.** Another box sees the requests from this box's public address, and the CrowdSec allowlist of the fleet's own addresses never bans it. Keep box addresses out of `vpn_allowed_ips` and every app allowlist. On its own box, Traefik sees the container's private address (in `bay_egress_subnet_pool`) as the client. `vpn` routes stay 403, but an app that trusts private client addresses would serve the crawler as an internal user.
- **Do not set the key on a box that routes fleet addresses through another overlay or VPN interface** (one not named `tailscale*`). The request would then arrive from an address that `vpn` routes may trust.
- **Behind a cloud 1:1 NAT** (the public address is not on the box's own interface), the crawler cannot reach its own box. The rules fail closed there. The other boxes still answer.
- **A new box opens at the next `bay up`** on the egress container's box, like the blocked set.

## [2.21.0] - 2026-11-13

This release gives the Zot registry longer request time limits and adds pull-only registry accounts. It also stops a verbose run from printing the registry admin password.

### Added
- Zot: new variables `zot_http_read_timeout` and `zot_http_write_timeout` (role `zot`, default `"30m"`). They render `http.readTimeout` and `http.writeTimeout` in `config.json`. Zot's own default is 60s, an absolute limit for the whole request or response body. A layer upload that still streamed at 60s was cut: zot logged `i/o timeout` and the proxy answered 502. A large pull on a slow link was cut the same way. `""` renders nothing (zot's 60s). `"0s"` turns a limit off. The deploy refuses a value that is not a Go duration. The keys need zot v2.1.17 or later; the role pins v2.1.22.
- Zot: new variable `zot_pull_users` (role `zot`, default `[]`), a list of `username` and `password`. Each entry is an htpasswd account that can only read (pull) every repository. The `docker_registries` entry for `zot_domain` stays the only account that can push and delete. With at least one entry, `config.json` gets `http.accessControl`: `read` on `**` for the pull accounts, and every action for the admin through `adminPolicy`. With the list empty the block is absent and zot has one account, as before. The deploy refuses an entry without a username or a password, a username that does not match `^[a-z0-9][a-z0-9._-]{0,62}$`, a duplicate, and the admin username. A machine logs in with `docker login <zot_domain> -u <username>`. A pull account cannot write a buildx registry cache (`git_deploy_registry_cache`).
- Traefik: new variable `traefik_public_read_timeout` (role `traefik`, default `""`). It sets the request read limit of the public `websecure` entrypoint, with and without `traefik_split_entrypoints`. It applies to every router on that host. Set it only on the host that serves the registry, when machines push over the public address. Empty renders nothing, so `traefik.yml` is unchanged and Traefik keeps its 60s default. The deploy refuses a value that is not whole seconds or a Go duration.
- Docs: `docs/build-strategies.md` has a new section "Registry accounts and time limits". `docs/build-pipeline.md` has a troubleshooting entry for a push that fails at exactly 60 seconds.

### Changed
- Zot: `htpasswd` now holds the admin line plus one line per pull account. It still changes only when something changed. The role verifies each account with `htpasswd -iv` (password on stdin), and a read-only probe compares the user names in the file with the wanted names. When either check fails, the role writes the whole file again and restarts zot. So a removed pull account and an unknown line added by hand also disappear. Both probes run in check mode too.

### Fixed
- Zot: the task that reads the admin account from `docker_registries` had no `no_log`, so a run with `-v` printed the registry admin password. It now has `no_log: true`.

### Upgrade notes
- **Zot restarts once.** The first run that applies the `zot` role on the registry host after the upgrade writes the two new time limits into `config.json` and restarts zot. That is `bay up` on that env, or a `bay deploy` that runs the rig roles. Other regions pull from this registry, so run the registry host's env first, or run `bay deploy <env> --tags zot` there before the others. To keep zot's old 60s limits and skip the restart, set both `zot_http_read_timeout` and `zot_http_write_timeout` to `""`.
- **Pull accounts are opt-in.** Put each password in the vault, add `zot_pull_users` to the group_vars of the registry host, and run `bay deploy <env> --tags zot`. The role rewrites `htpasswd` and `config.json` and restarts zot once. A deployment host can use a pull account through its own `docker_registries` entry for `zot_domain`. The registry host and the build server must keep the admin entry.
- **The public entrypoint limit is opt-in.** Nothing changes until you set `traefik_public_read_timeout`. When machines push to the registry over its public address, set it (for example `"30m"`) on the registry host and run `bay deploy <env> --tags traefik`. Traefik restarts once.

## [2.20.0] - 2026-11-12

This release closes the Headscale admin API to every client outside a short allowlist (loopback by default), makes Headscale log the real client IP, and makes a dry run validate a new ACL policy. Traefik no longer logs a missing middleware at start for each tailnet route. It also fixes six smaller findings: a stale `docker` group on the debug user, a nightly prune that deleted volumes, a dry run that failed on a new timer, a sidecar that ignored SIGTERM, an always-changed buildkit task, and a new validator warning.

### Added
- `bay validate` warns when a tag in `headscale_acl_policy.tagOwners` has more than one owner, an owner that is a `group:` or an `autogroup:*`, or the owner `*`. The warning names the tag and says: every owner can enrol a node with that tag and so gets every grant of the tag. It never fails the run. See `docs/tailnet-naming.md`.
- New variable `docker_prune_volumes` (see Fixed).

### Changed
- Headscale admin API: new variable `headscale_admin_api_allowed_ips` (access_gateway defaults, default `["127.0.0.1/32", "::1/128"]`). The `headscale-admin` router (`/api`, `/swagger`) no longer uses `vpn-chain`. It uses `public-chain`, the headers and compression of the main Headscale router, plus its own IP allowlist `headscale-admin-allow` from the new variable. In 2.19.0 and 2.19.1 every tailnet node reached the admin API, also the nodes of an external tenant, and an API key was the only guard there. Now every client outside the list gets 403, tailnet nodes included. Nothing in Bay needs the path: `bay gateway` and registration use `docker exec` on the control host, and the identity sidecar uses the docker network. `headscale_admin_api_public: true` still opens the API to everyone and adds no label.
- Headscale admin API: the deploy stops when `headscale_admin_api_allowed_ips` is empty, is not a list, or holds a value that is not an IP or a CIDR. Traefik drops a router whose allowlist it cannot parse.
- Headscale admin API, fail-safe: while the API is closed, the main Headscale router leaves out the admin paths (``Host(`<domain>`) && !PathPrefix(`/api`) && !PathPrefix(`/swagger`)``). If the `headscale-admin` router is ever dropped, `/api` and `/swagger` get 404. Before, they fell through to the public main router. With `headscale_admin_api_public: true` the main rule stays ``Host(`<domain>`)``. The admin router keeps priority 1000, which is still above the length of the longer main rule.
- Headscale: `config.yaml` now has `trusted_proxies` when Traefik fronts Headscale. New variable `headscale_trusted_proxies` (role `headscale`). Its default is computed on each run: the gateway of `traefik_docker_network`, read with `docker network inspect`, as a `/32` (a `/128` for an IPv6 gateway). Traefik runs with host networking, so it reaches the container from that address. Before, Headscale logged the gateway for every request, not the client. Only the gateway is trusted, not the subnet, so another container on the network cannot set the headers. The key and its rules are those of Headscale 0.29.7: prefixes only, `0.0.0.0/0` and `::/0` refused. The role stops on a bare IP or a `/0`, because Headscale would crash-loop. `[]` turns it off. The role creates the docker network before it reads it, so a fresh host gets the key on its first deploy.
- Headscale: both headscale routers now remove a `True-Client-IP` header sent by the client (new middleware `headscale-client-ip`). Headscale reads that header before `X-Real-IP` and `X-Forwarded-For`, and Traefik passes it through, so with `trusted_proxies` a client could otherwise choose the IP Headscale logs. Traefik already replaces `X-Real-IP` and `X-Forwarded-For`.
- Headscale admin API, docs: `docs/tailnet-ingress.md` renames the section to "The Headscale admin API is closed" and shows how to open the API for one device. `docs/access-gateways.md`, `docs/multi-region.md`, `docs/tailnet-naming.md`, the `headscale` role defaults header and the `bay gateway apikey` hints say the same. The 2.19.0 text that said the API answers over the tailnet is gone.

### Fixed
- Traefik: at each start, Traefik logged `middleware "vpn-only@docker" does not exist` once for each tailnet route (`<route>-tailnet@file`). The route file is loaded by the file provider, and the file provider was ready before the docker provider had read the `vpn-only` label on the traefik container. The routes worked a second later. The route file now defines its own copy of the allowlist, and each route names it as `vpn-only@file`. The docker-label routers keep `vpn-only` and `vpn-chain` as before. Both copies read `vpn_allowed_ips` with the same default, and a test renders both and compares the ranges.
- Access gateway: the task that adds the Headscale tailnet range to `vpn_allowed_ips` is now tagged `always`. Before, `bay deploy <env> --tags traefik` skipped it, so the route file could get a shorter list than the label. It only sets a fact.
- Headscale ACL: a dry run (`-- --check`) now validates a new `headscale_acl_policy` and fails on an invalid one. Before, check mode skipped "Check headscale container is running", then printed "SKIPPING ACL validation, the headscale container is not running", which was false, and the policy was first validated in the real run. The container probe, the staging write, `headscale policy check` and the removal of the staged file now run in check mode too (`check_mode: false`). They only read, or write the hidden staged file that the dry run removes again, also when the check fails. The install of the policy stays skipped in check mode. On a host where the container does not run, the dry run stages nothing and the warning is now true.
- Debug agent: the `debugbot` account kept its membership of the `docker` group on a host that an older Bay version provisioned. The group is root-equivalent. The role only ever added groups (`append: true`), so it never took the membership away. With `debug_agent_docker_access: false` the role now reads `id -nG` and runs `gpasswd -d <user> docker` when the account is a member. The step is idempotent. The primary group and the other groups stay. It runs in check mode as a read only and skips the removal. `docs/debug-agent.md` says so.
- Cron jobs: the nightly or weekly `docker system prune -af --volumes` deleted every volume that no container used at that moment. The data volume of a service whose deploy failed shortly before is such a volume. New variable `docker_prune_volumes` (default `false`). Without it the job runs `docker system prune -af`. The cost: an anonymous volume of a removed container stays on disk, a small leak. Set `docker_prune_volumes: true` to get the old command back. The comments in `roles/cronjobs` and the docs that quoted `--volumes` say the same.
- Dry runs: `bay provision <env> --tags outbound_monitor -- --check` failed on a host that had no `bay-reboot-alert.timer` yet, with `Could not find the requested service`. Check mode writes no unit file, so the systemd module could not find the unit. The enable and the disable tasks of the three timers of `outbound_monitor` (outbound check, disk alert, reboot alert) now skip in check mode when the task that writes their unit file reports `changed`. The same flaw was in the backup timers and the maintenance timers (`backup`), the trigger watchdog timer (`git_deploy`) and the CrowdSec data refresh timer (`crowdsec`). They follow the same rule. A real run is not affected.
- Tailnet identity: the `tailnet-identity` sidecar ignored SIGTERM. The server is PID 1 in its container, Linux does not apply the default SIGTERM action to PID 1, so `docker stop` waited 30 s and then killed it. The server now handles SIGTERM and SIGINT, stops listening and exits 0. A test starts it as PID 1 of a fresh PID namespace and checks that SIGTERM ends it in under 3 s.
- Build server: the task `Apply memory limit to the bay buildx container` (and `Apply memory limit to builder container` for local builds) had `changed_when: rc == 0`. `docker update` exits 0 also when nothing moves, so the task said `changed` on every deploy. It now reads memory and swap of the container before and after, and reports `changed` only when they differ. See Upgrade notes for the part that is not a bug.

### Upgrade notes
- Apply on existing hosts, in this order. Run each command against the fleet of that env.
  1. Check your own Headscale API clients first (see "Headscale admin API" below). A client that calls `/api/...` over the tailnet gets 403 after step 3.
  2. `bay provision <env> --tags agent-debug` on each host with `debug_agent_enabled: true`. No container is touched.
  3. `bay deploy <env> --tags headscale` on the env that runs Headscale. **Recreates `headscale`** once; every node reconnects once.
  4. `bay deploy <env> --tags tailnet_identity` on the control and ingress env. **Recreates `tailnet-identity`** (new image); requests with `identity_inject` fail for a few seconds.
  5. `bay deploy <env> --tags traefik` on the ingress env. Rewrites `dynamic/tailnet-proxies.yml`; no container is recreated.
  6. `bay deploy <env> --tags cronjobs` on each env. Rewrites one cron line; no container is touched.
  7. Optional: `bay deploy <env> --tags git_deploy` on each env with builds, for the new buildkit memory reporting. No container is recreated.
  No other container is recreated by this release. The dry-run and validator changes need no command.
- Headscale (admin API allowlist, `trusted_proxies`, `True-Client-IP` strip): run `bay deploy <env> --tags headscale` against the fleet that runs Headscale. The router labels change, so the `headscale` container is recreated once and every node reconnects once. This happens also with `headscale_admin_api_public: true`, because the main router gets the `headscale-client-ip` middleware. The same run renders `trusted_proxies` into `config.yaml` before the recreate, so there is no second restart. No other container is recreated. A plain `bay up` of the control box env also recreates the container for the labels, but it does not render `config.yaml`; run `--tags headscale` for `trusted_proxies` (one more restart).
- Headscale `trusted_proxies`: after the deploy, `docker logs headscale` shows client IPs in the request lines instead of the docker gateway. If a line still shows the gateway, compare `headscale_trusted_proxies` with `docker network inspect <network>`.
- Headscale admin API: check your own API clients first. A client that calls `/api/...` over the tailnet gets 403 after the deploy. Add the tailnet IP of its device to `headscale_admin_api_allowed_ips` as a `/32`, and keep the loopback entries. `docs/tailnet-ingress.md` has the steps.
- Headscale ACL dry run: nothing to run. The next `bay deploy <env> --tags headscale -- --check` validates the policy. A dry run now writes `/opt/headscale/config/.policy.hujson.staged` for a moment and removes it. No container is recreated.
- Traefik start noise: run `bay deploy <env> --tags traefik` on the ingress box (or the next `bay up` of that box env). It rewrites `dynamic/tailnet-proxies.yml`, and Traefik reloads the file without a restart. No container is recreated: no label changes.
- Tailnet identity: run `bay deploy <env> --tags tailnet_identity` on the control and ingress env. The build context changed, so the role rebuilds the image, and the reconciler **recreates the `tailnet-identity` sidecar** (and only that container). Requests that use `identity_inject` fail for a few seconds while it restarts. Later stops are fast. A plain `bay up` of that box env does the same as a recreate step.
- Debug agent: the role is in `provision.yml` (tags `users` and `agent-debug`). Run `bay provision <env> --tags agent-debug` on each existing host that has `debug_agent_enabled: true`. No container is touched. An SSH session that the account already has keeps its old groups until it logs in again.
- Cron jobs: the role is in `deploy.yml` and is a rig role. Run `bay deploy <env> --tags cronjobs`. It rewrites one cron line. No container is touched. A fleet that wants `--volumes` back sets `docker_prune_volumes: true` in group_vars.
- Build server: run `bay deploy <env> --tags git_deploy` to see the new reporting. No container is recreated. Fleets that share one build server share one buildkit container, so they share one memory cap. If two such fleets set different values of `git_deploy_buildkit_memory_max`, each deploy resets the cap that the other fleet set. The task also sets swap equal to memory, which turns container swap off. A fleet that pins memory and swap by hand sets `git_deploy_buildkit_memory_max: ""` at the `all` scope, and every other fleet on that build server must set the same value. `docs/services.md` says so.
- Dry runs: nothing to apply. The change is in the task files. `outbound_monitor` and `crowdsec` are in `provision.yml`, `backup` and `git_deploy` are in `deploy.yml`.
- Validator: nothing to run. Run `bay validate` and read the new warning, if any.

## [2.19.1] - 2026-11-11

### Fixed
- `bay deploy --log <file>` and `bay provision --log <file>` crashed at start with `ModuleNotFoundError: No module named 'click'`. This was so from 2.19.0 on a machine installed with `uv tool install`. Newer Typer carries Click inside itself and does not install a top-level `click`. The tests did not see it, because the test environment has `click` through its dev dependencies. The crash came before the run began, so no box was touched and nothing was deployed or provisioned. The same import sat in an error path of `bay up --json` and `bay rollback --json`, which hit it only on an unexpected error. Bay now gets the exit and error classes through Typer and no longer imports `click`. A new test bans `import click` in `src/` and runs the `--log` summary with `click` unimportable.
- Without `--log`, `bay deploy` and `bay provision` were not affected.

## [2.19.0] - 2026-11-11

This release adds three things. Hosts alert when a reboot stays pending. The Headscale admin API is closed to the internet, and a box in another region registers through the control host over SSH. `bay host upgrade` upgrades the OS packages of one box, and `bay deploy --tags tailnet_identity` rotates the sidecar key alone.

### Added
- Reboot alert: new alert `host.reboot_pending` (level `warn`, on by default). A daily timer, `bay-reboot-alert.timer`, checks `/var/run/reboot-required`. `unattended-upgrades` installs a kernel update but never reboots, so a host could run for months on an old kernel with no word to anyone. When the file is older than the threshold, the alert names the host, the days pending, the first five packages from `/var/run/reboot-required.pkgs`, and the running kernel against the newest installed one.
- Reboot alert: new `outbound_monitor` variables: `reboot_alert_enabled` (default `true`), `reboot_alert_threshold_days` (default `7`) and `reboot_alert_repeat_days` (default `7`). The first alert comes when the file reaches the threshold. After that, one reminder per repeat interval while it stays pending. The age counts from the first time the probe saw the file, so a later package that rewrites the file does not restart the clock. The state (`first_seen` and `last_alert`) is kept in `/var/lib/bay-outbound-check/reboot-alert.state`, and it is cleared when the file is gone. Set `reboot_alert_enabled: false` to stop and mask the timer.
- Reboot alert, docs: `docs/alerting.md` has a new section "Pending reboot alert".
- Headscale admin API: new variable `headscale_admin_api_public` (default `false`). A second Traefik router on the Headscale host name takes `PathPrefix(/api)` and `PathPrefix(/swagger)` and sends them through `vpn-chain`, the chain of every `access: vpn` service. The REST API and the Swagger page answer only to `vpn_allowed_ips` (loopback and the tailnet range). From the internet they answer 403. The router has priority 1000, above the main Headscale router, whose priority is the length of its rule. Under `traefik_split_entrypoints` it also binds `websecure_tailnet`. The tailscale protocol paths stay public: `/ts2021`, `/key`, `/register/...`, `/auth/...`, `/oidc/callback`, `/verify`, `/derp`, `/bootstrap-dns`, `/machine/ping-response`, `/apple`, `/windows`, `/health`, `/version`. A test checks this list against Headscale 0.29.7. `true` keeps the old behaviour and adds no label.
- Headscale admin API: `bay gateway apikey list` shows the ID, prefix, expiry and creation time of every API key. `bay gateway apikey expire <prefix-or-id>` expires one key. It takes the prefix as `list` prints it (`hskey-api-<prefix>-***`), the bare prefix or the ID. Both run the Headscale CLI in the container on the control host, like every other `bay gateway` verb.
- Headscale admin API: new variable `headscale_register_via_api` (default `false`, role `tailscale_register`). `true` keeps the old API registration path for a fleet whose deploy machine cannot reach the control host over SSH.
- Host upgrade: `bay host upgrade <env> --box <box> [--reboot] [--json] [--log <file>]` upgrades the OS packages of one box. It runs `apt-get dist-upgrade` (keeping local config files) in a detached systemd unit, `bay-host-upgrade`, so a dropped SSH session does not stop it, then `dpkg --configure -a` (with one repair pass when apt fails, see below). It checks Docker, every container that ran before (healthy where it has a healthcheck), nftables and the Bay tables, Docker's chains, one published port, CrowdSec, the bouncer and tailscale. A container that is `restarting`, or whose restart count grew during the wait, fails the run (`container_restarts`), and its last log lines are printed: after a cold boot, Traefik looped until tailscaled had its address. Where tailscale is installed, `tailscale ip -4` must give an address. A failed check fails the run with its name. `--reboot` reboots when a reboot is needed and waits for the box. Without it, the command says that a reboot is pending. `-- --check` changes nothing on the box. It writes no receipt and no lock record. See `docs/host-upgrade.md`.
- Host upgrade: the upgrade refuses to start while a `bay up` holds a claim on the box env (`env_busy`, exit 43), while the box holds the deploy lock (`box_locked`, exit 43), or while an earlier upgrade unit still runs (`upgrade_running`, exit 43). It holds the deploy lock while it runs and touches it at each poll round.
- Host upgrade: when `apt-get dist-upgrade` exits with an error, the run does not fail yet. It runs one repair pass: it waits up to `host_upgrade_crowdsec_wait` (60 s) until `cscli lapi status` answers (when CrowdSec is installed), runs `dpkg --configure -a`, then `apt-get -f install -y` and one more `dist-upgrade` with the same flags, in the same detached unit and the same log. The apt step fails only when that pass fails or `dpkg --audit` still lists a package. The result has `apt_repair`, `apt_first_rc`, `apt_rc` and `dpkg_audit`. A live trial needed it: the postinst of `crowdsec-firewall-bouncer-nftables` started the bouncer while CrowdSec restarted, and apt exited 100 on an upgrade of 78 packages.
- Host upgrade: once the apt unit started, the firewall repair and the checks always run, also when the apt step failed. The result always has `checks` and `containers.after`. The run still fails, and `failed_task` names the apt step. The deploy lock is released on every path.
- Host upgrade: `--reboot` never reboots when the apt step failed or `dpkg --audit` is not empty. `reboot_note` in the result says why.
- `bay deploy`, `bay provision` and `bay host upgrade` with `--log <file>` and no `--json` end with a short summary on the terminal: the result word (`ok` or `FAILED`), the PLAY RECAP counts per host (ok, changed, failed, and unreachable when not 0) and the log path. `bay host upgrade` adds its key facts: packages upgraded, a repair pass, a pending or done reboot, the checks. Before, the terminal showed only the `fleet:` line, also for a failed run. `bay up` does not change.
- Host upgrade: an upgrade of the `nftables` package flushes the whole ruleset (`ExecStop=nft flush ruleset`), Docker's rules included. When the package was upgraded, when `nftables.service` started again, or when a Docker chain is missing, the upgrade loads `/etc/nftables.conf` again, then restarts Docker, then the CrowdSec bouncer.

### Changed
- Headscale admin API: `tailscale_register` no longer calls the public REST API for a box outside the control region. It delegates to the control host, the first host of the inventory group named by `headscale_control_region`, and runs `docker exec headscale headscale ...` there as root: create the user, list users as JSON, make a 5-minute pre-auth key as JSON. The box then runs `tailscale up` with the key. No API key is needed. The deploy stops with a message that says what to do when the control host is not in the inventory, does not answer over SSH, or does not run Headscale. In check mode nothing runs, as before.
- Headscale admin API: on the API path (`headscale_register_via_api: true`), a 403 from Traefik stops the deploy with a message that names `headscale_admin_api_public`.
- Headscale admin API: `bay gateway apikey` says that Bay does not need the key. The next steps of `bay region add` no longer name `headscale_api_key`; they say to check SSH access to the control host. Docs: `docs/tailnet-ingress.md` has a new section "The Headscale admin API is tailnet-only". `docs/multi-region.md` has "Registration and the admin API" and new troubleshooting lines. `docs/access-gateways.md` and the `headscale` role defaults header say the same.
- Headscale admin API, limit: a deploy machine with no SSH to the control host cannot enrol a box of another region, unless the fleet opts back in with `headscale_register_via_api: true`, `headscale_admin_api_public: true` and `headscale_api_key` in the vault.
- Host upgrade: `deploy.yml` and `provision.yml` start with a guard: they stop before any role touches the box while a host upgrade runs on it (a fresh lock of kind `host_upgrade`, or the unit `bay-host-upgrade` active). Before, a deploy died on the apt lock half way.
- Host upgrade: the `deploy_stack` lock message says when a host upgrade holds the lock.
- Tailnet identity: `bay deploy <env> --tags tailnet_identity` now rotates the sidecar's Headscale API key alone. When the run does not include `deploy_stack`, the role reconciles only the `tailnet-identity` container on the control host (`container_lifecycle_only`, no orphan removal, no receipt), as the headscale role does for its container. The env file is in the sidecar's config hash, so a new key recreates it and an unchanged key is a no-op. No other container is touched. The role then waits until `/healthz` answers, and with the `api` source it checks the key against Headscale from inside the sidecar and fails the run unless the answer is `200`. Before, a rotation needed `--tags tailnet_identity,deploy_stack`, which reconciles every container on the box. Steps: `docs/tailnet-ingress.md`, "Rotating the sidecar's API key".
- `bay deploy` and `bay provision` take `--log <file>`, with the meaning it has for `bay up`. Progress and the Ansible output go to the file, and the terminal gets only the end summary. It works before or after the environment name. All of `bay up`, `bay plan`, `bay remove`, `bay host upgrade`, `bay deploy` and `bay provision` now use one implementation of the redirect (`bay_cli.commands.output`), and one help text.

### Fixed
- `bay deploy` and `bay up` printed "This deploy changed no containers" after a run that had recreated containers. The reconciler runs once per pass, and a run can have several passes on one host: the narrow headscale, tailnet-identity and webhook passes, then `deploy_stack`. Each pass wrote the same report file, so the last pass replaced the others. Each pass now writes its own file (`<host>.<pass>.json`) and the summary merges them all. When a report file is unreadable, the summary prints no "changed" or "no containers" line and shows every service in one list.
- `bay deploy -- --check` pushed the local fleet commits before the dry run. A dry run (`--check` or `-C` after `--`) now pushes nothing. It still fetches, fast-forwards a fleet that is behind, and refuses a diverged fleet, an unreachable remote and uncommitted files, as a real run does. It prints one note that the local fleet commits were not pushed because this is a dry run. `bay provision` follows the same rule.
- `bay gateway apikey` printed help text around the key, and the key twice, when stdout was not a terminal. `bay gateway apikey | bay vault set ...` was not safe. Now stdout carries only the key and one newline, once, in every mode (also with `--json`). The header, the hints, the fleet line and every error go to stderr. `bay gateway key` and `bay gateway enroll` follow the same rule: on a pipe, stdout is the pre-auth key and the join command with a `<key>` placeholder goes to stderr. `bay --json gateway enroll` keeps its JSON document. On a terminal nothing changes: the key shows in the alternate screen. `docs/tailnet-ingress.md` rotates the sidecar key with the pipe.

### Upgrade notes
- Reboot alert: the probe is part of the `outbound_monitor` role, and that role runs from `provision.yml` only. A deploy does not install it. On each existing host, run `bay provision <env> --tags outbound_monitor`. A host that is not re-provisioned has no check and sends no alert.
- Reboot alert: expect one alert per host that has had a pending reboot for 7 days or more, on the first run after the install.
- Reboot alert: Bay does not reboot hosts. Reboot at a quiet time, one box at a time.
- Headscale admin API: run `bay deploy <env> --tags headscale` against the fleet that runs Headscale. The headscale role reconciles the `headscale` container alone. The new router labels change its spec, so the container is recreated once and every node reconnects once. A plain `bay up` of the control box env does the same and shows it as a `headscale` recreate step. A fleet that sets `headscale_admin_api_public: true` before the deploy keeps its labels, and its container is not recreated.
- Headscale admin API: check your own API clients first. A script or tool that calls `https://<headscale_domain>/api/...` from outside the tailnet gets 403 after the deploy. Move it onto the tailnet, or set `headscale_admin_api_public: true`. The tailnet-identity sidecar is not affected: it calls `http://headscale:8080` on the docker network.
- Headscale admin API: boxes that are already on the tailnet are not touched. The new registration path runs only when a box joins. From then on, a deploy of a remote box (also with `--limit`) runs tasks on the control host, so the deploy machine needs SSH and sudo there.
- Headscale admin API: when the deploy is live and every remote box has joined, `headscale_api_key` has no Bay user left. Find its prefix (the 12 characters after `hskey-api-` in the key, or `bay gateway apikey list`), run `bay gateway apikey expire <prefix>`, and remove the key from the vault with `bay vault edit <env>`. Keep it if the fleet sets `headscale_register_via_api: true`, or if `tailnet_identity_api_key` or another client holds the same key.
- Tailnet identity: to rotate the key: `bay gateway apikey`, `bay vault set <env> tailnet_identity_api_key`, `bay deploy <env> --tags tailnet_identity`, verify, then expire the old key with `bay gateway apikey expire <id>` (`bay gateway apikey list` shows the ID).
- Fresh framework checkout: `bay provision` needs the roles in `vendor/roles`, and they are not in git. Run `bay self update` or `make install` in the checkout first. Both fill `vendor/roles`.
- Host upgrade: nothing to run for the guard. The guard is part of every deploy and provision from 2.19.0. A machine on an older Bay does not know the guard, so upgrade the machines that deploy before you run `bay host upgrade`.

## [2.18.1] - 2026-11-11

A HALF project stays HALF until every box it waits for got a deploy. A later run that skips such a box no longer clears it.

### Fixed
- A `bay up` that failed on one box left the project HALF, but the next run cleared it even when that run did not deploy the failed box. The failed run commits its compile, so the next plan of the project often has a smaller scope: no build change (no build server), no route change (no ingress box), no move (no old box), no planned step of another project. That run passed on the project's own box and wrote `result: ok`. The fleet then said the project was fine, while the failed box never got the deploy. `bay rollback` and `bay up --take-over` cleared it the same way.
- A run with no host map at receipt time took the env-wide result for every box of the box env, also for the boxes its scope skipped. Only the boxes of the scope get a result now.
- With `traefik_split_entrypoints: true`, a cold boot could leave Traefik down. Traefik binds `websecure_tailnet` to the tailnet address, and tailscaled has no address until it reaches Headscale. Traefik exited with `listen tcp <ip>:443: bind: cannot assign requested address`, which stopped the public 80 and 443 too. On the Headscale host it was a deadlock, because Traefik serves Headscale. The `traefik` role now sets `net.ipv4.ip_nonlocal_bind=1` (live, and in `/etc/sysctl.d/99-bay-traefik-nonlocal-bind.conf`) before it writes the Traefik config. The listener still binds only the tailnet address. The variable `traefik_nonlocal_bind` follows `traefik_split_entrypoints`; set it to false to opt out (the file is removed, the live value stays until the next reboot). IPv4 only.
- The boot unit `bay-infra-boot.service` (`bay-infra-ensure.sh`) removed Traefik when port 80 was not bound 30s after boot, and made a new one from the infra compose file. The removed container came from the Bay reconciler (label `com.bay.config-hash`). The compose copy has no such label and may differ from the Bay spec, so the next rig deploy planned a Traefik recreate ("the container has no config-hash label"). The recreate could not help anyway when the cause was a missing tailnet address. The script now never removes or replaces a container with that label. A labelled container that is dead or restarting, or Traefik with port 80 unbound, gets one `docker restart`, then a WARNING in the journal that names the likely cause. An exited container stays stopped, so a deliberate stop survives a boot. Compose create stays for a container that does not exist, and the log says the next `bay deploy --rig <env>` recreates it under the reconciler. A container without the label keeps the old behaviour.

### Changed
- A `pending` or `failed` lock record has a new key `half_boxes`: the boxes that still need a deploy. `bay up` writes it with the pending record, before it touches a box. After the deploy it keeps the boxes that failed or wrote no receipt from this deploy. A one-project run counts every box of its scope; a run of the whole environment counts the project's own box and the old box of its move.
- A later run removes a box from the list only when its scope covered the box and the box passed. The record stays `failed` while one box is left. Such a run exits 0 and adds a note: `<project> <env> stays HALF: this run did not deploy box <box>, ... Run bay up <env> --project <project> --all-boxes`. `pinned` rows of a HALF record carry `half_boxes`.
- `bay show` ends the HALF reason with the boxes and the command that covers them (`--all-boxes` when a box other than the project's own box is left). `bay show --json` has `envs[].half_boxes` and `envs[].next`.
- `bay plan` adds a note when its scope skips a box that the project still waits for.
- Docs: `docs/plan.md` has a new section "A HALF record names its boxes", and the `HALF` row of the `bay show` table names the boxes.

### Upgrade notes
- Every machine that deploys a fleet needs 2.18.1. An older CLI refuses `half_boxes` in a lock as an unknown key, so its compile, plan and deploy stop with a lock schema error. `bay.compat.json` stops it earlier: the first 2.18.1 `bay up` writes `deployed_with: 2.18.1` in the same claim commit that first writes `half_boxes`, so a 2.16.0 to 2.18.0 machine stops with `bay_older` (exit 45) before it writes anything. `lock_version` stays 2.
- A record that is HALF before the upgrade has no list, so it waits for every box of its box env. A one-project run no longer clears it. Run `bay up <env>` in the fleet (the whole environment), or `bay up <env> --project <name> --all-boxes`, once per such project. `bay show` names the command.
- Split-entrypoint hosts: run `bay deploy <env> --tags traefik` on every such host. The sysctl takes effect at once and recreates no container. This tag restarts Traefik only when the rendered Traefik config changes, and this release does not change it, so Traefik keeps running. The fix matters at the next cold boot.
- Every rig host: run `bay deploy <env> --tags boot_safety` (`--tags` turns the rig roles on) to install the new `/usr/local/bin/bay-infra-ensure.sh`. The `boot_safety` role runs from `deploy.yml` (rig roles only), not from `provision.yml`. It only rewrites the script. The unit file does not change and no container restarts.

## [2.18.0] - 2026-11-11

Headscale hardening: random IP allocation for new nodes, a consistent and checked DB backup, a locked-down container, and tighter file modes.

### Changed
- New role variable `headscale_ip_allocation` feeds `prefixes.allocation` in the Headscale config. The default is `random`. The value must be `random` or `sequential`; the `headscale` role stops on any other value. Reason: ACL `hosts:` aliases and grants point at IPs, and with `sequential` Headscale gives the IP of a deleted node, and every grant on it, to the next node that joins.
- `tailscale_register` now checks a host right after it registers: when its tailnet IP is not `headscale_server_tailnet_ip`, the deploy stops and the message names the IP to set. Under `random`, a fresh control host no longer gets `100.64.0.1`, the default of that variable. A host that is already registered is never stopped by this check.
- The Headscale backup no longer copies the live database with `docker cp`. The DB runs in WAL mode, and a file copy can catch `db.sqlite` and `db.sqlite-wal` at different moments. A root helper (`/usr/local/sbin/bay-headscale-db-snapshot`) runs `sqlite3 .backup` on the live DB, runs `PRAGMA integrity_check` on the copy, and fails unless it prints `ok`. The snapshot and the noise and DERP private keys go to restic as before (`headscale.tar`, same `headscale/` layout). The live `-wal` and `-shm` files are no longer in the archive. The temp copy is 0600 in the root-only `/var/lib/bay-headscale-backup` and is removed on every exit. A failed check stores no snapshot and sends the usual `backup.failed` alert. The backup unit still runs as the app user and calls the helper through one sudoers rule (`/etc/sudoers.d/bay-headscale-backup`) that allows no arguments. Restic, retention, the size check, maintenance and alerts are unchanged. `backup_headscale_source_path` is gone; `backup_headscale_data_dir`, `backup_headscale_snapshot_bin` and `backup_headscale_snapshot_dir` are new.
- The Headscale container runs with a read-only root filesystem, a tmpfs for its unix socket (`/var/run/headscale`, so `docker exec headscale headscale ...` keeps working), the config folder mounted `:ro`, `cap_drop: [ALL]` plus `cap_add: [DAC_OVERRIDE]`, and `no-new-privileges`. It still runs as root. DAC_OVERRIDE is the one capability it needs: the config and data folders belong to the app user, so root without it cannot read `config.yaml` or write the data folder (checked against `headscale/headscale:0.29.7`: with every capability dropped it does not find its config; with DAC_READ_SEARCH alone it cannot write its noise key). The reconciler learned the `read_only`, `tmpfs` and `cap_add` spec keys; a spec without them hashes as before, so no other container is recreated.
- File modes: `/opt/headscale/data` is 0700 and `/opt/headscale/config` 0750 (both were 0755). `db.sqlite`, its `-wal` and `-shm` files and every DB copy in the data folder or in `/opt/headscale/backups` become 0600 (Headscale created them 0644). The role fixes the modes on every run and deletes nothing. SQLite creates new `-wal` and `-shm` files with the mode of `db.sqlite`, so they stay 0600 after a restart.
- The `headscale` role refuses `tailnet_identity_source: sqlite`: the sidecar runs as a non-root user and can no longer read the DB. The default `api` source is unaffected.
- Docs: `docs/backups.md` describes the snapshot helper, moves the old `-wal` and `-shm` files away before a restore, and has a new "Restore test (Headscale)" section. `docs/access-gateways.md` says how to set `headscale_server_tailnet_ip` under random allocation.

### Upgrade notes
- Run `bay deploy <env> --tags headscale,backup` against the fleet that runs Headscale (both roles are in the deploy playbook, not in provision). `headscale` sets the file modes and recreates the container with the hardened spec. `backup` installs the `sqlite3` package on the host, the helper, its folder and the sudoers rule, and renders the new backup script. A full `bay deploy --rig <env>` does the same.
- The Headscale container restarts once (the spec hash changes). Nodes reconnect within seconds. Nothing else is recreated.
- A plain `bay up` on that fleet also recreates the Headscale container, because `bay up` builds the same spec. `bay plan` shows it as a `headscale` recreate step. So the first `bay up` after the upgrade is not a no-op on the control host. Run the `--tags headscale,backup` deploy first, so the modes, the helper and the container change in one step.
- IP allocation: existing nodes keep their addresses; only nodes that join after the upgrade get a random free IP. Headscale reads every assigned IP from its database as used, and its startup backfill only fills a node that has no IP. To keep the old behaviour, set `headscale_ip_allocation: sequential` in group_vars before the deploy.
- A fleet that sets `tailnet_identity_source: sqlite` must switch to `api` first, or the `headscale` role stops.
- The first backup after the upgrade is a new-format archive. Restore older snapshots as before; `docs/backups.md` covers both.
- An old copy such as `/opt/headscale/backups/db.sqlite.pre-v0292-*` becomes 0600 but stays. Delete it by hand when you no longer need it.

## [2.17.3] - 2026-11-11

A test fix. Nothing changes for a fleet or a box.

### Fixed
- `tests/test_log_retention_integration.py` failed now and then with `subprocess.TimeoutExpired` when the Docker daemon of the test machine was busy. Its Docker calls had limits of 5 to 30 seconds. They are now 60 to 120 seconds. This test stopped one release gate.

### Upgrade notes
- None needed.

## [2.17.2] - 2026-11-11

A forced push to a `local` build no longer fails with no reason. `[build] repo` is checked for its shape. A service with no token no longer names a credential helper that does not exist.

### Fixed
- A `local` build with the same repo URL and a replaced history (a forced push with an unrelated root commit) ran `git pull`, which stopped with exit 128 (`fatal: Need to specify how to reconcile divergent branches`). The failure was the generic "Webhook deploy failed" with no reason, and the circuit breaker counted it. The only way out was a manual full-build mark on the box. A `local` build now updates its checkout as a `remote` build does: `git fetch` of the deploy branch, then `git reset --hard FETCH_HEAD`. The checkout is build-only, so any history moves it. A fetch that fails ends in the existing loud path ("Repo fetch failed", one `build.failed` alert with the likely cause), not in the ERR trap.
- `rebuild.sh` now asks after the reset whether the old head (the checkout's HEAD before the fetch, as the service saw it) is an ancestor of the new head (`git merge-base --is-ancestor`). When it is not, or when git cannot find the old commit, the history was rewritten: the build is a full build, with the mark of a new checkout (`.git/bay-full-build/<container>`). No config-only tag and no no-input-change tag use the old commit. The log says `history of <container> was rewritten (<old12> is not in <new12>), full build`. When the old head is an ancestor, nothing changes. A `remote` build did not fail on this, but it did not look either: it built because nothing used the old commit (the receiver writes no no-input-change marker for a force push, and the old commit stays in the checkout for `git diff`). A trigger file with that marker, after a rewrite that kept the same tree, was a tag-only push of the old image. It now takes the same explicit full-build path.
- A service with no token had `GIT_ASKPASS` set to a helper file that Ansible writes only for a service with a token. A public `https://` repo that answered 401 or 404 made git run the missing file, and the failure reason read `fatal: cannot exec '<...>/.git-askpass-<name>': No such file or directory`. `rebuild.sh` now sets `GIT_ASKPASS` only for a service with a token, in both strategies. A service with no token keeps `GIT_TERMINAL_PROMPT=0`, so git fails at once with its own message. The lines of a service with a token are unchanged.

### Changed
- `bay toml validate`, `bay plan` and `bay up` now refuse a `[build] repo` that is not a git URL or an absolute path. Accepted: `https://`, `http://`, `ssh://`, `git://` and `file://` URLs with a host and a path, `user@host:path`, and an absolute local path. Refused: an empty value, a space inside, a bare word, a relative path. Message: `build.repo: "<value>" is not a git URL or an absolute path; use for example git@github.com:org/repo.git or https://github.com/org/repo.git`.
- A URL with a password or a token inside (`https://user:secret@host/...`, `https://token@host/...`) is refused too. The message shows the URL redacted and says to give the token in `repo_tokens` in `bay.fleet.toml` instead. The secret is never printed. The `bay.lock` `repo` is not checked: it is written by the CLI from the origin of a checkout, and a check there could stop a `bay up` after it touched a box.
- Docs: `docs/build-pipeline.md` replaces the "known limit" of a local build with a replaced history by what now happens (no manual step), and explains the ancestor rule and the no-token case. `docs/bay-toml.md` names the accepted forms at the `repo` key.

### Upgrade notes
- The build script fixes reach a box with the next `bay up` (or `bay deploy`), which renders `rebuild.sh` again. The upgrade recreates no container: `rebuild.sh` is a plain file that no container hash or handler reads. The container config hash, the `com.bay.receiver-hash` (the receiver files) and the `com.bay.receiver-config-hash` (the receiver config and the image map) read none of the files this release changes.
- The next push after the upgrade is a normal one. A `local` build moves from `git pull` to fetch and reset, with the same result for a push that adds commits.
- Run `bay toml validate` in a project before `bay up`. A `[build] repo` that is a relative path or has a space in it was never usable by git on the box, and `bay plan` now stops on it. A token in a repo URL moves to `repo_tokens` in `bay.fleet.toml`.

## [2.17.1] - 2026-11-10

A changed `[build] repo` no longer leaves the box on the old repo. The next build uses the new repo, or fails loud.

### Fixed
- After a change of `[build] repo` and `bay up`, the box kept the old repo. A `remote` build reused its checkout, whose `origin` still named the old repo, so the build server went on building the old code with no error (with a token, only a full `bay deploy --tags git_deploy` reset `origin`; with an SSH URL, nothing did). A `local` build keys its checkout folder on repo and branch, so the new URL named a folder that only a full deploy clones: the next push failed at the repo lock with a bare "Webhook deploy failed". A changed deploy branch hit the same `local` failure.
- `rebuild.sh` now holds the expected repo of each container (`EXPECTED_ORIGIN`) and the credentials of a fetch. Before the fetch it clones a missing checkout (into a temp folder, moved into place when complete), and it repoints a checkout whose `origin` names another repo: first `git ls-remote` of the new repo and branch, then `origin` is set, and the fetch and `reset --hard FETCH_HEAD` move the checkout to the new head, whatever its history. Log line: `repo of <container> changed from <old> to <new>, checkout repointed`. The repos are compared in the CLI's normal form (`host/owner/repo`, lower case, no user, password, port or `.git`), so the same repo in another form is no change.
- The first build from a new or repointed checkout is a full build: the commit of the old repo decides no config-only or no-input-change tag, and a `local` build fetches and resets instead of `git pull`, which refuses an unrelated history. A mark in `.git/bay-full-build/` keeps it so until a run has built or found the image of the head.
- A repo that the box cannot clone, check or fetch ends with one `build.failed` alert, "Repo check failed (N/MAX)" (or clone, or fetch). It names the container, the repo, the branch and the likely cause: the token cannot read it, the deploy key is not on it (GitHub takes a key on one repo only), the box has no deploy key yet, an https repo is private or missing, the branch is missing, or the host key is not pinned. Nothing is built, and the checkout and its `origin` stay as they were. The circuit breaker counts it like any failed build. Before, a failed fetch of a `remote` build fell to the ERR trap with no reason, and the HTTP 403 hint after it never ran.
- A token in a repo URL is redacted (`***`) in every log line, alert, state file and plan note.
- `bay build reset` wrote an invalid state file. The JSON went through the remote shell inside double quotes, so the shell removed the quotes (`{version: 1, consecutive_failures: 0, ...}`). `bay build status` then failed to parse it and printed "No build state found", until the next build rewrote the file. The state now travels as base64, so no shell can change it. The file has the same shape as `rebuild.sh` writes (`last_failure` is `null`, not a block of empty strings), the owner and group of the state directory (the app user and the build group) and mode 0664, as `rebuild.sh` does. Before, it was root-owned with mode 0644: `rebuild.sh` could still replace it (it needs write access to the directory, not to the file), but the build group could not write it. The command no longer creates a missing state directory, which would have been root-owned and would have locked `rebuild.sh` out.
- `bay build status` names a state file that is not valid JSON: "the state file of <service> is not valid JSON; run `bay build reset <service> --env <env>` or wait for the next build to rewrite it". The other services still show. Before, one bad file made the whole listing say "No build state found".
- `bay up` (`--tags deploy_stack`) now also writes the GIT_ASKPASS helper of each `local` build with a token. The helper path holds the checkout slug, so a new repo or branch needed a helper that only a full deploy wrote.

### Changed
- `bay plan` and `bay up` add a note when the build repo of a container changes: `<container>: the build repo changes from <old> to <new>. The box builds from the new repo from the next push. Add the box's deploy key to the new repo and create its push webhook first.` For a `remote` build the second sentence says: the build server builds from the new repo from the next push or trigger file, and the deployment box recreates the container when it gets the pull signal. With a token the note names its vault key. The `changed: build` step stays. Notes are not part of the plan id. A `registry` build gets no note: Bay does not clone its repo.
- The plan after `bay toml move` (and `bay adopt`) shows one `bay-webhook` recreate step for each box of the box environment that runs a webhook receiver, not one step in all. `bay up` deploys the whole box environment, and each receiver holds the config (four such boxes give four steps). The docs (`docs/plan.md`, `docs/bay-toml.md`, `docs/layout-scenarios.md`) and the output and JSON `notes` of the verb now say: expect only `bay-webhook` recreate steps, one per box with a webhook receiver. Any other step: stop.
- A missing `local` checkout is now cloned by the build script itself, with the key or token the box has. The SSH deploy key of a new `local` build app still comes only from `bay deploy <env>` with no `--tags`.
- Docs: `docs/build-pipeline.md` has a new section "When the repo URL changes" (what the box does, the loud failure, the operator checklist for the deploy key, the webhook, the old hook and the old checkout folder, the circuit breaker, rollback, branch changes). `docs/bay-toml.md` links it from the `repo` key. The observability contract has row 25 for the new exit. The section also says who builds and who recreates with the remote strategy, how to check the switch without waiting for a recreate (the journal line and `git remote get-url origin`), why a repointed checkout may skip the image build (the image of the head is already in the registry), and that a same-URL history replacement needs no step on a remote build. A local build still fails there at `git pull`: the section gives the manual step.

### Upgrade notes
- The fix reaches a box with the next `bay up` (or `bay deploy`), which renders `rebuild.sh` again. No step is needed, and the upgrade recreates no container: `rebuild.sh` is a plain file that no container hash or handler reads, and the receiver config and image map are unchanged. On a box with a `local` build that uses a token, `bay up` writes its GIT_ASKPASS helper file, with the content a full deploy already wrote.
- A box that already lost a `local` checkout this way clones it on the next push.
- When you change a repo URL: give the box read access to the new repo and create its push webhook before `bay up`, then push or write a trigger file. Remove the old repo's hook and deploy key afterwards. The old `local` checkout folder stays; remove it by hand. See the checklist in `docs/build-pipeline.md`.

## [2.17.0] - 2026-11-10

A project's `bay.toml` can move from its app repo back into the fleet. `bay adopt` gets a clearer name.

### Added
- `bay toml move <name> --to fleet`: moves a project's `bay.toml` from its app repo into the fleet, at `projects/<name>/bay.toml`. Use it when an app repo goes public: the file names the fleet, the domains, the secret names and other account details. Run it from anywhere with a fleet selected. It reads the app repo at the pinned commit (the checkout you stand in, else the fleet's repo cache).
- It copies the `bay.toml` as pinned (not the branch head) and every file its mounts read from beside it. A `fleet:` mount, and a file the compile reads from the fleet's `files/` tree, stay where they are. It adds no `[build] repo`: the compile keeps taking the lock `repo`.
- The lock takes the fleet form: `repo` stays, `toml_path` goes, `commit` and every env `commit` become the move commit, and every env records `adopted.from_app_commit` and loses `previous`. Every other adopted name (database, role, volumes, containers, images, files) stays. Two local fleet commits: `bay: move <name> bay.toml to the fleet` and `bay: pin <name> after the move`. Nothing is pushed; the next `bay up` pushes.
- It refuses, before it changes anything, when the fleet is not in step or has uncommitted files (exit 41, as `bay up`), when the fleet's `bay.compat.json` names a newer Bay (exit 45), when an env is `pending`, `failed`, claimed or frozen, when the `bay.toml` or a mounted file differs between the pin and WANTED (run `bay up` first), when an env sets `track = "pin"`, and when two locks name the same `bay.toml` of one repo.
- The next `bay plan` shows 0 steps for the project's containers, database and volumes, and one step for the webhook receiver `bay-webhook` (recreate, safe). The first `bay up` moves no code and recreates no app container: the running image stays. The compile drops only the hold-guard keys of the build (`bay_toml_hash`, `bay_build_hash`, `bay_toml_path`, `bay_toml_files`), which the container hash leaves out.
- `bay rollback` straight after the move is refused with "bay toml move put the bay.toml in the fleet, so there is no earlier fleet pin to return to", and the mirror text after a move to the repo. The hint names `bay up --at <commit>` and `bay rollback --to <commit>`.
- `--check` prints the files and the lock diff and changes nothing. `--json` prints one document with `files`, `kept`, `delete`, `keep_in_repo`, `lock_diff`, `fleet_commit`, `lock_commit`, `notes` and `next`.

### Changed
- `bay adopt <name>` is now `bay toml move <name> --to repo`. Same code, same rules, same output. `bay adopt` still works: it prints one note line on stderr, and `bay --help` marks it deprecated.
- `bay adopt` (`--to repo`) removes `adopted.from_app_commit` from the lock, so a round trip leaves no stale mark. The lock schema knows the new key.
- The docs of `bay adopt` said the plan after a move shows no step. It shows one: the webhook receiver is recreated. This was always so. The receiver config file holds `bay_toml_path` for each build service, and the hash of that file is a label of the receiver container, so a move in either direction recreates the receiver once. It is down for about one second, and a GitHub push that arrives then can be missed: redeliver it from the GitHub webhook page, or push again. On a box, the "Restart bay-webhook" handler also restarts it once before the recreate. The output of `bay toml move` and `bay adopt` now says: expect one step, `bay-webhook` recreate; any other step: stop. The JSON `notes` carries the same line.
- The refusal when the pinned commit is in neither the repo cache nor the checkout now says where Bay looked and names the likely cause first: the commit is not pushed yet.
- Docs: `docs/plan.md` "bay toml move" covers both directions (the old `#bay-adopt` link still lands there), with the order for `--to fleet`: move, `bay up`, then delete the files in the app repo and push. `docs/bay-toml.md` gains a rule of thumb: a private app of one operator can keep its `bay.toml` in its repo; an app that is public, or that other people deploy, keeps it in the fleet.

### Upgrade notes
- None needed. `bay adopt` keeps working. This release changes no box. A later `bay toml move` recreates the webhook receiver `bay-webhook` once (see Changed).
- After `bay toml move --to fleet`, delete the `bay.toml` from the app repo only after the `bay up`. Pushed before it, the box builds that push and holds it (one `build.held` alert, nothing recreated).
- Every machine that deploys a moved project needs 2.17.0: an older CLI rejects `adopted.from_app_commit` in the lock as an unknown key.

## [2.16.1] - 2026-11-10

Two fixes: nightly log rotation no longer leaves Traefik down after a Docker restart or a reboot, and the repair hint of a broken `bay.compat.json` is correct. Plus a note on the exit code.

### Fixed
- The nightly Traefik log rotation (`/etc/logrotate.d/traefik`) ran `docker kill --signal=USR1 traefik`. Docker marks a container as stopped by hand after any `docker kill`, and the mark survives a daemon restart. So after the first rotation, `systemctl restart docker` or a reboot left Traefik down, with the whole box offline from the web, until someone ran `docker start traefik`. The rotation now reads the container's main process id with `docker inspect` and sends `USR1` to it from the host with `kill`. It does nothing when the container is absent or stopped (an empty or 0 pid never reaches `kill`). Traefik still reopens its log file. Role: `docker_monitor`.
- The `compat_invalid` message no longer says `git checkout HEAD -- bay.compat.json`. When the broken file is committed at HEAD (it arrived by a pull), that command restores the broken file. The message now says to find the last good version with `git log -- bay.compat.json`, restore it with `git checkout <commit> -- bay.compat.json`, commit and push. If the file was never good, delete it and commit the deletion: a missing file does not block, and the next `bay up`, `bay rollback` or remove writes it again.

### Changed
- Docs only: `docs/plan.md` now says that a refused `bay up --json` prints the plan document, so its `exit_code` is the plan's own code (20 for a blocked plan). Branch on the process exit code (41, 43, 45) and read `reason`. Behaviour is the same as before.

### Upgrade notes
- The Traefik fix needs two steps on each fleet, in this order:
  1. `bay --fleet <path> deploy <env> --tags monitoring` writes the new `/etc/logrotate.d/traefik`. No container is recreated.
  2. Restart Traefik one time on each box: `docker restart traefik` (a few seconds of downtime). This clears the mark that the old rotation already left. The new rotation does not set the mark again.
  A box stays exposed until both steps are done. `docker inspect` does not show the mark. It is `HasBeenManuallyStopped` in `/var/lib/docker/containers/<id>/config.v2.json`.
- The `bay.compat.json` fix needs no step.

## [2.16.0] - 2026-11-09

A machine with an older Bay no longer deploys from a fleet that a newer Bay deployed last.

### Added
- `bay.compat.json` in the fleet root: `{"compat_version": 1, "deployed_with": "2.16.0"}`. Only the CLI writes it. `deployed_with` is the Bay version of the last run that claimed a deploy from this fleet. Schema: `src/bay_cli/schemas/bay_compat.schema.json`.
- `bay up`, `bay rollback`, a remove, `bay deploy` and `bay provision` check it after the fleet fetch and before they write anything or touch a box. When this machine runs an older Bay (any part of the version, also a patch), they stop with `reason: bay_older` and the new exit code 45. The message names both versions and `bay self update --to v<version>`; `next` holds that command, and `box_touched` is false.
- `--allow-older-bay` on `bay up`, `bay rollback`, `bay deploy` and `bay provision`: a deliberate downgrade, for example after a bad release. The run goes on with one `WARNING: --allow-older-bay: ...` line. `bay up` and `bay rollback` record `allowed_older_bay` in the result and write the older version, so the floor moves down.
- A `bay.compat.json` that Bay cannot read stops the same verbs with `compat_invalid` (exit 45; restore the file from git), and one with a higher `compat_version` with `compat_newer` (exit 45; run `bay self update`). No flag skips these.
- `bay plan` shows `bay_older` as a blocker (exit 20), like `env_busy`, and the check as `bay_compat` in the plan JSON. Neither is in the plan hash. `bay fleet status` prints `last deployed with Bay vX (this machine: vY)` and `bay_compat` in its JSON.

### Changed
- `bay up`, `bay rollback` and a remove write `bay.compat.json` in their claim commit when it names another version than this machine runs, or is missing. A steady fleet gets no diff. A run that stops before the deploy puts the file back, or removes it when the run created it. A fleet inside a bigger repo gets it committed the same way.
- `--allow-dirty` never covers an uncommitted `bay.compat.json`, as for a `bay.lock`.
- A lock whose `lock_version` is higher than this Bay knows now stops with a clear line, not a schema error: the line names the lock and its `lock_version`, says this Bay knows up to 2, and says to run `bay self update`.
- A machine that cannot read its own version (`version.yml`) prints one warning line, does not check the file and does not write it.

### Upgrade notes
- The first `bay up` from a 2.16.0 machine adds `bay.compat.json` to the fleet in its claim commit.
- Machines still on 2.15.0 or older ignore the file and are NOT stopped by it. Update every machine that deploys (`bay self update`).
- No box change and no container restart.

## [2.15.0] - 2026-11-09

A service can reach the public internet and nothing else.

### Added
- `egress = "public"` on a `[services.<name>]` table in `bay.toml`. That container can reach the public internet only: no tailnet address (including MagicDNS), no private or reserved range, no other container, not the box, not the public address of any box in the inventory, and no IPv6. Use it for a container that runs untrusted content, such as a headless browser.
- The project's main container (and its canary) can still call it at `http://<container>:<port>`. `egress_clients = ["<service>"]` lets sibling services call it too. The egress container cannot open a connection to its clients.
- The validator requires `port`, `inherit = false` and `dns` with public IPv4 resolvers, and refuses a route, an `expose` other than `loopback`, any `needs` and `update = "auto"` (also when inherited).
- On every `bay up` the box creates the Docker network `services-egress-<container>` (IPv4 /28 from the new `bay_egress_subnet_pool`, default `172.31.240.0/20`, bridge `bayeg<8 hex>`), pins the container at `.2` with `NET_RAW` dropped and `no-new-privileges`, and loads `/etc/nftables.d/bay-egress.conf` (tables `inet bay_egress` and `bridge bay_egress`, which match only the `bayeg*` bridges). The rules are checked with `nft -c`, loaded with `nft -f` without a Docker restart, and checked live before the reconciler runs. A failure stops the deploy before the container starts. Unused egress networks are removed after the reconciler; the tables and the file go when no container uses egress any more.
- The reconciler creates a container with more than one network, or a fixed address, by create, connect, start. Before, every network after the first was dropped without a word. Such a container is recreated when it is not attached as its spec says (new reason code `networks`).
- A push build (`rebuild.sh`) attaches the egress network to a client before it starts the new container.

### Upgrade notes
- No action needed. A container without `egress` gets the same spec, the same config hash and the same SDK call as in 2.14.0, so this release recreates nothing by itself. `bay compile --check` reports all three fleets up to date. A box with no egress container pays one `stat` per deploy.
- A box that runs an egress container needs the nftables boot config from `bay deploy <env> --rig` (`include "/etc/nftables.d/*.conf"` and the `nftables` service enabled); the deploy stops and says so otherwise.
- Adding `egress` recreates the service and its clients once. Emergency rollback: `nft delete table inet bay_egress` and `nft delete table bridge bay_egress`. Normal rollback: remove the key and run `bay up`.
- Every machine that runs `bay up` for a project with `egress` needs 2.15.0. An older CLI refuses the key as unknown.

## [2.14.0] - 2026-11-09

A container can have its own DNS resolvers.

### Added
- `dns` in `bay.toml`: a list of 1 to 3 IP addresses. Bay passes them to that one container as Docker `--dns`. It works at the top level (the main container), in `[services.<name>]` and in `[deploy.<env>]`. It is never inherited by a sibling service. Each entry must be an IPv4 or IPv6 address, not a domain name, and no entry may repeat. The order is kept. The limit is 3 because Docker and glibc use at most 3 nameservers.
- Use it for a container that must not see the box's tailnet split DNS, for example a scraper browser. Without `dns`, a container uses the box resolver as before.
- The reconciler puts `dns` in the container spec and the config hash, and reads `HostConfig.Dns` back. Adding, changing or removing `dns` recreates that container once. The box prediction names it as `dns: <now> -> <wanted>` (new reason code `dns`).
- A push build (`rebuild.sh`) passes the same `--dns` flags, so a main container keeps its resolvers on every push.

### Upgrade notes
- No action needed. A container without `dns` gets the same spec and the same config hash as in 2.13.0, so this release recreates nothing by itself. `bay compile --check` reports all three fleets up to date.
- Every machine that runs `bay up` for a project with `dns` needs 2.14.0. An older CLI refuses the key as unknown.

## [2.13.0] - 2026-11-06

`bay up` for one project runs only on the boxes it needs.

### Changed
- A run for one project (`bay up`, `bay plan` and `bay rollback`, in an app repo or with `--project`) now has a scope: the fleet boxes it needs. The playbook, the box check of `bay plan --remote`, the receipt read after the deploy and the health check run only on the inventory hosts of those boxes (`ansible-playbook -l <hosts>`). Before, every run deployed every host of the box env, so a deploy for one app took the time of all boxes and could fail because of another box.
- A box is in the scope when it is the box of the project, the old box of a move, the ingress box of a plan with a route step, or a box with a planned step of another project. When the compiled entry of a container with a `build` changes, the scope also takes every box with a webhook receiver and the build server: each receiver renders the config of every build of the fleet. A pin move with no `bay.toml` change adds no box. A box that shares an inventory host with a box of the scope runs too.
- There is no limit for `bay up <env>` in the fleet, a route-only plan, a box env with one box, a scope that holds every host, a fleet with no host map, a plan with a `tailnet` step, a step that Bay cannot place on one box, and a Jinja `build_server` when the build surface changed. The notes say why.
- A scoped plan replaces the note about the shared proxy, the gateway and the update watcher. The new note names the boxes the run deploys and the boxes it skips. `bay up` prints the same line.
- A project on a skipped box keeps its lock record: not pinned, not marked failed, not counted in the receipt commit. A skipped box that is down does not fail or warn the run.
- The build server bootstrap play in `deploy.yml` (`run_once` with `delegate_to: build_server`) no longer touches a build server outside the hosts of a limited `bay up`. `bay deploy --region` keeps the old behaviour.
- A move to a box in another box env deploys the old box env on the old box only.

### Added
- `--all-boxes` on `bay plan`, `bay up` and `bay rollback`: the run deploys every box of the box env, as before 2.13.
- `scope` in the plan JSON and in the `bay up --json` result: `all_boxes`, `boxes`, `hosts`, `skipped_boxes`, `reasons`, `limits` and `why`. It is part of the plan id. `bay up --plan-id` deploys the scope of the saved plan, and the plan is stale when a new plan has another scope. `--all-boxes` with a scoped plan id is refused.
- Drift. A scoped `bay plan` adds one note per skipped box with drift: its fleet files changed since its last deploy (the count and up to three paths), or it runs another framework than this machine deploys (`Bay v2.12.2 (this machine: v2.13.0)`). One box gets one line for both. Bay compares the framework commits when both sides have one, else the versions. A receipt with no framework fields shows "an unknown framework". `bay show <project>` prints the same line under the env row when the box of the project has drift (`fleet_drift` in `--json`, with `framework: {box, here, differs}`). The status word does not change.
- `docs/plan.md` has a section "Which boxes a run touches".

### Upgrade notes
- A run for one project no longer refreshes the shared proxy, the gateway and the update watcher on the other boxes. After a change of fleet files (`bay.fleet.toml`, `group_vars/`, `files/`), run `bay up <env>` in the fleet, or pass `--all-boxes`.
- The plan JSON and the `bay up` result have `scope`. A one-project plan saved by 2.12 is stale under 2.13: plan again.
- After a Bay upgrade (`bay self update`), run one `bay up <env>` (no `--project`) per box environment, so that every box gets the new framework. A scoped run renders it only on the boxes it deploys. From 2.13 on, a changelog line that says "the next `bay up` does X on every box" means that whole-environment run.
- Every machine that deploys a fleet moves to 2.13.0 together. `env_busy` is still per box env, so two scoped runs on different boxes of one box env still block each other.

## [2.12.2] - 2026-11-06

`bay fleet ls` no longer breaks a path across lines, and CI is green again.

### Fixed
- `bay fleet ls` word-wrapped long paths with real newlines at the console width. The fleet name could land on its own line, and a link path could be split from its `-> <target>` part. That breaks copy-paste and scripts. Each fleet now prints on one logical line, and the terminal does the display wrapping. The text of each line is the same as before. A fleet path with square brackets is also printed as is now, and is no longer read as Rich markup.
- CI had been red since 2.11.0 on one test, `tests/test_fleet_link.py::test_ls_shows_the_real_path_of_a_link`. The test sets `COLUMNS=500` for the one command, but Rich reads `COLUMNS` once, when the console is created at import time. A narrower width at import time (a CI runner, a long `/tmp/pytest-of-runner/...` path) won over the test, and the line wrapped. The output fix above makes the test pass at any width.

## [2.12.1] - 2026-11-06

A push now builds every service of a `bay.toml`, and a remote build that `bay up` adds can clone its repo.

### Fixed
- A push built only the service in the hook URL. The extra services of the same `bay.toml` (`[services.<name>]` with their own `build`, compiled to `<project>-<name>`) never got a trigger. The receiver config now lists them as `siblings` of each service (the new filter `bay_push_siblings`: same repo and branch, same project). A project with its `bay.toml` in the app repo is known by its `bay_toml_path`. A project with its `bay.toml` in the fleet is known by `bay_project`, which `bay compile` now writes on each build of such a project with two or more own builds. A fleet without such a project compiles to the same bytes as before. After the signature check, the receiver runs the push handling for the hook's service and then for each sibling. Each one uses its own branch, `watch`, `ignore`, regions and peers, and gets its own trigger and correlation id. A sibling in another region is forwarded there. One sibling that fails or is skipped does not stop the others. A forwarded push handles only its own service. A service that the alias fan-out of `rebuild.sh` or the image pull fan-out already reaches is never a sibling: a service that shares the main build (`shared_from`), and a local-strategy alias of `bay_build_dedup_map` whose primary is in the same project with the same `regions`. A config with no siblings renders as before, and so does the HTTP answer for a service with no siblings. With siblings, the answer adds a `siblings` object with the result of each one.
- `bay validate --check-webhook-health` checks the services of one `bay.toml` as a group. A hook on any of them is enough. With no hook, it reports one failure that names every service of the group. With two or more hooks, it warns that the others are redundant.
- A remote-strategy service that `bay up` added had no git credential helper on the build server. `bay up` runs `--tags deploy_stack`, and only `remote_build.yml` (tags `build`, `git_deploy`) wrote `.git-askpass-<service>`. So the first clone in `rebuild.sh` failed with exit 128. The build server now writes the helper under `deploy_stack` too, for every remote build with a `token`: owner `app_user`, mode 0700, with `no_log`.
- `docs/bay-toml.md` said only "Command to run" for a service `command`. The string is split into words with shell quoting rules and passed to the image ENTRYPOINT as its arguments. No shell runs it, so `exec`, `&&`, pipes and `$VAR` do not work. `command = "exec bun server/start.ts"` fails with `exec: not found`. The docs now say so. `release` and a job `command` still run as `/bin/sh -c`.

### Upgrade notes
- The receiver files changed, so the receiver hash changes once: the next `bay up` rebuilds `bay-webhook:latest` and recreates `bay-webhook` on every box that runs a receiver, and `bay plan` predicts the recreate. The new hash is `sha256:32526eb7a972775a9ae1c6fc427482c2da84a7e92e6c72c2de2e5d34bc750019`.
- A fleet that worked around the missing fan-out with a second GitHub hook on an extra service should delete that hook. One hook now builds the whole group. The receiver drops the repeat by its delivery id, but it keeps that record in memory per receiver process: a restart loses it, two regions do not share it, and a caller without a delivery id skips it. Then a double build is still possible. `bay validate --check-webhook-health` warns about a second hook.
- A `.git-askpass-<service>` file that was copied to the build server by hand is overwritten with the same content.
- Builds on one box run one at a time, and `git_deploy_build_timeout` (default 1200 seconds) includes the wait for the build lock. A project with several extra services may need a higher value. See "Extra services of one repo" in `docs/build-pipeline.md`.

## [2.12.0] - 2026-11-05

One fleet can now serve several machines. Bay pulls the fleet for you, claims the fleet commit before a deploy, and lets one run at a time use a checkout.

### Added
- `bay plan`, `bay up`, `bay rollback`, `bay deploy` and `bay provision` fast-forward a fleet that is only behind its remote. They print one line on stderr: `fleet: pulled 3 commits from origin/main (a1b2c3d..d4e5f6a)`. The plan and up JSON have `fleet_sync`. `bay show` does not pull. Before the fast-forward, Bay removes each untracked file under `plans/` that the remote now holds (the same plan, made on two machines) and says how many. It deletes nothing else.
- `bay up` claims before it deploys: it pushes its fleet commit first. When the remote moved, Bay undoes the commit (the lock files, `services.yml` and the plan record are as before the run, and no other path changes) and stops before the box. Exit 42, `reason: claim_refused`. Run `bay up` again: it pulls first. A push that reports a failure but did land goes on.
- After the deploy, a refused push of the receipt runs `git pull --rebase` and pushes again, at most twice. When that fails, Bay aborts the rebase, keeps the commits local and exits 44 (`reason: receipt_unpushed`, `next: bay fleet push`).
- A run lock per fleet checkout: `bay up`, `bay rollback`, `bay deploy`, `bay provision`, `bay fleet pull` and `bay fleet push` hold it. A second run stops at once (exit 43) and names the holder: `the fleet is busy: bay up production (pid 4121 on machine-a, since 14:01)`.
- `bay fleet status [--json]`, `bay fleet pull` and `bay fleet push`. Status shows the branch, the upstream, ahead and behind, uncommitted paths, untracked plan records, the run lock holder and every lock record that is pending or failed.
- Lock env records get `claimed_by` and `claimed_at` while `result` is `pending`. `bay show` says `deploying` for a claim less than 30 minutes old, and HALF with `an up from <host> at <time> never reported` after that.
- Every `bay up --json` and `bay rollback --json` document (a result or an error) has `reason`, `box_touched`, `next` and `fleet` (`name`, `path`, `selected_by`).
- A fresh claim blocks every other run on the box env. When a lock record of the plan's box env is `pending` with a `claimed_at` less than 30 minutes old, and the record is not this run's own, the plan is blocked with `reason: env_busy`: `machine-a is deploying production since 14:02 CET (plan <id>). Wait for it. If that run is dead, the claim expires at 14:32 CET, or pass --take-over.` The times are local with their zone. The plan id is the claimer's (`holder.plan_id`), and is left out when the record has none. `holder` in the plan JSON names the claim (`claimed_by`, `claimed_at`, `plan_id`, `expires_at`). `bay up`, `bay rollback` and a remove exit 43; `bay plan` exits 20. An older pending record does not block. The blocker is not in the plan hash.
- The claim record has `claimed_run`: `<machine>:<pidns>:<pid>:<start>`. The machine part is a salted SHA-256 of `/etc/machine-id` (the raw id is never stored), the pidns part is the pid namespace, and the start part is the start time of the process. A pending claim is dead only when `claimed_by` is this host name, the machine and the pid namespace are this run's, and the pid is gone (no `/proc` entry and `kill(pid, 0)` says no such process, so `hidepid` cannot hide a live run) or has another start time (killed, or Ctrl-C after the claim). Then it does not block the next run. The plan notes, the `bay up` result notes and one `REPAIRING: ...` line on stderr say that it repairs this host's own stopped run. Every claim Bay cannot judge blocks until it expires: another machine (also one with the same host name), another pid namespace, an empty or unreadable `claimed_run`, or none. A machine with no `/etc/machine-id` or no `/proc` writes an empty `claimed_run`. `claimed_by` is for people and is never compared.
- `receipt_unread` in the `bay up` result: the boxes whose receipt could not be read after the deploy.
- `bay up --take-over` and `bay rollback --take-over` skip only the `env_busy` blocker. Bay prints a `TAKING OVER: ...` line and records `took_over` in the result. `bay plan` has no `--take-over`.
- `bay up` and `bay rollback` have `--allow-dirty`, as `bay deploy` has (see Changed).
- `fleet_sync` in the `bay up`, `bay rollback` and remove result is an object for every fleet that Bay pushes, also when nothing was pulled (`pulled` 0). It has `claimed`, `claim_commit`, `receipt_pushed` and `receipt_rebased`, so an agent reads the claim and the receipt rebase from the JSON. `bay deploy` and `bay provision` print no JSON, so they have no `fleet_sync`.

### Changed
- `bay deploy` and `bay provision` check the fleet before the playbook. An unreachable remote refuses (`--offline` overrides). A diverged fleet refuses. Uncommitted files refuse and are listed (`--allow-dirty` overrides). A fleet that is ahead is pushed first. A fleet with no remote or inside a bigger repo gets the dirty check only. A dry run follows the same rules.
- A diverged fleet now blocks `bay plan` and `bay up` with its own message (`reason: diverged`): run `bay fleet push`, and never merge `services.yml`, a `bay.lock` or a vault file by hand.
- `bay up` exits 41 instead of 20 when only the fleet sync state blocks the plan (diverged, unreachable remote, no upstream). `bay plan` still exits 20.
- A remote that refuses every push used to give a warning after the deploy. Now the claim stops the run before the box (exit 42).
- `bay up`, `bay rollback` and a remove refuse a fleet with uncommitted files, with the rule and the list of `bay deploy` (`plans/` left out). The plan shows it as a blocker, `reason: dirty`, exit 41. `--allow-dirty` skips only this blocker and records `allowed_dirty`. The stricter rule for a destructive plan stays. The files that the run writes itself do not count.
- Results are per box. A project of the plan is `failed` when the run failed, when its box receipt says `failed`, or when its box has no receipt from this deploy. Else it is `ok`. Any other project that the deploy covered gets the result of its own box, and keeps its record as it was when its box has no receipt from this deploy. On a failed box, a project whose pin this run did not move and whose record is `ok` keeps its record as it was. So a failure no longer marks a confirmed pin of another project `failed`, on another box or on the same box. The limit that stays: one box has one receipt, so on a failed box every project whose pin this run moved is `failed`.
- A receipt names its inventory host (often an address), and the lock names the box of `bay.fleet.toml`. Bay maps each host to its box through the inventory groups, the way the deploy places containers: a box with a `group` gets the hosts of that group and only those, a box with no group gets every host of its box env. Bay reads the inventory once per run with `ansible-inventory --graph` and the deploy's environment, collections and folder (no vault password needed). A receipt host that maps to no box is a note in the result.
- When Bay has no host-to-box map (the inventory cannot be read, has no host in the box env, or a box maps to no host), it never takes a host name for a box name. It uses the 2.11 rule for the whole box env: with no receipt from this deploy, no box has a result (a project of the plan is `failed`, any other project keeps its record); else every box is `failed` when the run failed or a receipt is not `ok`, and `ok` otherwise. One note says that per-box results were not available, and why.

### Fixed
- A git error in a Bay message is the first `fatal:` or `error:` line of git (without the prefix), not the last line. An unreachable remote now says `cannot fetch the fleet remote: '<url>' does not appear to be a git repository`, not `and the repository exists.`.
- `bay fleet status --json` reports `clean: false` only for uncommitted fleet files. A fleet that is only behind its remote is `clean: true` with `in_sync: false`. The exit code is unchanged.
- `previous` in a lock now names the last pin whose deploy was confirmed. Before, a `bay up` that replaced a failed or pending pin made that pin `previous`, so `bay rollback` went back to a commit that never ran. A rollback from a failed pin also put the failed pin back as `previous`. Now an up over a failed or pending pin keeps the `previous` the record has, and drops it when it names the new pin. A record with no `result` (an older lock, `bay adopt`) counts as confirmed. The other projects that a `bay up` pins follow the same rule.
- A second machine could deploy a box env while the first machine's claim was in flight. The `env_busy` blocker now stops it.
- The claim, the receipt push, the push before `bay deploy` and `bay fleet push` went where `push.default`, `branch.<b>.pushRemote` or `remote.pushDefault` sent them, which can be another remote than the one the fleet tracks. Bay now runs `git push <remote> HEAD:refs/heads/<branch>` for the tracked branch. After every push, also one that reports success, Bay fetches and checks that the tracked branch holds the commit. When it does not (for example a `pushurl` that points elsewhere), the claim is refused: "the push did not reach the tracked branch". A branch with no upstream is still `no_upstream`.
- `bay up` and `bay rollback` deployed a fleet with uncommitted files. They now refuse it (see Changed).
- A failed deploy of one project marked an unrelated project on another box `failed`, so a later `bay rollback` of that project skipped its last confirmed pin. Results are now per box (see Changed).
- The rebase of a refused receipt push stopped on a local untracked plan record that the remote also held. It now gets the same plan record cleanup as the fast-forward, and a failed rebase puts the record back.
- `box_touched` was true for every error after the plan. It is now true exactly when Ansible started against a box: false when the run stops in validation or before, true for every error after the start. An error after the start that is not a Bay error (for example a lock that breaks its schema) still gives one JSON document with `--json`.
- The refusal of an app commit that is on no branch of its remote had `reason: auto`. It is now `app_commit_unpushed`, and `next` is the push of the app repo.
- A failed remove had `reason: receipt_unpushed` when its receipt push failed too, and printed `DEPLOYED, but ...`. It now has `deploy_failed` and prints `DEPLOY FAILED, but the receipt is not on the remote`. The remove uses the same final step as `bay up`.
- A failed `git status` read as a clean fleet, and a failed git call in the push check or the fleet state read as "no remote". Bay now stops with `reason: git_failed`. "No remote" and "inside a bigger repo" are still not errors.
- After a refused claim on a fleet that was already ahead of its remote, Bay said "Run bay up again", and that run would be blocked as `diverged`. It now says to run `bay fleet push`, then the command, and `next` is `bay fleet push`.
- The run lock was one file per git repo, so two fleets inside one bigger repo blocked each other. It is now one lock per fleet: `bay-run-<key>.lock` in the git common directory, where `<key>` is a hash of the fleet's path in the repo. Worktrees and other paths to the same fleet share it. `bay fleet status` probes the lock with a shared lock and no longer takes it.
- A failed `git rebase --abort` went unreported. Bay now says so and prints the commands to finish it by hand.
- A fast-forward that timed out reported a plain git failure. It now says that it timed out after 120 s.
- The per-box result looked a receipt's inventory host up as a fleet box name. On a real fleet the host is an address, so nothing matched: every project came out `failed` with "no receipt from this deploy on box ...", and `bay up` exited 1 after a good deploy. Bay now maps the host to its box first. The test fake boxes report an address host now, as production does.
- An error, also Ctrl-C, between the first lock write and the fleet commit left the lock files and `services.yml` changed in the work tree, and the next run was then blocked as `dirty`. Any error from the first lock write to the start of Ansible now runs the same undo as a refused claim: this run's lock files and `services.yml` come back, its plan record is unstaged and restored (or removed), a local fleet commit is undone, and no other path changes. Ctrl-C after the claim reached the remote prints what the remote holds and what to run. The undo ignores a second Ctrl-C and says that Bay is putting the fleet back. Its check of the remote fetches for at most 10 seconds; when that fails, Bay undoes nothing and prints what to check (`STOPPED DURING THE CLAIM`). A deploy that fails or is refused in the deploy step, also by its own validation, is recorded as `failed` and is not undone. Ctrl-C after Ansible started prints that the box may be half deployed, that the lock stays pending, and the command to run next. These lines reach the terminal also with `--log`. With `--json`, an interrupt ends in one JSON document (`reason: "interrupted"`, `box_touched`, `next`) and exit 130.
- A retry on the same machine after a crash or Ctrl-C was blocked as `env_busy` for 30 minutes. The `claimed_run` rule above lets it through with no flag.
- On a failed box, a confirmed pin that the run did not move was marked `failed`, so a later `bay rollback` of that project skipped it. It now keeps its record.
- `env_busy` looked only at the plan's box env. It now also looks at the old box env of each move, which the run deploys too.
- A git error in the push step after the deploy replaced the result document. The result now stays, `push_error` names the git error, and the exit code is 44 after an ok deploy. A failed deploy keeps its own exit code and reason.
- A receipt that could not be read after a good deploy counted as "no receipt from this deploy". Bay now reads it up to 3 times, 2 seconds apart. A box that stays unreadable fails its projects with "the deploy ran, but the receipt ... could not be read", and `next` is the same `bay up`, which confirms with a no-op run.
- A `bay fleet status` that looked at the run lock at the moment a run started made that run report the fleet as busy. A run now tries for the lock for up to 1 second.
- A `claimed_at` more than 30 minutes in the future (a clock that is ahead) did not block. It now blocks until `claimed_at` plus 30 minutes, and more than 2 minutes ahead adds a note that the clocks differ. The message names `--take-over`, the way out for a claim far in the future. A claimer whose clock is far behind is not detected.
- `--allow-dirty` covered uncommitted edits in a `projects/*/bay.lock` and in `services.yml`, and the undo of a run could then destroy that hand edit. An uncommitted `bay.lock`, and a `services.yml` whose hash header does not match its body, now refuse `bay up`, `bay rollback`, a remove, `bay deploy` and `bay provision` (`reason: dirty`), also with `--allow-dirty`. The message says to restore the file with `git checkout HEAD -- <path>`, which also drops a staged edit. A `services.yml` whose header matches (`bay compile --working-tree`) is an ordinary dirty file: `--allow-dirty` deploys it.
- With `--json`, "no fleet selected" and "more than one fleet" printed plain text for some verbs (`bay status`, `bay fleet status`), and `bay up` and `bay plan` replaced "more than one fleet" with a general message. Every verb now prints one JSON document with `reason` (`no_fleet` or `fleet_ambiguous`) and `candidates`.
- The undo of a refused claim checks every git call. When a path cannot be put back, the message says the undo was partial and names the paths, and the JSON error has `undo_failed`.
- A plain `bay deploy` (with or without `--rig`) now ships the config files of a project. Before, it failed at `deploy_stack : Deploy config files` on a box with a project whose config file sits beside its `bay.toml` (for example `projects/gatus/config.yaml`). Only `bay up` and `bay plan --remote` told the role where those files are. Now `bay deploy` compiles the fleet into a scratch folder, as `bay up` does, and the role copies from there. The compile writes nothing into the fleet. When it fails, the deploy stops before the playbook. A run whose tags skip `deploy_stack` (for example `--tags headscale`) does not compile. With `--allow-dirty`, the config files still come from the committed fleet and the pinned project commits.
- The default Zot image is now `ghcr.io/project-zot/zot:v2.1.22` (was v2.1.15). v2.1.15 has a dedupe cache bug: with the S3 driver and dedupe on, a layer can serve 0 bytes after a cleanup run. The fix came upstream in PR #4201 (first in v2.1.19) and PR #4465 (first in v2.1.22). The CA bundle mount stays: v2.1.22 is built with Go 1.27.1.
- A deploy from another checkout or another machine rebuilt `bay-webhook:latest` and recreated the `bay-webhook` container although the receiver hash was the same, and `bay plan` had predicted no change. The deploy copied the whole receiver folder, including the git-ignored `__pycache__/` that a test run leaves there, and its bytecode differs per checkout. A deploy now ships exactly the files that the receiver hash covers (the new filter `bay_tree_files`, from the same walk as `bay_tree_hash`). The receiver image is rebuilt when it is missing or its `com.bay.receiver-hash` label is not the hash; a changed copy alone no longer triggers a build.

### Upgrade notes
- The receiver folder has a `.dockerignore` (`__pycache__/`, `*.pyc`), so bytecode that an earlier deploy left in the build folder on a box stays out of the image. It is a build input, so the receiver hash changes once: every box rebuilds `bay-webhook:latest` and recreates `bay-webhook` on its next deploy, and `bay plan` predicts the recreate. The new hash is `sha256:3672cb749d8bc3296e8ecab4b54bb303c08dca08a15ae342867ed0d72fc79f60`.
- A registry with the S3 driver and dedupe on moves to Zot v2.1.22 on the next rig deploy. v2.1.22 repairs the dedupe cache at each start. This walk takes a few minutes. During the walk, a broken layer returns 404.
- A registry that already serves 0-byte layers: set `zot_gc_enabled: false` for the first start of v2.1.22. Check that the layers pull, then remove the setting and deploy again.
- A fleet that sets `zot_image` itself does not change. Set it to v2.1.22 by hand.
- Update every machine that runs `bay up` on a fleet (`bay self update`). An older CLI cannot write a lock that holds `claimed_by`, `claimed_at` and `claimed_run`: its schema refuses the keys. It meets them while a 2.12 machine deploys, and after a 2.12 `bay up` that died before its receipt. Its `bay up` then stops with a lock schema error, possibly after its deploy ran.
- `bay deploy` and `bay provision` now refuse a fleet with uncommitted files, a diverged fleet and an unreachable remote. Commit and push first, or pass `--allow-dirty` or `--offline`. Run `bay fleet push` after an `--offline` run.
- `bay up` and `bay rollback` now refuse a fleet with uncommitted files too. A tailnet route that exists only as an uncommitted `bay.fleet.toml` edit now needs a commit first, or `--allow-dirty`.
- New exit codes: 41 (the fleet is not in step with its remote, a git error, or a dirty fleet), 42 (claim refused), 43 (fleet busy, or box env busy), 44 (deployed, but the receipt is not on the remote). 40 stays the first image of `bay up`. Scripts that read the exit code of `bay up`, `bay deploy` or `bay provision` must know them.

## [2.11.0] - 2026-11-05

Bay finds the fleet from the folder you stand in. A new verb links a fleet checkout.

### Added
- Fleet discovery has a new rule 5, after `BAY_FLEET_NAME`. Rule 5a: the nearest folder at or above the working directory that holds `bay.fleet.toml` is the fleet. Rule 5b: if 5a finds nothing, Bay walks up from the working directory. A folder that holds exactly one fleet gives that fleet. A folder with more than one fleet is an error that lists them. Bay never searches your home folder, its parents, the root folder or `~/.config/bay/fleets`. A `bay.toml` that names a fleet which is not there still stops with "fleet not found".
- Every verb that finds the fleet in the usual way uses rule 5 now, not only `plan`, `up`, `approve`, `rollback`, `remove` and `doctor`. `init`, `adopt` and `show --routes` still need rules 1 to 4. `bay server add|remove` and `bay service prune-webhooks` use rule 5a, then the working directory, and ignore 5b.
- `bay fleet link [PATH]` makes the link `~/.config/bay/fleets/<name>` to a fleet checkout. `<name>` is the `name` in its `bay.fleet.toml`. `PATH` defaults to the working directory. Bay never replaces an entry that exists. `bay fleet ls` shows the real path of a link.
- The "fleet not found" hint (also the one for a missing `BAY_FLEET_NAME` fleet) names the ways to fix it: `bay fleet init <name> --from <url>`, `bay fleet link <path>`, or `--fleet <path>`.

### Fixed
- `bay vault set` failed outside the fleet folder. It ran `ansible-vault` in the working directory, so Ansible did not find the vault password file and asked for a password. It now runs for the fleet, as `vault edit`, `view`, `encrypt` and `decrypt` do.

### Upgrade notes
- A command run in a folder next to exactly one fleet now acts on that fleet. Before, it stopped with "no fleet selected". Name the fleet with `--fleet` in scripts that must not guess.
- `fleet.source` in `bay status --json` and the `source` in `bay doctor --json` can now be "the fleet folder you stand in" or "the only fleet nearby". The `status.schema.json` enum has both values.

## [2.10.1] - 2026-11-05

The test suite now passes on NixOS. No change on a box.

### Fixed
- 5 tests failed on NixOS, because NixOS has no `/usr/bin/cat` and no tools in `/usr/bin:/bin`. The `bay-readlog` tests ran the box script with its Debian paths, and the `select-builder.sh` tests set `PATH` to `/usr/bin:/bin`. Each test now uses a folder of symlinks to this host's own tools. The box scripts keep their fixed paths. A release from a NixOS machine no longer needs `BAY_RELEASE_SKIP_CHECKS=1`.

## [2.10.0] - 2026-11-05

`bay provision` now locks the root password.

### Added
- `roles/users` locks the root password on every provision. Bay already refused root over SSH, but it never locked the password. Hetzner images ship with a locked root, so those boxes looked locked. A netcup image ships with a root password, and that password stayed valid at the provider console. New variable `users_lock_root_password`, default `true`.

### Upgrade notes
- Run `bay provision <group> --tags users` on each box to apply the lock. After that, root has no console login. Recovery without network is the provider's rescue system.
- Set `users_lock_root_password: false` in the fleet group vars before the provision to keep a console root password.
- A box whose root is already locked reports the task as unchanged.

## [2.9.2] - 2026-11-04

The first `bay deploy --rig` on a fresh box no longer fails at the Traefik restart handler.

### Fixed
- `roles/traefik`: the "Restart traefik" handler now checks that the container exists before it restarts it. On a fresh box the config is written before `deploy_stack` creates the container, and the restart failed with "image is not specified". The handler now skips the restart in that case. `deploy_stack` then creates the container with the new config. On an existing box the restart works as before.

### Upgrade notes
- No action needed.

## [2.9.1] - 2026-11-04

`bay provision` now works on a fresh Debian 13 minimal image.

### Fixed
- `provision.yml`: a new first task installs `python3-apt` with `raw` before the first apt task. A fresh Debian 13 image does not have the package, and the apt module could not install it for itself on Python 3.13. The first run failed and the second run worked. Ubuntu images already have the package, so the task changes nothing there.

### Upgrade notes
- No action needed. Existing hosts report the task as unchanged.

## [2.9.0] - 2026-11-04

Debian 13 (trixie) is now a supported target OS for `bay provision`, next to Ubuntu.

### Changed
- `tailscale_node`: the Tailscale apt key and repository URLs use the host distribution name (`ubuntu` or `debian`) instead of a fixed `ubuntu`. On Ubuntu the rendered URLs are the same as before.
- `crowdsec`: the role now uses the distro-independent CrowdSec source, `https://packagecloud.io/crowdsec/crowdsec/any/`. packagecloud has no source for Debian trixie. This is the source the official install script uses. The role removes the old `ubuntu/<codename>` line.
- `common`: `software-properties-common` is no longer in `common_packages` (not in Debian trixie, unused by Bay; existing hosts keep it installed).

### Upgrade notes
- Existing Ubuntu hosts move to the distro-independent CrowdSec source on the next `bay provision <env> --tags crowdsec`.
- The role removes the old `ubuntu/<codename>` line, so apt does not list the packages twice.
- Package versions are identical in both sources.
- The `netplan` role stays off by default and must stay off on Debian hosts. Do not set `netplan_enabled` to `true` there.


## [2.8.0] - 2026-11-04

Headscale moves to 0.29.7. Split DNS stops sending unknown names into a loop. `bay deploy --tags headscale` now also moves the Headscale container onto the pinned image.

### Changed
- `headscale_version` 0.29.3 → 0.29.7, in both pins. 0.29.4 stops a map request that only changes endpoints, DERP region or LastSeen from resending the whole node to every peer (juanfont/headscale#3417). 0.29.6 and 0.29.7 are security releases (Go 1.27.3 for the eMudhra intermediates, and the oss-scanner and Tailworm findings). No config change and no manual database step is needed.
- Split-DNS routes in `config.yaml` now have an empty resolver list (`domain: []`) in place of `- 100.100.100.100`. The Tailscale client treats an empty route as a suffix that its own resolver answers: names in the extra records resolve, other names get NXDOMAIN at once. The old value made the client's resolver forward the query to itself, so every name under a VPN domain without an extra record timed out, and clients showed the `dns-forward-failing` warning.
- The headscale role runs the reconciler for the `headscale` container alone after it renders the config (`container_lifecycle_only: [headscale]`, no orphan removal). A version bump now reaches the host with `--tags headscale`. Before, only a full `deploy_stack` run moved the image, and that run also reconciles Traefik and every other container on the box. The "Restart headscale" handler is skipped when the reconciler recreated the container in the same run, so nodes reconnect once, not twice.

### Upgrade notes
- Run `bay --fleet <path> deploy --rig --tags headscale --region <control region> <env>`. The container is recreated once and every node reconnects once. Back up `/opt/headscale/data/db.sqlite` first: 0.29.7 trims stored hostnames, endpoints and routes to its new limits at startup.
- 0.29.7 stops serving a route that is a single address inside the node ranges (for example `100.64.0.11/32`). Run `headscale nodes list-routes` before the upgrade if you approve such routes.
- With empty routes, a public name *under* a VPN domain that has no extra record now returns NXDOMAIN on tailnet clients, where before it timed out. Give such a name its own `headscale_extra_dns_records` entry.

## [2.7.1] - 2026-11-01

Multipath TCP (MPTCP) is now off by default on the host. The public exploit for CVE-2026-98432 requires an MPTCP listener, so this change reduces exposure. It does not fix the bug: the flaw is in plain TCP, and only a patched kernel resolves it.

### Added
- `common_mptcp_enabled` (default `false`): sets `net.mptcp.enabled` in the host network namespace with `/etc/sysctl.d/99-bay-mptcp.conf`. No Bay role requires MPTCP. Go 1.24+ daemons fall back to plain TCP when MPTCP is off. The task has its own tag, `mptcp`.

### Upgrade notes
- The new default applies to every fleet that upgrades, but not at once. It takes effect during the next provision that runs the `common` or `mptcp` tag, or during a full provision. It does not run during `bay deploy`, because `provision.yml` contains the `common` role.
- Run `bay --fleet <path> provision <env> --tags mptcp` to apply this setting immediately.
- If a host requires MPTCP, set `common_mptcp_enabled: true`.
- The sysctl applies per network namespace. Containers with their own network namespace keep their existing setting. Existing listeners keep MPTCP until their daemons restart.
- Run `sudo ss -HtlnipO | grep tcp-ulp-mptcp` to list those listeners. Do not use `ss -M` for this check: without the `mptcp_diag` kernel module, it outputs nothing and exits 0, which falsely indicates no listeners.

## [2.7.0] - 2026-10-30

The nftables role gets a pre-routing extension point, and drops IPv4 TCP with IP options by default (GH#4). The CVE-2026-98432 mitigation no longer needs a hand-placed file.

### Added
- `nftables_prerouting_rules`: a list of `{comment, rule}` entries. The role renders them into `/etc/nftables.d/bay-prerouting.conf` as the table `inet bay_prerouting` (hook `prerouting`, priority -350). That runs before conntrack, routing and Docker's DNAT, so a Docker-published port cannot bypass it.
- `nftables_drop_ipv4_options` (default `true`): drops IPv4 TCP packets that carry IP options (`ip hdrlength != 5`). Legitimate TCP does not use them. This mitigates CVE-2026-98432, a use-after-free in IPv4 option parsing.
- The role warns about each `*.conf` in `/etc/nftables.d/` that no Bay role writes. Bay writes only `bay-prerouting.conf` (nftables role) and `trellis-blocklist.conf` (crowdsec role). Other files stay in place but are unsupported.

### Changed
- A change to the pre-routing rules loads only that table with `nft -f`. It does not reload `nftables.conf` and does not restart Docker. `nft -c` checks the file before it is written, so a bad rule fails the task and leaves the live rules as they were. The role also loads the table when the file is unchanged but the table is missing from the live ruleset.

### Upgrade notes
- Run `bay --fleet <path> deploy <env> --tags nftables` on each fleet. No container restarts. The only `nftables.conf` change is a comment, so nftables is not reloaded.
- A host with the hand-placed CVE-2026-98432 file shows a warning for `/etc/nftables.d/cve-2026-98432.conf`. After the deploy, check that `nft list table inet bay_prerouting` shows the `hdrlength` rule. Then remove the old file and table: `sudo rm /etc/nftables.d/cve-2026-98432.conf && sudo nft delete table ip cve_2026_98432`.
- A host that needs IPv4 options on inbound TCP sets `nftables_drop_ipv4_options: false`.

## [2.6.2] - 2026-10-21

Security fix for the eMudhra CA incident. Three rig parts trusted the root "emSign ECC Root CA - G3", which signed eight bad intermediates.

### Security
- The local buildx builder runs `moby/buildkit:v0.34.1`, pinned by digest, in place of `buildx-stable-1` (v0.29.0). v0.34.1 is built with Go 1.26.10, whose x509 block list rejects the eight intermediates. The builder pulls every base image and pushes every build, so a MITM there poisons the supply chain.
- Zot mounts the host's `/etc/ssl/certs/ca-certificates.crt` read-only over its own bundle. Zot v2.1.15 is built with Go 1.25.8, and its bundle still trusts the root. The mount goes away when zot ships a build with Go 1.27.3 or newer.
- `bay-webhook` and `tailnet-identity` build from `python:3.12-slim` pinned by digest. That image ships `ca-certificates 20250419+deb13u1`, without the root. The webhook sends alerts to the Telegram API with the bot token in the URL.

### Added
- `git_deploy_buildkit_image`: the BuildKit image of the local builder. Set `""` to leave the choice to buildx.

### Changed
- `git_deploy` compares the builder's image with `git_deploy_buildkit_image` on each deploy. When they differ, it waits for the build lock, removes the builder and creates it again. Both builder paths do this: `setup_builder.yml` and the remote build server block in `main.yml`.

### Upgrade notes
- The first deploy after the update recreates the builder on every host that builds. `docker buildx rm` drops the local build cache, so the next build on each host starts cold. The task waits up to `git_deploy_build_lock_timeout` for a running webhook build. Do not run a second `bay deploy` against the build server at the same time.
- A builder that was registered by hand under another user (for example the admin user) still points at the old container settings. Remove that user's registration file, `~/.docker/buildx/instances/<builder>`. Do not run `docker buildx rm` as that user: it removes the new container.
- The first deploy that reaches `deploy_stack` recreates `zot` on the registry host and `bay-webhook` on each host that runs one, with or without `--rig`. Zot is down for a few seconds, so do not deploy the registry host during a push.
- `tailnet-identity` rebuilds only in a rig deploy: `bay deploy --rig <env> --tags tailnet_identity,deploy_stack`.

## [2.6.1] - 2026-10-09

Each release now gets a GitHub Release page with its changelog notes.

### Added
- `make release` creates a GitHub Release for the new tag. The notes are the tag's section of `CHANGELOG.md`.
- `scripts/release-notes.sh X.Y.Z` prints that section. If `gh` fails after the tag is pushed, the release still stands, and the script prints the command to rerun.

### Upgrade notes
- None. No code that runs on a box changed. No deploy is needed.

## [2.6.0] - 2026-10-09

A skill for coding agents. `bay skill install` teaches Claude Code, Codex, OpenCode and Pi how to use Bay.

### Added
- `bay skill install|update|status|uninstall|show`. It writes `SKILL.md` (the file `bay --skill` prints) to `skills/bay/SKILL.md` in the user-level folder of each agent harness found on the machine, and records every file in `~/.config/bay/skills.json`.
- Each file ends with a stamp, `<!-- bay-skill <version> <hash> -->`. Bay never overwrites a file without a stamp, and overwrites a hand-edited one only with `--force`.
- `bay self update` rewrites the recorded skill files after it moves the checkout.

### Changed
- `SKILL.md` teaches the v2 flow first: the three truths, `show`, `plan`, `approve`, `up`, the plan exit codes, `--log` for agent shells, and when to ask the operator. "Deploy services" in the task table is now `plan` then `up`.

### Upgrade notes
- Run `bay skill install` once on each machine where you use a coding agent. Later updates come with `bay self update`.
- No code that runs on a box changed. No deploy is needed.

## [2.5.4] - 2026-10-09

Docs only. Long docs get a contents list at the top.

### Docs
- `README.md` and every doc over 150 lines (22 files in `docs/`) start with a generated "Contents" list of their `##` and `###` headings. The anchors follow GitHub's slug rules.
- `make toc` rewrites the lists after a docs edit. `scripts/docs-toc.py --check` and `tests/test_docs_toc.py` fail when a list does not match its headings.
- Fixed a broken anchor link in `docs/features.md` (reconciler check mode).

### Upgrade notes
- None. No code that runs on a box changed. After you edit a heading in a long doc, run `make toc`.

## [2.5.3] - 2026-10-09

Docs only. The lockfile gets a plain-words overview, and the README is easier to read.

### Docs
- `docs/plan.md`, "The lockfile": a new "In plain words" part. It shows which actions move the lock (`bay up`, `bay rollback`) and which do not (a push, a held push), how the lock syncs through git, and that `bay deploy` and `bay provision` do not check for a fleet behind its remote, so pull first.
- `docs/plan.md`, the `bay up` steps: a receiver config change is a `bay-webhook` recreate that the plan shows (2.5.2), not a restart at the end of the run.
- `README.md`: shorter, plainer sentences throughout. No command, link or heading changed. One fix: Watchtower in monitor-only mode may pull a newer image, and the next `bay up` then plans a recreate.

### Upgrade notes
- None. No code changed.

## [2.5.2] - 2026-10-09

A change to the webhook receiver's config now shows in `bay plan` and in the `bay up` receipt.

### Fixed
- A change to the receiver config (`config.json`, `image-map.json`), for example a `watch` edit or a new build app, now recreates `bay-webhook` through the reconciler. `bay plan` shows it as a `bay-webhook` step and `bay up --json` lists it in `applied`. Before, an Ansible handler restarted the container and neither the plan nor the receipt showed it.

### Added
- The `bay-webhook` container carries the label `com.bay.receiver-config-hash`, a sha256 of the two rendered receiver templates, computed on the control node.

### Upgrade notes
- The first 2.5.2 `bay up` recreates `bay-webhook` once on each box with a receiver, because the new label is added. This is expected. A second `bay up` applies nothing.
- Under `bay up` the restart handler can still restart the receiver once before the container pass. This is harmless.

## [2.5.1] - 2026-10-08

Two projects that build from one repo each get an image for every pushed commit, `bay up` no longer moves `:latest` while a webhook build runs, and a webhook deploy stamps the receipt from the image that really started.

### Fixed

- A push that changes none of a project's build inputs now tags that project's image with the pushed commit (gap 39). Two projects can build from one repo and branch, each with its own `watch`. A push of only one project's code was skipped for the other. The other project then had no image for the repo head, and every `bay up` noted `code: kept <project>`. The webhook receiver now writes a `no_input_change` trigger instead of skipping the push.
- `rebuild.sh` checks the diff itself. When no input changed, it tags the previous commit's image. On the box it runs `docker tag`. In the registry it runs `imagetools create --prefer-index=false`. There is no build, no recreate and no alert. The log says `no-input-change push <commit12>: tagged, run bay up`. When its own diff finds an input change, it builds. When there is no previous commit, or no image of it, the push is skipped as before (`... skipped (as before)`).
- Build inputs are the `watch` paths. Without `watch`, they are a `[build]` context narrower than the repo, plus the Dockerfile. `ignore` paths are removed. The project's own `bay.toml` and its mounted files are added. A project with no `watch` and the repo root as its context still builds on every push.
- `bay up` and `bay rollback` no longer move `:latest` while a webhook build promotes and starts its image. codepin takes the build lock that `rebuild.sh` holds for its whole run (`git_deploy_build_lock_path`) before it moves `:latest` or `:previous`. It waits at most `container_lifecycle_build_lock_wait` seconds (default 300) and plans again under the lock. On a timeout, `:latest` stays, the move is `skipped` (`build running: ...`) and `bay up` notes the container as kept. A deploy that moves nothing never waits. The codepin report has a new field `build_lock`.
- codepin finds the target image by its commit label when `<image>:<commit12>` is not on the box. It tags that image and goes on. This removes a false `kept` note for a container whose `:latest` carries the pin's label while the container runs another image.
- A webhook deploy stamps the receipt from the image that really started. After promotion, `rebuild.sh` reads the image ID of `:latest` (or of the pulled image) once. It compares that ID with the image the container runs. When they differ, it logs `started image differs from promoted :latest: ...`. The receipt then names the commit label of the started image, or no commit. It never names the pushed commit, and the pushed commit is not marked failed. On the pull path, an image without a revision label passes the revision check only when the container runs the image ID read after the pull.
- `rebuild.sh` lists the changed files with `git diff --name-only --no-renames` in both decisions (`_no_input_change` and `_config_only`). With rename detection, a build input moved to `docs/a.txt` listed only the new path. A removed input then looked like no input change, and an input moved into a config path looked like a config-only push. Now the old path counts, and the push builds.
- The webhook receiver pins `pathspec>=1,<2` (it was `>=0.12,<1`). The receiver, the box-side matcher and the parity test now follow the same pathspec major version. The receiver image changes.

### Upgrade notes

- The receiver code and its pathspec pin changed. The next `bay up` recreates `bay-webhook` (receiver hash), which also clears its replay memory. The box gets the new `bay_reconcile.pushinputs` module with the reconciler package.
- A normal `bay up` ships the new reconciler, the codepin task and `rebuild.sh`. No provision is needed.
- A 2.5.1 receiver in front of an older `rebuild.sh` builds a no-input-change push as a normal push. The normal deploy ships both together.
- A push that changes only `ignore`d files, or only files outside `watch`, now runs `rebuild.sh` (a fetch, then a tag or a skip). Before, the receiver skipped it. It builds only when its own diff finds an input change.
- A container whose `:latest` or `:previous` is labelled with its pin, but which runs another image, is recreated to the pin at the next `bay up`. Before, it was kept.
- `bay up` can wait up to 300 seconds while a build runs on the box.

## [2.5.0] - 2026-10-08

A registry retag keeps the image ID, the deploy receipt names the running code of tag-only images, a backup run checks every snapshot, and the database role step stops reporting `changed` on every run.

### Added

- The deploy receipt names the commit of a container that has no commit label, when its image has exactly one commit tag (12 lowercase hex) in the container's own image repository. A tag of another repository never counts. Container rows get `commit_source` (`label`, `tag` or null) and `commit_tags` (the own-repo commit tags of an unlabelled container's image, else null). The change is additive: `receipt_version` stays 1 and `status_version` stays 2.
- `bay show` prints `code <c12> (tag)` when the commit comes from a tag, also when the pin is one of several own commit tags. `bay show --json` has `envs[].running.code_source`.
- `bay plan` names each build container whose running code is unknown: `code of <name> on <box> is unknown (no commit label or tag); up will try to pin it to <c12>`. In `track = "pin"` the note ends `up will stop unless <box> has or can pull an image tagged <c12> (track pin)`. For an in-fleet project or an adopt commit, the note has no last clause. There is no new step and no change to the exit codes.
- Filters `bay_scram_verifier`, `bay_md5_verifier` and `bay_db_password_verifier` compute a Postgres password verifier on the control node.
- A check-mode task, "Predict database, role and password changes", reads the database state in a read-only session.
- A test fails when a single-source `docker buildx imagetools create` under `roles/` has no `--prefer-index=false`, also when the command continues over several lines.

### Changed

- The backup role accepts restic 0.19.x. The assert is now `>= 0.17.0` and `< 0.20.0`. The size check reads the JSON from the last stdout line that starts with `{`, so a progress line before it no longer breaks the check.

### Fixed

- A registry retag copies the manifest as it is. `rebuild.sh` runs `docker buildx imagetools create --prefer-index=false` at all three single-source retag sites: the config-only push (remote strategy) and the `:latest` repoint when the commit is already in the registry. Before, buildx wrapped the manifest in a new index: same child, new top-level digest. On a box with the containerd image store that digest is the image ID, so a config-only push recreated the container (gap 34).
- `rebuild.sh` renders `IMAGE_REGIONS` in sorted order. `bay_image_region_map` iterated a set, so the task "Deploy rebuild script" reported `changed` on every run (gap 35).
- The backup size check reads every snapshot the run made, by id (`restic stats <id>`). Before, a run with several databases checked only the last one (`stats latest`). A small snapshot fails the run, and the alert names the file. A size that cannot be read now fails the run with `backup.failed`.
- A second failing database in one run no longer trips `set -u` in `backup_from`.
- `bay up` no longer notes `kept` when the box already runs the target commit, for example after a local build that tagged only `:latest`. The move is `noop` with `already running <c12>`. If `:latest` points at another image, codepin first moves that old `:latest` to `<repo>:previous`, then points `:latest` back at the running image (gap 37).
- The task "Provision databases, roles and grants" no longer reports `changed` on every run (gap 36). A read step fetches each role's verifier kind and its SCRAM `<iter>:<salt>`, never the keys. The control node computes the verifier of the password from the encrypted secrets file. The server sets the password only when the stored verifier differs. A rotated password is still set and reported. The password and the verifier travel as psql variables, never inside the SQL text (see the review fixes).

### Pre-release review fixes (2.5.0)

- Database passwords never sit inside SQL text (security). In the first 2.5.0 draft, and in every release before, the password was a literal inside `DO $bay$ ... $bay$`. A password with `$bay$` in it ended that body. With a newline and a psql meta-command after it, the rest ran as SQL as the database superuser; a test proves the old template created a superuser role that way. The script now sets the password and the computed verifier as psql variables (`\set bay_pw '...'`, with every `'` and every `\` doubled and a newline written as `\n`) and reads them as `:'bay_pw'`. Each create or alter statement is a guarded `SELECT format(...)` run by `\gexec`, and the grants run unconditionally as before, so the script has no `DO` block left. The check-mode predict script holds only the verifier. A YAML int password is cast to a string, so it is compared too. Tests run passwords with `'`, `\`, `$bay$`, `$$`, `:`, `;`, spaces, a newline, a leading `-` and an int against real Postgres 17 and 18: each sets, logs in, and the next run reports no change.
- Commit tags count only in the container's own image repository. A 12-hex tag of another repository on the same image no longer names the commit and never becomes the receipt's `image`. The codepin noop check uses the same rule. The new receipt field `commit_tags` lists the own-repo commit tags of an unlabelled container's image. When `commit` is null and the pinned commit is among them, `bay plan` and `bay show` read the running code as the pin, source `tag`. So after a config-only push gives the running image a second tag, `bay show` keeps `code <pin12> (tag)`.
- The unknown-code note in `track = "pin"` now says that `bay up` will stop unless the box has or can pull the image. The verdict stays: the plan reads only the receipt, not the images on the box, and a push in pin mode builds that image, so `bay up` does not always fail.
- The retag guard test joins backslash-continued lines before it matches. Before, a one-source `imagetools create` whose line ended in `\` read the backslash as a second source and passed without the flag.

### Upgrade notes

- Remote build strategy: the build server needs buildx 0.15 or newer. On buildx 0.12 to 0.14 every retag fails with `unknown flag` and the push ends as `build.failed`. There is no fallback. The next `bay up` renders the new `rebuild.sh`, so no separate deploy is needed. Index tags that are already in the registry stay. A box that already runs one has the same image ID.
- Backups: the restic pin stays 0.17.3. The role never upgrades an existing binary. The backup scripts reach a box only through `bay --fleet <fleet> deploy <env> --tags backup`, because `bay up` runs only the stack, unless the plan has a volume backup step (then `bay up` adds the `backup` tag). Redirect the output of that command, because `bay deploy` has no `--log`.
- Receipt and plan: no manual step. The first receipt after the upgrade fills the commit. Until then, the plan reads the old receipt and may note unknown code for a container that has a tag.
- Databases: no manual step. A role stored as md5 on a scram-sha-256 server is set once more, then compared. `bay plan --remote` (deploy in check mode) now opens two read-only psql sessions per database accessory. The comparison needs a superuser `POSTGRES_USER`, which the official image makes. Without one, the old behaviour stays. Test CI with docker pulls `postgres:17-alpine` and `postgres:18-alpine`. `BAY_TEST_PG_IMAGES` overrides them.

## [2.4.0] - 2026-10-08

The plan predicts the receiver recreate and drops a false push note, two projects in one app repo both get commit tags, jobs get a timeout and entrypoint-safe commands, a failed dump no longer stores a cut-off backup, and a route of a box that has not deployed since the pin reads `unknown`.

Spec 01: plan and up notes tell the truth

- `bay up` no longer asks you to push a `bay adopt` commit that is already on a branch of the remote. It asks the remote first (as the plan already did). The note "is the bay adopt commit; no code moves, git push it after this bay up" now comes only when the commit is not on the remote, or when Bay cannot tell. In every case `bay up` still takes the adopt commit and moves no code for it. Before, the 2.2.0 gates printed this note for eight apps whose adopt commits were already pushed.
- `bay plan --remote` predicts the `bay-webhook` recreate when the receiver changes. Bay hashes the receiver files on the control node (`bay_tree_hash` in `filter_plugins/bay_filters.py`: sha256 over the file contents in sorted path order, with `__pycache__`, bytecode, dotfiles (but not `.dockerignore`), `*~` and `*.swp` left out, a dangling symlink an error, and mtimes and modes not read). It puts the hash on the image and on the container as the label `com.bay.receiver-hash`. The label is part of the container spec, so a new receiver changes the config hash, also in check mode, where the image is not built. The box then predicts `recreate`, with the reason `labels: differ for com.bay.receiver-hash`. With the same receiver files it predicts `noop`. Before, the check-mode run saw the old image ID and predicted `noop`, and the real `bay up` then recreated `bay-webhook` on every box.
- The receiver image is also rebuilt when its `com.bay.receiver-hash` label is not the hash of the receiver files. Before, an image that an earlier run left stale (files copied, build failed) stayed until the files changed again.
- Docs: plan.md (the adopt note, the check mode list, the receiver image), build-pipeline.md and reconciler.md.

Spec 02: commit tags for two projects in one app repo

- A push that changes only the `bay.toml` of one project now also counts as config only for every other project that builds from the same repo and branch. `bay up` pins each project of the repo at the repo's head, so each image needs the commit tag of that push. Before, the push gave the other project no tag, and the next `bay up` kept its code (`code: kept <container> (<image>:<commit12> is not on this box)`). The second adopt commit of two projects in one repo hit this.
- The compile adds no key. At render time, `rebuild.sh` gets `SHARED_TOML_PATHS` per service and the webhook receiver config gets `shared_toml_paths`: the `bay.toml` paths of the other projects of the same repo and branch (filter `bay_shared_toml_paths`). Only a project whose `bay.toml` is in the app repo gets them. The files that the other project's mounts read do not count, because such a file can be an input of this project's build.
- The webhook receiver passes a push of one of those files whatever `watch` and `ignore` say, and logs `config file changed: <files>`, as it does for the project's own `bay.toml`.
- Local builds share one checkout per repo and branch. For a container with no `com.bay.commit` label (created before 2.1.0), the second service's run read the HEAD that the first service's pull had left, saw no change, and built. Each service now keeps its own mark in the checkout, the git ref `refs/bay/seen/<service>`: the commit the checkout was at after that service's last pull. The first run after the upgrade gives every service of the checkout a mark at the current HEAD. Remote builds have one checkout per service and are unchanged.
- A remote build still tags in the registry only. The box pulls `<image>:<commit12>` at `bay up`.
- Docs: build-pipeline.md ("Config-only push" and the order of the guards), the observability contract (row 20, and the line numbers of every row), bay-toml.md and plan.md ("bay adopt").

Spec 03: deploy idempotence, job timeouts and entrypoint-safe commands

- Env directory (gap 33): the zot task that creates `<stack_dir>/env` now sets the same owner, group and mode as `deploy_stack` and `traefik` (owner app user, group `docker`, mode 0750). It set 0755 with group app user, so on a box that ran all three tasks the mode flipped on every deploy and two tasks reported changed. Docker reads the zot env file as root, so 0750 is enough. A test parses the roles and fails when the tasks disagree.
- Jobs: a new optional job key `timeout` (integer seconds, 1 to 86400, default 3600) becomes `TimeoutStartSec` of the job. The shared `bay-job@.service` carries the default 3600. Each job gets a drop-in `bay-job@<job>.service.d/timeout.conf` with its own value. Past the limit systemd stops the run and `ExecStopPost` removes the container. The compile writes `timeout` into `jobs:` only when the job sets it. A job that is gone loses its drop-in. The timer keeps no `Persistent=` setting, so a run missed while the box was off is not made up. The docs say so.
- Command forms: `release` (project, per environment) and a job `command` accept a string or a non-empty list of strings. A string runs as `/bin/sh -c "<cmd>"` with the image entrypoint overridden, so an image with `ENTRYPOINT ["node"]` no longer runs `node sh -c ...`. A list keeps the image ENTRYPOINT and is passed to it as the arguments, so `release = ["bin/migrate", "up"]` runs `node bin/migrate up`. The same rule holds in the reconciler (`run_release`), in `rebuild.sh` (`_run_release`) and in the job script. In the shell templates each list element is quoted on its own, and the hostile-render test covers the new paths.
- The compiled output of a string `release` or `command` and of a job without `timeout` is unchanged, byte for byte. The compile writes a list as a YAML list. The `services.yml` schema accepts both forms.
- Docs: `bay-toml.md` and `services.md` describe the two command forms, `timeout` and the missed-run rule.

Spec 04: backups that cannot be cut off

- No backup method pipes its dump into `restic backup --stdin` any more. A dump that failed mid-stream closed the pipe like a finished one, and restic stored the cut-off dump as the newest snapshot before the script sent `backup.failed`. restic now runs the dump command itself (`restic backup --stdin-from-command`) and stores no snapshot when the command exits non-zero. This covers `pg_dump`, `mysql` (`mysqldump`), `redis` (the `docker cp` of the RDB) and `file` (every volume backup, the Headscale state and an accessory with `method: file`). The dump commands are unchanged: the same `docker exec` user, env and flags. The snapshot file names are unchanged (`<name>.sql`, `<name>-<db>.sql`, `<name>.rdb`, `<name>.tar`), so `restore.yml`, `bay backup list`, `bay backup restore` and the snapshot size check read them as before.
- The `backup.failed` text changes. A failed dump reads `Dump command failed with exit code <n>, no snapshot stored (<file>)`; the script reads `<n>` from restic's error line (`command failed: exit status <n>`), and the dump command's own error is in the journal. When restic fails for its own reason, the text is `Restic backup failed with exit code <n> (<file>)`. If a later restic changes the wording of that error line, a failed dump falls back to the restic text: still an alert, still no snapshot.
- `pg_dump` with several databases: a failed database no longer hides behind a later one that succeeds. Before, only the exit codes of the last database were checked. Each database is still its own snapshot, the next one still runs, and the alert names the first failure.
- The backup role stops when the restic at `backup_restic_bin` is older than 0.17.0, the first version with `--stdin-from-command`, or is 0.19.0 or newer (see the review fixes). The role still installs `backup_restic_version` (0.17.3) only when no binary is there. It does not upgrade an existing one. Under `--check` the version is not read and the check is skipped.
- A deploy waits for a running volume backup (lock `<stack_name>_<volume>.lock`) before it recreates containers, in the same task and with the same 300 s timeout as for accessory backups. Only volumes whose container runs on the box are waited for.
- Redis restore fix: `bay backup restore` of a `redis` accessory wrote a tar archive to `/data/dump.rdb`. The `<name>.rdb` snapshot holds the output of `docker cp <name>:/data/dump.rdb -`, a tar with one entry `dump.rdb`, and the restore copied it as a plain file. It now unpacks it with `docker cp - <name>:/data`. The backup format does not change, so existing Redis snapshots restore correctly with 2.4.0. The container is stopped while the file is replaced and now starts again also when the restore fails (before, a failed restore left it stopped).
- Docs: backups.md describes the new command, the failure behavior and the volume lock wait.

Spec 05: route status and the last route removal

- `bay show --routes` says `unknown`, not `drift`, for a route whose box has not deployed since the pin. The receipt must list routes and must come from a deploy with the pinned routes: Bay reads the compiled services file at the receipt's fleet commit and compares its `tailnet_proxies` with the pinned map. The check costs one git call for the whole table. `--json` has a new `running_current` field.
- Removing the last tailnet route now removes `dynamic/tailnet-proxies.yml` from the ingress box. Traefik drops the routers, the receipt lists no routes, and the plan step converges. Check mode predicts the removal. A fleet with routes renders the file as before.
- Docs: plan.md and tailnet-ingress.md.

Pre-release review fixes (2.4.0)

- Route status: the `git log -G` pin check is gone. It missed domain list items (an alias edit) and matched `domains:` and `entrypoint:` lines of services. Bay now reads the compiled services file at the receipt's fleet commit (one git call) and compares its `tailnet_proxies` with the pinned map. Equal: the receipt speaks (`ok` or `drift`). Different, a commit the local clone does not know, or no `fleet_commit`: `unknown`. A route alias edit reads `unknown` until the ingress box deploys; an unrelated service edit leaves `ok`.
- Webhook receiver: a push of a sibling project's `bay.toml` passes only when every other changed file is a config file or matches this project's own `watch`. A sibling `bay.toml` plus sibling code outside the watch is skipped for this project, as in 2.3.0. Before, it passed, and `rebuild.sh` refused it as config only, so it built and recreated this project. A skipped push can still end in a build when a later push of only a sibling `bay.toml` has the skipped code in its diff range. That is safe (docs/build-pipeline.md).
- A failed tag command on a config-only push is a failed push. `docker tag` and `docker buildx imagetools create` ended in `|| true`, so the push reported success and `bay up` then found no `<image>:<commit12>`. The script now logs `config-only push <commit12>: tag failed`, counts a failure for the circuit breaker, sends `build.failed` with the output of the command, and exits 1. It builds nothing. New row 22 in the observability contract.
- The backup role refuses restic 0.19.0 and newer: 0.19 prints a progress line before the JSON of `restic stats --json`, so the snapshot size check would fail after every backup. A box needs restic 0.17.0 up to 0.18.x.
- A `tailnet_proxies:` that is null (an empty key in YAML) reads as no routes in the Traefik role (the removal task, the render task and the template) and in the Headscale templates. `default({})` alone keeps null and `length` of it failed.
- A dump that exits 0 and writes nothing no longer leaves a snapshot. restic fails with `no data read` but still stores a snapshot of the empty file. The script removes it (`restic forget` of the id restic printed for this run), sends `backup.failed` with `Dump produced no data, no snapshot stored (<file>)` and exits 1. The script also reads the exit code of a failed dump from restic's `Fatal: command failed:` line, not from the first `command failed:` in stderr. backups.md says `--stdin-from-command` and notes the Redis restore change.
- CI installs the restic the role pins (version and sha256 from `roles/backup/defaults/main.yml`, checked before use) and sets `BAY_TEST_RESTIC`, so the backup tests run against the real binary. The tests do not use the network.
- String commands: a string `release` or job `command` bypasses the image ENTRYPOINT entirely. A wrapper entrypoint ending in `exec "$@"` does not run. bay-toml.md and services.md say so and recommend the list form for an image that needs its entrypoint.
- The deploy wait for volume backups names its locks with `stack_name | default('bay')`, so a render problem cannot turn into "wait for nothing" under `ignore_errors`.
- `bay_tree_hash` leaves editor files out (dotfiles other than `.dockerignore`, `*~`, `*.swp`) and raises on a dangling symlink instead of skipping it. The Dockerfile of the receiver copies named files only, so none of these is a build input. The hash value differs from the first 2.4.0 builds; the label is new in this release, so nothing is affected.
- Jobs: the deploy prunes an orphan `bay-job@<job>.service.d` directory of a removed job even when its timer and script are already gone, and reloads systemd. The job `timeout` has a maximum of 86400 seconds in both schemas.

### Upgrade notes

- `bay-webhook` is recreated once per box. The first `bay up` (or `bay deploy`) of each box env with a build app after 2.4.0 rebuilds the receiver image and recreates the container: the receiver code changed (spec 02), and the running container and its image have no `com.bay.receiver-hash` label yet (spec 01). `bay plan --remote` shows this as a `bay-webhook` recreate step with the reason `labels: differ for com.bay.receiver-hash`. It is expected, and it belongs in the 2.4.0 allowed set. The next plan predicts `noop` for `bay-webhook`.
- Shared app repo rule: a push that changes only the `bay.toml` of one project is config only for every project that builds from the same repo and branch, so each of their images gets that commit's tag. `rebuild.sh` and the receiver config change on every box that builds a project. Only projects that share an app repo with another project get a non-empty `shared_toml_paths`. A project of a shared repo whose pinned commit has no image tag (the second adopt commit before 2.4.0) gets it from the next push that changes only a `bay.toml` of that repo, or from a redelivery of that push in the GitHub webhook settings, once 2.4.0 is deployed on the box that builds it. The build log says `config-only push <commit12>: run bay up`. Nothing builds or recreates.
- Job timeout: every existing job gets a `timeout.conf` drop-in with the default of 3600 seconds on the next deploy. A job that ran longer than an hour is now stopped. Set `timeout` on it first. The `deploy_stack` role carries the job tasks, so a normal `bay up` installs the drop-ins. No `provision` run is needed.
- String commands run through the absolute path `/bin/sh`: a string `release` or job `command` runs as `/bin/sh -c "<cmd>"` with the image entrypoint overridden. A release or job that ran as `sh -c "<cmd>"` on an image with an exec-form ENTRYPOINT was broken before (the entrypoint received `sh -c ...`). An image with no `/bin/sh` cannot run a string command. Use a list there, which keeps the image ENTRYPOINT. A string command bypasses the image ENTRYPOINT entirely: a wrapper entrypoint that sets things up and ends in `exec "$@"` no longer runs for a string `release` or job `command`. Use the list form for an image that needs its entrypoint.
- Backup script: the new script reaches a box only when the `backup` tag runs, and a plain `bay up` runs `deploy_stack` only. On each environment with `backup_enabled: true`, run `bay --fleet <path> deploy <env> --tags backup` once. The deploy wait for volume locks comes with the next `bay up` or `bay deploy`.
- restic must be 0.17.0 or newer and older than 0.19.0, and the backup role now asserts it: a box with another restic stops the `backup` tag with a message. Remove the binary and run the tag again, and the role installs 0.17.3. The role does not upgrade an existing restic. All boxes with backups ran restic 0.17.3 at release time, so no upgrade is needed.
- restic 0.19 is not supported yet, and the role refuses it (see the review fixes). Do not move `backup_restic_version` to 0.19 without a fix to the snapshot size check: restic 0.19.0 prints a progress line on stdout before the JSON of `restic stats --json`, and the script reads that JSON with `jq`.
- `mysql`: the password still reaches the dump as `docker exec -e MYSQL_PWD=<value>`, as before. That argument list is now also restic's, so the value shows in the process list of the restic process too, as it did for `docker`. restic does not store the command in the snapshot.
- The first `bay up` or `bay deploy` that touches a box with the zot S3 driver sets its `<stack_dir>/env` to 0750, group `docker`. The next one reports no change for that directory.
- Route status `unknown` rule: `bay show --routes` reports a route as `unknown` until the ingress box has deployed from a fleet commit whose compiled `tailnet_proxies` equal the pinned ones. Only such a receipt can report `drift`. An edit of a service in the compiled file does not make a route `unknown`; an edit of a route alias does. A receipt with no fleet commit, or with a commit that the local fleet clone does not know, also reads `unknown`, so pull the fleet before you read the table.
- A fleet that removed its last route and still has the old route file on the box: the next `bay deploy <env> --tags traefik` (or any `bay up` on the ingress box env) deletes the file. Nothing changes for a fleet that still has routes.

## [2.3.0] - 2026-10-08

Every key the validator accepts now deploys or is an error. The receipt lists routes, and `bay validate` checks the boxes against the inventory.

Spec 04: the compiler deploys what it validates

- `release`: the compile writes it on the main container (the env value wins). The reconciler runs it once in a one-shot container `<name>-release` of the new image, before it creates or recreates the container. A non-zero exit or a timeout (`bay_release_timeout`, 600 s) fails that action, and the old container keeps running. A push build runs it before the swap. On a failure `build.failed` fires and the old container keeps running. For a local build `:latest` stays where it was. For a remote build the build server has already pushed `:latest` to the registry, and that stays moved: the box pulls the image, runs the release with it, and on a failure points its local `:latest` tag back at the running image. A change of `release` alone recreates nothing.
- `[[jobs]]`: compiled to a top-level `jobs:` map (`of`, `schedule`, `on_calendar`, `command`, `memory`). `deploy_stack` installs a script, the one-shot `bay-job@.service` and a UTC `bay-job@<job>.timer` on the box of the main container. The job runs the main container's current image, env file, network and mounts. A job that is gone loses its timer and script. A cron line that sets both the day of the month and the day of the week is a compile error. A job change is a safe plan step of kind `job`.
- A routed service with neither `image` nor its own `build` shares the project build. It gets a copy of the main build plus `build.shared_from`. `bay_build_dedup_map` makes the member without `shared_from` the primary, so the main container builds and the service re-tags its image. An internal service that does this stays unsupported.
- Service `path`: the service gets the main domains and a `Host(...) && (Path(p) || PathPrefix(p/))` router. Its priority is the rule length, so it outranks the main container's router in every shape. The prefix is not stripped. `bay validate` checks (domain, path) pairs for collisions.
- Volume backups: a volume mount with `backup` true (the default) compiles to a top-level `volume_backups:` entry (`container`, `path`, and `schedule` and `retain` from the project `[backup]`, then the fleet `[defaults.backup]`). The backup role adds a restic `file` target `<stack_name>_<volume>`. It reads the path through the Docker daemon (`docker cp`). `bay backup restore <env> <stack_name>_<volume>` extracts into the volume's mountpoint with the container stopped. A change is a safe plan step of kind `backup`, and `bay up` then also runs the `backup` tag.
- `access` keys other than `mode` on a main container that is internal in an environment are a validation error. Before, the compiler dropped them silently.
- `[tailnet] allowlist`: compiled to a top-level `tailnet_allowlist:` list. On every deploy it becomes `vpn_allowed_ips`, with `127.0.0.1` and `::1` kept, before the Headscale range is appended. `bay validate` warns while group_vars also sets `vpn_allowed_ips`. `bay gateway status` prints the enforced list, and `bay doctor` fails when it is empty.
- Docs: plan.md, bay-toml.md, services.md, tailnet-ingress.md and backups.md describe the keys above as deployed.

Pre-release review fixes (specs 04 and 05)

- `-release` is a reserved service suffix, like `-vpn`, `-public`, `-health` and `-new`. A service key that would collide with the one-shot `<name>-release` container is a compile error and a `bay validate` error. A failed push build removes a leftover `<name>-release` container only when its `com.bay.release-of` label names the service.
- The reconciler no longer force-removes a running `<name>-release` container. It removes a leftover only when it is created, exited or dead, and fails the release with a message that names the container when one is still running (a migration that a webhook build started).
- `release` together with `update = "auto"` is a bay.toml validation error, for the project and per environment. Watchtower recreates the container without running the release.
- `path = "/"` on a service is a validation error: it would take every request of the domain. `/api` and `/api/` are one route. Two services whose paths differ only by the slash collide in `bay toml validate` and in the `bay validate` domain check. The match stays case-sensitive, unlike `vpn_routes`; docs/bay-toml.md says why.
- `bay backup restore` of a volume stops every running container that mounts the volume, not only the owner, and starts that same set afterwards (also after a failure). When no targeted box runs the container of the volume, the restore fails and names the container. Before, every box ended and the command printed "Restore complete".
- A failed `bay up` that ran extra tags (`backup`, or `headscale,traefik` for a route) prints the retry: `bay deploy <env> --tags <the tags that up used>`. The failed up has already committed `services.yml`, so a second `bay up` plans no step and would skip those tags. The JSON result has `deploy_tags`.
- A cron step as wide as its field (`0 */24 * * *`, `*/60 * * * *`) compiles to the first value of the field. It became `00/24`, which systemd rejects.
- The receipt no longer crashes on a route file that is not valid UTF-8: `routes` is `[]`.
- The container monitor skips containers with the `com.bay.job-of` label in the restart-loop check. A job that runs every few minutes raised `container.restart_loop`. A failing job still raises `container.crash`.
- The job script scan on the box no longer warns about a missing `jobs/` directory on every deploy of a box that has no jobs.
- Docs: layout-scenarios.md and the README say that path, jobs, volume backups and routes deploy since 2.3.0. tailnet-ingress.md and this entry say that `bay doctor` fails on an empty allowlist, not that it shows it (`bay gateway status` prints it). plan.md says what a route-only up records as `receipt_commit`. build-strategies.md says that `bay up` deploys the whole box environment, and a test keeps that sentence in every doc that names `bay up`.

Spec 05: routes, boxes and validator checks

- The deploy receipt lists the tailnet routes the box serves. `bay_reconcile.receipt` reads the route file the traefik role rendered (`dynamic/tailnet-proxies.yml` in the stack directory) and writes it as `routes`: one `{name, domains, upstream, pass_host_header, identity_inject, entrypoint}` per route, `[]` on a box with no route file. The role passes `stack_dir` in the receipt meta. The field is additive: `receipt_version` stays 1 and `status_version` stays 2. `status.schema.json` declares it. `bay show --routes` now has a RUNNING column to compare.
- `bay status --env <env>` (no `--json`) prints one line per box of that env: the result, the deploy time, the container count and, for a receipt that lists routes, the route count. Plain `bay status` still reads no box. `--no-remote` skips the read.
- Route-only plan and up. When no project has `[deploy.<env>]` and `<env>` is the box env of `[tailnet] ingress_box`, `bay plan <env>` compiles the whole fleet at its pins and shows the route steps (and any other compile difference). The plan has no project and the note `route-only plan for <env>`. `bay up <env>` writes `services.yml`, commits `bay: up <env> (routes)`, deploys `<env>` (with `headscale,traefik` on a route step), reads the receipts and pushes the fleet. It pins nothing and writes no lock. A plan with zero steps still deploys. A step that belongs to a project blocks a route-only plan, because nothing would pin it. Any other env with no project keeps the old note and refusal.
- `bay validate` checks that `[tailnet] ingress_box` is the Headscale host: `access_gateway` must be `headscale`, and with `headscale_control_region` set, the ingress box's region (`region` from `group_vars/<box group>/`, else the box group, else the box name) must equal it.
- `bay validate` checks the boxes against the inventory: the box env needs a host or a group of that name in `hosts/<box env>` (error, with the `[<box env>:children]` hint), a box `group` must be a group there (error), and a box name that is neither a host nor a group there is a warning.
- One `access_gateway` default. `config.access_gateway_type()` returns the value of `group_vars/all/access_gateway.yml`, else the value in `roles/access_gateway/defaults/main.yml` of the framework checkout (`wireguard`). `bay doctor`, `bay gateway`, `bay region` and `bay validate` use it. Before, `bay doctor` read a fleet with no `access_gateway.yml` as `none`, and `bay gateway` assumed `headscale` in one place.
- `bay doctor`: with `wireguard`, an empty `vpn_allowed_ips` (or an empty `[tailnet] allowlist`) fails only when a service uses `access: vpn`. A fleet that serves everything public needs no list.

Docs fix

- backups.md: the dump commands and the manual Headscale restore used `docker compose`. Bay creates the containers with `docker run`, and the compose file only describes the stack. The dump table now names `docker exec` and `docker cp` on the container named after the accessory key, and the Headscale restore runs `docker stop headscale` and `docker start headscale`.

### Upgrade notes

- `backup = false` is no longer needed on volume mounts. A volume mount with the default now gets a backup entry. The backup runs when `backup_enabled` is true in the box env. A backup change makes `bay up` run the `backup` tag as well.
- When `bay.fleet.toml` sets `[tailnet] allowlist`, it is enforced: it replaces `vpn_allowed_ips` from group_vars for the `vpn-only` allowlist on the next deploy. No live fleet sets it today. If you add it, make sure it lists every address that must still reach tailnet-mode services. Run `bay validate` first and read the warning.
- The first `bay up` (or `bay deploy`) of each box env after 2.3.0 ships the new `bay_reconcile` and rewrites that env's receipt with `routes`. Until then `bay show --routes` reports RUNNING as `unknown` and `bay status --json` shows no `routes`.
- A `bay up <ingress box env>` with no project on that env now deploys (route-only) instead of stopping with "nothing to deploy". Read its plan first: it deploys the whole box environment.
- `bay validate` (and the pre-deploy gate of `bay deploy` and `bay up`) can now fail on a fleet whose `ingress_box` is not the Headscale host, whose hosts file has no group named after the box env, or whose box `group` is missing from the hosts file. Fix the fleet file or the hosts file.
- `bay doctor` on a fleet with no `group_vars/all/access_gateway.yml` now reports `wireguard` (what the boxes deploy), not "no access gateway".
- A bay.toml with `release` and `update = "auto"` (project or environment) now fails `bay validate` and `bay toml validate`. Set `update = "notify"` or `"off"`, or drop `release`. A service with `path = "/"` fails too: write a prefix. Rename a service key that ends in `-release`.
- `bay backup restore` of a volume now stops every container that mounts the volume for the length of the extract. Plan for the downtime of each of them.
- After a failed `bay up` with a route or a backup step, do not run `bay up` again to retry. Run the `bay deploy <env> --tags ...` line that the error prints.

## [2.2.0] - 2026-10-08

Spec 01: plan, show and rollback tell the truth

- `bay plan` in branch mode shows a step when the box runs code older than WANTED (a held push, or a build not deployed yet): kind `image`, action `update`, risk `safe`, one per container. `bay up` already moved that code; the plan said nothing before. The note `code at <running>, config pinned at <pin>` ends with `, WANTED <commit>` when WANTED is not the running code.
- `bay show` names the running code: RUNNING prints `<container> code <commit12>` per build container (`code ?` when the receipt names none). `bay show --json` has `envs[].running.code`, and each container has `commit`.
- New status word `ahead`: WANTED is ahead of the pin and every build container runs WANTED (a push deployed it). Run `bay up` to pin it. `behind` now means the box does not run WANTED yet. Order: HALF, unknown, drift, ahead, behind, ok.
- `bay up` exits 40 when the deploy failed only because a build container has no image yet (the first deploy of a build app). It names the way out: push to the deploy branch, wait for the build, run `bay up` again. A push cannot build on a box that has no clone of the app repo yet, because `rebuild.sh` never clones. The note adds a second step for the case where the box builds the app itself: run `bay deploy <env>` once with no `--tags`. That run clones the repo, builds the first image and deploys. The JSON result adds `first_image`. Any other failed deploy still exits 1. The receipt marks a failed container action with `failed: true`, so `bay up` can tell the two apart.
- Plain `bay rollback` takes its code target from the lock: `bay up` records `previous.containers` (the commit and image each build container ran before it) when it moves a pin. A later deploy of the box env no longer moves the rollback target. A container with `commit: null` keeps its image and shows in `code_kept`.
- `bay status --json` schema: `fleet.source` lists only the four sources Bay sets; `cwd` is gone.
- deploy-receipt.md: a container built from source before 2.1 has `commit: null` until its first build after 2.1.

Spec 02: the webhook follows bay up

- `bay up` registers a new build app with the webhook receiver and enables its build trigger. The `git_deploy` role renders, under the `deploy_stack` tag too: the receiver directories, the HMAC key, `config.json`, the receiver files and the `bay-webhook:latest` image (built when the files changed or the image is missing), the trigger units `bay-build@.path`, `bay-build@.service` and `bay-build-alert@.service`, `select-builder.sh`, `build-alert.sh`, and the enable of `bay-build@<container>.path` for each build container. The work moved from `webhook.yml` and `systemd.yml` into `render_webhook.yml` and `render_trigger_units.yml`.
- A change of `config.json` restarts the receiver (`Restart bay-webhook`). The receiver reads the file once, at start.
- `bay up` stops and disables `bay-build@<container>.path` for every container that left the box. After `bay remove`, no trigger of the removed app is left running.
- The webhook receiver passes a push that changes the project's `bay.toml` or a file its mounts read (a file under a mounted directory too), whatever `watch` and `ignore` say. It logs `config file changed: <files>`. Such a push now always reaches the config-only rule and the hold guard. You no longer add `bay.toml` and the mounted files to `watch`. The receiver config carries `bay_toml_path` and `bay_toml_files` per service for this.
- `bay webhook` is removed, with the root `webhook.yml` playbook. It ran without the fleet's inventory and read deploy keys from `/opt/bay/` only.
- Every alert delivery from a shell emitter writes one line to stderr, with no setting: `alert <id> <level> sent <adapter>`, `alert <id> failed <adapter> <reason>` (`http_code=<n>` or `unreachable`), or `alert <id> <level> muted`. The line lands in the journal of the unit that sent it, for example `journalctl -u bay-build@<container>`. `BAY_ALERT_FAILURE_LOG` works as before. See docs/alerting.md, "The delivery log".
- The first clone and the SSH deploy key of a `local` build app still come only from a `bay deploy <env>` with no `--tags`.

Spec 03: init, fleet init and the dead verbs

- `bay fleet init` makes the first commit, `bay: fleet init`, so the README quick start works with no manual `git commit`. When the commit fails (for example, git has no user name), the fleet stays and Bay prints the `git commit` line to run. `--from` makes no commit.
- `bay fleet init` puts `.vault_pass` in the new `.gitignore`. After `--from`, Bay warns when the clone does not ignore `.vault_pass`.
- `bay init` stops in a fleet folder, or below one, before it writes anything. The hint says to write `projects/<name>/bay.toml`.
- `bay init` looks for the `Dockerfile`, `package.json` and `pyproject.toml` at the repo root, the default build context. With `--toml-path services/api/bay.toml` it no longer warns "no Dockerfile" for a root `Dockerfile`.
- `[build] repo` is a new key in `bay.toml`. An app that lives in the fleet and builds from source names its repo there. The compile takes the build repo from `[build] repo`, then from the lock `repo`. With neither, the error names both places. An app in its own repo builds from its lock `repo`, and a different `[build] repo` there is a compile error. `bay validate` reports an in-fleet build with no repo before a deploy.
- `bay adopt` takes `[build] repo` as the lock `repo` and leaves the key out of the `bay.toml` it writes into the app repo. The compiled `build.repo` does not change.
- `bay self update --help` shows the version from `version.yml` in its example, not a fixed tag.
- Removed `bay service add`, `bay service edit` and `bay service remove`. They wrote the generated `services.yml` by hand, and the next compile refused the file. `bay service list|show|catalog|prune-webhooks` and `bay server add|remove` stay. The helpers that only the removed verbs used are gone too: `StackConfig` write methods, `catalog.resolve_dependencies` and `BayError.dependency`.

### Upgrade notes

- New status word `ahead` in `bay show`. A script that matches status words must accept it.
- New exit code 40 from `bay up` (and `bay up <env>`): the expected first-image failure. A script that treats every non-zero exit as an error still works; one that matches exit 1 for a failed deploy must accept 40 too.
- New lock field `previous.containers`, written by the next `bay up` that moves a pin. A lock written before 2.2 has none, so a plain `bay rollback` falls back to the box's `<env>.prev.json` and says so in a note, until the next pin move. The same fallback applies when a `bay up` records no map: the plan did not read the box, a box returned an error during the plan, or the bay.toml of the old pin cannot be read.
- New receipt field `failed` per container. It ships with the deploy, so it needs no manual step.
- `bay webhook` is removed. Use `bay deploy <env>` instead, or `bay up`, which now renders the receiver and the build triggers. The first `bay up` on each box with a webhook receiver after 2.2.0 rebuilds `bay-webhook:latest` (the receiver code changed) and recreates the `bay-webhook` container. The plan shows no step for the render of `rebuild.sh` and the alert scripts. The alert snippet changed, so the first `bay up` after 2.2.0 rewrites them, and it recreates `bay-webhook`. Each emitter gets the delivery line when its script renders next. `bay up` renders `rebuild.sh`, `build-alert.sh` and the log archive scripts. `bay deploy <env>` renders the backup scripts and the trigger watchdog. The disk and outbound checks need `bay --fleet <path> provision <env> --tags outbound_monitor`.
- Preview the stop of old trigger units before the first `bay up` after 2.2.0. Run `bay plan <env> --remote --log <file>` and read the task "Stop and disable the trigger units no container needs" in the log. Every unit it lists stops on the next `bay up`.
- Two fleets must not share a build box. The unit template `/etc/systemd/system/bay-build@.path` is one file for the whole box, and it names the `triggers` directory of one stack. A deploy now reads the installed template first. When it names another stack, the deploy fails with "The build triggers on this box belong to the stack at <path>" and changes nothing. If you move the builds to the new stack on purpose, check that the old stack no longer needs this box, remove that file by hand, and deploy again.
- `bay service add|edit|remove` are removed, write `bay.toml` instead. An in-fleet app that builds from source may set `[build] repo`; without it, the compile still uses the lock `repo`.

## [2.1.13] - 2026-10-07

Docs only. README and features.md checked sentence by sentence against the v2 docs and the code.

- Build strategies are `local` (default), `remote` and `registry`; `push` is a deprecated alias of `remote`. `build_image` only logs in and pulls; `git_deploy` builds. Access modes in `bay.toml` are `public`, `tailnet` and `internal`; `tailnet` compiles to `vpn`, `open` to `public_routes`, `locked` to `vpn_routes`.
- One Docker network per box, `services` (`traefik_docker_network`), shared by every env. A non-primary env carries the env in the container name, so read the injected `<NAME>_URL`. README, features.md, bay-toml.md and layout-scenarios.md say the same (the last two said each env had its own network).
- Restore is `bay backup restore <env> <accessory>`; `bay restore <env>` is the low-level playbook run. Plain `bay status` shows the version, the fleet and the feature flags; `bay status --json` adds the receipt of every box.
- The webhook receiver and its list of build containers come from `bay deploy <env>` with no `--tags` or with `--tags git_deploy`; `bay up` and `bay remove` refresh only `rebuild.sh` and `image-map.json`. `access_gateway: none` fails a deploy that has a `tailnet` app.
- README alerting shows the `alert_recipients` list; the rig role lists, the privilege phases, `make test` (three suites) and `make lint` (mypy and ruff first) match the playbooks and the Makefile.

## [2.1.12] - 2026-10-07

Docs only. Reader round 12: two places where two docs stated different facts.

- Container creation: the reconciler (`bay up`, `bay deploy`) and `rebuild.sh` create containers with `docker run`, on the build path and on the pull path. `docker compose` is not used for a service. The rendered compose file only describes the stack. README, features.md, build-pipeline.md and build-strategies.md say the same.
- Trigger files: the webhook receiver writes the trigger of a service. `rebuild.sh` consumes the trigger it processes and writes a trigger only for the aliases of an alias fan-out. A `manual-<epoch>` correlation id means `rebuild.sh` ran with no trigger file. build-pipeline.md says this in the format section and in the ownership rule.

## [2.1.11] - 2026-10-07

Docs only. Reader round 11: one place where two docs stated different facts.

- deploy-receipt.md lists four values for `fleet.source` in `bay status --json`: `--fleet`, `BAY_FLEET`, `bay.toml` and `~/.config/bay/fleets`. `bay status` never takes the fleet from the directory you stand in, so it never reports `cwd`. This agrees with install.md, plan.md and layout-scenarios.md.

## [2.1.10] - 2026-10-07

Docs only. Reader round 10: four places where two docs stated different facts.

- README "Renaming `stack_name`": containers carry the project name (`shop`, `shop-worker`), not the stack name. A rename changes the volume prefix, the stack directory, the local image tag, the Headscale user and the MagicDNS domain. The migration steps find containers by the volumes they mount.
- The stack name is the default Headscale user that owns the server nodes (`headscale_server_user`). README and tailnet-ingress.md say the same.
- `bay provision` tests the SSH connection as `ansible_user` and falls back to `root` when the host is unreachable. README, onboarding.md and layout-scenarios.md no longer ask for `-- -u root`.
- A `[resources.*.backup]` table in `bay.fleet.toml` requires `method`. Image-name detection applies only to a hand-written `backup: true` in a `services.yml` that `bay compile` does not own (features.md, backups.md).

## [2.1.9] - 2026-10-07

Docs only. Reader round 9: four places where two docs stated different facts.

- features.md says `bay.toml` and `bay.fleet.toml` are the source of truth. `bay compile` writes `services.yml`, and a hand edit makes the next compile refuse. The fleet repo lists `bay.fleet.toml` and `projects/<name>/bay.toml`.
- features.md targets one region with `bay deploy production -- --limit eu`. A deploy with the group name as the env writes `eu.json`, which `bay status` and `bay plan` do not read.
- tailnet-ingress.md: a tailnet-only port is `expose = "tailnet"` in `bay.toml` and compiles to `expose: tailnet`. `gateway` is an older spelling that the deploy still accepts and `bay import` rewrites.
- The webhook receiver image and the build triggers come from a `bay deploy <env>` with no `--tags`, or with `--tags git_deploy` (plan.md, layout-scenarios.md, build-pipeline.md agree). The reconcile step needs the env file from a `deploy_stack` run, so run `bay up` on a new box first.

## [2.1.8] - 2026-10-07

Docs only. Reader round 8: ten places where two docs stated different facts.

- Access gateway: when the fleet does not set `access_gateway`, the deploy uses `wireguard` (the role default), not `none`. `access_gateway` and `headscale_domain` go in `group_vars/all/access_gateway.yml`, the file `bay gateway`, `bay region` and `bay doctor` read.
- App account: the docs name it by `app_user` (`bay` in the example fleet). No role sets a default, so the fleet must set it.
- `git_deploy_health_check_timeout` defaults to 90 seconds in every doc. `bay.toml` has no per-service key for it.
- build-strategies.md speaks in `bay.toml` values for `update` (`notify`, `auto`, `off`) and marks `monitor` and `false` as the compiled form.
- Remote build: `:<commit12>` is always pushed, the moving tag (usually `:latest`) only when the push is not held. Trigger files: build-strategies.md describes format v2 and calls the one-line `pull` or empty file the legacy v1 form, which `rebuild.sh` still accepts.
- multi-region.md is marked historical. It uses `bay deploy production -- --limit <group>` throughout, sets domains in `[deploy.<env>]` of `bay.toml`, drops `bay service add|edit`, and says a region `secrets:` mapping replaces the production one.

## [2.1.7] - 2026-10-07

Docs only. Reader round 7: fourteen places where two docs stated different facts.

- Circuit breaker: the README says 5 consecutive failures by default (`git_deploy_cb_max_failures`). `bay build` takes the fleet from `--fleet` or `BAY_FLEET`, not from the directory you stand in.
- Prune cron: every doc names `docker system prune -af --volumes` and says it keeps named volumes (on Docker Engine 23 and later it removes only anonymous ones), so `--data keep` and `bay remove` volumes stay.
- "Full deploy" is gone: the docs say "`bay deploy <env>` with no `--tags`" for the untagged run, and "every deploy that reaches the container pass" for the `.prev.json` rotation. deploy-receipt.md names the verbs that rotate it.
- Webhook: the hook URL is `https://<webhook domain>/webhook/<container name>`. `bay deploy <env>` installs the receiver and trigger and makes the deploy key on the box; you add the key to GitHub. `bay webhook` is marked as the v1 form.
- `services.yml` is generated: install.md, layout-scenarios.md and onboarding.md no longer tell you to edit it or copy it from `example/`.
- Multi-region: a deploy aimed at a group writes `<group>.json`, which `bay status` and `bay plan` do not read. Use `bay deploy <env> -- --limit <group>`.
- Quick start: commit the new fleet before `bay init`. install.md says what `bay fleet init` writes.
- bay-toml.md: `dockerfile` and `context` are relative to the repo root, `track = "pin"` holds each push with `build.held`, and the old mounts fallback stays until a release removes it. plan.md states WANTED as two cases.

## [2.1.6] - 2026-10-07

Docs only. Reader round 6: nineteen points that confused two new readers.

- bay-toml.md: says where the file lives for an app with no repo, defines WANTED where it first appears, and says before the mounts table to write `backup = false` on every volume mount.
- Config-only push: names the signs that a `bay up` is due (`bay show` says `behind`, the `config-only push <commit12>: run bay up` log line, the new `<image>:<commit12>` tag), and says to add `bay.toml` and its mounted files to `watch`.
- plan.md: lists the three ways `bay plan` reads the box (`--no-remote`, the default, `--remote`), and says which rig roles `bay up` runs and which need a full `bay deploy`.
- Rollback: a happy path for pin mode, how far back `--to` reaches (the `docker system prune -af` cron job, weekly by default), and that `--to` also rolls config back; use `git revert` to keep newer config.
- Two environments: the compile reads only the top-level lock `commit`, so every deploy branch must hold every `[deploy.<env>]` table.
- layout-scenarios.md: the steps for a new box (provision, `bay deploy --rig`, the first full deploy), links to the `bay show` status table, and `service`/`server` take the working directory.
- tailnet-ingress.md: run `bay validate` again after `bay route add`. Scenario 15 keeps the once-per-fleet setup apart from the two ACL edits each route needs.
- README: puts the `bay.toml` or `bay.fleet.toml` form beside each compiled `services.yml` example.

## [2.1.5] - 2026-10-07

### Fixed

- Test only, no behaviour change: `test_adopt_prints_plan_hint` now collapses whitespace in the
  captured output, so it passes at any console width (rich wraps the `push it after bay up` hint
  across lines at some widths).

### Upgrade notes

No change on any box or fleet.

## [2.1.4] - 2026-10-07

### Changed

- Docs: fourth reader round. Every key that the compiler validates but does not deploy is tagged
  `(validated, not deployed yet)` in `docs/bay-toml.md`, and the list in `docs/plan.md` follows the
  compiler (a volume mount with the default `backup = true` is on it, and so is a need of a
  resource on another box). The box name, the inventory host name and the `[<box env>:children]
  group` that the box env needs are defined once, and the sample hosts files are fixed. One
  procedure for adding a tailnet route, with the env name, the deploy of the prerequisites, the
  ACL commit and the Headscale host. The rules for rollback (which record gives the config and
  which gives the code, the approval path, the half rolled-back pin mode), for the config-only
  push (it tags the previous image), for the first `bay up` of an app with no image, for adopt with
  several deploy envs, for the first plan of a new env, for what a plain `bay plan` cannot see, and
  for the risk of a box-predicted step are stated from the code.

### Fixed

- `bay up --json` now carries the adopt note in `notes`. When the commit is the `bay adopt`
  commit, the sentence "no code moves, git push it after this bay up" went to the log only.

### Upgrade notes

- Docs only plus one note fix; no box change. `bay self update` on other machines.

## [2.1.3] - 2026-10-07

### Fixed

- `bay up` no longer stops in its pre-deploy validation for a fleet that moved a mounted
  file beside its `bay.toml` (for example `projects/gatus/config.yaml`, as 2.1 documents).
  The "Config Files" check read only the deprecated `files/<name>/<from>` and failed with
  "has no file at files/gatus/config.yaml", while `bay plan` and the deploy accepted the
  file. The check now looks where the compile and the deploy look: the files root of the
  `bay up` compile, then `projects/<name>/<from>`, then `files/<name>/<from>`. The error
  names every place it looked. `bay validate` uses the last two.

### Upgrade notes

- A fleet that moved a mounted file beside its bay.toml can run `bay up` again.

## [2.1.2] - 2026-10-07

### Fixed

- A `bay.toml`-only push (for example the `bay adopt` commit) is now config only also
  for a container built before 2.1.0. Such a container has no `com.bay.commit` label and
  its image has only `:latest`, so `rebuild.sh` found no previous commit, built the app
  and recreated the container. Now the previous commit falls back to the commit that the
  box's checkout was at before the pull or fetch. The previous image falls back to
  `<image>:latest` when it holds that commit: its commit or revision label names it, or
  (a local build with no label) the circuit breaker shows no failure, the failed-commits
  record does not list it, and the running container runs that image. `:latest` then
  also gets the previous commit's tag. When no such image is found, the push builds as
  before. See `docs/build-pipeline.md`, "Config-only push".

### Upgrade notes

- Deploy once (`bay up`) so the new rebuild.sh reaches the boxes before the first
  config-only push.

## [2.1.1] - 2026-10-07

### Changed

- New `docs/layout-scenarios.md`: fifteen scenarios of where Bay files live, with a
  sample `bay plan` output, a "Bay does not do" list and "What never goes where". It is
  linked from the docs index. Features that are not built stay marked `(planned)`.
- Every current doc that names `bay up` now says it deploys the whole box environment.
- `--data move` and `bay init --secrets` carry `(planned)` wherever the docs name them.
- Docs from the Bay 1 consumer model (M116/06): `design-decisions.md` and the two
  external-tailscale docs carry `Status: historical`. `services.md` and
  `rollout-playbook.md` use `bay --fleet <path> <verb>`, name no consumer clone and say
  `bay self update` instead of a pin bump. `services.md` says `services.yml` is compiled.
- `docs/install.md` has a section "Development mode: the editable install" (M116/08).
- `docs/plan.md` no longer says a code pin is future work, or that a new box in
  `bay.toml` gives only a note.
- Fixes from two blind-reader reports of the 2.1 docs. One install path (`bootstrap.sh`)
  in `install.md`, the README and scenario 14. The vault password file, the rule for the three
  fleet names and one ordered fleet pick list (the fleet directory you stand in included) are
  in `install.md`. The README body describes the v2 model. `plan.md` now covers the `--remote`
  default and its effect on the plan id, the dirty check, the full flag list, how to create a
  project with no repo, the first image, which projects `bay up` pins, one `rollback --to`
  rule, undoing a bad push in branch mode, pin-mode rollback, `frozen_commit`, and
  what `<env>` means in `bay up --plan-id` for a removal. It also lists the features the
  compiler cannot deploy yet. `layout-scenarios.md` defines deploy env, box env and group,
  says that `access.mode` has no default and that a resource maps to boxes by `kind` and `box`, and
  has an ordered "second env on a new box" list. `bay-toml.md` states the container name rule
  and the `from` fallback. `build-pipeline.md` gives the order of the push guards.
  `tailnet-ingress.md` is 2.1 first: routes in `[tailnet.routes.*]`, `bay route add` never edits the ACL,
  one prerequisites list, one list of the two ACL edits, the upstream host form and the
  `allowlist` key. `deploy-receipt.md` takes the WANTED definition of `plan.md`.

### Fixed

- **A file moved beside the toml no longer blocks the plan of every other project.** A
  project in the fleet is read at its pin, but the deploy reads config files from the
  fleet HEAD. After `git mv files/<name>/<from> projects/<name>/<from>`, the pin still
  held the old place, so every `bay plan` was `blocked` with `from = '<from>' cannot be
  listed` while `bay plan --project <name>` was fine. A `from` of a project in the fleet
  is now read first beside the toml at the fleet HEAD, then beside the toml at the pin,
  then at the old place `files/<name>/<from>`. The box path does not change.
- **A plan saved before the lock migration no longer goes stale.** `bay up --plan-id`
  moves the locks into project folders first, and that fleet commit made the recheck
  report `stale` (exit 30, reason `fleet`). When the commits between the saved plan
  and HEAD only rename `projects/<name>.lock` to `projects/<name>/bay.lock` and change
  the `format` line of `bay.fleet.toml`, the plan stays fresh and says
  `fleet commit moved by the layout migration only`. Any other fleet change still
  makes it stale.
- **`bay route import --json`.** The verb now takes `--json` like the other route
  verbs and prints one document: `fleet_commit`, `routes` (name, domain, upstream),
  `deleted` (the old file) and `cert_domain`.
- **`bay remove` takes `--remote` and `--no-remote` like `bay plan`.** It always saved
  `box_checked: false` and an empty `box_prediction`, and had no flag to change that.
  The default is the one of `bay plan`: the receipt is read, the box is not asked.
  With `--remote`, Bay runs the check mode of the deploy on each box against the compile
  without the project. Each remove step takes the box's prediction into its reason
  (`source: box`), and a step the box does not predict is named in a note. A saved
  plan keeps its box check when it is checked again.
- **The remove step reason has the right verb.** It read `volume <name> stay`. It now reads
  `volume <name> stays`, `volumes <a>, <b> stay`, and the same for databases.

### Upgrade notes

- The lock migration no longer makes a saved plan stale; a plan saved before the first 2.1 writing run can be applied with `bay up --plan-id`.
- `bay remove` takes `--remote` like `bay plan`.
- After moving a mounted file beside its `bay.toml`, no other project's plan is blocked any more; the moved file is read from the fleet HEAD.

## [2.1.0] - 2026-10-07

### Changed

- **Lock version 2, one folder per project.** A project's lock moves from
  `projects/<name>.lock` to `projects/<name>/bay.lock`. The lock holds `repo`,
  `toml_path`, `commit` and `envs`. It no longer holds `local_path`: a lock never
  names a path on a machine. A version 1 lock is read as version 2, and the next
  write stores version 2.
- **Bay finds an app repo by its URL.** It reads the git checkout you stand in when
  its `origin` is the lock's `repo`. Otherwise it reads a mirror clone in
  `<fleet>/.bay-cache/repos/<slug>`, which it clones on first use and fetches before
  each plan. Two projects in one repo share one cache.
- In the repo cache, WANTED is the head of the branch `[deploy.<env>].branch`
  names, not the mirror's HEAD (the remote default branch). With no branch
  declared it stays HEAD. `bay show` uses the branch when every environment
  names the same one.
- **A missing commit is an error.** A pinned commit that is in neither the checkout
  nor the cache stops the plan and names the project. Before, a lock with a repo and
  no local path could drop out of the compile without a word.
- **`from =` is relative to the directory of the `bay.toml`**, in an app repo and in
  the fleet. A project that lives in the fleet keeps its mounted files beside its
  toml: `projects/<name>/config.yaml`. The box path stays `config/<name>/<from>`, so
  no container is recreated.
- An in-fleet project's WANTED commit no longer counts `projects/<name>/bay.lock`.
  So the lock commit that `bay up` makes does not make the project look changed.
- `bay import` writes the new layout: `format = 2`, the lock in the project folder,
  and the files a project owns beside its `bay.toml`.
- **A step of another project keeps its own risk.** In a plan for project A, a
  change to project B's container carries `project: B` and B's own risk class. A
  safe change stays safe, so two safe changes give the verdict `auto`. Before,
  every such step was `shared`. `shared` now means a fleet-wide thing only: a
  `[resources.*]` entry, the webhook, the tailnet allowlist, or a container that no
  project owns.
- `bay plan` prints a `PROJECT` column in its step table.
- A lock's `previous` records the `plan_id` that deployed the replaced pin.

### Added

- **`bay remove <project> [--env <env>]`.** It plans taking a project, or one
  environment of it, out of the fleet: one `remove` step per container, risk
  `destructive`, so the verdict is `approve`. The plan record has a `remove`
  block with the containers per environment, every volume by its name on the
  box, and the database and its role. `bay approve`, then
  `bay up <env> --plan-id <id>` applies it: compile without the project,
  commit, deploy, read the receipt. Only a receipt that confirms the containers
  are gone deletes the environment from the lock; with none left,
  `projects/<name>/` leaves the fleet (`git rm`). Otherwise the lock keeps the
  environment with `result: failed` and the command exits 1. Bay never deletes
  data: it prints the `docker volume rm` and `DROP DATABASE ...; DROP ROLE ...;`
  lines to run by hand. `--env` is blocked while `bay.toml` still has
  `[deploy.<env>]`. A remove is blocked when another project needs the project,
  or when the compile would change anything else. A `[resources.*]` entry and
  the containers Bay runs on every box are refused. See `docs/plan.md`,
  "bay remove".
- **`bay doctor` answers the pre-deploy questions.** New lines: the fleet Bay
  picked and why, with its real path; the fleet `format`; the CLI version and
  install path; whether the vault opens; whether each box answers; whether each
  app repo's pinned commit can be read; whether the fleet clone is behind its
  remote; plan files that are not committed. Bay 1 leftovers stay a warning.
  Each line is `ok`, `warn` or `fail`; a `fail` exits 1. `--json` prints the
  lines, `--no-remote` skips the boxes and the fetch. The environment argument
  now defaults to the fleet's primary environment. See `docs/install.md`.
- **`bay adopt <name>`.** Run it in a checkout of the app repo, with the fleet
  named by `--fleet`, `BAY_FLEET` or `BAY_FLEET_NAME`. It moves an in-fleet
  project's `bay.toml` and its files (including a mount still read from the old
  place `files/<name>/<from>`) into the repo, at `--toml-path` (default
  `bay.toml`). It makes one local app commit,
  `chore: add bay.toml (adopted from fleet <fleet>)`. The lock
  takes the repo form (`repo`, `toml_path`, `commit`) with
  `adopted.from_fleet_commit` and `adopted.app_commit` per environment. Every
  other adopted name stays. The fleet loses the folder contents except the
  lock, in one commit, `bay: adopt <name> into <repo>`. Nothing is pushed. The
  order is adopt, `bay up`, then `git push`: `bay up` accepts the unpushed
  adopt commit and moves no code for it, so the box gets the new `rebuild.sh`
  first, and the push is then config only. Pushed first, the old script would
  build and recreate the app. The compiled output stays
  the same, so the next `bay plan` shows 0 steps. `--check` prints the files and
  the lock diff and changes nothing. Bay refuses a dirty app repo or project
  folder, an existing `bay.toml`, a name mismatch, a lock that names another
  repo, and a project whose fleet folder changed after its last `bay up`. See
  `docs/plan.md`, "bay adopt".
- `bay rollback` straight after `bay adopt` is refused: "the previous pin is a
  fleet commit; use `bay up --at <commit>`".
- **Config-only push.** A push that changes only the `bay.toml` and the files
  its mounts read builds nothing and deploys nothing. `rebuild.sh` logs
  `config-only push <commit12>: run bay up` and ends the run: no image build, no
  `:latest` move, no alert, no circuit-breaker change. The previous commit's
  image gets the new commit tag. `bay compile` writes `build.bay_toml_files`
  (the mounted paths, relative to the repo root) next to `build.bay_toml_hash`.
  The same rule runs on the build server for remote builds. So the adopt commit,
  pushed after its `bay up`, is a no-op on the box, and "edit bay.toml, push,
  bay up" is the clean flow.
  See `docs/build-pipeline.md`, "Config-only push".
- `bay plan` shows no step when a container entry differs only in
  `build.bay_toml_hash`, `build.bay_toml_path` or `build.bay_toml_files`. The
  container hash leaves the `build` table out, so nothing is recreated; `bay up`
  still writes the keys to the box. A build project gains these keys when
  `bay adopt` moves its `bay.toml` into the app repo.
- **Box move step.** When `deploy.<env>.box` in `bay.toml` (or the fleet default)
  differs from the box in the lock, the plan has a step `move`. Its risk is
  `destructive` when the project has a named volume or a database, `shared`
  otherwise. The plan also lists a `remove` on the old box and a `create` on the
  new box per container, and a `moves` record. A destructive move is `blocked`
  until `--data keep`: the new box starts empty, the data stays untouched on the
  old box, and the notes give the `docker volume rm` and `DROP DATABASE` lines for
  later. `--data move` is refused as deferred. `bay up` writes the new box into the
  lock. The compiler still uses the lock's box, so an edit alone moves nothing.
- **Whole-environment plan.** `bay plan <env>` with no `--project`, run in a fleet
  directory or with `--fleet`, `BAY_FLEET` or `BAY_FLEET_NAME` and no `bay.toml`
  here, plans every project that has `[deploy.<env>]`, each at its WANTED commit.
  The record has `project: null` and a `projects` list. `bay up <env>` there
  applies it; `bay up --plan-id <id>` takes such a plan. In an app repo, `bay plan`
  keeps its one-project meaning.
- **`plans/` prune.** After its receipt commit, `bay up` keeps the 50 newest plan
  records plus every record a lock names (`plan_id`, `previous.plan_id`) and
  removes the rest with `git rm` in one commit, `bay: prune plans (<n> files)`. An
  approval file goes with its record. An untracked plan file is never touched.
- **Fleet line.** Every verb that writes to a fleet repo or acts on a box prints
  `fleet: <name> (<path>)` as its first stderr line, also with `--json`. Readers
  (`show`, `status`, `toml validate`, `self version`, `fleet ls` and others) do
  not. A test walks the CLI, so a new verb must be sorted into one of the two lists.

- `from = "fleet:<path>"` mounts the shared fleet file `files/<path>`.
- `bay init --toml-path services/api/bay.toml` for a repo with several apps. The
  lock records it as `toml_path`.
- `format = 2` in `bay.fleet.toml`. A CLI refuses a fleet whose format is newer
  than it knows.
- `bay up` refuses a repo project's commit that is on no branch of the remote:
  "push first". `bay plan` says so in a note.
- `bay up` and the box check of `bay plan --remote` deploy config files from the
  plan's scratch copy of the fleet at its commit (`bay_config_files_root`), with each
  file a `bay.toml` mounts from beside it mapped to `files/<target>`. So the deploy
  ships what the plan compiled. An uncommitted file is not deployed; the plan names
  it in a note. A plain `bay deploy` still copies from the fleet's `files/`.
- `bay doctor` warns when the fleet still has the Bay 1 leftovers `bin/`, `.bay/`
  or `.bay-version`.
- `[deploy.<env>] track = "branch" | "pin"` in `bay.toml`. `branch` (the
  default) lets a push deploy new code under the pinned config. `pin` makes a
  push only build; `bay up` deploys. `pin` needs the `bay.toml` in the app repo.
- Every build is tagged `<image>:<commit12>` and labelled `com.bay.commit`.
  `:latest` moves only when the push may deploy.
- Hold guard. `bay compile` writes `build.bay_toml_hash` (the SHA-256 of the
  parsed `bay.toml` as sorted JSON) for a project whose `bay.toml` lives in the
  app repo. When a push changes that hash, the build is held: the image keeps
  its commit tag, the container keeps running, the circuit breaker is not
  touched, and the new alert `build.held` (warn) says "config changed, run bay
  up". A comment edit does not hold. `track = "pin"` and a frozen environment
  hold every push. So `build.held` fires on every push of a `track = "pin"`
  project, by design. `bay up` releases a hold.
- `bay compile` also writes `build.bay_build_hash`: the canonical hash of the
  `[build]` keys (top level, `[deploy.<env>]` and `[services.<name>]`), from
  `python -m bay_reconcile.tomlhash --section build`. A push is config-only only
  when this hash matches: a `[build]` edit (a new Dockerfile, a build arg) always
  builds.
- The receipt names the `commit` and the `image` of every container, plus
  `image_ref` (the reference the deploy asked for). A webhook build stamps the
  new commit into the receipt. Additive: `receipt_version` 1, `status_version` 2.
- `bay plan` prints `code at <commit>, config pinned at <commit>` in branch
  mode. In pin mode, code that is not the pin is a step of kind `image`, risk
  safe.
- In branch mode `bay up` applies config at the pin and moves code only
  forward. When the box runs a commit newer than the pin, `:latest` stays and
  only the config changes (plan field `code.keep`). So a `bay up` from a stale
  checkout never moves the running code to an older image. The
  whole-environment plan (`bay plan <env>`, `bay up <env>`) runs the same check
  per project and carries the union in `code.keep`. When Bay cannot
  order the two commits, `bay up` refuses: "cannot order <pin> and <running>;
  fetch the repo or pass --force-code". `--force-code` (on `bay plan` and
  `bay up`) moves the code anyway, as a destructive `image` step. Pin mode and
  `bay rollback` still move code backwards.
- `bay rollback` restores code as well as config: the box points `:latest` at
  the image of the previous receipt. A code move the box skipped is reported:
  `code_kept` in the JSON and `code: kept <container> (<reason>)` in the output
  (from the new receipt field `code_moves`). A previous receipt from before 2.1
  names no commit, so the first rollback after the upgrade rolls back config
  only and says so. It also freezes the environment
  (`frozen = true` in the lock): a push builds but does not deploy until a
  `bay up` to a newer commit. `bay rollback --to <commit>` rolls back to a
  commit whose image is on the box, and lists the commit tags when it is not.
- **Tailnet routes are a table in `bay.fleet.toml`.** `[tailnet] ingress_box` and
  `cert_domain`, and one `[tailnet.routes.<name>]` per route: `domain`, `upstream`,
  `host` (`client` or `upstream`), `identity`, `aliases`, `entrypoint`. `bay compile`
  writes them as `tailnet_proxies:` into `services.yml`, in their order and with
  defaults left out, so the box renders the same bytes as before. The compile refuses
  a domain outside `cert_domain`, a domain used twice on the fleet, an upstream that
  is not a tailnet name or address with a port, and routes in both
  `[tailnet.routes]` and a hand file. `bay validate` warns when no ACL rule has the
  ingress box as the only `src` for a route's upstream port. See
  `docs/tailnet-ingress.md`, "Routes in bay.fleet.toml (2.1)".
- `bay route add`, `bay route ls`, `bay route rm` and `bay route import`. They edit
  `bay.fleet.toml` with a small text edit (comments stay), refuse what the compile
  would refuse, and commit the fleet repo (`--no-commit` only edits).
- A route change is a plan step of kind `route` (`route_added`, `route_changed`,
  `route_removed`) at risk `shared`. A domain change says "Headscale restarts". `bay
  up` then runs the tags `deploy_stack,headscale,traefik`. A plan for another box env
  than the ingress box's is blocked while a route change is pending.
- `bay show --routes`: WANTED, PINNED and RUNNING per route. RUNNING needs a receipt
  that lists routes; until the receipt writes them, it says `unknown`.
- `bay import --out` converts `tailnet_proxies` into `[tailnet.routes]` when one
  group sets `tailnet_ingress_cert_domain`.

### Fixed

- A webhook build now keeps the `com.bay.config-hash` label of the container it
  replaces, so the next `bay up` no longer recreates it for `no config-hash
  label` (M116/03).
- `bay up` of several boxes (a box move) stops at the first failed deploy. The
  old box is never deployed after the new one failed, so its container stays.
- After a failed health check, `rebuild.sh` removes the failed `<image>:<commit12>`
  tag and records the commit in `/var/lib/bay/failed-commits/<svc>`. `bay up` and
  the code pin never promote that commit again ("failed its health check on this
  box, so it is never deployed again; push a fix"). A later healthy build of the commit clears the record.
- `_promote_latest` keeps `:previous` when `:latest` already is the candidate image
  (a rebuild of the running commit), so the health-check rollback keeps the last
  good image. The pull path does the same.
- On a build server, the previous commit of a config-only check falls back to the
  checkout's last build only when `<image>:<commit12>` is in the registry.
- The box-move notes name volumes with the stack prefix (`<stack_name>_<volume>`),
  the name Docker uses on the box.
- A tailnet route upstream is never `localhost` or a loopback address.
- `plans/` prune refuses, with a warning, when a lock cannot be read.
- `:previous` rotates at promote time, before the health check: it is the image
  that ran before the push.
- `bay compile --working-tree` reads only the checkout you stand in. Another repo
  project is not read, not from the repo cache either, and the compile names it.
- `bay status` does not show routes yet. `bay show --routes` prints RUNNING as
  `unknown` until a receipt lists routes.

### Upgrade notes

- **Move the tailnet routes once per fleet** that has
  `group_vars/all/tailnet_proxies.yml`: run `bay route import` (it reads the file,
  writes the routes into `bay.fleet.toml` with their names, deletes the file and makes
  one fleet commit), then `bay plan <env>` for a project on the ingress box's env,
  `bay approve`, and `bay up <env>`. The first `up` shows one `route_added` step per
  route; the route file and the split-DNS records on the box keep their bytes, so no
  container is recreated. Until you move them, the old file keeps working; a fleet
  with routes in both places does not compile.
- `bay validate` may warn about the ACL of each route's upstream port. A warning does
  not stop a deploy.

- **The first 2.1 writing run moves the locks.** The first `bay up`, `bay rollback`,
  `bay compile`, `bay adopt` or `bay init` on a fleet moves each
  `projects/<name>.lock` to `projects/<name>/bay.lock` with `git mv`, adds
  `format = 2` after the `name` line of `bay.fleet.toml`, and makes one fleet commit:
  `bay: move locks into project folders`. It refuses on a fleet that is behind its
  remote: pull the fleet first. `bay show` and `bay plan` never move them: they read
  either form and print `layout: migration to project folders pending (bay up or bay
  compile does it)`. Commit any edit to
  `bay.fleet.toml` first: Bay refuses to run while it has uncommitted changes. Bay
  also refuses when one project has a lock in both places.
- A 2.0 CLI refuses a format 2 fleet (`format: unknown key`), so update every
  machine that works on the fleet with `bay self update`.
- Both places work in 2.1: beside the `bay.toml` and the old
  `files/<name>/<from>`. The old place prints a note that names each file. Move each
  file with `git mv`, for example
  `git mv files/gatus/config.yaml projects/gatus/config.yaml`. The box path does not
  change, so no container is recreated.
- `bay up` no longer deploys an uncommitted config file. Commit a file before you
  run `bay up`; the plan names each uncommitted one in a note.
- `bay init` now refuses a repo with no `origin` remote.
- Remove the Bay 1 leftovers `bin/`, `.bay/` and `.bay-version` from each fleet
  and drop the shell alias `bay='bin/bay'`. `bay doctor` lists what is left.
- Deploy the boxes once (`bay up`, or `bay deploy <env> --tags deploy_stack`)
  so `rebuild.sh`, the reconciler package and the group-writable receipts
  directory (`/var/lib/bay/receipts`, group `docker`, mode `0775`) reach them.
  Also run `bay deploy <env> --tags git_deploy` on build servers.
- The hold guard hashes `bay.toml` with Python's `tomllib` (3.11+) or `tomli`.
  A box or build server with neither holds every config-checked push. Check
  with `python3 -c 'import tomllib'`.
- Images built before this release have no commit tag. `bay rollback --to`
  works only for commits built after the upgrade.
- A config-only push needs `build.bay_build_hash` on the box. Until the next
  `bay up` writes it, every push of the project builds as before. The same deploy
  creates `/var/lib/bay/failed-commits` (group `docker`, mode `0775`).
- The config-only rule lives in `rebuild.sh`. Run `bay up` for an adopted
  project before you push its adopt commit (plus `bay deploy <env> --tags
  git_deploy` on build servers). A box with the old script builds and deploys
  that push as a normal one.

## [2.0.2] - 2026-10-07

### Fixed

- `bay up --plan-id` no longer calls a plan stale when the plan was made with
  `--remote`. The re-check now runs the same check on the box, so the two plans
  match. Before, the re-check skipped the box check, and a plan that you had
  approved came back stale.
- The stale reason now names the plan field that changed. It used to print `?`
  when the change was outside the five fields it knew.
- Plan `notes` are no longer part of the plan hash. They are text for the
  reader, such as a hint to pass `--remote`, and they never change a deploy.

### Upgrade notes

- Plans saved by an earlier version have a different hash. Run `bay plan` again
  for any plan that you have not applied yet, and approve the new plan id.

## [2.0.1] - 2026-10-07

### Fixed

- `bay up` now re-renders `rebuild.sh`. It kept a frozen copy of each
  container's labels, ports and mounts from before the `up`, so the next webhook
  build recreated the container with the old values. The `git_deploy` role now
  renders the script under the `deploy_stack` tag too, as it already did for
  `image-map.json`. `bay up` and `bay plan` still run `deploy_stack` only, so
  they do the same work, and nothing clones, builds or pulls.
- The plan no longer shows a false `volumes` reason when the box reports a
  mount with Docker's default `:rw` suffix. A missing mode now equals `rw`,
  and the order of mode flags does not matter.
- `bay compile` writes a loopback resource port as `127.0.0.1:5432:5432`, not
  `5432:5432`. The deploy role always bound loopback, so the container spec
  does not change. A `tailnet` resource port keeps `5432:5432` and its
  `expose` line.

### Upgrade notes

- The first `bay up` after this release rewrites `rebuild.sh` on each box that
  has webhook builds. Nothing else changes on the box.
- The next compile changes the `port` line of each loopback resource in
  `group_vars/all/services.yml`. Commit it. The containers do not recreate.

## [2.0.0] - 2026-10-07

Bay 2.0 is a machine-level tool. You install it once per machine, a fleet
repo holds your boxes, and each app repo holds a `bay.toml`. The consumer
repo, the `.bay/` clone and the `bin/bay` wrapper are gone.

### Added

- `bay self update [--to <tag>]` and `bay self version`. The first moves this
  machine to the newest release or to one tag. It fetches the tags, checks
  out the tag, syncs the dependencies, installs the command again and prints
  the old and the new version. It refuses to run when the checkout has edits.
- `bay fleet init <name> [--from <url>]` and `bay fleet ls`. They make or
  clone a fleet at `~/.config/bay/fleets/<name>` and list the fleets on this
  machine.
- `docs/install.md`: the one install path. `bootstrap.sh` is now the
  idempotent installer. It clones or updates the checkout, syncs the
  dependencies and installs the `bay` command.
- `--fleet <path>`, `BAY_FLEET` and `BAY_FLEET_NAME` pick the fleet, as does
  the `fleet = "<name>"` line of the `bay.toml` in the app repo you are in.
- `boxes.<b>.webhook_domain` in `bay.fleet.toml`. It gives one box its own
  deploy webhook domain. `[webhook] domain` stays the default. `bay import`
  writes it when the webhook domain differs per box.
- `bay deploy`, `bay provision` and `bay restore` run from any directory.
  They read the fleet from `--fleet` and the playbooks from the checkout.

### Changed

- `bay status --json` is `status_version` 2. `framework` holds `version`
  and `path`. `fleet` holds `root`, `source` (how Bay found the fleet),
  `commit` and `dirty`. The human output shows the same facts.
  `docs/deploy-receipt.md` and `status.schema.json` follow.
- With no fleet selected, a command stops and lists the three ways to pick
  one.
- The deploy version gate tells you to run `bay self update`.
- `memory = "X"` in `bay.toml` sets `mem_limit` and `memswap_limit` to X,
  so a container never uses swap. The compile now writes both keys, for a
  project, a service and a `[resources.*]` entry. `bay import` carries a
  `mem_limit` with no `memswap_limit`, or with one equal to it, and flags a
  `memswap_limit` that differs, because `bay.toml` cannot allow swap.
- The webhook receiver lists its build services in name order, so its
  `SERVICE_BRANCHES` value no longer depends on the order of `services.yml`.
- `bay plan --remote` names a memory difference with the reason `memory`
  (`mem_limit` or `memswap_limit` against what the container runs with). It
  no longer reports `env_order`: the old env file is not on the box, so the
  cause of a bare hash change is not observable and the reason stays
  `config_hash`. The `env_order_recreates` plan field is gone.
  `bay import --check` still names env files that only changed in line order.
- `bay plan --remote` now predicts env file changes. The check-mode deploy
  renders every env file into a scratch directory on the box, never over the
  live files, and hashes those. A container whose env file bytes change is a
  `recreate` with the reason `env_file`, which names the added, removed and
  changed keys, or says "same variables, different order". Before, the plan
  hashed the old env files and said `noop`, so a deploy could recreate more
  containers than the plan listed. A new service with env no longer fails the
  check for a missing env file.
- The reconciler's per-box reports go to a fresh temporary directory outside
  every working tree, for `bay up`, `bay deploy` and `bay plan --remote`, and
  are removed afterwards. Before, a deploy wrote `.reconcile-report/` into the
  framework checkout. `.reconcile-report/` is gitignored for a playbook run by
  hand.
- `bay up` pins every project it deployed. The deploy covers the whole box
  environment, so Bay now updates the lock of every project with a
  `[deploy.<env>]` on that box environment: a project in the fleet gets the
  commit the compile read, a pinned repo project keeps its commit, and each
  gets `result`, `deployed_at`, `plan_id`, `last_receipt_sha256` and
  `previous`. An unpinned repo project is left out and named in `notes`. One
  commit: `bay: receipt <box env> (<n> projects)`. `bay show` reports `ok`
  for all of them, not `unknown` for all but one.
- `bay up --json` reports what the deploy did: `applied` lists, per box,
  every container whose receipt action is not `noop` (`box`, `container`,
  `action`, `healthy`). `steps` stays the plan. A receipt from an earlier
  deploy is left out, with a note. The human output prints both counts.

### Removed

- The `bin/bay` wrapper and `scripts/bin-bay-wrapper.sh`. Use `bay`.
- The `.bay/` clone model: `bay setup`, `bay install`, `bay update`,
  `.bay-version`, `read_pinned_version` and the `group_vars` link into
  `.bay/`. Use `bay self update`, and `bay fleet init` for a new fleet.
- `bay dev-link`, `bay dev-unlink`, the `.bay-dev` sentinel file and its
  banner. Use `bay --fleet <path>` to try changes without a release, and
  `bay self update --to <tag>` to move between releases.
- `bay guide` and the interactive setup wizard. Use `bay init` in an app
  repo, `bay import` to adopt an existing fleet, and `docs/onboarding.md`.
- The `bay.mk` Makefile aliases and the `make bay:*` targets, and the
  `example/` consumer files (`Makefile`, `deploy.yml`, `provision.yml`,
  `restore.yml`, `webhook.yml`, `ansible.cfg`, `tests/test_infra.sh`). Run
  the `bay` commands directly.
- The legacy layer: the `argo` command alias, the `.argo` fallback paths,
  the `ARGO_*` variables and the old-layout warning. The box-side old names
  that tag themselves `kept-argo` (the `argo-admin` account, `argo-builder`,
  the `argo-` image tag and the migration role) stay.
- Discovery by walking up from the working directory (`find_bay_dir`,
  `consumer_root`). A fleet is picked as `docs/install.md` says.

### Upgrade notes

- Install once per machine, then point Bay at your fleet. See
  `docs/install.md`. Existing fleet repos keep their `hosts/`,
  `group_vars/` and `bay.fleet.toml`. Move or clone the repo to
  `~/.config/bay/fleets/<name>`, or pass `--fleet <path>`.
- Delete the `.bay/` clone, `.bay-version`, `bin/bay` and the `Makefile`
  includes from old consumer repos. Nothing on a box depends on them.
- CI jobs that ran `bin/bay ...` run `bay --fleet <path> ...` after the
  install step.
- A script that reads `bay status --json` must handle `status_version` 2:
  `framework.pinned`, `framework.checkout` and `framework.latest` are gone.
- `bay test` still runs `tests/test_infra.sh` from the fleet.
- The webhook receiver recreates once at the first deploy, because its
  `SERVICE_BRANCHES` value is now sorted by service name and its config hash
  changes.
- A container that has `mem_limit` and no `memswap_limit` gains the swap cap
  at its first deploy from a compiled file, so it recreates once.
- All three operator fleets were cut over on 2026-10-06 and 2026-10-07.
  Each cut-over used `bay import`, `bay compile --adopt` and `bay up`.
- The first `bay up` on a cut-over fleet recreates some containers. This
  happens when the env file order, the swap cap or the webhook env changed.
  The plan now predicts these recreations, so you can read them first.
- Install the CLI once per machine. See `docs/install.md`. The `bin/bay`
  wrapper is gone.

## [1.0.0] - 2026-10-06

### Changed

- This is the last release of the `services.yml` era: the consumer repo
  holds a clone of Bay in `.bay/`, you edit `group_vars/all/services.yml`
  by hand, and you run `bin/bay`. There is no functional change versus
  0.10.0.
- Fixes to this model ship as 1.0.x from the `v1` branch.
- Bay v2 replaces the consumer repo with a machine-level CLI, a fleet repo
  that only the CLI writes, and a `bay.toml` file in each project. v2 is
  developed on the `v2` branch.

### Upgrade notes

- You can pin v1.0.0 safely. There is nothing to do.

## [0.10.0] - 2026-10-05

### Added

- `memswap_limit` per service and accessory, next to `mem_limit`. Set it
  equal to `mem_limit` and Docker gives that container no swap, so its
  memory pages never reach disk. The host can keep its swap file for
  everything else. `bay validate` rejects `memswap_limit` without
  `mem_limit`, and a `memswap_limit` smaller than `mem_limit`. A service
  that does not set the key gets the same config hash as before, so
  upgrading recreates no container.

## [0.9.2] - 2026-10-03

### Fixed

- The revision check no longer raises a false alert for an image built
  before the revision label existed. The build server skips the build when
  the `:<sha>` tag is already in the registry, so the first pull after an
  upgrade can announce such an image. When the running image has no label,
  the check now compares the container's image ID with the image the pull
  fetched, and passes when they match. A stale container still fails,
  because its image ID differs.

## [0.9.1] - 2026-10-03

### Fixed

- `git_deploy` now brings the webhook receiver onto its current image. Before,
  it rebuilt `bay-webhook:latest` when `app.py` changed, but the running
  container kept the old image: the `Restart bay-webhook` handler only
  restarts, and only `--tags deploy_stack` recreated it. After a release that
  changed the receiver, `bin/bay deploy <env> --tags git_deploy` left every
  host on a stale receiver that silently dropped new pull-signal fields.
  Every `git_deploy` run now reconciles the receiver alone, through the same
  spec and reconciler as `deploy_stack`. The reconciler compares the running
  container's image ID with the local `bay-webhook:latest` on every run, so
  existing drift heals too, and a matching container is left alone (no
  restart). Hosts that have no receiver yet are skipped; `deploy_stack`
  creates it. The image is also rebuilt when it is missing and the files are
  unchanged. `--check` plans the change and writes nothing.
- The `Restart bay-webhook` handler is now `docker restart bay-webhook`. It no
  longer fails on a host with no receiver, and it is skipped when the
  receiver was just recreated in the same run.

**Upgrade notes**

- Run `bin/bay deploy <env> --tags git_deploy` once per host after updating.
  It now also brings a receiver left stale by earlier releases up to date. A
  receiver that is already current is not touched.

## [0.9.0] - 2026-10-03

### Fixed

- Traefik: the tailnet entrypoint (`websecure_tailnet`) now has a
  `readTimeout` of `600s`, set by the new `traefik_tailnet_read_timeout`
  role default. Traefik v3's 60 s default cut registry blob PUTs from the
  build host, which reach Zot through this entrypoint. The public
  entrypoint is unchanged. Set the variable to `""` to keep the Traefik
  default.
- `rebuild.sh` consumes the build trigger at the start of a run (moved to
  `<service>.trigger.running`) instead of `bay-build@.service` deleting it
  afterwards. A trigger written while a build runs is no longer lost: it
  fires the path unit again once the run ends. `ExecStartPost` is replaced by
  an `ExecStopPost` that removes only the `.running` leftover, and
  `_record_failure` and `bay-build-alert` no longer delete the live trigger.
  The trigger file may now carry two optional extra lines (revision,
  `built_at`); old triggers still work.
- Registry push failures: `rebuild.sh` retries a build that failed with a
  transient registry error (`blob upload invalid`, `unexpected EOF`, 499,
  502, 503, 504, `i/o timeout`, `connection reset`) up to two more times on
  the same builder, after 15 s and 45 s. Compile errors are not retried.
- Failure alerts are suppressed only when the commit, the stage and the
  error all match the previous failure. A different error on the same commit
  now notifies.

### Added

- Revision check. Builds set the `org.opencontainers.image.revision` label
  and the `BAY_GIT_SHA` build argument to the 12-char commit SHA. The pull
  signal body gains `revision` and `built_at`; the webhook writes them as
  optional trigger lines 3 and 4 (old triggers still work). After a pull
  deploy turns healthy, `rebuild.sh` compares the running container's label
  with the expected revision and raises a `Revision check` failure on a
  mismatch, or logs `live <sha> in <N>s` on a match.

  **Upgrade notes:** an image built before this release has no revision
  label. If the build server skips a build because that image already exists
  in the registry, the app host's first check reports it as missing. Rebuild
  once (push a commit) to clear it.

### Upgrade notes

- Run `bin/bay deploy production --tags git_deploy` on every host. `rebuild.sh`
  runs on both the build server and the app hosts, and the revision check needs
  the new script on both sides.
- The Traefik read timeout is static config. Deploy it with
  `--tags traefik` on the host that runs Zot. Traefik restarts.

## [0.8.0] - 2026-10-02

### Added

- Optional remote BuildKit builder over the tailnet. Set
  `git_deploy_remote_builder_endpoint` (for example `tcp://100.64.0.8:1234`)
  and the build server registers a second buildx builder, `bay-remote`, with
  the `remote` driver and mutual TLS. The PEM files come from
  `git_deploy_remote_builder_ca`, `_cert` and `_key` (vault, lowercase keys).
  They go to `<stack_dir>/.buildkit/` on the build server, mode `0600`. When
  the endpoint is set and a PEM value is empty, the role stops the deploy.
- `<stack_dir>/bin/select-builder.sh` picks the builder for each build. It
  probes the remote builder (`timeout 5 docker buildx inspect --bootstrap`)
  and prints `bay-remote` when it answers, or the local builder when it does
  not. Webhook auto-builds and `bin/bay deploy` remote builds both use it.
  Each webhook build logs one `builder=<name>` line.
- When a webhook build fails on the remote builder and the remote then does
  not answer, `rebuild.sh` retries the build one time on the local builder. It
  sends the new `build.remote_fallback` alert (`debug`, off by default). When
  the remote still answers, the failure is real and there is no retry. Only
  the last attempt counts for the circuit breaker.
- Docs: "Remote builder over the tailnet" in `docs/build-strategies.md`. It
  covers the remote BuildKit container, mTLS, GC, the ACL rule and how to
  verify.

### Changed

- The builder prune (`roles/cronjobs`) still prunes the local builders only.
  A guard comment and a test keep the remote builder out of the list. Its GC
  is configured on the remote host.

### Upgrade notes

- Nothing changes until you set `git_deploy_remote_builder_endpoint`. With
  the default (`""`), every build uses the local builder as before.
- The builder is registered by the `git_deploy` role. After you set the
  variables, run `bin/bay deploy production --tags git_deploy` one time. That
  writes the certificate files, registers `bay-remote` and installs
  `select-builder.sh` on the build server.
- Set the variables in `group_vars/all`. Other hosts install the helper on
  the build server during remote builds.
- Under a default-deny Headscale ACL, add a rule from the build server to the
  remote BuildKit port, for example
  `{ action: accept, src: [infra], dst: ["buildbox:1234"] }`, and deploy it
  with `--tags headscale`.

## [0.7.5] - 2026-10-01

### Fixed

- `bin/bay validate` now refuses a service name that collides with a name Bay
  derives. A service name must not end in `-vpn`, `-public`, `-health` or
  `-tailnet`. Bay builds its Traefik router names from these endings, and the
  v0.7.4 CrowdSec whitelist trusts routers ending in `-vpn@docker`. On a
  public service named `foo-vpn`, a 403 that a Traefik middleware answers
  (for example a ForwardAuth deny) would have been ignored. A
  service or accessory named `X-new` is also an error when a service `X`
  exists, because `X-new` is the canary container of `X` during a zero-downtime
  deploy.
- The CrowdSec YAML check now covers Bay's own parser files too. It matched
  only `custom-*.yaml`, so a bad render of
  `bay-vpn-allowlist-refusals.yaml` was not caught. It now matches
  `custom-*.yaml` and `bay-*.yaml`, and still skips Hub-managed files. The
  check runs after Bay deploys its parser.
- The reconciler tar is now packed atomically. With forks, two hosts could pack
  the same file on the controller at once, and a third host could then ship a
  half-written tar. Each host now packs into its own temporary file and renames
  it onto the final path. The temporary file is removed if the pack fails.

### Upgrade notes

- `bin/bay validate` may now reject a service name. Rename any service whose
  name ends in `-vpn`, `-public`, `-health` or `-tailnet`, or that is another
  service's name plus `-new`. Bay did not check `tailnet_proxies` names, which
  also get a `-tailnet` router, so keep those away from these endings too.
- The crowdsec role runs from `provision.yml`, so a deploy does not apply the
  parser check. Run `bin/bay provision <env> --tags crowdsec` on each
  environment.
- The tar fix needs no action.

## [0.7.4] - 2026-10-01

### Fixed

- CrowdSec no longer bans a client for requests that Bay's VPN allowlist
  refused. The `vpn-only` middleware answers 403 to a client outside the VPN,
  and no backend sees the request. The Hub HTTP scenarios could not tell that
  403 from an app's own 403. `crowdsecurity/http-admin-interface-probing`
  banned an operator for 24 hours after three requests to `/admin`, `/Admin`
  and `/ADMIN/x` from outside the VPN. The bouncer drops before the SSH rule,
  so SSH stopped too. The crowdsec role now installs a whitelist parser that
  drops an event before any scenario sees it, when all three are true: the
  status is 403, no backend was reached, and the router carries the VPN chain
  (`<svc>-vpn@docker` or `<proxy>-tailnet@file`). An app's own 403, any other
  status, and every public router are still detected. To turn it off, set
  `crowdsec_ignore_vpn_refusals: false`. See docs/crowdsec.md.
- `bin/bay deploy <env> -- --check --diff` now prints the container plan
  (GH#2). Check mode skipped the reconciler, so a dry run showed no plan for
  containers. The reconciler now runs in plan-only mode from a temporary
  directory on the host, with the new bundle and package, and the directory
  is removed afterwards. Plan-only mode makes no change to any container. The
  plan uses the images and env files on the host now, so a pending rebuild or
  secret change shows as NoOp. See "Check mode" in docs/reconciler.md.

### Upgrade notes

- The crowdsec role runs from `provision.yml`, so a deploy does not apply
  this fix. Run `bin/bay provision <env> --tags crowdsec` on each environment.
- A ban that already exists stays. Remove it with
  `sudo cscli decisions delete --ip <ip>` on the server.

## [0.7.3] - 2026-10-01

### Fixed

- A canary swap that falls back no longer force-kills the canary. If the
  swap failed after the old container was already stopped and removed (for
  example `rename` raised), the healthy canary was the only live copy. The
  fallback removed it with a force remove, and Docker sends SIGKILL for that.
  It now stops the canary first, like every other removal.
- The stop and healthcheck settings in the `container_lifecycle` defaults now
  reach the reconciler. Before, the reconciler ignored them and used its
  built-in values, so a consumer override in `group_vars` had no effect. The
  variables are `container_lifecycle_stop_timeout`,
  `container_lifecycle_healthcheck_timeout` and
  `container_lifecycle_healthcheck_poll`. The bundle now carries them in an
  optional `config` object. An unknown key or a value that is not a positive
  number stops the run before it touches any container.

### Upgrade notes

- Nothing to do. The defaults give the same values that deploys already used:
  stop timeout 30, healthcheck timeout 120, healthcheck poll 1.
- The poll default in the role file changed from 5 to 1. The old 5 was never
  applied. The new 1 matches what deploys already did, so live behaviour does
  not change.
- A consumer that set one of the three variables above in `group_vars` will now
  see it take effect. Check those values before you deploy.

## [0.7.2] - 2026-10-01

### Fixed

- A deploy no longer kills a running container without warning. To recreate
  a container, or to remove one that left `services.yml`, the reconciler
  force-removed it, and Docker sends SIGKILL to a force-removed container.
  The process got no chance to shut down. A recreated PostgreSQL accessory
  came back with "database system was not properly shut down; automatic
  recovery in progress". Postgres recovers from its write-ahead log, but
  Redis or Valkey loses every write since its last snapshot. The reconciler
  now stops the container first and removes it after. Docker sends the
  image's own stop signal (SIGINT for postgres) and waits up to 30 seconds
  before it kills the process. This applies to a recreate, to an orphan
  removal, and to the old container when a canary swap falls back to a
  recreate. A recreate still pulls the new image before it stops the old
  container, so the download adds no downtime.

### Upgrade notes

- Nothing to do. A recreate or an orphan removal can now take up to 30
  seconds longer while the container shuts down. A container that stops
  quickly costs no extra time.

## [0.7.1] - 2026-10-01

### Security

- `vpn_routes` now ignores letter case (GH#3). Each entry rendered as Traefik
  `PathPrefix`, which compares case-sensitively. Many backends (Express and
  React Router by default) route paths without regard to case. So `/Admin` or
  `/ADMIN/x` missed the VPN router, fell through to the public catch-all and
  reached the backend from the internet. Each entry now renders as
  ``PathRegexp(`(?i)^/admin`)``: a prefix match like before, with no case.
  The health router uses the same match, so a `healthcheck_path` such as
  `/Admin/health` under a VPN route keeps the VPN chain.
  `public_routes` stays case-sensitive: there a case variant falls through to
  the VPN catch-all, which fails closed. See "Traefik Label Generation" in
  docs/services.md.

### Fixed

- `bin/bay dev-link` refuses a target that is not a framework checkout. It
  only checked that the target was a git repository, and a consumer is one
  too. `Path.cwd()` gives the physical path, so from a consumer reached
  through a symlink the default `../bay` can resolve to the consumer itself.
  dev-link then deleted `.bay/` and linked the consumer into itself. The
  target must now hold `version.yml`, and it must be neither the consumer nor
  the consumer's own pinned `.bay/` clone (`bin/bay dev-link .bay` used to
  delete the clone and link `.bay` to itself).

### Upgrade notes

- Run `bin/bay deploy <env>`. The VPN router rule is a container label, so
  each service with `vpn_routes` is recreated once on the next deploy. Nothing
  changes for services without `vpn_routes`.
- A `vpn_routes` entry may hold `.`, `+` and `*` (the schema allows them).
  They still match literally. The services schema already refuses any other
  character with regex meaning.
- dev-link: nothing to do. A target that is a real framework checkout links
  the same as before.

## [0.7.0] - 2026-09-23

### Added

- `config_files_mode: public` on a service or accessory makes its
  `config_files` world-readable. Bay writes config files as 0640 and their
  directories as 0750, owner the deploy user, group `docker`, so a container
  that runs as another uid (a `node` image runs as uid 1000) could not read a
  folder mounted from there, and a service block has no `user` or `group_add`
  to fix it from the container side. With `public`, that definition's files
  become 0644, and every directory on the way to them, `<stack_dir>/config`
  included, becomes 0755. A file listed by a public and a private definition
  is public. A directory shared with private files exposes their names, never
  their contents. `bin/bay validate` and the deploy both refuse any value
  other than `private` and `public`. See "Config Files" in docs/services.md.
- The config file tasks moved from `roles/deploy_stack/tasks/main.yml` into
  `config_files.yml`, so a test can run them for real against a scratch
  directory.

### Upgrade notes

- Nothing to do. Without the key, modes stay 0640 and 0750, the same as
  before, on every host.

## [0.6.12] - 2026-09-19

### Fixed

- webhook receiver: alerts now reach `alert_recipients`. The receiver's
  `send_alert` read only the legacy pair (`docker_monitor_telegram_*` and
  `alert_webhook_url`). A consumer on `alert_recipients` has those empty, so
  `webhook.fanout_failed` (warn, on by default) reached nobody, while
  `bin/bay alerts list` showed it as delivered. The receiver now routes like
  `bay_notify` and docker-monitor, with the same shared helpers: mute first,
  then the legacy pair unchanged, then each recipient whose alert IDs contain
  the alert. deploy_stack writes the routing table (`BAY_ALERT_ROUTING`, no
  secrets) and the recipient credentials (`BAY_RC_<n>_TOKEN`,
  `BAY_RC_<n>_URL`, `BAY_RC_<n>_HEADERS`, same index as `/etc/bay/alert.env`)
  into the receiver's 0640 env file, and only when `alert_recipients` is set.
- webhook receiver: the operator mute file now applies to its alerts, for the
  legacy pair too. The directory that holds it is mounted read-only at
  `/etc/bay-alert-policy`, so a new mute reaches the running container.
- docker_monitor: crash rows no longer stay in the state file for ever. A row
  for a one-off `docker run` container that never starts again was kept
  indefinitely. Rows older than the new `docker_monitor_crash_state_max_age`
  (default 604800 seconds, 7 days, `0` keeps them) are dropped when the file
  is written and when the monitor starts. A row with an unparsable
  `crashed_at` is dropped too.
- docker_monitor: the first `container.health_check_failed` after a host boot
  is no longer suppressed. The cooldown compared `time.monotonic()`, which
  counts from boot, against a default of 0, so every unhealthy event in the
  first 300 seconds after a reboot looked like a repeat.
- docker_monitor, webhook receiver: `datetime.utcnow()`, which is deprecated,
  is replaced. The alert timestamp reads the same.

### Upgrade notes

- Rebuild and recreate the webhook receiver on every host that runs
  `bay-webhook`: `bin/bay deploy <env>`, or
  `bin/bay deploy <env> --tags git_deploy,deploy_stack`. `git_deploy`
  rebuilds the `bay-webhook:latest` image and `deploy_stack` writes the env
  file and recreates the container. `bin/bay webhook <env>` alone rebuilds the
  image but does not recreate the container. Every consumer gets one
  recreate, because the image and the mounts change.
- Re-render the monitor with `bin/bay deploy <env> --tags monitoring`.
- Consumers still on the legacy pair see no change in what the receiver sends,
  except that mutes now apply.
- A recipient that uses `token_env`, `chat_id_env` or `url_env` reads that
  variable from the receiver container's environment, which holds only what
  its env file and spec set. Such a recipient gets no webhook receiver alerts
  unless the named variable is one of those, for example
  `TELEGRAM_BOT_TOKEN`. Use a literal `bot_token` or `url` from the vault to
  get them.

## [0.6.11] - 2026-09-19

### Fixed

- docker_monitor: container alerts now reach `alert_recipients`. The monitor's
  `send_alert` threw the alert ID away and sent only through the legacy pair
  (`docker_monitor_telegram_*` and `alert_webhook_url`). A consumer that had
  moved to `alert_recipients` has those empty, so `container.crash`,
  `container.restart_loop` and `container.health_check_failed` were delivered
  to nobody, while `bin/bay alerts list` showed them as delivered. The monitor
  now routes like `bay_notify`: the per-recipient alert IDs are resolved at
  render time with the same filter, and credentials are read at run time from
  `/etc/bay/alert.env`. They are never written into the script.
- docker_monitor: the operator mute file (`bin/bay alerts disable`) now
  applies to container alerts, for the legacy pair too. Before, a mute did not
  reach the monitor at all.
- docker_monitor: `container.restart_loop` no longer re-alerts every detection
  window for the same container. A new per-container cooldown,
  `docker_monitor_restart_loop_cooldown` (default 1800 seconds, `0` turns it
  off), is stored in the monitor's state file, so restarting the monitor does
  not reset it. A looping container sent the same critical alert every minute
  before this.

### Upgrade notes

- Re-render the monitor with `bin/bay deploy <env> --tags monitoring`. Until
  you do, the old script keeps sending to the legacy pair only.
- Consumers still on the legacy pair see no change in what is sent, except
  that mutes now apply. The legacy pair still ignores `alerts_disabled` and
  `enabled_by_default`, the same as in the shell emitters, so it still gets
  `container.recovered`.

## [0.6.10] - 2026-09-19

### Fixed

- reconcile: canary swaps now run one at a time within a dependency phase. The
  executor used to run every action of a phase in one thread pool, so a plan
  with three zero-downtime services started three canaries at once. A canary
  keeps the old container running until the new one is healthy, so each one
  doubles its service's memory for the length of the health wait, and parallel
  canaries add those peaks together. On a 4 GB host with its swap already full
  that ended in a host-wide out-of-memory kill of one canary, whose rescue
  then recreated the service with downtime. The phase's other actions still
  run in parallel first. The report keeps plan order.

### Upgrade notes

- None. A deploy with several canaries takes longer, by roughly the sum of
  their health waits instead of the longest one.

## [0.6.9] - 2026-09-11

### Fixed

- headscale: 0.6.8 did not actually upgrade anything. `headscale_version` is
  declared twice, and 0.6.8 bumped the copy in `roles/headscale/defaults/`,
  which only that role's own tasks read. The pin that decides the running image
  is in `roles/access_gateway/defaults/`, because
  `container_lifecycle/tasks/build_specs.yml` builds the container spec from it
  and the reconciler is the only thing that creates the container. The deploy
  ran clean and reported no change, which is what a bump to a value nothing
  reads looks like. Both copies now pin 0.29.3.
- `tests/test_headscale_version_pin.py` asserts the two pins agree, that the
  reconciler still builds the image tag from the variable, and that neither
  pins a floating tag. A duplicated constant fails silently in one direction
  only, so a comment was not enough.

### Upgrade notes

- The 0.6.8 upgrade note named the wrong tag. `--tags headscale` renders
  headscale's config but not the container, so it cannot change the image. Use
  `bin/bay deploy <env> --tags deploy_stack`, which is what reconciles
  containers. Headscale restarts; existing sessions coast through it.
- Consumers that took 0.6.8 are still running headscale 0.29.2. Take 0.6.9 and
  deploy with the tag above. Confirm with
  `docker inspect headscale --format '{{.Config.Image}}'`, not with the deploy
  output.

## [0.6.8] - 2026-09-10

### Changed

- headscale: bump default `headscale_version` 0.29.2 → 0.29.3. Fixes
  re-registering a tagged node with a different pre-auth key (it now applies
  the new key's tags), plus other tag-related fixes.

### Upgrade notes

- `bin/bay deploy <env> --tags headscale` recreates the headscale container on
  the new image. Headscale restarts; existing WireGuard sessions coast
  through it.

## [0.6.7] - 2026-09-10

### Fixed

- `gateway enroll --help` led with `--user laptop`, which models a user per
  device. The user is an ownership principal, so one human's machines share
  one user; `docs/tailnet-naming.md` has said so since it was written, but
  the CLI example taught the opposite and that is what gets copied. The
  example now names a person and a device separately, and the docstring
  points at `gateway key <user>` for an existing owner.
- `make typecheck` failed on an unused `type: ignore` in
  `src/bay_reconcile/models.py`, which blocked every release. Removed.

## [0.6.6] - 2026-09-10

### Fixed

- **The healthcheck duration check ran too late to protect the container.**
  v0.6.5 converted the durations in `SdkDockerClient.create`. A `Recreate`
  removes the running container before it creates the replacement, so a
  `ValueError` raised at create time costs the same outage the daemon's own 400
  cost, and the docstring claiming it failed "at plan time" was wrong. The
  conversion now runs in `bundle.spec_from_dict`, as the JSON bundle is turned
  into ContainerSpecs, which is before the fleet is observed and before a single
  action is planned. A bundle carrying a duration that cannot be parsed fails
  the whole run there, with the service name, the key and the value in the
  message, and the reconciler exits non-zero without making one docker call.
  `create` still calls the converter, on values that are already integers, so a
  ContainerSpec built by hand rather than loaded from a bundle is still
  protected. **No container recreates because of this.** `config_hash` is
  computed by the `bay_spec_hash` filter over the raw inventory spec, on the
  control node, before the bundle is written, so converting a duration on the
  server cannot reach it. The hash of a spec with `interval: 5s` is frozen in a
  test against the value v0.6.5 produced.

## [0.6.5] - 2026-09-10

### Fixed

- **A healthcheck interval written as `5s` took postgres down for ten
  minutes.** The reconciler forwarded a spec's healthcheck block to the docker
  SDK unchanged, and the SDK's `Healthcheck` wants `interval`, `timeout` and
  `start_period` as integer nanoseconds. The daemon answered "cannot unmarshal
  string into Go struct field
  HealthcheckConfig.Config.Healthcheck.Interval of type time.Duration" and the
  create failed. A `Recreate` removes the old container first, so postgres was
  simply gone, and every service on that host that talks to it went down with
  it. The three duration fields are now converted from Go duration syntax
  (`5s`, `1m30s`, `500ms`, `1.5s`) to nanoseconds before the create, and a
  number is passed through as it was written. A duration that cannot be parsed
  raises at plan time, naming the key and the value, instead of reaching the
  daemon. Postgres was the only shipped service with a healthcheck, which is
  why no earlier deploy hit this. The remove-before-create ordering that turned
  a rejected create into an outage is not fixed; it is written up under
  **Known gaps** in `docs/reconciler.md`.

## [0.6.4] - 2026-09-09

### Fixed

- **A rebuilt image under an unchanged tag was reported as a no-op.** The
  reconciler decided no-op against the config hash alone, and that hash covers
  the config text. Rebuilding `bay-webhook:latest` on the host left every byte
  of that text identical, so `deploy_stack` planned a no-op and the container
  kept running the old layers. The only recovery was `docker rm -f bay-webhook`
  by hand, which cost about a minute of webhook downtime. The observed state of
  a container now carries two image ids: the one the running container was
  created from, and the one its image reference resolves to in the local image
  store. A mismatch is a reason to redeploy, on the same path a config change
  takes, so a zero-downtime service still swaps through a canary. This is not a
  `:latest` special case. A pinned tag whose local id changed after a pull
  redeploys under the same rule. An image that is not present locally reads as
  unknown, which is never on its own a reason to redeploy.

## [0.6.3] - 2026-09-09

### Fixed

- **A push to a repo with two hooks built only one of its services.** GitHub
  sends the SAME `X-GitHub-Delivery` GUID to every hook configured on one
  repository. The webhook receiver remembered accepted deliveries by that GUID
  alone, so the first service path to arrive consumed the GUID and the second
  path was answered "duplicate" and never built. Where the first service also
  skipped on its own path filter, the push built nothing at all. The replay key
  now carries the service path as well as the GUID, so each service gets an
  independent first look at a delivery. Replay protection per service is
  unchanged: the same GUID twice on one path is still ignored.
- **The Tests job on CI was red at the bootstrap stage.** `tests/test_bootstrap.sh`
  ran `bin/bay setup --no-interactive`, which refuses to scaffold without an
  admin SSH key. A CI runner has no `~/.ssh`, so the job failed on every push
  to main. The test now generates a throwaway key in its temp directory and
  passes it with `--ssh-key-file`, so it is hermetic. It no longer borrows the
  developer's personal key either.

### Upgrade notes

- The webhook fix is in `roles/git_deploy`. Run a deploy with the `git_deploy`
  tags to put the new receiver on the host. Until you do, a repo with two hooks
  keeps losing one of them.

## [0.6.2] - 2026-09-08

### Fixed

- **A custom scenario removed from `crowdsec_custom_scenarios` stayed on the
  host and kept banning.** The role rendered one file per list entry and never
  removed the file of an entry that left the list, so dropping or renaming a
  scenario left it live in `/etc/crowdsec/scenarios`. One renamed scenario
  survived three times on a production consumer, and an operator deleted the
  stale file by hand each time. The role now removes the orphaned files and
  flushes their decisions, so a provision converges. Only regular files
  carrying the custom-scenario template header are candidates, so hub content
  (a symlink into `/etc/crowdsec/hub`) and the built-in scenarios are never
  touched.

### Upgrade notes

- The prune lives in `provision.yml`, not `deploy.yml`. Run
  `bin/bay provision <env> --tags crowdsec` to pick it up. A deploy will not
  apply it.
- The first run removes every file this template rendered whose name is no
  longer in your `crowdsec_custom_scenarios`, and deletes that scenario's
  decisions. If you renamed a scenario and want its bans kept, re-add the old
  name to the list before you provision.

## [0.6.1] — 2026-09-08

### Fixed

- **A deploy that changed nothing showed no probe table at all.** Every service
  landed in the untouched group, the green-collapse rule fired, and the whole
  summary was two lines — less than an operator saw before grouping existed.
  The untouched group now collapses only when there is a touched group to
  contrast it against. Caught on a live deploy, not by the tests.

## [0.6.0] — 2026-09-08

### Added

- **The post-deploy summary now says which failures are this deploy's.**
  Results are split into what the deploy changed and everything else, and the
  headline count plus the "users may see outages" warning are driven by the
  first group only. Nothing is hidden: everything is still probed, and an
  untouched failure is still shown under its own heading, named as pre-existing
  or collateral. A fully green untouched group collapses to one line.

  Narrowing the probe set to the changed containers was the obvious design and
  it is wrong. A deploy can break a container it never touched — an accessory
  recreated under an unchanged app, a Traefik config change, a link moving —
  and hiding those would be a worse failure than the noise this replaces.

  The grouping comes from the reconciler, which already knew. It now writes its
  report to `.bay/.reconcile-report/<host>.json` on the control node, one file
  per host, because role-scoped facts do not cross into `hostvars`. The CLI
  empties that directory before each deploy, so a report present afterwards can
  only be the current run's.

  No report is a normal outcome, never an error: the summary prints one line
  saying so and falls back to the previous ungrouped output. That covers
  `--check`, a `--tags` deploy, and a server still on an older framework.

- `bin/bay healthcheck` is unchanged. It has no deploy to attribute to.

### Upgrade notes

- `.bay/.reconcile-report/` is created inside the framework clone, which is
  already gitignored in every consumer. Nothing to add.

## [0.5.2] — 2026-09-08

### Changed

- The `[gated]` reason is shorter, so it stops wrapping in an 80-column
  terminal: `gated -- basicauth, no healthcheck_path`.

### Fixed

- `docs/services.md` said a dead service behind the carve-out answers 502/503.
  That is the supervisor case. A fully stopped container answers 404, because
  Traefik's Docker provider drops the router with the container. Both fail; the
  docs now say which you will see.

## [0.5.1] — 2026-09-08

### Fixed

- **The health-probe carve-out shipped in 0.5.0 did not actually take effect.**
  The router was emitted correctly and still lost. A Traefik router with no
  explicit priority does not rank last — it ranks by the CHARACTER LENGTH of
  its rule. A plain two-domain public service renders a single router with no
  priority label, giving it an effective priority of 66, and the health
  router's `30` lost to it. The probe kept getting the password challenge.

  The health router's priority is now far above anything the length rule can
  produce. Anyone on 0.5.0 with a `basic_auth` + `healthcheck_path` service
  should move to 0.5.1; 0.5.0 behaves exactly like 0.4.0 for them.

  Only the two-router shape (`public_routes` / `vpn_routes`) sets explicit
  priorities, so the original test compared against the one shape that already
  worked. Two tests now pin the single-router shape and the constant itself.

## [0.5.0] — 2026-09-08

### Fixed

- **A password-protected service is no longer reported as an outage.**
  Traefik's basic-auth middleware answers before the request reaches the
  container, so an unauthenticated probe of a gated service returned 401
  whether the app was healthy or dead. `bin/bay deploy` reported those as
  failures on every single run, and `bin/bay healthcheck` exited non-zero for
  them.

  A service declaring both `middleware.basic_auth` and `healthcheck_path` now
  gets a dedicated Traefik router for that one exact path with basic auth
  removed from its chain, so the probe reaches the real backend. A healthy
  service answers 200; a dead one fails, with 502/503 when an inner process
  died behind a live supervisor and 404 when the container is gone. The
  carve-out is an exact `Path()` match, never a prefix, and every other
  middleware still applies to it.

  This deliberately does **not** treat 401 as a pass. That would have converted
  a false failure into a false success and defeated `healthcheck_path`, which
  exists to catch an inner process dying behind a live supervisor.

- **A gated service with no `healthcheck_path` now reports `[gated]`** rather
  than failing. There is nothing to carve out and the probe cannot see the
  backend, so it is counted separately: never a pass, never a failure, and it
  does not affect the `bin/bay healthcheck` exit code. The message names the
  field to declare.

- **The failure headline counts services, not domains.** A service with two
  domains reported as "2 service(s) failed". `summarize()` gains
  `failed_services` for the headline; `failed` keeps its per-target meaning
  because it is part of the `--json` payload.

### Changed

- **One renderer for both healthcheck outputs.** `bin/bay healthcheck` and the
  post-deploy summary kept separate copies of the same render loop and had
  already drifted apart on glyphs and on the wording of the headline. They now
  share `render_results()`. Every number in the totals line carries its unit.

### Upgrade notes

- **Expect one recreation per affected service on the first deploy after this
  version.** The new health router changes the container's config hash, so the
  reconciler recreates (or canary-swaps, where `zero_downtime: true`) each
  service that declares both `middleware.basic_auth` and `healthcheck_path`.
  No action needed; it settles after one deploy.
- **Check that your health route is safe to serve unauthenticated.** It becomes
  reachable without a password on services that declare both fields. It should
  return liveness only. If yours leaks build metadata, config or internal
  hostnames, fix the route before upgrading. See the `basic_auth` section in
  `docs/services.md`.
- **`--json` consumers:** `summarize()` gained `gated` and `failed_services`,
  and each result object gained a `gated` boolean. `failed` is unchanged and
  still counts probe targets, not services.

## [0.4.0] — 2026-09-02

### Changed

- **Zot tag-retention policy is now bounded.** The prior policy kept every
  tag pushed OR pulled within `zot_retention_keep_within` (720h) **in
  addition to** the N-most-recent rules, so a busy repo could accumulate
  dozens of tags — one repo hit 91. The policy is now: 10 most recently
  pushed tags (`zot_retention_keep_count`), 3 most recently pulled tags
  (new `zot_retention_keep_pulled_count`, so the image a host is
  currently running survives even if older than the last 10 pushes), and
  any tag matching `zot_retention_always_keep` (new, default `["^latest$"]`).
  `zot_retention_keep_within` is now empty/optional — set it only if you
  understand that a time window is unbounded in count.

### Upgrade notes

- Consumers that already override `zot_retention_keep_within` keep their
  window (it now layers on top of the bounded count rules instead of
  replacing them). Everyone else gets the new bounded policy after
  `bin/bay deploy <env> --tags zot` on the registry host. Zot applies the
  new policy on its **next GC pass**, not immediately — GC runs on
  `zot_gc_interval` (default `24h`).

## [0.3.4] — 2026-09-02

### Fixed

- **A git credential prompt could hang a deploy indefinitely on the
  SSH/no-token fetch path.** Every git invocation now disables terminal
  prompts and fails fast instead.

## [0.3.3] — 2026-09-02

### Fixed

- **Two more tasks reported "changed" on every deploy of an unchanged
  consumer.** The git-deploy-config timestamp sentinel was written with
  mode `0644` and no group, so `webhook.yml`'s state/ re-group task found
  it group-write-less and flipped it back on every following run. Fixed by
  writing the sentinel with group `git_deploy_build_group` and mode `0664`,
  same as the directory it lives in. Applied the same fix to the other
  writers under `state/`: `cb_state_migration.yml`'s migration script,
  `rebuild.sh`'s `_write_state`, and the stall watchdog's audit log and
  rate-limit file. The first deploy after this change flips the sentinel's
  mode once; every deploy after that is a no-op.
- **The git_deploy-side image pull reported "changed" on every deploy,
  even with nothing new to pull.** `roles/git_deploy/tasks/main.yml`'s
  "Pull freshly-pushed images on deployment server" task (the
  remote-build-strategy counterpart to `build_image`'s batched pull) had
  `changed_when: true` unconditionally. Fixed by keying `changed_when` on
  `docker pull`'s own "Downloaded newer image" marker, matching the
  batched task. No behaviour change beyond the reported status.

## [0.3.2] — 2026-09-02

### Fixed

- **`systemd.yml` reset the build state directory to 0755 on every deploy,
  blocking the webhook container from writing its own log.** Two tasks in
  `roles/git_deploy` disagreed about `{{ stack_dir }}/state`. `webhook.yml`
  sets it to owner `app_user`, group `git_deploy_build_group`, mode `2770`,
  so the webhook container (UID 10001, GID 2000) and `rebuild.sh` can both
  write into it. `systemd.yml` runs right after and re-created the same
  directory as mode `0755` with no group at all, undoing that on every
  single run. The webhook container could not write
  `telegram-failures.log` into `/state` on any 0.3.0 or 0.3.1 host, which
  is exactly the failure the `/state` mount was meant to fix. The mode
  flip also made three unrelated tasks report "changed" on every deploy
  for no functional reason. Fixed by making `systemd.yml` declare the same
  owner, group, mode and `become: true` / `become_user: root` as
  `webhook.yml`. The first 0.3.2 deploy changes the directory mode once,
  from `0755` back to `2770`; every deploy after that is a no-op.

## [0.3.1] — 2026-09-02

### Fixed

- **Webhook receiver rate-limit labels rendered as integers, breaking every
  deploy that enables it.** `build_specs.yml` set the
  `bay-webhook-ratelimit` Traefik labels (`ratelimit.average`,
  `ratelimit.burst`) from `"{{ webhook_rate_limit_average | default(10) }}"`.
  Ansible's native Jinja renders a pure `{{ ... }}` template as its native
  Python type, so with no override set the label came out as the int `10`,
  not the string `"10"`. The reconciler feeds specs straight to the Docker
  API, and Docker requires label values to be strings, so `docker create`
  for the webhook receiver failed on every 0.3.0 deploy with the webhook
  receiver enabled, and the container was removed. Fixed by adding
  `| string` to both labels, matching the existing pattern next to them
  (`zot_port | default(5000) | string`, `WEBHOOK_PEER_TIMEOUT`). The
  container is recreated on the next deploy with the fix in place.

## [0.3.0] — 2026-09-02

Three milestones land together: security hardening, onboarding repair and
performance. Read **Upgrade notes** before you bump an existing consumer, the
release adds validate failures that stop a deploy.

### Security

- **Headscale OIDC needs an allowlist.** `headscale_oidc_allowed_domains`,
  `headscale_oidc_allowed_users` and `headscale_oidc_allowed_groups` render
  into the OIDC block. `bin/bay validate` fails when OIDC is on with no
  allowlist, and warns when OIDC is on with no `headscale_acl_policy`.
- **`expose: host` needs `expose_host_ack: true`.** The flag records that you
  accept the port bypassing nftables and CrowdSec. Nothing about the rendered
  port changes.
- **A split entrypoint fails closed.** The deploy now stops when
  `traefik_split_entrypoints` is true and `traefik_public_bind_ip` is blank,
  instead of rendering a wildcard bind that collides with
  `websecure_tailnet`.
- **Traefik TLS floor and metrics bind.** `minVersion` is TLS 1.2 by default,
  and the metrics entrypoint binds `traefik_metrics_bind_ip` (`127.0.0.1`)
  instead of every interface. `sniStrict` stays off unless you set
  `traefik_tls_sni_strict: true`. `tls.options` is dynamic-only configuration,
  so the floor is rendered to `<stack_dir>/dynamic/tls-options.yml` and served
  by Traefik's file provider, which is now always enabled. The same block in
  the static `traefik.yml` is parsed and then ignored, so it enforced nothing.
- **The webhook receiver mounts `<stack_dir>/state`.** It writes its Telegram
  delivery-failure log there. The compose path already mounted it, the
  reconciler spec did not, so on the reconciler path those writes went to the
  container's writable layer and were lost on every recreate.
- **New nftables knobs, both default-compatible.**
  `nftables_forward_permissive` defaults to `true` and
  `nftables_container_host_ports` defaults to empty, so today's behaviour is
  unchanged until you tighten them.
- **Alert credentials leave world-readable files.** The Telegram token and
  alert webhook URL now live in `/etc/bay/alert.env` (0600 root), sourced by
  every notify snippet and read through `EnvironmentFile=` in nine systemd
  units. Emitter scripts drop to 0750, and recipient literals render as
  `BAY_RC_<n>_*` names.
- **PATs leave `argv` and `.git/config`.** `git_deploy` uses a `GIT_ASKPASS`
  helper in `clone_repos`, remote builds and `rebuild.sh`, build directories
  are 0700, and build args pass through the task environment rather than the
  command line.
- **Other credential handling.** `rebuild.sh` reads its HMAC key from a 0600
  file, `zot` takes the htpasswd password on stdin, webhook receiver and
  Watchtower secrets ship via `env_file`, and `no_log` covers the `cscli
  console enroll` and `alert_channel` URI tasks.
- **Basic-auth hashes move from APR1 to bcrypt**, with a deterministic
  secret-derived salt so the render stays stable for the reconciler. Passwords
  are unchanged. This adds a `bcrypt` Python dependency.
- **`bay-docker-ro inspect --format` is restricted** to an allowlist that
  cannot reach `Config.Env`, and the Headscale config file is 0640.
- **Every consumer value that reaches a shell or SQL is quoted.** The services
  schema gained name and env-key regexes plus route patterns, and
  `bin/bay validate` restates them in words. A bare `/` in `public_routes` and
  a backtick in a Traefik rule literal are now errors.
- **`bin/bay vault set` reads the value from stdin** when the positional
  argument is omitted, so a secret stops landing in shell history. The
  positional form still works for one transition release.
- **Build trigger and state directories are 2770**, owned by a fixed
  `bay-build` group (GID 2000) shared by `app_user` and the webhook container
  (UID 10001). They were 0777, so any local user could force a rebuild or
  rewrite the circuit breaker state.
- **Webhook receiver hardening.** A 1 MiB body cap is checked before any read,
  a 256-entry `X-GitHub-Delivery` cache drops repeat deliveries after the HMAC
  check, `/health` returns a service count instead of names, and the webhook
  router carries a Traefik rate-limit middleware
  (`webhook_rate_limit_average|burst|period`).
- **Supply chain pins.** restic is verified by sha256, Watchtower is pinned by
  index digest, the CrowdSec apt repository uses a `signed-by` keyring instead
  of the deprecated global key, and `github.com` host keys ship with the role
  so every `GIT_SSH_COMMAND` uses `StrictHostKeyChecking=yes`.
- **Push gates.** Gate A matches the public remote by root-commit identity,
  bypass environment variables print a loud warning, and `leak-scan` gained a
  lowercase-plus-digit entropy tier proven red by re-injection, plus an
  allowlist for RFC 2606 reserved TLDs.

### Onboarding

- **A scaffolded project now validates and deploys.** The generated Gatus
  service used `healthcheck.path` and the MariaDB accessory used
  `backup.method: mysqldump`, neither of which the schema accepts. They are now
  `healthcheck_path` and `mysql`.
- **Services that declare `config_files` now ship them.** `catalog/gatus/`
  gained `files/gatus/config.yaml`, and `bin/bay setup` copies catalog files
  into the consumer's `files/` through the same helper `bin/bay service add`
  uses.
- **Scaffolded secrets are generated**, by the same generator `bin/bay secret`
  uses, instead of written as empty strings.
- **The SSH-key step has no Skip.** At least one key is required for the admin
  account, because provisioning disables root and password login and a keyless
  admin locks you out. `--defaults` and `--no-interactive` take `--ssh-key` or
  `--ssh-key-file`, or fall back to `~/.ssh/*.pub`.
- **Four new validate hard failures**: a missing `config_files` entry, an admin
  user with no SSH keys, an empty referenced secret, and an empty or
  placeholder `letsencrypt_email`.
- **The wizard defaults the access gateway to none.** Headscale is still
  offered, and you can add it later with `bin/bay setup --gateway headscale`.
  It adds a DNS record, a Tailscale client install and four post-deploy steps
  to a first run, which is a lot to carry before anything works.
- **`bin/bay setup --defaults` requires `--server-ip` and `--domain`.** It
  previously scaffolded `0.0.0.0` and `example.com`, which can never deploy.
  `--defaults` also works without a TTY now.
- **`bin/bay setup` takes `--email`** (alias of `--letsencrypt-email`), honoured
  on every path. Without it, `admin@<domain>` is derived and announced.
- **The wizard scaffolds `group_vars/all/alerts.yml`** with an empty
  `alert_recipients` list. The legacy `docker_monitor_telegram_*` keys are no
  longer generated, they sit at env level and outrank
  `group_vars/all/alerts.yml` by Ansible precedence, which causes duplicate
  delivery once a real recipient is added.
- **One documented entry path**: clone over HTTPS into `.bay/`, run
  `.bay/bootstrap.sh`, then `bin/bay setup`. `README.md`, `SKILL.md`,
  `docs/onboarding.md` and `example/README.md` now agree, and a test fails the
  build if they drift.
- **`make bay:setup` delegates to `.bay/bootstrap.sh`.** It no longer carries
  its own copy of the pin, symlink, `uv sync` and Galaxy-install logic, which
  had drifted and never created `bin/bay`. `BAY_REPO` defaults to the HTTPS
  clone URL, override it for SSH.
- **`bin/bay setup` and `bootstrap.sh` write an identical `bin/bay` wrapper**,
  from the single source `scripts/bin-bay-wrapper.sh`. `bootstrap.sh` also
  snapshots the wrapper before checking out an older pinned tag, which used to
  leave a newer checkout with no wrapper to copy.
- **`bin/bay doctor` is trustworthy now.** The SSH check tries `root` then
  `admin_user` instead of your local username, the DNS check resolves a service
  domain instead of the apex a wildcard record does not cover, the webhook
  check reads `group_vars/all/services.yml` which the wizard actually writes,
  and a crashed probe counts as an issue instead of printing "All checks
  passed".
- **The next-steps panel lists DNS, secrets, validate, doctor, provision and
  deploy, in order.** DNS guidance prints for every gateway choice, not only
  for Headscale.
- **Error hints point at commands that exist.** "bay not found" names the clone
  and `.bay/bootstrap.sh` rather than `bin/bay setup`, and the version-drift
  guard names `.bay/version.yml` and `.bay-version` instead of the pre-1.0
  `.argo` paths.
- **Docs corrections.** `docs/features.md` dropped a non-existent `admin`
  access mode and the `validate` versus `doctor` mix-up, and `README.md`
  dropped a dangling link and the hand-written `git tag` advice.
  `CONTRIBUTING.md` documents the release process.
- **Repository metadata**: GitHub issue and pull request templates, a CI badge,
  and a README note to run `make install` before `make test`.
- **`docker_registry_org`, `docker_registry_username` and
  `docker_registry_token` are no longer scaffolded.** They stay readable and
  deprecated for existing consumers, move to the `docker_registries` list in
  `registry.yml`.

### Performance

- **The connection strategy is visible.** `run_playbook` prints one
  `strategy: mitogen_linear` line, or names the linear fallback. `--profile` on
  `deploy` and `provision` turns on `profile_tasks` and the timer. See
  `docs/performance.md`.
- **Pipelining and lighter facts.** The wizard `ansible.cfg` template and the
  example gain `pipelining = True`, and `provision.yml` and `restore.yml` now
  gather a reduced fact subset like `deploy.yml` already did.
- **Image pulls batch into one task** with `xargs -P 4`, reported changed only
  on a real download, retries kept.
- **Per-container task fans collapse.** `log_archive` renders one setup script
  instead of 16 looped tasks, `database_provision` runs one idempotent SQL
  script per accessory instead of six `docker exec` calls, and the log
  retention boundary uses one batched `docker inspect` per side.
  `deploy --list-tasks` drops from 269 to 255.
- **The reconciler ships as a tar**, gated on `<stack_dir>/.reconcile/.version`,
  and reads env digests in one batched call instead of one per container. The
  canary poll interval is 1 s.
- **Remote builds push straight from buildx.** One `--push` call carries both
  tags, so the `--load` export and import and the two separate `docker push`
  steps are gone, on the Ansible path and the webhook path alike.
- **Opt-in registry layer cache.** `git_deploy_registry_cache` (default
  `false`) adds `--cache-to`/`--cache-from type=registry` against a
  `:buildcache` tag, so a builder prune no longer costs a from-scratch rebuild.
- **`bin/bay validate` caches successful probes for an hour** in
  `<bay_dir>/.validate-probe-cache`, a gitignored JSON dotfile. Only successes
  are cached, credentials in a repo URL are stripped before writing, and
  `--no-probe-cache` forces a full re-probe. A success can go stale for up to
  an hour.
- **The CLI starts faster.** `requests` and `ruamel.yaml` load inside the
  functions that use them, taking `import bay_cli.cli` from about 200 ms to
  about 80 ms, pinned by a test.
- **`make test-python` runs under `pytest-xdist`** (`-n auto --dist loadfile`),
  about 125 s down to about 29 s.

### Upgrade notes

Work through these in order on an existing consumer.

- **Run `bin/bay validate` first, before you deploy.** This release adds hard
  failures that stop the pre-deploy gate, and each one is real breakage that
  used to be silent.
- **OIDC allowlist.** If `headscale_oidc_issuer` is set, add at least one of
  `headscale_oidc_allowed_domains`, `headscale_oidc_allowed_users` or
  `headscale_oidc_allowed_groups`. Until now the tailnet accepted any account
  your issuer authenticated, so audit `bin/bay gateway nodes` for unexpected
  entries and treat it as an incident.
- **`expose: host`.** Add `expose_host_ack: true` next to every `expose: host`
  on a service port or accessory, or validate fails.
- **Admin SSH keys.** Every user in the `ssh-access` group needs a non-empty
  `keys` list. An empty list was skipped silently and left the server with no
  way in.
- **Empty secrets.** A referenced vault key with an empty value now fails.
  Generate one with `bin/bay secret` and re-encrypt with
  `bin/bay vault encrypt production`.
- **`letsencrypt_email`.** It must be set and not a placeholder. There is no
  ACME opt-out, so an empty value always meant broken SSL.
- **`config_files`.** Every entry must have a real file behind it under the
  consumer's `files/`. A service that mounts a config it never received starts
  and dies.
- **Identifier regexes.** Service, accessory, database and database-user names
  must match `[a-z0-9_-]`, and env keys must be POSIX names. Renaming a service
  is not free, it renames the container and the database, so check before you
  rename.
- **`public_routes: ["/"]` is an error.** It made a `vpn` service entirely
  public. Set `access: public` deliberately instead.
- **Uppercase database names.** SQL identifiers are quoted now, and a quoted
  identifier is case-sensitive where an unquoted one was folded to lower case.
  Compare `psql -c '\l'` and `\du` against `services.yml` before upgrading.
- **Rotate the Telegram bot token and the alert webhook URL.** Both were
  readable by any local user on every Bay host, through 0755 scripts and
  `systemctl show`. Changing the file mode does not un-leak the old value.
- **Rotate the GitHub PAT.** The token is removed from `.git/config` only on
  the next clone, so existing build checkouts still hold the old one.
- **Delete `{{ git_deploy_build_dir }}` to force a fresh clone.** The role
  re-creates it at 0700 with the `GIT_ASKPASS` helper in place.
- **`/etc/bay/alert.env` needs a run to exist.** `roles/alert_channel` is in
  both `provision.yml` and `deploy.yml`, and alerts stop working on a host that
  has not been re-run since the upgrade. The roles that own the affected
  systemd units re-render them and reload systemd themselves, so no manual
  `daemon-reload` is needed, but a deploy alone does not cover the
  provision-only units.
- **Provision-only roles need a provision run.** Use
  `bin/bay provision <env> --tags crowdsec`, `--tags nftables`,
  `--tags outbound_monitor` and `--tags docker_monitor`, or
  `bin/bay deploy --rig <env>` for the rig roles. A plain deploy does not reach
  them.
- **Purge the old CrowdSec apt key by hand.** A host provisioned before this
  release still carries it in the global `/etc/apt/trusted.gpg`, where it can
  sign any repository. Delete it from `trusted.gpg` or `trusted.gpg.d`, the new
  `signed-by` keyring does not remove it.
- **The webhook container is recreated once.** The image gains a fixed UID
  (10001) and the build directories move to group `bay-build`, GID 2000. Change
  `git_deploy_build_gid` only if 2000 collides on your host. Local tooling that
  drops a `.trigger` file as another user stops working, use `bin/bay build`.
- **One extra container recreate from the basic-auth change.** The label value
  moves from APR1 to bcrypt, so each basic-auth-protected container is
  recreated on the first deploy. Passwords are unchanged and no consumer edit
  is needed.
- **`traefik.yml` and `nftables.conf` change once**, so Traefik is recreated
  and the ruleset reloads on the first run after the upgrade. The nftables
  defaults are compatible, so nothing is blocked that was allowed before.
- **TLS 1.2 floor and loopback metrics.** Clients below TLS 1.2 are refused.
  Any external Prometheus scraping Traefik's metrics port directly breaks, set
  `traefik_metrics_bind_ip` back or scrape over the tailnet.
- **Traefik gains a dynamic-config mount and is recreated once.**
  `<stack_dir>/dynamic` is now mounted on every host, not only hosts with
  `traefik_dns_challenge_enabled`, because the TLS floor lives there. The file
  provider is enabled unconditionally for the same reason. Nothing else in the
  directory changes, so no routing changes with it.
- **The webhook receiver is recreated once** to pick up the
  `<stack_dir>/state` mount.
- **Remote builds no longer leave a local image on the build server.** The
  build pushes directly, so anything expecting to `docker run` the image there
  will not find it, and registry credentials now fail inside `buildx build`
  rather than at a later push step.
- **`git_deploy_registry_cache` is opt-in.** Setting it writes an extra
  `:buildcache` tag to the image repository, expect that tag to grow to about
  one full layer set.
- **Add `pipelining = True`** under `[ssh_connection]` in your consumer
  `ansible.cfg`. The wizard template only renders at scaffold time, so an
  existing consumer keeps the old block. If a host was hardened outside Bay
  with `requiretty`, you will see `sudo: sorry, you must have a tty`, see
  `docs/performance.md`.
- **First deploy rewrites each `.retention` file and reships the reconciler.**
  Both are expected one-time changes. A host with a hand-edited `.reconcile/`
  tree is only repaired when the marker moves, delete
  `<stack_dir>/.reconcile/.version` to force a reship.
- **Watchtower and restic.** Watchtower is pinned by digest and recreated once.
  Overriding `backup_restic_version` now also requires
  `backup_restic_checksum`, the two move together.
- **Webhook behaviour changes.** Payloads above 1 MiB get 413, repeated
  deliveries are no-ops within the cache window, `/health` returns a `services`
  integer instead of an array, and bursty fan-out may see 429.
- **The wizard gateway default flipped to none.** This affects new projects
  only. An existing consumer with Headscale configured is untouched.
- **Legacy alert keys.** Consumers setting `docker_monitor_telegram_*` keep
  working. Migrate to `alert_recipients` and delete the legacy keys in the same
  change, or alerts arrive twice.
- **Your `Makefile` is a generated file.** Re-run `bin/bay setup --force` to
  pick up the new `bay:setup` target, it backs the old one up to
  `Makefile.bak`. The old target still works.
- **Framework developers: run `uv sync`.** This bump adds `bcrypt` and
  `pytest-xdist`. Without it, `make test` fails with
  `unrecognized arguments: -n`. Consumers get both through `bin/bay install`.

## [0.2.4] — 2026-08-25

### Fixed

- Restore notifications go through the alert channel. `restore.yml` POSTed
  directly to `api.telegram.org`, so a restore alert reached one hard-coded
  sink, ignored every recipient's `min_level`, never appeared in
  `bin/bay alerts list` and could not be muted. It now composes an alert and
  delegates delivery to `roles/alert_channel`, like every other alert.
- A failed restore now alerts. Previously only success notified, so the case
  that matters — the restore broke and the pre-restore backup is the way back
  — was silent. `restore.yml` runs inside a block with a rescue handler that
  emits `restore.failed` and re-raises the original failure.

### Added

- Two alert IDs: `restore.completed` (`info`, default **off**) and
  `restore.failed` (`critical`, default **on**).

### Changed

- The control-node alert fan-out moved from
  `roles/deploy_stack/tasks/send_deploy_alert.yml` to
  `roles/alert_channel/tasks/send_alert.yml`, and callers reach it with
  `include_role` + `tasks_from: send_alert`. Ansible has no cross-role task
  include path, so while it lived in `deploy_stack` no playbook could use it —
  which is exactly why `restore.yml` had its own sender. Behaviour for
  `deploy.complete` / `deploy.failed` is unchanged.
- `tests/test_alert_registry.py` scans the top-level playbooks as well as
  `roles/`. A new guard in `tests/test_alert_channel.py` fails the build on any
  Telegram request outside `roles/alert_channel`.

### Upgrade notes

- Restore alerts are now **routed**, not broadcast. `restore.failed` is
  `critical`, so it reaches every recipient. `restore.completed` is `info` and
  ships **default-off** like the other success notices — if you relied on the
  old unconditional "Restore complete" message, opt back in:

  ```yaml
  # group_vars/all/alerts.yml
  alerts_enabled:
    - restore.completed
  ```

  A recipient with `min_level: warn` or higher will not receive
  `restore.completed` unless it is named in `alerts_enabled`, which overrides
  `min_level`.
- No deploy is needed for this. Both alerts are sent from the control node by
  `restore.yml` itself, so `bin/bay update` is enough.

## [0.2.3] — 2026-08-25

### Changed

- Docs pass from a newcomer review: aligned `example/README.md`'s Setup
  section with the main README's Quick Start (wizard-first, manual `.vault_pass`
  path kept as a fallback); added `bin/bay validate` ahead of provision/deploy
  in the README and onboarding guide, with `doctor` (environment) vs
  `validate` (config, also runs automatically on every deploy) spelled out;
  fixed the "copied by bootstrap.sh" attribution to `bin/bay setup`; fixed a
  broken doc-server pointer in `docs/README.md` and added a Glossary; fixed
  the `docs/tailnet-ingress.md` ACL-policy anchor in `docs/access-gateways.md`;
  gave the public pre-push hook a runbook pointer that resolves for outside
  contributors; documented accessory `expose:` and a worked `database:`
  binding example in `docs/services.md`, plus a new "Rotating a secret"
  section covering the config-hash/env-digest recreate behavior; clarified
  how an operator alert mute reaches the hosts in `docs/alerting.md`; added
  CrowdSec lockout-recovery re-enable + verify steps; and documented the
  first-provision-as-root command form.

## [0.2.2] — 2026-08-25

### Changed

- Corrected the copyright holder named in LICENSE.

## [0.2.1] — 2026-08-25

### Fixed

- **`--check` no longer kills the play in three more places.** Ansible does not
  execute `command`/`shell` modules in check mode, but the registered result
  still carries `rc: 0` and an **empty** `stdout`. Anything that then parses
  that stdout dies with exit 2, taking the whole dry run with it. Same shape as
  the reconciler fix in 0.2.0.
  - `roles/tailscale_register` — "Set registration needed fact" piped
    `tailscale status --json` through `from_json`. Now guarded with
    `is not skipped`, and every consumer of the fact reads
    `_needs_registration | default(false)`, so the role cannot register a node
    in a dry run.
  - `roles/headscale` — "Install validated headscale ACL policy" copied
    `.policy.hujson.staged`, which does not exist in check mode, and aborted
    with "Source does not exist". Now skipped in check mode; the staging task
    still shows the rendered policy as a diff.
  - `restore.yml` — "Parse snapshot details" piped `restic snapshots --json`
    through `from_json`. Now guarded, and every task that dereferences `_snap`
    is gated on it being defined.

  None of these uses `rc is defined`: a command task skipped by check mode
  registers `rc: 0`, so that guard passes and the crash happens anyway.
- **A comment-only nftables change no longer restarts the Docker daemon.**
  Reloading nftables wipes the chains Docker installs at daemon start, so the
  reload handler has to restart Docker and every container on the host bounces.
  `Deploy nftables configuration` is a `template`, which reports "changed" for
  any byte difference — so an edit to a comment in `nftables.conf.j2` (or a
  re-rendered `ansible_managed` header) triggered that outage on every host.
  The live file is now fingerprinted with comments and trailing whitespace
  stripped, before and after the write, and the reload is notified only when
  the fingerprints differ. The file itself is still always written, so comments
  land on the host; a real ruleset change reloads exactly as before, including
  on first install.

### Upgrade notes

- The nftables fix is picked up by `bin/bay deploy --rig <env>` (the role runs
  under `_rig_mode`) or by `bin/bay provision <env> --tags nftables`. A plain
  non-rig `bin/bay deploy` does **not** run the role. Upgrading costs no
  container bounce: if your ruleset is semantically unchanged, the new
  fingerprint comparison matches and nothing is reloaded.

## [0.2.0] — 2026-08-24

### Added

- **`.githooks/pre-push` — two gates on every push out of this repo.**
  - *History gate.* If the remote is recognised as the public one, a ref that
    descends from the private root commit is refused. The public repo is a
    separate orphan history; publishing such a ref would expose everything
    behind it.
  - *Content gate.* `scripts/leak-scan.sh` now runs against **every commit
    being pushed**, not just the tip. A leak introduced in one commit and
    fixed in the next leaves a clean worktree and a dirty history — and
    history is what a push publishes.
- **`scripts/leak-scan.sh` takes an optional REF argument.**
  `bash scripts/leak-scan.sh <commit>` scans that commit's tree instead of the
  working tree. With no argument the behaviour is unchanged.
- **Environment variables read by the hook:**
  - `BAY_PUSH_SKIP_GUARDS=1` — skip both gates. Prints a loud multi-line
    warning to stderr. For a human who has read the runbook, not for scripts.
  - `BAY_PUBLIC_REMOTE_PATTERN` — extra extended regex that marks a remote URL
    as public, on top of the built-in match.
  - `BAY_PRIVATE_ROOTS` — space-separated root commit SHAs, overriding the
    built-in list. Used by the tests.
- `tests/test_pre_push_hook.py` proves both gates go red, including the
  leak-in-a-middle-commit case that a tip-only scan would wave through.

### Fixed

- **`--check` no longer kills the deploy play.** `container_lifecycle`'s
  `Reconciler report` task debug-printed `_reconcile_result.stdout |
  from_json`. In check mode the reconciler command task is skipped, so
  `stdout` is empty and `from_json` raised — the play died with exit 2 and
  `bin/bay deploy <env> -- --check --diff` was unusable as a dry run. The
  report is now guarded by `when: _reconcile_result is not skipped`. It is
  deliberately not an `rc`-based guard: a command task skipped by check mode
  still registers `rc: 0`.

### Upgrade notes

- Run `make hooks` (or `make install`) in every existing clone, **including the
  public one**. `core.hooksPath` is per-clone git config, so a clone that has
  never run it has no hooks at all and neither gate applies.

## [0.1.1] — 2026-08-24

Post-launch hygiene pass over the public tree.

### Security
- `debug_agent` no longer grants root by accident. The `docker` group is
  gone from the default groups (it is root-equivalent); opt back in with
  `debug_agent_docker_access: true`, documented as "this is root". The bare
  `cat`/`tail`/`head`/`grep`/`journalctl`/`systemctl` sudo entries — which
  allowed `sudo cat /etc/shadow` and a `!sh` root shell from the pager —
  are replaced by four argument-validated wrappers: `bay-readlog`
  (paths limited to `debug_agent_readable_paths`), `bay-journal`,
  `bay-systemctl-ro` and `bay-docker-ro` (all `--no-pager`, read-only
  verbs only). Sudo target narrowed from `(ALL)` to `(root)` with
  `env_reset`, `secure_path` and `!use_pty`.
- `files/hooks/validate-ssh.sh` is now deny-by-default: it parses the
  command, refuses chaining, `-J`, `-F`, `-e`, `ProxyCommand`/`ProxyJump`/
  `User` options, and checks every `user@host` token. It was previously
  bypassed by any command containing the string `debugbot@`. The docs now
  describe it as a client-side guard, not a security boundary.

### Changed
- `scripts/leak-scan.sh` closes five blind spots found by planting test
  leaks: case-insensitive and apex-domain hostname matching, base64 in the
  entropy check, an IPv6 section, a long-hex section, and a tracked-junk
  check; the `vendor/` exclusion now applies only to the entropy sections.
- Internal tracker IDs (`M85`-style) removed from docs, comments and tests.
- Small identity scrub: LICENSE holder, example usernames, one ADR incident
  narrative.

### Upgrade notes
- `debug_agent` lives in `provision.yml`: run
  `bin/bay provision <env> --tags users,agent-debug`.
- If your agent relied on `sudo cat`/`sudo tail`/`sudo docker ps`, switch
  it to `sudo bay-readlog`, `sudo bay-journal`, `sudo bay-docker-ro`.
  A consumer that overrides `debug_agent_sudoers_commands` or
  `debug_agent_groups` keeps its own list — and its own exposure.

## [0.1.0] — 2026-08-24

First public release.

Bay had a long private life before this tag — roughly 340 releases of it. The
version line restarts at 0.1.0 because this is the first release anyone
outside its original operator could actually use, and it would be dishonest to
present a 1.x number as a stability promise to a public that has never run it.
The code is mature; the public contract is new.

### What Bay does

Provisions and operates hardened Docker hosts with Ansible and a Python CLI:

- **Declarative service surface.** One `services.yml` describes every app and
  accessory — domains, ports, env, secrets, health checks, log retention.
- **Traefik ingress** in host-network mode, so services see real client IPs,
  with automatic TLS.
- **Access gateways.** `none` for a plain public deploy, `wireguard` for
  hand-configured peers, or self-hosted `headscale` for a managed tailnet with
  split-DNS, ACLs and per-device identity. All three sit behind one adapter
  contract; see `docs/access-gateways.md`.
- **CrowdSec and nftables** for intrusion detection and firewalling.
- **A server-side reconciler** that diffs desired against running container
  state instead of re-applying everything each deploy.
- **Build pipeline** with local, remote and registry strategies, a self-hosted
  Zot registry, and a webhook receiver for push-to-deploy.
- **Alerting** with a single registry of alert IDs and severities, fanned out
  to Telegram or any webhook adapter.
- **Restic backups**, multi-region deploys, and cross-region service links.

### Getting started

`README.md` for the tour, `docs/onboarding.md` for a walkthrough, and
`example/` for a complete runnable consumer to copy.

### Licence

MIT.
