# Fleet & App Layout Mental Model

Three places hold Bay files. See [`example/`](../example/) for a runnable reference fleet, [`src/bay_cli/fleet.py`](../src/bay_cli/fleet.py) for fleet/lock parsing, and [`src/bay_cli/commands/fleet_cmd.py`](../src/bay_cli/commands/fleet_cmd.py) for `bay fleet init`.

| Place | Written by | Holds |
|---|---|---|
| Machine | `bootstrap.sh`, `bay fleet init` | `bay` CLI, cloned fleets (`~/.config/bay/fleets/<name>/`), `.vault_pass` |
| Fleet repo | Operator + `bay` CLI | `bay.fleet.toml`, `hosts/`, `group_vars/`, `projects/`, `files/`, `plans/`, v3 state/keys |
| App repo | Operator | `bay.toml` next to source code + mounted `from` files |

Rule of thumb: **an app with its own repo keeps `bay.toml` in that repo** (`bay init --fleet <name>`); an image-only app keeps `projects/<name>/bay.toml` in the fleet. Both kinds keep `projects/<name>/bay.lock` in the fleet.

## Where Files Live

```text
~/.local/bin/bay                          # CLI installed once per workstation
~/.config/bay/fleets/<fleet>/             # Fleet clone (folder name == bay.fleet.toml `name`)
├── .vault_pass                           # Gitignored vault password (out of band)
├── .bay-cache/repos/<slug>               # Gitignored bare clones of app repos
├── .bay-keys/signers/<name>.ed25519.key  # Gitignored 0600 workstation signing private key (bay v3)
├── bay.fleet.toml                        # Hand-edited: format=2, boxes, [resources.*], [webhook], [tailnet]
├── bay.v3.state.json                     # bay v3 per-box migration / engine state (`bayd`)
├── bay.v3.keys.json                      # Authorized Ed25519 signer public keys + box X25519 pubkeys
├── bay.acl.toml                          # Optional declarative Headscale ACL input for `bay v3 acl`
├── hosts/<box-env>                       # Ansible inventory ([group] + [<box-env>:children])
├── group_vars/
│   ├── all/services.yml                  # COMPILED by `bay compile` (hash header; never hand-edit)
│   └── <box-env>/secrets.yml             # Ansible Vault secrets (shared across deploy envs on that box env)
├── projects/<name>/
│   ├── bay.lock                          # CLI-owned pin, box mapping, adopted DB/role/volume/file names
│   ├── bay.toml                          # Only for in-fleet apps (with mounted files beside it)
│   └── ...
├── files/                                # Shared (`from = "fleet:<path>"`) and rig config files
└── plans/                                # Committed plan records (CLI prunes to last 50 + active pins)
```

For runnable examples and exact field schemas, see [`example/bay.fleet.toml`](../example/bay.fleet.toml), [`example/hosts/`](../example/hosts/), [`src/bay_cli/schemas/bay_fleet.schema.json`](../src/bay_cli/schemas/bay_fleet.schema.json), and [`src/bay_cli/schemas/bay_lock.schema.json`](../src/bay_cli/schemas/bay_lock.schema.json) (`projects/<name>/bay.lock` is CLI-owned and never stores local workstation paths).

### Direct Control Plane Files (`bay v3`)

- **`bay.v3.state.json`:** Tracks per-box migration state and active engine (`"ansible"` vs `"bayd"`); see [`src/bay_cli/v3_migrate.py`](../src/bay_cli/v3_migrate.py) and [v3-migration.md](v3-migration.md).
- **`bay.v3.keys.json` & `.bay-keys/`:** Operator workstations generate local `0600` Ed25519 keys under gitignored `.bay-keys/signers/<name>.ed25519.key` (`bay v3 keys add-signer <name> --generate`) and publish public keys + box X25519 keys in `bay.v3.keys.json` ([`src/bay_cli/v3_control.py`](../src/bay_cli/v3_control.py), [security.md](security.md)).

## Words: deploy env, box env and group

Five terms name distinct concepts (never conflate them):

| Word | Where set | What it means |
|---|---|---|
| **Box** | `[boxes.<name>]` in `bay.fleet.toml` | One server label (`eu-1`). Referenced by `box =`, `default_box`, `[resources.*].box`, and `ingress_box`. Give it the same name as its `inventory_hostname` or group in `hosts/<box-env>`. |
| **Box env** | `env` of `[boxes.<name>]` | Names `hosts/<box-env>`, `group_vars/<box-env>/`, and `/var/lib/bay/receipts/<box-env>.json`. Must exist as a group (`[<box-env>:children]`) in `hosts/<box-env>`. |
| **Group** | `group` of `[boxes.<name>]` | The `[eu]` inventory heading inside `hosts/<box-env>`. Give each box in a shared box env its own `group` so boxes do not run each other's containers. |
| **Deploy env** | `[deploy.<env>]` in `bay.toml` | One app environment: own box, database/volumes, container suffix, and `bay.lock` entry. Its secret values come from the **box env** of its box. |
| **Primary env** | `primary_env` in `bay.fleet.toml` | Deploy env with bare container names (`shop` instead of `shop-<env>`). Default: `production`. |

- **Secret values are per box env:** `group_vars/<box-env>/secrets.yml` is shared by every deploy env whose box belongs to `<box-env>`. Use separate box envs (or distinct key names / `fleet_secrets`) to isolate values.
- **Three truths:** **WANTED** (`bay.toml` at app `HEAD`), **PINNED** (`projects/<name>/bay.lock`), and **RUNNING** (box receipt / `bayd` `/v1/status`); see [plan.md](plan.md).

### Which env does a verb take?

| Command | Env meaning | Uses it for |
|---|---|---|
| `bay plan`, `bay up`, `bay rollback` (default `primary_env`), `bay remove --env` | **deploy env** | `[deploy.<env>]` table of `bay.toml` |
| `bay approve <plan-id>`, `bay show [name]` | none | `show` prints all deploy envs of the project |
| `bay deploy <env>`, `bay provision <env>` | **box env** (or group) | Ansible host pattern (use `-- --limit <box>` rather than group for `bay deploy` so receipts stay `<box-env>.json`) |
| `bay validate --env`, `bay vault <verb>`, `bay secret missing`, `bay doctor`, `bay status --env` | **box env** | `hosts/<env>`, `group_vars/<env>/secrets.yml`, and `/var/lib/bay/receipts/<env>.json` |

## What `bay up` does

A one-project `bay up` (run in an app repo or with `--project <name>`) deploys **only the boxes it needs** ([plan.md](plan.md#which-boxes-a-run-touches)), builds the first image if missing, commits `plans/` + `bay.lock` + `services.yml`, and pushes the fleet. Running `bay up <env>` in the fleet directory without `--project` pins every covered project in that box env and deploys the entire box env.

| Where you run `bay up <env>` | Pinned to WANTED commit | Other covered projects |
|---|---|---|
| App repo or `--project <p>` | `<p>` only | Keep existing pins |
| Fleet directory (no `--project`) | Every covered project in `<env>` | All move together |

- **Verdicts (`bay plan <env> --json`):** `0` (`auto`), `10` (`approve` → `bay approve <id> --reason "..."`), `20` (`blocked`), `30` (`stale`). Steps carry `risk` (`safe` | `shared` | `destructive`) and `source` (`compile` | `box`, with `--remote`). See [plan.md#verbs--exit-codes](plan.md#verbs--exit-codes).
- **Fleet inside a larger repo:** Bay uses path-scoped commits and skips `git push` (`push_skipped`).

## Common Lifecycle Patterns

- **In-fleet image app vs repo app:** Create `projects/<name>/bay.toml`, commit it, and run `bay up <env> --project <name>` for image-only apps; for source-built apps, run `bay init` in the app repo, `git push` (so the remote holds the commit), then `bay plan` / `bay up` and `bay service add-webhook <name>`.
- **Moving `bay.toml` (`bay toml move <name> --to repo|fleet`):** Relocates `bay.toml` and adjacent `from` files while preserving adopted names in `bay.lock`. For `--to repo`, run `bay toml move` → `bay up` (per box env, accepting the unpushed adopt commit) → `git push` (config-only); for `--to fleet`, run `bay toml move` → `bay up` → delete files from the app repo ([plan.md](plan.md#bay-toml-move)).
- **Multi-tenant apps:** One repo with `tenants/<customer>/bay.toml` (`bay init --toml-path ...`) gives each customer an independent `bay.lock` pin and rollback boundary (unlike multiple `[deploy.*]` tables, which share one lock `commit`).
- **Adding or moving a box:** Add `[boxes.<name>]` in `bay.fleet.toml`, add the host and `[<box-env>:children]` in `hosts/<box-env>`, provision (`bay provision <group>` + `bay deploy --rig <box-env> -- --limit <box>`), and list the new box on any required `[resources.*].box`. Moving a stateful project between boxes requires `--data keep` (Bay stops old containers, starts empty data on the new box, and prints manual `docker volume rm` / `DROP DATABASE` commands).
- **Removing a project (`bay remove <name>`):** The command only plans. Run `bay approve <plan-id> --reason "..."`, then `bay up <env> --plan-id <plan-id>`. That run removes containers, jobs, and backup timers (never volumes/databases) and deletes `projects/<name>/` once the receipt confirms removal. Clean up external GitHub hooks with `bay service prune-webhooks <owner/repo>`.
- **Direct v3 control plane (`bay v3`):** Signs `HostManifest` payloads (Ed25519) and seals secrets (X25519) directly to `bayd` without reading or updating `bay.lock` or `services.yml` ([plan.md#bay-v3-direct-control-plane-bay-v3](plan.md#bay-v3-direct-control-plane-bay-v3)).

## Bay does not do

- Canary/blue-green traffic splits (`zero_downtime = true` overlaps one container swap).
- Cross-fleet `needs` or cross-box `[resources.*]` sharing (blocked unless `--allow-unsupported`).
- Automated cross-box data migration (`--data move` is planned; move volumes/DBs manually) or automatic data deletion (`bay remove` and box moves preserve volumes/DBs).
- `bay init --secrets` (planned; add secret values with `bay vault edit <box-env>`).
- Tailnet DNS names for individual containers (use `[tailnet.routes.*]` or injected `<NAME>_URL`).

## What never goes where

- **No secret values** in `bay.toml` or `bay.fleet.toml` (names only; values stay in `group_vars/<box-env>/secrets.yml`).
- **No box IPs, SSH users, or tailnet routes** in app repos (`bay.fleet.toml` / `hosts/` only).
- **No local disk paths** in `bay.lock` (repo URL only).
- **No hand-edits** to `group_vars/all/services.yml`, and **no manual `rm -r plans/`** (leaves the fleet dirty).
- **No rig components** (Traefik, CrowdSec, Headscale, Zot, `bay-webhook`, `bayd`) modeled as `projects/*`.
