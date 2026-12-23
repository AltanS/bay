# Onboarding Guide

## Quick start

Your first project takes three steps.

```bash
# 1. Install Bay once on this machine
git clone https://github.com/AltanS/bay ~/.local/share/bay/framework
~/.local/share/bay/framework/bootstrap.sh

# 2. Make a fleet (it gets its first commit), then check bay.fleet.toml
bay fleet init prod

# 3. In your app repo, register the app (it drafts bay.toml if there is none)
cd my-app
bay init --fleet prod
```

Step 1 is covered in full in **[install.md](install.md)**. It also shows how to update Bay
and how Bay picks a fleet.

A *fleet* is the repo that holds your boxes, their config and their secrets. Bay keeps it
at `~/.config/bay/fleets/<name>`. To clone a fleet you already have, use
`bay fleet init prod --from <git url>`. To list the fleets on this machine, use
`bay fleet ls`.

## Your first project

Run `bay init` inside the app repo. It registers the app in the fleet. If the repo has no
`bay.toml`, it drafts one. By default it names the project after the repo directory. Use `--name`,
`--box` and `--domain` to set them. The file format is in **[bay-toml.md](bay-toml.md)**.

If you wrote `bay.toml` first, run the same command. Bay checks the file, registers
the project it names and leaves the file as it is. The name and the fleet come from the file, so
`--name`, `--box` and `--domain` do not apply. Commit and push `bay.toml`, then run `bay plan`.

Then:

```bash
bay plan      # compare WANTED (bay.toml), PINNED (the lock) and RUNNING (the box)
bay up        # pin this commit in the fleet and deploy it
```

`bay plan` prints the steps, the risk of each, and a verdict. A one-project `bay up` deploys only the boxes it needs (`bay up <env>` in the fleet deploys the whole box environment). It refuses a plan that
needs approval until you run `bay approve`. See **[plan.md](plan.md)**. For an app that builds from
source, the first `bay up` also builds the first image, before it creates the container (see
[plan.md](plan.md#the-first-image)). Then run `bay service add-webhook <project>` once, so that a
push builds: it creates the GitHub push hook (see
[build-pipeline.md](build-pipeline.md#the-push-hook)). It uses your `gh` login first,
so the GitHub token stays on your machine. A machine with no `gh` login uses `github_admin_token`
from the vault. Bay never stores the token.

If you already have a fleet in the older YAML layout, `bay import --fleet <path> --out
<new path>` writes the new files without changing the old ones. `bay compile` turns
`bay.fleet.toml` and every `bay.toml` into `services.yml`. Both commands list their flags
with `--help`.

Fleet config that Bay does not write for you (the boxes, domains, secrets and the access
gateway) lives in the fleet's `group_vars/` and `hosts/` files. The sections below cover
them.

## Pre-flight Doctor Check

Before your first deploy, run `bay doctor` to validate your environment (DNS, vault password, SSH connectivity, gateway config — `bay doctor --help` lists the checks). Then run `bay validate` to check your config files (YAML syntax, the services schema, inventory, vault keys) — this also runs automatically before every deploy, so running it here just lets you fix issues before the provision step. Fix any reported issues before running `bay provision` and `bay deploy`.

For the very first provision, the target server usually only has a `root`
account. `ansible_user` in `group_vars/all/main.yml` defaults to
`bay-admin`, an account provisioning itself creates. You do not need to
override the SSH user. `bay provision` first tests the connection as
`ansible_user`. When the host is unreachable as that user, the playbook
falls back to `root` for that run:

```bash
bay provision production
```

Later provisions and deploys use `bay-admin` as normal.

## Enable `bayd` (Bay v3, optional)

Bay v3 adds `bayd`, a daemon on each box that applies signed manifests. It is opt-in. Provision the box first, then enable `bayd` with `bay deploy --rig <env>` (the rig roles install it).

- Each operator workstation keeps its own Ed25519 signer key under `.bay-keys/` in the fleet. The folder is gitignored (`0700`). Never copy a private key between machines.
- Only public keys go into `bay.v3.keys.json`, which is committed. Add a key with `bay v3 keys add-signer <name> [--pub <b64> | --generate]`, and remove one with `bay v3 keys revoke-signer <name>`.
- `group_vars/<env>/bayd.yml` holds the optional declarative `bayd` config.

Then use `bay v3 plan` and `bay v3 up` for direct-to-box deploys. See [v3-migration.md](v3-migration.md).

## Gateway Paths

Configure `access_gateway` in `group_vars/all/access_gateway.yml` (full details: [networking.md](networking.md) and [access-gateways.md](access-gateways.md)):

- **`headscale` *(recommended)*:** Set `access_gateway: headscale` + `headscale_domain` (with public DNS A record), run `bay provision production && bay deploy production`, then enroll devices with `bay gateway enroll`.
- **`wireguard` *(default)*:** Manual peer IPs in `group_vars/all/vpn_access.yml` (`vpn_allowed_ips`).
- **`none`:** Public-only boxes (shortest path to a first deploy; `access: vpn` fails validation).

> [!IMPORTANT]
> **The default is `wireguard`, not `none`.** A fleet that omits `access_gateway` inherits `wireguard` from [`roles/access_gateway/defaults/main.yml`](../roles/access_gateway/defaults/main.yml). Set `access_gateway: none` explicitly if you have no VPN yet.

## Service Catalog

Run `bay service catalog` (and `bay service catalog <id> --toml`) to inspect the curated catalog of self-hosted services and accessories ([`catalog/`](../catalog/)). To run one, write a `bay.toml` for it (an app in the fleet lives in `projects/<name>/bay.toml`) or add a shared database in `bay.fleet.toml` as a resource; see **[bay-toml.md](bay-toml.md)**. Do not edit `group_vars/all/services.yml`: `bay compile` writes it and refuses hand-edited files. **[services.md](services.md)** describes the compiled form.

## Fleet Files

Run `bay fleet init <name> --scaffold --domain <domain> --email <email>` to bootstrap a complete fleet skeleton (`hosts/production`, `group_vars/all/{main,access_gateway,security,users}.yml`, `group_vars/production/{main,domains,secrets}.yml` encrypted in-place, and `0600` `.vault_pass`), or copy templates from [`example/`](../example/) (which includes `example/bay.fleet.toml`, `hosts/`, and `group_vars/`, but not Bay v3's `group_vars/production/bayd.yml` or `bay.v3.keys.json` — generate those via `bay v3 keys init` / `bay migrate prepare`). Do not copy `example/group_vars/all/services.yml` — `bay compile` generates it.

Key files to edit in a new fleet:

- `hosts/production` — real server IPs (use `[production:children]` for multi-region).
- `group_vars/all/main.yml` — `stack_name`, `admin_user`, `app_user` (required; no role sets a default), `docker_users`.
- `group_vars/all/users.yml` — SSH public keys (required by `roles/users`).
- `group_vars/all/access_gateway.yml` — `access_gateway: headscale | wireguard | none` (and `headscale_domain` for Headscale; keep in this file because `bay gateway`, `bay region`, and `bay doctor` read it by name).
- `group_vars/production/domains.yml` — `domain_base`, `letsencrypt_email`.
- `group_vars/production/secrets.yml` — generate values with `bay secret` and encrypt with `bay vault encrypt production`.
- Optional Bay v3: `group_vars/production/bayd.yml` + `bay.v3.keys.json` (see [v3-migration.md](v3-migration.md) and [security.md](security.md)).

See [layout-scenarios.md](layout-scenarios.md) for fleet/app repository layout conventions and [`src/bay_cli/schemas/bay_fleet.schema.json`](../src/bay_cli/schemas/bay_fleet.schema.json) for the full `bay.fleet.toml` schema.
