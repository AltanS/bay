---
name: bay
description: Operate Bay infrastructure — deploy and provision servers via Ansible or Bay v3 (bayd), manage bay.toml apps and secrets, run the Headscale tailnet gateway, use bay mcp / bay dev / bay preview, and find the right deep doc. Use when the repo has a bay.toml or bay.fleet.toml, or a fleet at ~/.config/bay/fleets, when developing Bay itself, or when the user mentions Bay or a bay deploy.
---

# Bay

Bay is an infrastructure framework combining **Ansible host provisioning** with
**Bay v3's signed, direct-to-box host daemon (`bayd`)**: Traefik reverse proxy,
CrowdSec/nftables firewall, self-hosted Headscale tailnet, declarative `bay.toml`
apps, restic backups, build pipeline, and `bay mcp`.

**Framework + fleet.** Bay is a command you install once per machine, from a
checkout at `~/.local/share/bay/framework` (see `docs/install.md`). A *fleet* is
the repo that holds your boxes and the apps on them. It keeps `group_vars/`,
`hosts/` and `bay.fleet.toml`, at `~/.config/bay/fleets/<name>`. An app repo
holds a `bay.toml` that names its fleet. The framework owns roles, playbooks and
the CLI. Standard fleet verbs pick the fleet in one order (`docs/install.md`, "Pick a fleet"; respects `XDG_CONFIG_HOME`):
`bay --fleet <path>`, `BAY_FLEET=<path>`, the `fleet = "<name>"` line of the `bay.toml` you
are in, `BAY_FLEET_NAME=<name>`, the fleet folder you stand in, and last the only fleet nearby
(exactly one fleet lives in the folder you stand in, or in a folder above it). `bay migrate`
uses this same order. Note: `bay v3` and `bay preview` use a narrower resolver (pass
`--fleet <path>` or `BAY_FLEET=<path>` explicitly outside the fleet dir). `bay mcp` locks to a fleet only with `--fleet` or
`BAY_FLEET`, else it serves registered fleets by name. Link a checkout you have with `bay fleet link <path>`.

```
~/.local/share/bay/framework/   # the framework checkout (bay self update)
~/.config/bay/fleets/prod/      # a fleet
├── bay.fleet.toml              # fleet settings
├── group_vars/                 # config + vault-encrypted secrets
└── hosts/                      # inventory
my-app/bay.toml                 # an app repo, names its fleet
```

This file is generated in part. `bay --skill` prints it; `make docs-skill`
in the framework repo rebuilds the generated sections. `bay skill install`
copies it into the skill folder of each coding agent on the machine (Agent Skills `~/.agents`,
Claude Code, Codex, Cursor, Gemini CLI, OpenCode, Pi, Windsurf), and `bay self update` keeps
those copies current.

## Three truths, and who moves them

- **WANTED** is `bay.toml` (in the app repo, or `projects/<name>/bay.toml` in
  the fleet). **PINNED** is `projects/<name>/bay.lock` in the fleet plus the
  compiled `group_vars/all/services.yml`. **RUNNING** is the receipt each box
  writes after a deploy.
- **A push never moves the lock.** A git push to an app repo builds and
  deploys code (`bay show` then says `building`, then `ok`; no `bay up` is
  needed). A push that edits `bay.toml` or a file it mounts is held until
  `bay up` (`bay show` says `behind`). Only `bay up` and `bay rollback` move
  the pin.
- **`services.yml` is generated** by `bay compile` and has a hash header.
  Never hand-edit it. Edit `bay.toml` or `bay.fleet.toml`.

## The daily loop: show, plan, approve, up

```
bay show <project>                                    # one status word per env
bay plan <env> --project <p> --remote --json          # WANTED vs PINNED vs RUNNING; asks the box
bay approve <plan-id> --reason "<why>"                # only when the verdict is approve (exit 10)
bay up <env> --project <p> --json --log /tmp/up.log   # pin, compile, commit, deploy, receipt, push
bay status --json --env <env>                         # read the receipt right after
```

- Plan exit codes: 0 auto, 10 approve, 20 blocked, 30 stale (plan again). `bay up` exit 40 (`first_image`) means only unbuilt first-image build containers failed.
- `bay up` for one project deploys **only the boxes it needs** (its box, the
  old box of a move, the ingress box for a route change, every webhook box and
  the build server when a build entry changes). `bay up <env>` in the fleet,
  or `--all-boxes`, deploys the whole box environment. The plan and the
  `bay up --json` result say which in `scope`. Fleet-level changes reach the
  skipped boxes only with `bay up <env>`. It pins every project on the boxes
  it deployed, commits the plan record under `plans/` and the receipt, and
  pushes the fleet. Never delete `plans/`.
- `bay up --json` lists what the deploy did in `applied`. Its `steps` field
  is the plan, not the result.
- `bay rollback <env> --project <p>` returns to the previous pin and freezes it.
- With `--json`, stdout is one JSON document (pass global `bay --json <cmd>`
  for commands without a local `--json` flag — see `docs/reference-v3.md` for
  the exact per-command matrix). Pass `--log <file>` (or redirect stderr):
  Ansible refuses to run when stderr is non-blocking, which is common in agent
  shells.
- **Prefer `bay plan` then `bay up` for app changes** (or `bay v3 plan` then
  `bay v3 up` on `bayd`-managed boxes). Use `bay deploy` and `bay provision`
  for infrastructure work.
- **Ask the operator first** before running any mutating or destructive command
  on a production env: `bay up`, `bay v3 up`, `bay v3 rollback`, `bay deploy`,
  `bay provision`, `bay rollback`, `bay restore`, `bay backup restore`,
  `bay host upgrade`, `bay preview up --apply`, `bay migrate cutover|rollback`,
  `bay remove`, `bay prune`, `bay restart`, `bay logs --scrub --yes`,
  `bay gateway delete-node|delete-user`, `bay v3 keys rotate|revoke-signer`,
  the MCP deploy tools (`bay_up`, `bay_rollback`, `bay_deploy`, `bay_restart`, and
  `bay_op_cancel` on an operation that changes a box or the fleet), or any vault write. Read-only inspection verbs (`show`,
  `plan`, `status`, `doctor`, `validate`, `secret missing`, `fleet status`,
  `alerts list|doctor`, `v3 plan|status|top|forensics|acl audit`) are safe to
  run without asking. `plan` writes an untracked record under `plans/`; leave
  it or remove that one file.
- **Never print or commit a secret value.** `bay secret missing <env>` prints
  names only. The vault password is `.vault_pass` in the fleet root, never in git.

## Bay v3 (`bayd`), MCP & local dev

```
bay --fleet <path> v3 plan <env> --json               # PolicySpec check + box plan (exit 10 = needs approval)
bay --fleet <path> v3 up <env> --stream               # sign (Ed25519), seal secrets (X25519), POST /v1/apply
bay --fleet <path> v3 status <env>                    # live status across boxes (also v3 top, v3 forensics)
bay --fleet <path> v3 keys add-signer <name> --generate  # add workstation Ed25519 signer (revoke-signer to remove)
bay dev [--write-compose]                             # local Docker Compose twin from ./bay.toml
bay preview up <pr> --project <p> --image <img> --domain <d> [--apply]  # PR preview (dry-run without --apply; --apply needs an env = "preview" box)
bay mcp [--mode knowledge|read-only|deploy]           # stdio MCP server (default read-only)
bay mcp --print-config claude                         # client settings (also codex, cursor, gemini, ...)
```

`bay v3 plan` exits `10` when PolicySpec requires human approval; `bay v3 up` exits `10` when policy refuses. Pass auth via `BAYD_TOKEN` / `BAYD_BEARER_TOKEN` env vars, never committed in `bay.fleet.toml`. Full API/metrics/MCP tool table: `docs/reference-v3.md`.

`bay mcp` serves 15 tools plus this skill and the docs (MCP resources, `skills/list` / `skills/get`,
three prompts). `knowledge` mode reads docs and checks TOML offline, the default `read-only` adds
plans, status, logs, crash bundles and cancel of operations that change nothing, and `deploy` adds pinned
deploys from a saved plan (`bay_up`), rollback, check-first Ansible runs, restart and cancel of the
operations that change a box or the fleet. No MCP tool applies a v3 manifest. Modes are
guardrails of the MCP tools, not a sandbox for an agent that also has a shell. See `docs/install.md`.

## Rules — operating a fleet

- **Always go through `bay`.** Never call `ansible-playbook` directly — the
  CLI runs pre-deploy validation, version checks and other guards.
- **`bay validate` before any deploy that touches config.** An invalid
  Headscale ACL crash-loops the control server; an invalid `services.yml`
  reaches the host.
- **Several machines, one fleet: Bay pulls for you.** `bay plan`, `bay up`,
  `bay rollback`, `bay deploy` and `bay provision` fast-forward a fleet that
  is only behind its remote. Commit and push a config change before you
  deploy it: `bay deploy` and `bay provision` refuse uncommitted files
  (`--allow-dirty`) and push local commits first. `bay up` pushes its fleet
  commit before the deploy; exit 42 (`claim_refused`) means the remote moved
  and nothing was deployed, so run it again. Exit 41 is a diverged fleet or
  an unreachable remote, exit 43 another run / active env claim / host lock (`fleet_busy`, `env_busy`, `box_locked`, `upgrade_running`), exit 44 a
  receipt that is not on the remote (`bay fleet push`), exit 45 a fleet last
  deployed with a newer Bay (`bay_older`: run `bay self update --to v<version>`;
  `--allow-older-bay` only for a deliberate downgrade). Never merge
  `services.yml`, a `bay.lock` or a vault file by hand. `bay fleet status`
  shows the clone against its remote.
- **A deploy ships app code, not just config.** `git_deploy` pulls each
  service's repo, so `bay deploy` can change what is running even when no
  framework or config file changed. Weigh blast radius accordingly.
- **Not every role runs on deploy.** Some (e.g. `outbound_monitor`) live in
  `provision.yml`, so a deploy will never apply them no matter which tags you
  pass — a role can sit broken for months this way. Check the CHANGELOG's
  *Upgrade notes* for `bay provision --tags <role>` instructions.
- **Bay v3 (`bayd`) & multi-signer keys.** Boxes with `bayd` enabled run
  `bayd.service` on `gateway_bind_ip` or `127.0.0.1:9443`. Fail-closed Ed25519
  verification requires setting `bayd_require_signed_manifests: true` (defaults
  to `false` in `roles/bayd/defaults/main.yml`) and syncing public keys into
  `bayd_authorized_signers` (`[auth.authorized_signers]`). Each workstation
  keeps its own local signing private key under
  `.bay-keys/signers/<name>.ed25519.key` (gitignored, `0600`) — never copy
  signing private keys between hosts. Always persist `bayd_enabled: true`,
  `bayd_require_signed_manifests: true`, `bayd_authorized_signers`,
  `bayd_bearer_token`, and `bayd_box_private_key_b64` in `group_vars/*/bayd.yml`
  (sourced from lowercase vault keys) so Ansible deploys never disable `bayd`
  or downgrade signature enforcement. Note that `bay v3 up` compiles directly
  into `HostManifest` and does **not** update `bay.lock` or `services.yml`.
  See `docs/architecture.md`, `docs/security.md`, and `docs/reference-v3.md`.
- **Enrolling a tailnet node does not grant it access.** Under a default-deny
  ACL an unlisted node is dead on arrival; rules are **directional** (a node
  that is reachable still cannot initiate); failures are silent, because
  tailscale ACLs are accept-only and an ungranted peer is simply absent from
  `tailscale status`. sshd `AllowUsers`/`ListenAddress` is a second, independent
  gate. **Read `docs/networking.md` before `gateway enroll` or any ACL
  edit**, and verify with `bay gateway acl audit` (or `bay v3 acl audit`).
- **Secrets live in `group_vars/<env>/secrets.yml`** under `ansible-vault`.
  Key casing is load-bearing: UPPERCASE = container env var, lowercase =
  Ansible role variable.
- **Rig infrastructure is not in `services.yml`.** Traefik, CrowdSec,
  Watchtower, Headscale, Zot, the webhook receiver, and `bayd` are framework-managed
  roles; `services.yml` is the app surface only.

## Rules — developing the framework

- **Framework changes are invisible to users until tagged.** Commit in
  `bay/`, add a `CHANGELOG.md` entry, then `make release VERSION=X.Y.Z` (never
  `git tag`/`git push` by hand — `version.yml` would drift from the tags). Then
  `bay self update` on each machine, and one `bay up <env>` (no `--project`)
  per box environment, so that every box gets the new framework. A one-project
  `bay up` renders it only on the boxes it needs.
- **For local iteration** from an editable install use `bay --fleet <path>`
  (or `uv run bay --fleet <path> <verb>` from a separate framework clone) to
  test changes without a release, and `bay self update --to <tag>` to move the
  installed copy to a given tag.
- **Alerts fan out from `roles/alert_channel`.** Call `bay_notify <literal.id>`
  with an ID registered in `alerts/registry.yml` — never add a private curl to
  the notification API of the day.

## CLI reference

One line per command — the inventory, not the manual. Run any command with
`--help` for its flags; that output is always current, so nothing below tries
to reproduce it. The flags that change what a command *means*:

- `deploy --rig` — also run the infrastructure roles (nftables, Traefik,
  monitoring, backups). Without it, only services are deployed.
- `deploy --tags <tag>` — restrict to one role. `deploy_stack` recreates
  containers; `traefik` rewrites routing config without touching containers.
- `-- <args>` — on `deploy`, `provision`, `restore`, and `host upgrade` (which
  forbids `-l`/`--limit`/`-t`/`--tags`/`--skip-tags`), everything after `--`
  goes straight to `ansible-playbook` (`-- --check --diff` for a dry run,
  `-- --limit <box>` to target one host).
- `deploy --skip-validate` — bypasses the pre-deploy guards. Emergency use only.
- `up --all-boxes` / `--take-over` / `--allow-dirty` / `--allow-older-bay` / `--force-code` —
  override box scoping, stale claim takeover, dirty-tree check, newer-Bay guard,
  or code-pin enforcement.
- `v3 up --stream` / `--approval-token` / `--remove-orphans` — NDJSON streaming,
  fail-closed PolicySpec human approval proof (digest or signed approval record,
  never a bypass), and orphan container cleanup.
- `dev --write-compose` — writes `compose.bay-dev.yml` + `.env.bay-dev` instead
  of printing YAML to stdout.
- `preview up|down <pr_number> --apply` — dry-run manifest generation unless
  `--apply` is passed. `up --apply` needs a dedicated `env = "preview"` box with no
  other managed containers. `down --apply` refuses to wipe the box and prints what to
  remove by hand.
- `fleet init --scaffold` — generates `hosts/`, `group_vars/`, encrypted `secrets.yml`,
  and `0600` `.vault_pass`.
- `logs --scrub` — destructive: GDPR erasure that rewrites live and archived
  logs on the host. Dry-run preview unless you add `--yes`.

<!-- BEGIN GENERATED CLI REFERENCE -->

### Daily

- `bay approve <plan_id>` — Approve a saved plan with destructive or shared steps.
- `bay init` — Register this app repo in the fleet. Draft a bay.toml if it has none.
- `bay plan [env]` — Compare WANTED (bay.toml at HEAD), PINNED (the lock) and RUNNING (the box).
- `bay remove <project>` — Plan the removal of a project: its containers stop, its data stays.
- `bay rollback [env]` — Return an environment to its previous pin and its previous code, and freeze it.
- `bay route` — Tailnet routes in bay.fleet.toml: add, list, remove, import.
- `bay route add <name>` — Add a tailnet route to bay.fleet.toml.
- `bay route import` — Move tailnet_proxies from the old YAML file into bay.fleet.toml, names kept.
- `bay route ls` — List the tailnet routes in bay.fleet.toml: name, domain, upstream, host, identity.
- `bay route rm <name>` — Remove a tailnet route from bay.fleet.toml.
- `bay show [name]` — Print WANTED, PINNED and RUNNING for a project, and a status per environment.
- `bay up [env]` — Pin the project's commit in the fleet and deploy it.

### Bay v3

- `bay dev` — Render (and optionally write) a local-to-prod docker compose dev twin from bay.toml.
- `bay mcp [harness]` — Start the Bay Model Context Protocol (MCP) server on stdio, read-only by default.
- `bay migrate` — Zero-downtime, reversible v2-to-v3 server migration workflow.
- `bay migrate cutover <box_name>` — Apply signed manifest via bayd, verify v2 receipt, and switch box engine to bayd.
- `bay migrate preflight` — Verify fleet readiness and classify boxes into v2 (ansible) vs v3 (bayd).
- `bay migrate prepare <box_name>` — Provision signing/box keys and emit Ansible role vars for zero-downtime bayd install.
- `bay migrate rollback <box_name>` — Revert a box's engine marker back to v2 Ansible without touching running containers.
- `bay migrate status` — Show the v2/v3 engine status of every box in the fleet.
- `bay migrate verify <box_name>` — Run read-only POST /v1/adopt to prove 100% zero-restart container adoption.
- `bay preview` — Create and tear down ephemeral PR preview environments.
- `bay preview down <pr_number>` — Build the teardown manifest of an ephemeral PR preview, without applying it.
- `bay preview up <pr_number>` — Build (and optionally apply) an isolated ephemeral PR preview manifest.
- `bay v3` — Bay v3 direct-to-box control plane (plan, up, status, rollback, forensics, keys, acl, top).
- `bay v3 acl` — Compile and bidirectionally audit declarative Headscale ACL policies.
- `bay v3 acl audit` — Audit Headscale ACL rules bidirectionally for inbound/outbound half-listing bugs.
- `bay v3 acl compile` — Compile a declarative least-privilege Headscale ACL from fleet + projects.
- `bay v3 forensics <env>` — List or inspect crash forensic bundles captured by `bayd`.
- `bay v3 keys` — Manage Bay v3 Ed25519 fleet signing keys and per-box X25519 encryption keypairs.
- `bay v3 keys add-signer <name>` — Authorize an operator Ed25519 signer key in bay.v3.keys.json.
- `bay v3 keys init` — Generate Ed25519 fleet signing keys and per-box X25519 keypairs.
- `bay v3 keys list` — List authorized Ed25519 operator signers and legacy signing key status.
- `bay v3 keys revoke-signer <name>` — Revoke an authorized operator Ed25519 signer key from bay.v3.keys.json.
- `bay v3 keys rotate <box>` — Rotate a box's X25519 keypair.
- `bay v3 plan <env>` — Fan out `/v1/plan` directly across boxes and evaluate PolicySpec guardrails.
- `bay v3 rollback <env>` — Roll back boxes in `env` to their previous healthy manifest.
- `bay v3 status <env>` — Fetch parallel live `/v1/status` and `/metrics` across boxes.
- `bay v3 top <env>` — Live fleet health & Prometheus metrics dashboard across boxes.
- `bay v3 up <env>` — Sign manifests, seal per-box secrets, and push directly to `bayd`.

### Framework

- `bay fleet` — Create, clone, link and list the fleets on this machine.
- `bay fleet init <name>` — Create a fleet at ~/.config/bay/fleets/<name>, or clone one with --from.
- `bay fleet link [path]` — Link a fleet checkout into ~/.config/bay/fleets/<name>.
- `bay fleet ls` — List the fleets in ~/.config/bay/fleets.
- `bay fleet pull` — Fetch and fast-forward the fleet. Never merges: a diverged fleet refuses.
- `bay fleet push` — Push the fleet. When the remote moved: git pull --rebase once, then push again.
- `bay fleet status` — Show the fleet checkout against its remote. Exit 0 when in sync and clean, else 41.
- `bay fleet validate [path]` — Check a standalone bay.fleet.toml file; print one line per violation.
- `bay self` — Show or change the Bay version installed on this machine.
- `bay self update` — Move this machine to the newest Bay release, or to the tag given by --to.
- `bay self version` — Print the installed Bay version and where the checkout lives.
- `bay skill` — Install and update the Bay skill for coding agents (Agent Skills, Claude Code, Codex, Cursor, Gemini CLI, OpenCode, Pi, Windsurf).
- `bay skill install` — Write the skill into the user-level skill folder of each harness.
- `bay skill show` — Print the SKILL.md text of this Bay, with its stamp.
- `bay skill status` — One line per harness: found here, recorded, and the state of the file.
- `bay skill uninstall` — Remove the recorded skill files (all, or the --harness ones).
- `bay skill update` — Rewrite every recorded install with the skill of this Bay.
- `bay status` — Show the installed Bay version, the fleet it works on, and the feature flags.

### Operations

- `bay admin-shell <host>` — Open an SSH session as the configured admin user on the named host.
- `bay alerts` — Inspect and configure Bay's alert surface.
- `bay alerts disable <pattern>` — Mute one or more alerts.
- `bay alerts doctor` — Diagnose the failure modes that have actually bitten.
- `bay alerts enable <pattern>` — Un-mute one or more alerts, timed and permanent.
- `bay alerts list` — Show every alert with its effective per-recipient state.
- `bay alerts test [alert_id]` — Show — or with --live, prove — where an alert would be delivered.
- `bay build` — Inspect and reset the webhook build circuit breaker.
- `bay build reset [service]` — Reset the build circuit breaker after fixing the underlying issue.
- `bay build status` — Show circuit breaker state for all services on the target host(s).
- `bay deploy <env>` — Deploy services to the target environment.
- `bay gateway` — Manage the access gateway (headscale tailnet / wireguard).
- `bay gateway acl` — Inspect the tailnet ACL policy.
- `bay gateway acl audit` — Flag tailnet nodes that no accept rule can reach.
- `bay gateway add-user <name>` — Create a new headscale user (headscale only).
- `bay gateway apikey [action] [target]` — Create, list or expire Headscale API keys (headscale only).
- `bay gateway delete-node <name>` — Delete a node from the tailnet.
- `bay gateway delete-user <name>` — Delete a headscale user.
- `bay gateway enroll` — Enroll a device: create user, generate key, print the join command.
- `bay gateway key <name>` — Generate a pre-auth key for a user (headscale only).
- `bay gateway nodes` — List tailnet nodes with user, IP, and last-seen time (headscale only).
- `bay gateway rename-node <old_name> <new_name>` — Rename a node in the tailnet.
- `bay gateway rename-user <old_name> <new_name>` — Rename a headscale user.
- `bay gateway route-approve <node_name> <route>` — Approve or revoke an advertised route for a node.
- `bay gateway routes` — List all advertised routes across the tailnet.
- `bay gateway status` — Show access gateway status.
- `bay gateway user-info <name>` — Show details for a user and their nodes.
- `bay gateway users` — List all headscale users with node counts.
- `bay healthcheck <env>` — Hit every public service's domains and report reachability.
- `bay host` — Operate on one box: upgrade its OS packages.
- `bay host upgrade <env>` — Upgrade the OS packages of one box: apt dist-upgrade, checks, reboot on request.
- `bay logs <service>` — Show container logs for a service, or operate on its log archive.
- `bay provision <env>` — Provision and harden a server (base OS, users, firewall, Docker).
- `bay prune <env>` — Reclaim disk space by pruning unused Docker images and build cache.
- `bay region` — Manage deployment regions (multi-region inventories).
- `bay region add` — Add a new region to an existing multi-region deployment (interactive).
- `bay restart [service...]` — Restart service containers without a full deploy.
- `bay restore <env>` — Run the restore playbook directly (low-level).

### Stack Manager

- `bay server` — Manage inventory servers.
- `bay server add <ip>` — Add a server to the inventory.
- `bay server inspect [env]` — Inspect live network configuration from servers via SSH.
- `bay server list [env]` — List servers from the inventory.
- `bay server remove <ip>` — Remove a server from the inventory.
- `bay service` — List services, show the catalog, add or repair GitHub push hooks, and prune orphan ones.
- `bay service add-webhook <project>` — Create or repair the GitHub push hook of each build container of a project.
- `bay service catalog [entry_id]` — List available service/accessory definitions from the catalog.
- `bay service list` — List all configured services and accessories.
- `bay service prune-webhooks <repo>` — List and optionally delete orphan GitHub webhooks for a repository.
- `bay service show <name>` — Show the full configuration for a service or accessory.

### Vault

- `bay vault` — Manage encrypted secrets (ansible-vault).
- `bay vault decrypt <env>` — Decrypt a secrets file in place — leaves PLAINTEXT on disk.
- `bay vault edit <env>` — Edit encrypted secrets in $EDITOR (decrypt, edit, re-encrypt).
- `bay vault encrypt <env>` — Encrypt a plaintext secrets file in place.
- `bay vault set <env> <key> [value]` — Set one secret key non-interactively (decrypt, modify, re-encrypt).
- `bay vault view <env>` — View encrypted secrets (read-only, no temp files).

### Backup

- `bay backup` — Manage restic backups (list, run, restore, status, check).
- `bay backup check <accessory>` — Verify backup repository integrity (restic check).
- `bay backup list <accessory>` — List backup snapshots for an accessory (newest first).
- `bay backup pitr-restore <project> [env]` — Restore a pitr database to a point in time, into a scratch container.
- `bay backup restore <env> <accessory>` — Restore an accessory from a backup snapshot (interactive).
- `bay backup restore-test <env> <accessory>` — Prove a pg_dump backup restores: restore it into a scratch container and count.
- `bay backup run [accessory]` — Trigger a backup now (one accessory, or all).
- `bay backup status` — Show which backup targets each box should have, and whether they run.

### Utilities

- `bay compile` — Compile bay.fleet.toml and every pinned bay.toml into services.yml.
- `bay doctor [env]` — Run pre-deploy checks: fleet, format, CLI, vault, boxes, repos, git, and more.
- `bay import` — Import a fleet from today's YAML files into bay.fleet.toml, bay.toml files and lockfiles.
- `bay secret` — Generate random secrets or hash passwords.
- `bay secret missing <env>` — List secret NAMES the services need that the env's vault lacks.
- `bay test` — Run the consumer's infrastructure tests (tests/test_infra.sh).
- `bay toml` — Work with bay.toml files.
- `bay toml move <name>` — Move a project's bay.toml and the files its mounts read between the fleet and its app repo.
- `bay toml validate [path]` — Check a bay.toml file against schema v3; print one line per violation.
- `bay validate` — Validate configuration files before deploying.

<!-- END GENERATED CLI REFERENCE -->

## Documentation map

Paths are relative to the framework root (`~/.local/share/bay/framework`).

<!-- BEGIN GENERATED DOC MAP -->

**Start Here**

- `docs/architecture.md` — Bay v3 system architecture, Mermaid diagrams, Ansible vs `bayd` split, receipts, and host files.
- `docs/security.md` — Multi-signer Ed25519 manifests, per-box X25519 sealed secrets, host hardening, and CrowdSec guardrails.
- `docs/install.md` — Install `bay` once per machine, supported host OS, fleets, `bay skill`, `bay doctor`, `bay dev`/`preview`, and `bay mcp`.
- `docs/onboarding.md` — Stand up a fleet (`bay fleet init --scaffold`), provision your first server, and ship your first app.
- `docs/glossary.md` — Every Bay term in plain words: fleet, box, rig, plan, verdict, receipt, canary swap, tailnet and more.

**Configuration & Schemas**

- `docs/bay-toml.md` — `bay.toml` schema v3: generated schema tables, authoring rules, behavior invariants, egress keys, and `bay toml validate`.
- `docs/layout-scenarios.md` — Fleet & app directory layout mental model (`box`, `box-env`, `group`, `deploy-env`, and what never goes where).
- `docs/services.md` — Compiled `services.yml` layer (generated by `bay compile`, never hand-edited): DB binding, cross-region `links:`, and runtime gotchas.

**Deploys, Builds & Bay v3**

- `docs/plan.md` — Daily `bay plan` / `approve` / `up` / `rollback` loop, `bay v3` direct control plane, exit codes, scoping, and multi-machine fleet sync.
- `docs/build-pipeline.md` — Build strategies (`registry`, `remote`, `local`), GitHub push webhooks, hold/freeze guards, circuit breaker, and remote BuildKit pairing.
- `docs/reconciler.md` — Server-side container reconciler (`bay_reconcile`): config-hash gate, canary swap fail-closed safety, rename-to-rollback, and `-- --check`.
- `docs/deploy-receipt.md` — Box deploy receipts (`/var/lib/bay/receipts/<env>.json`), `bay status --json`, webhook stamps, and missing-secret checks.
- `docs/v3-migration.md` — Zero-downtime v2-to-v3 box migration: opt-in `bayd` rollout, zero-restart `POST /v1/adopt` verification, cutover, and rollback.

**Networking & Security**

- `docs/networking.md` — Access modes, access gateways, self-hosted Headscale & split-DNS, Tailnet HTTPS ingress, ACL/naming rules, and ForwardAuth.
- `docs/access-gateways.md` — WireGuard vs Headscale vs `none`, split-DNS mechanics, external device enrollment, cross-region `links:`, and the adapter contract.
- `docs/tailnet-ingress.md` — DNS-01 wildcard HTTPS on self-hosted Headscale, `[tailnet.routes]`, default-deny ACLs, hybrid tag naming, and `tailnet-identity`.
- `docs/crowdsec.md` — CrowdSec IDS/IPS: bouncer priority, VPN 403 allowlist parser, trusted IPs, GeoLite2 refresh, and lockout recovery runbook.

**Backups, Alerting & Operations**

- `docs/backups.md` — Restic S3 backups, auto-detected DB/volume/Headscale targets, scratch & live restores, `restore-test`, and Postgres WAL PITR.
- `docs/alerting.md` — `alert_recipients` (Telegram & declarative webhooks), severity ladder, default-off `info`, muting, and the generated alert registry.
- `docs/operations.md` — Multi-region deploys, rollout order, post-rollout checks, `debugbot`, Mitogen/deploy performance, and `bay doctor` vs `bay validate`.
- `docs/host-upgrade.md` — `bay host upgrade`: OS package upgrades of one box, `.deploy.lock`, apt repair, nftables recovery, checks, and reboot.

**Generated Reference**

- `docs/reference-v3.md` — Generated `bayd` HTTP routes, Prometheus `/metrics`, native MCP tools (`bay mcp`), and live CLI `--json` capability matrix.
- `docs/reference-roles.md` — Generated index of all top-level playbooks and Ansible roles linking directly to `roles/*/defaults/main.yml` and `tasks/main.yml`.

**Decisions & ADRs**

- `docs/design-decisions.md` — Settled architectural choices and non-goals (external Tailscale, custom domain, Ansible + `bayd` split, multi-signer keys).
- `docs/adr/001-docker-run-over-compose.md` — ADR: why container lifecycle uses standalone containers over Docker Compose.
- `docs/adr/002-log-archival.md` — ADR: host-side per-service log archival via cursor-based `docker logs --since`.

<!-- END GENERATED DOC MAP -->
