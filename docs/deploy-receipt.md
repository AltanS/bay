# Deploy receipt and `bay status --json`

Bay keeps three truths apart:

- **WANTED:** `bay.toml` at the current commit (checkout `HEAD` or `[deploy.<env>].branch` tip in the fleet repo cache for repo apps, or `projects/<name>/` at fleet `HEAD` for in-fleet apps). See [plan.md](plan.md).
- **PINNED:** `projects/<name>/bay.lock` and compiled `group_vars/all/services.yml`.
- **RUNNING:** the per-box deploy receipt (`/var/lib/bay/receipts/<env>.json`).

> "The fleet decides. Main suggests. The box reports."

Authoritative schema and writer: [`src/bay_cli/schemas/status.schema.json`](../src/bay_cli/schemas/status.schema.json) (`status_version` `2`; receipt is `$defs/receipt`, `receipt_version` `1`) and [`src/bay_reconcile/receipt.py`](../src/bay_reconcile/receipt.py).

## Versioning rules

- Additive fields never bump `receipt_version` or `status_version`; readers must ignore unknown fields.
- Removing, renaming, or changing a field's type bumps the version (`status_version` `2` replaced `framework.{pinned,checkout,latest}` with `framework.{version,path}` and `fleet.source`).
- Backward-compatible defaults when reading older receipts:
  - Missing `commit` or `image_ref` → `null`
  - Missing `commit_source` when `commit` is set → `"label"`
  - Missing `commit_tags` → `null`
  - Missing `failed` → unknown
  - Missing `routes` → unspecified ("this receipt does not say")

## The receipt

### Location, permissions & atomicity

- **Path:** `/var/lib/bay/receipts/<env>.json`, with the prior receipt rotated to `<env>.prev.json`.
- **Single source of truth:** `RECEIPTS_DIR` in [`src/bay_reconcile/receipt.py`](../src/bay_reconcile/receipt.py) must match the literal path in [`roles/container_lifecycle/tasks/reconcile.yml`](../roles/container_lifecycle/tasks/reconcile.yml) (enforced by tests).
- **`<env>` is the Ansible deploy target (`box_env`):** Deploying a group directly (`bay deploy eu`) writes `eu.json`, which `bay status --env production` and `bay plan` do not read. Limit hosts with `bay deploy production -- --limit eu` instead. One box can hold receipts for multiple environments.
- **Permissions:** Receipt files are root-owned mode `0644` (world-readable, no secrets). `/var/lib/bay/receipts` is group `docker` mode `0775` so `rebuild.sh` (running as `app_user`) can stamp webhook builds.
- **Atomic write sequence:** `python3 -m bay_reconcile.receipt` holds an exclusive `flock` on `.<env>.lock`:
  1. Copy `<env>.json` to a temporary file and rename (`os.replace`) to `<env>.prev.json`.
  2. Write the new receipt to a temporary file in the same directory and rename to `<env>.json`.
  Readers always observe either the complete old receipt or the complete new receipt.

### When it is written & webhook stamps

- **Written:** At the end of every deploy reaching the `deploy_stack` container pass (`Write the deploy receipt` in [`reconcile.yml`](../roles/container_lifecycle/tasks/reconcile.yml)), for both `"result": "ok"` and `"result": "failed"` (on failure, the receipt is written before the deploy exits non-zero). Every run reaching the pass (`bay up`, `bay rollback`, `bay remove` apply, `bay deploy <env>`) rotates `<env>.prev.json`.
- **Not written:** Dry runs (`-- --check`), check-mode plans (`-e bay_reconciler_plan_only=true`), deploys skipping `deploy_stack` (e.g., `--tags traefik`), or webhook stamps.
- **Failure & secret-bundle invariants:** If writing the receipt fails, the deploy prints a warning and continues (containers are already reconciled). The reconcile bundle (which holds resolved secrets) is always removed in the task block's `always:` handler on every exit path (success, pass failure, or earlier task failure).
- **CLI metadata:** `bay deploy` passes fleet and framework commits via:
  ```bash
  -e '{"bay_receipt_fleet_commit": "...", "bay_receipt_fleet_dirty": false, "bay_receipt_framework_commit": "..."}'
  ```
- **Webhook stamps:** After `rebuild.sh` swaps a container via webhook, it runs:
  ```bash
  python3 -m bay_reconcile.receipt stamp --env <env> --name <c> --commit <c12> --image <ref>
  ```
  Stamp atomically updates only `commit`, `image`, `commit_source: "label"` (or `null` when unnamed), and `commit_tags: null`. It leaves `image_ref`, `config_hash`, `action`, `deployed_at`, and `<env>.prev.json` untouched. A failed stamp logs a warning and never fails the build. Because `bay plan` hashes `image_ref`, a webhook stamp never causes config drift.

### Receipt format (`$defs/receipt`, version 1)

Full field definitions live in [`src/bay_cli/schemas/status.schema.json`](../src/bay_cli/schemas/status.schema.json) (`$defs/receipt`) and [`src/bay_reconcile/receipt.py`](../src/bay_reconcile/receipt.py). Non-obvious commit-resolution semantics on `containers[]`:

- **`image` vs `image_ref`:** `image_ref` is what the deploy asked for (e.g. `:latest`), hashed by `bay plan` so webhook commit stamps never look like config drift; `image` is the resolved `<repo>:<commit12>` running on the box.
- **`commit`, `commit_source`, `commit_tags`:** Commit reads `com.bay.commit` (else `org.opencontainers.image.revision`), falling back to a unique 12-hex own-repo tag when unlabelled (`null` if 0 or 2+ own-repo tags). `commit_tags` lists sorted own-repo 12-hex tags on unlabelled images so `bay plan` / `bay show` still match a pin after a config-only push adds a second tag.
- **`healthy`:** Sampled once right after the pass (`true` running+healthy, `false` stopped/unhealthy, `null` no healthcheck / `starting` / removed / unknown).

### Consumption by `bay up`

`bay up` reads receipts from the boxes it deployed: the whole box env for `bay up <env>`, or **only the boxes it needs** for a one-project run (skipped boxes keep their existing receipts).

- **Matching rule:** Only receipts whose `fleet_commit` equals the run's fleet commit are consumed.
- **`applied`:** Every container in a matching receipt with `action != "noop"`.
- **`code_kept`:** Every `code_moves` entry with `status` `"skipped"` or `"missing"` (printed as `code: kept <container> (<detail>)`). A `"noop"` move means the box already runs the target and is never listed as kept.

## `bay status --json`

```bash
bay status --json                     # every environment under hosts/
bay status --json --env production    # one environment
bay status --json --no-remote         # no SSH; boxes is []
```

- **Human mode (`bay status`):** Reads no boxes by default. With `--env <env>`, reads receipts for that environment and prints one summary line per box (result, deploy time, container count, and route count if present); `--no-remote` skips SSH.
- **Global envelope:** `bay --json status` wraps the document in `{"ok": true, "command": "status", "data": ...}`.

### Format & box interpretation

Top-level JSON shape (`status_version`, `framework`, `fleet`, `boxes`) lives in [`src/bay_cli/schemas/status.schema.json`](../src/bay_cli/schemas/status.schema.json) (reader: [`src/bay_cli/receipts.py`](../src/bay_cli/receipts.py), running `ansible <env> -m command -a "cat /var/lib/bay/receipts/<env>.json"` with `BatchMode=yes` and no `sudo`).

`fleet.source` reports how Bay selected the fleet ([install.md#pick-a-fleet](install.md#pick-a-fleet)).

| `boxes[].receipt` | `boxes[].error` | Meaning |
|---|---|---|
| object | `null` | Box reported normally. |
| `null` | `null` | Box answered SSH and has no receipt yet (not deployed since receipts shipped). |
| `null` | string | Box unreadable (unreachable, permission denied, invalid JSON, or Ansible failure). |

## Missing-secret check

`bay validate` and `bay secret missing <env>` compare secret **names** required by services (`env.secret` list/dict, `database`, `middleware.basic_auth`, `build.secrets`, `build.token`) against keys in `group_vars/<env>/secrets.yml` (falling back to `group_vars/all/secrets.yml`). Vault data is decrypted in memory only; values are never printed, logged, or passed on command lines. See [`src/bay_cli/secrets_check.py`](../src/bay_cli/secrets_check.py).

```bash
bay secret missing production          # names only; exits 1 when any secret is missing
bay secret missing production --json   # {"env", "checked", "warning", "missing": [{"name", "used_by"}]}
```

When `.vault_pass` is absent, both commands emit `"cannot check: no vault password"` as a **warning** (exit `0`), not a failure.
