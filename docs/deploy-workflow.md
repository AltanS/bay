# Deploy Workflow & `bay v3`

Bay separates **desired state** (`bay.toml`), **pinned fleet state** (`bay.lock` + compiled `services.yml`), and **live box state** (signed deploy receipts and `bayd` status).

## Three Truths

- **WANTED** — `bay.toml` at your app repo's `HEAD` (or `projects/<name>/bay.toml` for image-only apps).
- **PINNED** — `projects/<name>/bay.lock` plus the generated `group_vars/all/services.yml`. Only `bay up` and `bay rollback` move the pin; a git push rebuilds code without silently changing `bay.toml` topology.
- **RUNNING** — the deploy receipt on each box (`/var/lib/bay/receipts/<env>.json`) and live `bayd` `/v1/status`.

`group_vars/all/services.yml` is a **compiled build artifact** with a header hash (`bay compile`). Never edit it by hand; its schema is defined in `src/bay_cli/schemas/services.schema.json`.

## Daily Loop (`show`, `plan`, `approve`, `up`, `rollback`)

```bash
bay show <project>                                    # WANTED / PINNED / RUNNING summary
bay plan <env> --project <p> --remote --json          # diff + risk verdict
bay approve <plan-id> --reason "<why>"                # required only on exit 10
bay up <env> --project <p> --json --log /tmp/up.log   # pin, compile, commit, deploy, push
bay rollback <env> --project <p>                      # revert to previous pin & freeze
```

### Plan Exit Codes

| Exit | Verdict | Meaning |
|---:|---|---|
| `0` | `auto` | Safe to apply directly with `bay up`. |
| `10` | `approve` | Contains destructive or shared-resource changes; run `bay approve <plan-id>`. |
| `20` | `blocked` | Invalid config, unsupported key, or failed invariant. |
| `30` | `stale` | Repo or fleet moved since the plan was created; re-run `bay plan`. |

### Scope: Which Boxes a Run Touches

A one-project `bay up` deploys **only the boxes it needs** (the project's target box, the old box of a move, the ingress box for a route change, webhook boxes, and the build server when a build entry changes). Running `bay up <env>` from the fleet (or passing `--all-boxes`) deploys the entire box environment — use that after framework upgrades or fleet-wide changes.

### Multi-Machine Fleet Sync

Before deploying, Bay fast-forwards a fleet that is behind its remote and pushes local fleet commits before touching servers. Key sync exit codes:

- `41` — diverged fleet or unreachable remote
- `42` (`claim_refused`) — remote moved while claiming; safe to re-run
- `43` — another `bay` run holds the local checkout lock
- `44` — local receipt not pushed (`bay fleet push`)
- `45` (`bay_older`) — fleet was deployed by a newer Bay; run `bay self update`

## Bay v3 Direct Control Plane (`bay v3`)

With `bayd` enabled on your boxes (see [architecture.md](architecture.md), [security.md](security.md), and [reference-v3.md](reference-v3.md)), `bay v3` compiles `bay.fleet.toml` + `bay.toml` directly into signed `HostManifest` payloads and talks to `bayd` over HTTP (falling back to multiplexed SSH via `SshBridgeClient` → `bay_reconcile` when `bayd` is unreachable):

```bash
bay v3 plan <env>                  # fan out POST /v1/plan and check PolicySpec guardrails
bay v3 up <env> [--stream]         # sign HostManifest (Ed25519), seal secrets (X25519), push /v1/apply
bay v3 status <env>                # parallel GET /v1/status & /metrics across boxes
```

> **Important:** `bay v3 plan` / `bay v3 up` do **not** read or update `projects/*/bay.lock`, `group_vars/all/services.yml`, `bay.compat.json`, or `plans/`. Do not casually mix `bay up` and `bay v3 up` on the same box without reconciling pins.

Per-box `bayd` transport settings (`transport`, `bayd_url`, `bayd_port`, `bayd_scheme`, `bearer_token`, `tailnet_device`, `tailnet_ip`) and `[policy]` (`PolicySpec`) live in `bay.fleet.toml` (when `bayd_url` is omitted, `bay v3` inherits any `endpoint` recorded by `bay migrate` in `bay.v3.state.json`; declared `bay.toml` `secrets`/`fleet_secrets` are loaded automatically from Ansible Vault `group_vars/<env>/secrets.yml` and overridden by `.bay-secrets.<env>.json`; `POST /v1/apply` uses a 180s timeout and never auto-falls back to SSH after a read timeout). See [`src/bay_cli/v3_control.py`](../src/bay_cli/v3_control.py) and [`src/bay_spec/models.py`](../src/bay_spec/models.py), and `bay v3 --help` for `top`, `rollback`, `forensics`, `acl`, and `keys`.

### Workstation Signer Keys

Each operator workstation keeps its own local Ed25519 signing private key in `.bay-keys/signers/<name>.ed25519.key` (`0600`, gitignored). Private signing keys never leave the workstation; public keys are recorded in `bay.v3.keys.json` and deployed into `/etc/bay/bayd.toml` via `bayd_authorized_signers` in `group_vars/*/bayd.yml` + `bay deploy --tags bayd <env>`:

```bash
bay v3 keys add-signer <name> --generate   # generate local key & register pubkey in bay.v3.keys.json
bay v3 keys revoke-signer <name>           # revoke one workstation in bay.v3.keys.json
```

## When to Use `bay deploy` vs `bay up` / `bay v3`

| Task | Command |
|---|---|
| Ship app config / version changes (v2 pinned workflow) | `bay plan` → `bay up` |
| Ship app config directly to `bayd` (v3 direct control plane) | `bay v3 plan` → `bay v3 up` |
| Re-apply host rig (Traefik, CrowdSec, Headscale, nftables, `bayd`) | `bay deploy --rig <env>` or `bay deploy --tags <role> <env>` |
| Initial server hardening or OS-level roles (`provision.yml`) | `bay provision <env>` |
| Dry run Ansible + container plan | `bay deploy <env> -- --check --diff` |

> Run `bay <command> --help` for the live flag reference of every command; it is always authoritative.
