# Security Model & Host Hardening

Bay is designed around **fail-closed defaults**, **cryptographic separation between operator workstations and boxes**, and **defense-in-depth at the Linux host boundary**.

## Bay v3 Cryptographic Trust Model

```mermaid
flowchart TB
  subgraph Ops["Operator Workstations (Independent Keys)"]
    W1["Workstation A<br/>.bay-keys/signers/a.ed25519.key"]
    W2["Workstation B<br/>.bay-keys/signers/b.ed25519.key"]
  end

  subgraph Repo["Fleet Git Repo (Public Keys Only)"]
    KeysJSON["bay.v3.keys.json<br/>authorized_signers + box X25519 pubkeys"]
    Vault["Ansible Vault<br/>group_vars/&lt;env&gt;/secrets.yml"]
  end

  subgraph BoxA["Box EU"]
    BaydA["bayd (/etc/bay/bayd.toml 0600)<br/>Verifies Ed25519 pubkeys<br/>Unseals Box EU X25519 key"]
  end

  subgraph BoxB["Box NA"]
    BaydB["bayd (/etc/bay/bayd.toml 0600)<br/>Cannot decrypt Box EU envelopes<br/>(AAD bound to box_name)"]
  end

  W1 -- "Signs HostManifest<br/>Seals secrets for EU" --> BaydA
  W2 -- "Signs HostManifest<br/>Seals secrets for NA" --> BaydB
  KeysJSON -. "Deployed via Ansible" .-> BaydA
  KeysJSON -. "Deployed via Ansible" .-> BaydB
  Vault -. "Per-box token & X25519 privkey" .-> BaydA
  Vault -. "Per-box token & X25519 privkey" .-> BaydB
```

### 1. Multi-Signer Ed25519 Manifest Verification

- Every operator workstation generates its **own local Ed25519 private key** in `.bay-keys/signers/<name>.ed25519.key` (`0600`, inside a `0700` gitignored directory). Signing private keys never leave their originating machine.
- Public keys are registered in `bay.v3.keys.json` via `bay v3 keys add-signer <name> --generate` (or `--pub <b64>`). Note that `roles/bayd` does **not** read `bay.v3.keys.json` automatically: copy the `authorized_signers` map into `bayd_authorized_signers` in `group_vars/*/bayd.yml` and run `bay deploy --tags bayd <env>` to render `[auth.authorized_signers]` in `/etc/bay/bayd.toml` ([`roles/bayd/templates/bayd.toml.j2`](../roles/bayd/templates/bayd.toml.j2)).
- Set `bayd_require_signed_manifests: true` (defaults to `false` in [`roles/bayd/defaults/main.yml`](../roles/bayd/defaults/main.yml)) so `bay_spec.signing.verify_manifest_any` verifies canonical UTF-8 JSON bytes fail-closed — missing, malformed, or tampered signatures return HTTP `403`.
- Compromising or retiring one workstation requires `bay v3 keys revoke-signer <name>`, removing it from `bayd_authorized_signers`, and running `bay deploy --tags bayd <env>` — other workstations stay uninterrupted.
- Every `/v1/plan`, `/v1/apply`, and `/v1/adopt` result records `verified_signer` for audit attribution.

### 2. Per-Box Sealed Secrets (X25519 + HKDF-SHA256 + AES-256-GCM)

- Secrets sent to `bayd` are encrypted per target box ([`src/bay_spec/secrets.py`](../src/bay_spec/secrets.py)) using ephemeral-static **X25519**, **HKDF-SHA256** (`info = "bay-v3-box-secrets:<box_name>"`), and **AES-256-GCM** with `box_name` bound into AAD.
- **Blast-radius isolation:** An envelope sealed for `eu2` fails authentication if replayed onto `na` or `infra`.
- **Key & secret rotation:** `bay v3 keys rotate <box>` rotates a box's X25519 keypair (keeping `.previous.key`). With `--secret-name <NAME>`, it prints a freshly sealed envelope via `bay_spec.secrets.DualWindowRotation` (`current_value` is not yet wired as a CLI flag, so `<NAME>_PREVIOUS` is not populated automatically; `bayd` itself currently validates a single `bearer_token` and single webhook secret per repo — see [`src/bay_cli/commands/v3_cmd.py`](../src/bay_cli/commands/v3_cmd.py) and [`src/bayd/server.py`](../src/bayd/server.py)).

### 3. `bayd` Transport & Auth Guardrails

- **Bind address:** `bayd_bind_ip` defaults to `gateway_bind_ip` (the host's tailnet IP) when configured, falling back to `127.0.0.1` on `bayd_port: 9443` (never `0.0.0.0`).
- **Auth fail-closed:** Requests missing credentials, or with a non-`Bearer` `Authorization` scheme, return HTTP `401`; an invalid `Authorization: Bearer <token>` or unlisted `X-Tailnet-Device` returns HTTP `403`. Keep `allow_insecure_no_auth = false` in `/etc/bay/bayd.toml`.
- **Declarative persistence:** Declare `bayd_enabled: true`, `bayd_require_signed_manifests: true`, `bayd_authorized_signers`, `bayd_bearer_token`, and `bayd_box_private_key_b64` in `group_vars/*/bayd.yml` (referencing lowercase keys in `group_vars/<env>/secrets.yml`) so subsequent Ansible deploys never disable `bayd` or drift credentials.

## Host & Network Hardening

Provisioned by `bay provision` and `bay deploy --rig` (full defaults in [reference-roles.md](reference-roles.md)):

- **Firewall (`nftables`):** Default-drop `inet filter` input chain plus `inet bay_prerouting` (drops IPv4 TCP packets with IP options by default via `nftables_drop_ipv4_options: true`, plus opt-in `nftables_tailnet_ip_guard` so tailnet-addressed packets arriving on non-tailnet interfaces are dropped before conntrack/DNAT). `nft -c` checks the whole ruleset before it is written. It is applied atomically via `nft -f` without restarting Docker, and the fingerprint of the loaded ruleset goes to `/run/bay/nftables.loaded`, so a load that did not happen is repeated on the next run ([`roles/nftables/`](../roles/nftables/)).
- **Traefik with `network_mode: host`:** Preserves real client source IPs end-to-end (no Docker NAT masking), enabling accurate `IPAllowList` and CrowdSec enforcement.
- **SSH access (`sshd_hardening`):** sshd uses the first value it reads, so a cloud image's `50-cloud-init.conf` can turn password logins on again. Bay writes `PasswordAuthentication`, `KbdInteractiveAuthentication` and `PermitRootLogin` into `/etc/ssh/sshd_config.d/00-bay-hardening.conf` from the `security_ssh_*` variables, runs `sshd -t` before the restart, and fails the run when `sshd -T` shows another value.
- **Users and keys (`users`):** `keys: [...]` is the exact set of keys, `keys: []` removes every key, and an entry without `keys` is left alone. An account that leaves `users` stays on the box until you name it in `users_removed`. Groups are only added, never removed ([`roles/users/defaults/main.yml`](../roles/users/defaults/main.yml)).
- **SSH & user hardening:** Exclusive `authorized_keys` management, key-only auth, `users_lock_root_password: true` (locks console root password login — see [`roles/users/defaults/main.yml`](../roles/users/defaults/main.yml)), `MaxStartups 10:30:60`, `LoginGraceTime 30s` ([`roles/sshd_hardening/`](../roles/sshd_hardening/)).
- **Kernel & network mitigations:** Multipath TCP disabled (`common_mptcp_enabled: false`, mitigates CVE-2026-98432); kernel module blocklist (`/etc/modprobe.d/bay-blocklist.conf`, blocks `sctp` by default); configurable swap (default `2G`, swappiness `10`; disable on NFS/network-storage VMs via `swap_enabled: false`); container memory caps enforce `mem_limit == memswap_limit` (no container swap to disk).
- **Privilege separation:** App deploys run as unprivileged `app_user` (`bay`); only system-file tasks escalate. Sensitive host files (`restic.env`, `/etc/bay/bayd.toml`, `/etc/bay/alert.env`, `bayd`-rendered `/etc/bay/env/*.env`) are `0600` with `no_log: true`; v2 stack `.env` files are `0640` (`app_user`:`app_user`).

## CrowdSec IDS/IPS & Lockout Recovery

CrowdSec parses Traefik access logs and SSH auth logs and feeds ban decisions into `crowdsec-firewall-bouncer` (`nftables` chains at priority `-10`, **before** the base filter at priority `0`). A systemd drop-in automatically restarts the bouncer whenever the CrowdSec agent restarts so blocklist sets never stay empty after an OOM event.

- **Always set `crowdsec_trusted_ips`** (your admin/VPN exit CIDRs) before provisioning. The role syncs it into the CrowdSec allowlist `bay-trusted`, so neither a local scenario nor the community blocklist (CAPI) bans these addresses. Keep a second way in: see the limit in [crowdsec.md](crowdsec.md#trusted-admin-ips-crowdsec_trusted_ips).
- **VPN 403 whitelist parser:** `/etc/crowdsec/parsers/s02-enrich/bay-vpn-allowlist-refusals.yaml` drops middleware-only `403` responses from VPN routers before CrowdSec scenarios run, preventing self-bans when visiting a VPN route while disconnected.
- **Locked out?** Follow the authoritative recovery runbook in [crowdsec.md#recovery-from-lockout](crowdsec.md#recovery-from-lockout).
