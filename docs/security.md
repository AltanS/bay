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
- Public keys are registered in `bay.v3.keys.json` via `bay v3 keys add-signer <name> --generate` (or `--pub <b64>`) and deployed to each box's `[auth.authorized_signers]` in `/etc/bay/bayd.toml`.
- Set `bayd_require_signed_manifests: true` (defaults to `false` in `roles/bayd/defaults/main.yml`) so `bay_spec.signing.verify_manifest_any` verifies canonical UTF-8 JSON bytes fail-closed — missing, malformed, or tampered signatures return HTTP `403`.
- Compromising or retiring one workstation requires only `bay v3 keys revoke-signer <name>` followed by `bay deploy --tags bayd <env>` — other workstations stay uninterrupted.
- Every apply receipt records `verified_signer` for audit attribution.

### 2. Per-Box Sealed Secrets (X25519 + HKDF-SHA256 + AES-256-GCM)

- Secrets sent to `bayd` are encrypted per target box (`bay_spec.secrets`) using ephemeral-static **X25519**, **HKDF-SHA256** (`info = "bay-v3-box-secrets:<box_name>"`), and **AES-256-GCM** with `box_name` bound into AAD.
- **Blast-radius isolation:** An envelope sealed for `eu2` fails authentication if replayed onto `na` or `infra`.
- **Dual-window secret rotation (`DualWindowRotation`):** `bay v3 keys rotate <box> --secret-name <NAME>` uses `bay_spec.secrets.DualWindowRotation` to seal `<NAME>`, `<NAME>_PREVIOUS`, and `<NAME>_PREVIOUS_EXPIRES_AT` into a per-box X25519 envelope so services can accept both values in constant time (`hmac.compare_digest`) during zero-downtime secret rotation.

### 3. `bayd` Transport & Auth Guardrails

- **Bind address:** `bayd_bind_ip` defaults to `gateway_bind_ip` (the host's tailnet IP) when configured, falling back to `127.0.0.1` on `bayd_port: 9443` (never `0.0.0.0`).
- **Auth fail-closed:** Requests missing credentials return HTTP `401`; an invalid `Authorization: Bearer <token>` or unlisted `X-Tailnet-Device` returns HTTP `403`. Keep `allow_insecure_no_auth = false` in `/etc/bay/bayd.toml`.
- **Declarative persistence:** Declare `bayd_enabled: true`, `bayd_bearer_token`, and `bayd_box_private_key_b64` in `group_vars/*/bayd.yml` (referencing lowercase keys in `group_vars/<env>/secrets.yml`) so subsequent Ansible deploys never disable `bayd` or drift credentials.

## Host & Network Hardening

Provisioned by `bay provision` and `bay deploy --rig`:

- **Firewall (`nftables`):** Default-drop `inet filter` input chain plus `inet bay_prerouting` (drops IPv4 TCP packets with IP options by default via `nftables_drop_ipv4_options: true`, plus opt-in `nftables_tailnet_ip_guard` so tailnet-addressed packets arriving on non-tailnet interfaces are dropped before conntrack/DNAT). Applied atomically via `nft -f`.
- **Traefik with `network_mode: host`:** Preserves real client source IPs end-to-end (no Docker NAT masking), enabling accurate `IPAllowList` and CrowdSec enforcement.
- **SSH hardening:** Exclusive `authorized_keys` management, key-only auth, no root login after bootstrap, `MaxStartups 10:30:60`, `LoginGraceTime 30s`.
- **Kernel & network mitigations:** Multipath TCP disabled (`common_mptcp_enabled: false`, mitigates CVE-2026-98432); kernel module blocklist (`/etc/modprobe.d/bay-blocklist.conf`, blocks `sctp` by default); configurable swap (default `2G`, swappiness `10`); container memory caps enforce `mem_limit == memswap_limit` (no container swap to disk).
- **Privilege separation:** App deploys run as unprivileged `app_user` (`bay`); only system-file tasks escalate. Sensitive files (`restic.env`, `/etc/bay/bayd.toml`, `/etc/bay/alert.env`, `.env` files) are rendered `0600` with `no_log: true`.

## CrowdSec IDS/IPS & Lockout Recovery

CrowdSec parses Traefik access logs and SSH auth logs and feeds ban decisions into `crowdsec-firewall-bouncer` (`nftables` chains at priority `-10`, **before** the base filter at priority `0`). A systemd drop-in automatically restarts the bouncer whenever the CrowdSec agent restarts so blocklist sets never stay empty after an OOM event.

- **Always set `crowdsec_trusted_ips`** (your admin/VPN exit CIDRs) before provisioning — this writes `exclude_ips` on the bouncer so community blocklists (CAPI) never ban you.
- **VPN 403 whitelist parser:** `/etc/crowdsec/parsers/s02-enrich/bay-vpn-allowlist-refusals.yaml` drops middleware-only `403` responses from VPN routers before CrowdSec scenarios run, preventing self-bans when visiting a VPN route while disconnected.

### Recovering From a CrowdSec Lockout

If a host bans your IP before `crowdsec_trusted_ips` is set:

1. Reboot the host via your provider console and immediately SSH in.
2. Temporarily stop the bouncer:
   ```bash
   sudo systemctl stop crowdsec-firewall-bouncer && sudo systemctl disable crowdsec-firewall-bouncer
   ```
3. Add your IP to `crowdsec_trusted_ips` in `group_vars/all/security.yml` and re-provision:
   ```bash
   bay provision --tags nftables,crowdsec production
   ```
4. Re-enable the bouncer and verify:
   ```bash
   sudo systemctl enable --now crowdsec-firewall-bouncer
   sudo cscli decisions list
   sudo systemctl status crowdsec-firewall-bouncer
   ```
