"""Validate command — pre-deploy schema and connectivity checks."""

from __future__ import annotations

import functools
import json
import os
import re
import subprocess
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any

import typer

from bay_cli import ansible as _ansible
from bay_cli import console
from bay_cli.context import Context, cache_dir_for, context_from
from bay_cli.errors import BayError

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ruamel.yaml import YAML

# `requests` (~60 ms) and `ruamel.yaml` (~12 ms) are imported inside the call
# sites below, not at module scope: this module is on the `bay_cli.cli` import
# path, so a module-level import makes every `bay` invocation pay for them.
# See tests/test_cli_import_time.py.

# ── Stale config detection constants ──────────────────────────────────────
# sentinel file written by git_deploy/tasks/main.yml on the full deploy path
# (after both webhook.yml and systemd.yml complete). `--tags deploy_stack`
# does not write it.
_GIT_DEPLOY_SENTINEL = "state/git-deploy-config.timestamp"
# config files rendered by git_deploy that should be newer than the sentinel
_GIT_DEPLOY_CONFIG_FILES = [
    "bin/rebuild.sh",
    "webhook/config.json",
    "webhook/image-map.json",
]

# Jinja2 vault-ref pattern shared by _validate_build_tokens and _probe_token_scope
_TOKEN_RE = re.compile(r"\{\{\s*secrets\.(\w+)\s*\}\}")


# ── Stale config detection ────────────────────────────────────────────────

def _read_stack_name_local(root: Path) -> str | None:
    """Read stack_name from consumer group_vars/all/main.yml.

    Returns None when not found (validate may run without the framework
    fully installed). Uses ruamel.yaml (already a dependency).
    """
    main_yml = root / "group_vars" / "all" / "main.yml"
    if not main_yml.is_file():
        return None
    try:
        from ruamel.yaml import YAML

        _yaml = YAML()
        with main_yml.open() as fh:
            data = _yaml.load(fh)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    name = data.get("stack_name")
    return str(name) if name else None


def _check_config_age_remote(
    root: Path,
    env: str,
    bay_dir: Path,
    result: ValidationResult,
    *,
    limit: str | None = None,
) -> None:
    """SSH to the target host and compare git_deploy config file mtimes.

    Compares the mtime of each config file against the sentinel timestamp.
    Files older than the sentinel indicate a partial deploy left the webhook
    infrastructure stale. Since 2.2.0, `--tags deploy_stack` renders these
    three files itself. Only the sentinel, the backup scripts and the trigger
    watchdog still wait for the full deploy path (`bay deploy <env>` with no
    `--tags`).

    Reports a warning (not a hard failure) because:
    - The files might not exist yet (first deploy, or no build services).
    - Minor clock skew between renders is not actionable.
    """
    console.header("Config Freshness")

    stack_name = _read_stack_name_local(root)
    if stack_name is None:
        result.warn(
            "Config freshness   cannot read stack_name from "
            "group_vars/all/main.yml -- skipping config-age check"
        )
        return

    # shell snippet: emit one line per file: "<status>\t<filename>"
    # where status is:
    #   ok         — file is newer than sentinel (or sentinel missing → nothing to check)
    #   stale      — file is older than sentinel (drift!)
    #   missing    — config file doesn't exist (not deployed yet)
    #   no_sentinel — sentinel doesn't exist (git_deploy hasn't run yet)
    stack_dir = f"/opt/{stack_name}"
    sentinel = f"{stack_dir}/{_GIT_DEPLOY_SENTINEL}"
    files_expr = " ".join(
        f'"{stack_dir}/{f}"' for f in _GIT_DEPLOY_CONFIG_FILES
    )
    snippet = (
        f"SENTINEL={sentinel}; "
        f"if [ ! -f \"$SENTINEL\" ]; then "
        f"  echo 'no_sentinel\t(none)'; exit 0; "
        f"fi; "
        f"STIME=$(stat -c %Y \"$SENTINEL\"); "
        f"for F in {files_expr}; do "
        f"  NAME=$(basename \"$F\"); "
        f"  if [ ! -f \"$F\" ]; then "
        f"    echo \"missing\t${{NAME}}\"; "
        f"  elif [ $(stat -c %Y \"$F\") -ge $STIME ]; then "
        f"    echo \"ok\t${{NAME}}\"; "
        f"  else "
        f"    echo \"stale\t${{NAME}}\"; "
        f"  fi; "
        f"done"
    )

    try:
        from bay_cli import ansible

        uv_cmd = ansible._uv_run_cmd(bay_dir)
        full_cmd = [
            *uv_cmd,
            "ansible", env,
            "-m", "ansible.builtin.shell",
            "-a", snippet,
            "--become",
        ]
        if limit:
            full_cmd.extend(["--limit", limit])

        proc = subprocess.run(
            full_cmd,
            capture_output=True,
            text=True,
            timeout=30,
            env={**__import__("os").environ, **ansible._collections_env(bay_dir)},
        )
        output = proc.stdout or ""
    except subprocess.TimeoutExpired:
        result.warn(
            "Config freshness   timed out reaching host -- "
            "skipping config-age check"
        )
        return
    except FileNotFoundError:
        result.warn(
            "Config freshness   ansible not found -- "
            "skipping config-age check"
        )
        return

    # Parse ansible ad-hoc output — strip ANSI codes and header lines
    _ansi_re = re.compile(r"\x1b\[[0-9;]*m")
    lines = [_ansi_re.sub("", ln).strip() for ln in output.splitlines()]
    # Collect tab-separated status lines (filter out ansible header/footer)
    status_lines = [ln for ln in lines if "\t" in ln and not ln.startswith(">>")]

    if not status_lines:
        # Ansible may have returned a non-zero exit (host unreachable etc.)
        result.warn(
            "Config freshness   no output from host -- "
            "check ansible connectivity (ansible returned "
            f"rc={proc.returncode})"
        )
        return

    stale: list[str] = []
    missing: list[str] = []
    no_sentinel = False
    ok_count = 0

    for line in status_lines:
        parts = line.split("\t", 1)
        if len(parts) != 2:
            continue
        status, name = parts[0].strip(), parts[1].strip()
        if status == "no_sentinel":
            no_sentinel = True
            break
        elif status == "ok":
            ok_count += 1
        elif status == "stale":
            stale.append(name)
        elif status == "missing":
            missing.append(name)

    if no_sentinel:
        result.warn(
            "Config freshness   sentinel not found on host "
            f"({sentinel}) -- git_deploy hasn't run since sentinel "
            "support was added (deploy once with `bay deploy`)"
        )
        return

    if missing:
        result.warn(
            f"Config freshness   {len(missing)} config file(s) missing on host: "
            + ", ".join(missing)
            + " -- run `bay deploy` to create them"
        )

    if stale:
        result.warn(
            f"Config freshness   {len(stale)} config file(s) are older than "
            "the last git_deploy run: "
            + ", ".join(stale)
            + " -- these files may not reflect current services.yml. "
            "Re-run without --tags to refresh git_deploy configs."
        )
    elif not missing and not no_sentinel:
        result.ok(
            f"Config freshness   all {ok_count} config file(s) are current"
        )


# ── Result collector ─────────────────────────────────────────────────────

class ValidationResult:
    """Collect pass/fail/warn results across all checks."""

    def __init__(self) -> None:
        self.passed: list[str] = []
        self.failed: list[str] = []
        self.warnings: list[str] = []

    # A check that runs once per box group can say the same thing twice.
    def ok(self, msg: str) -> None:
        if msg not in self.passed:
            self.passed.append(msg)
            console.success(msg)

    def fail(self, msg: str) -> None:
        if msg not in self.failed:
            self.failed.append(msg)
            console.error(msg)

    def warn(self, msg: str) -> None:
        if msg not in self.warnings:
            self.warnings.append(msg)
            console.warning(msg)

    @property
    def total_issues(self) -> int:
        return len(self.failed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "failed": self.failed,
            "warnings": self.warnings,
            "total_passed": len(self.passed),
            "total_failed": len(self.failed),
            "total_warnings": len(self.warnings),
        }


# ── YAML parsing validation ─────────────────────────────────────────────

def _validate_yaml_files(root: Path, env: str, result: ValidationResult) -> dict[str, Any]:
    """Validate all group_vars YAML files parse correctly.

    Returns a dict of {relative_path: parsed_data} for files that parsed OK.
    """
    from ruamel.yaml import YAML
    from ruamel.yaml.error import YAMLError

    console.header("YAML Syntax")

    parsed: dict[str, Any] = {}
    yaml = YAML()
    yaml.preserve_quotes = True

    # Collect all YAML files in group_vars/
    group_vars = root / "group_vars"
    if not group_vars.is_dir():
        result.fail(f"group_vars directory not found at {group_vars}")
        return parsed

    yaml_files: list[Path] = []
    for subdir in sorted(group_vars.iterdir()):
        if subdir.is_dir():
            for f in sorted(subdir.iterdir()):
                if f.suffix in (".yml", ".yaml") and f.is_file():
                    yaml_files.append(f)

    if not yaml_files:
        result.warn("No YAML files found in group_vars/")
        return parsed

    for path in yaml_files:
        rel = path.relative_to(root)

        # Check if file is vault-encrypted
        try:
            first_line = path.read_text(errors="replace").split("\n", 1)[0]
        except OSError as e:
            result.fail(f"{rel}  read error: {e}")
            continue

        if first_line.strip().startswith("$ANSIBLE_VAULT"):
            # Attempt to decrypt and validate
            _validate_vault_file(root, path, rel, yaml, result, parsed)
            continue

        try:
            with path.open() as f:
                data = yaml.load(f)
            parsed[str(rel)] = data
            result.ok(f"{rel}")
        except YAMLError as e:
            # Extract the most useful line from the error
            err_msg = str(e).split("\n")[0] if str(e) else "parse error"
            result.fail(f"{rel}  {err_msg}")

    return parsed


def _validate_vault_file(
    root: Path,
    path: Path,
    rel: Path,
    yaml: YAML,
    result: ValidationResult,
    parsed: dict[str, Any],
) -> None:
    """Try to decrypt and validate a vault-encrypted file."""
    from ruamel.yaml.error import YAMLError

    vault_pass = root / ".vault_pass"
    if not vault_pass.exists():
        result.warn(f"{rel}  vault-encrypted, skipped (no .vault_pass)")
        return

    try:
        proc = subprocess.run(
            [
                _ansible.tool("ansible-vault"), "decrypt",
                "--vault-password-file", str(vault_pass),
                "--output=-",
                str(path),
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc.returncode != 0:
            stderr = proc.stderr.strip().split("\n")[0] if proc.stderr else "decrypt failed"
            result.warn(f"{rel}  vault decrypt failed: {stderr}")
            return

        from io import StringIO
        data = yaml.load(StringIO(proc.stdout))
        parsed[str(rel)] = data
        result.ok(f"{rel}  (vault-encrypted)")
    except subprocess.TimeoutExpired:
        result.warn(f"{rel}  vault decrypt timed out")
    except YAMLError as e:
        err_msg = str(e).split("\n")[0] if str(e) else "parse error"
        result.fail(f"{rel}  vault decrypted but invalid YAML: {err_msg}")
    except FileNotFoundError:
        result.warn(f"{rel}  ansible-vault not found, skipping")


# ── The vars of the validated env ───────────────────────────────────────


def _ordered_files(
    parsed_files: dict[str, Any], chain: Sequence[str] | None
) -> list[tuple[str, Any]]:
    """The parsed files that Ansible reads for ``chain``, weakest first.

    ``chain`` is a list of ``group_vars`` folder names (secrets_check.env_chains).
    None takes every file, ``group_vars/all/`` first.
    """
    files = sorted(parsed_files.items())
    if chain is None:
        return sorted(files, key=lambda item: not item[0].startswith("group_vars/all/"))
    return [
        item for group in chain for item in files if item[0].startswith(f"group_vars/{group}/")
    ]


def _effective_vars(
    parsed_files: dict[str, Any], chain: Sequence[str] | None
) -> tuple[dict[str, Any], dict[str, str]]:
    """``(vars, {var: file it came from})``. A dict is replaced, not merged, as in Ansible."""
    values: dict[str, Any] = {}
    origin: dict[str, str] = {}
    for rel, data in _ordered_files(parsed_files, chain):
        if isinstance(data, dict):
            for key, value in data.items():
                values[key] = value
                origin[key] = rel
    return values, origin


def _effective_vault(
    parsed_files: dict[str, Any], chain: Sequence[str] | None
) -> tuple[dict[str, Any] | None, str]:
    """``(secrets, file)``: the ``secrets`` mapping in effect, or a flat vault file."""
    values, origin = _effective_vars(parsed_files, chain)
    if isinstance(values.get("secrets"), dict):
        return values["secrets"], origin["secrets"]
    for rel, data in reversed(_ordered_files(parsed_files, chain)):
        if rel.endswith("secrets.yml") and isinstance(data, dict):
            return data, rel
    return None, ""


#: One set of vars to check: the group_vars chain, and the groups that select the entries.
EnvView = tuple[list[str], "set[str] | None"]


def _env_views(root: Path, env: str, parsed_files: dict[str, Any]) -> list[EnvView]:
    """One view per box group of ``env``. Groups that read the same files share one."""
    from bay_cli import secrets_check

    chains = secrets_check.env_chains(root, env)
    groups = secrets_check.env_groups(root, env)
    leaves = {chain[-1] for chain in chains}
    views: dict[tuple[str, ...], EnvView] = {}
    for chain in chains:
        mine = None if groups is None else (groups - leaves) | (set(chain) - {"all"})
        key = tuple(rel for rel, _ in _ordered_files(parsed_files, chain))
        if key not in views:
            views[key] = (chain, mine)
        elif mine is not None:
            views[key][1].update(mine)  # type: ignore[union-attr]
    return list(views.values())


def _entries_of(services_data: dict[str, Any], groups: set[str] | None) -> dict[str, Any]:
    """``services_data`` with only the services and accessories of ``groups``."""
    from bay_cli.secrets_check import entries_for_groups

    return {
        **services_data,
        "services": entries_for_groups(services_data.get("services"), groups),
        "accessories": entries_for_groups(services_data.get("accessories"), groups),
    }


# ── Inventory validation ─────────────────────────────────────────────────

def _resolve_inventory(root: Path, env: str) -> Path | None:
    """Find the inventory file for the given env.

    Checks hosts/<env> first, then falls back to hosts/production
    if <env> is a region group within it.
    """
    direct = root / "hosts" / env
    if direct.is_file():
        return direct
    # Multi-region fallback: env may be a group inside hosts/production
    production = root / "hosts" / "production"
    if production.is_file():
        content = production.read_text()
        if f"[{env}]" in content:
            return production
    return None


_DOCUMENTATION_NETS = ("192.0.2.", "198.51.100.", "203.0.113.")


def _is_documentation_ip(host: str) -> bool:
    """True for RFC 5737 documentation addresses (never routable)."""
    return host.startswith(_DOCUMENTATION_NETS)


def _validate_inventory(root: Path, env: str, result: ValidationResult) -> None:
    """Validate the hosts inventory file."""
    console.header("Inventory")

    inv_path = _resolve_inventory(root, env)
    if inv_path is None:
        result.fail(f"hosts/{env}  inventory file not found")
        return

    inv_label = inv_path.relative_to(root)
    if inv_path.name != env:
        inv_label = f"{inv_label} (group '{env}')"

    text = inv_path.read_text()
    lines = text.splitlines()

    # Check for basic structure: at least one group header or host line
    has_group = False
    has_host = False
    errors: list[str] = []

    for i, line in enumerate(lines, 1):
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith(";"):
            continue

        if stripped.startswith("["):
            if not stripped.endswith("]"):
                errors.append(f"line {i}: unclosed group header: {stripped}")
            else:
                has_group = True
            continue

        # Should be a host line: first token is hostname/IP
        has_host = True

    if errors:
        for err in errors:
            result.fail(f"{inv_label}  {err}")
    elif not has_group:
        result.fail(f"{inv_label}  no group headers found")
    elif not has_host:
        result.fail(f"{inv_label}  no host entries found")
    else:
        # Count hosts and groups
        from bay_cli.inventory import InventoryConfig
        inv = InventoryConfig()
        inv.load(inv_path)
        hosts = inv.list_hosts()
        groups = inv.get_groups()
        result.ok(
            f"{inv_label}  {len(hosts)} host{'s' if len(hosts) != 1 else ''} "
            f"in {len(groups)} group{'s' if len(groups) != 1 else ''}"
        )
        # The scaffolded inventory ships an RFC 5737 documentation address
        # so the file is structurally valid on day one. Deploying to it
        # goes nowhere, so say so every run until it is replaced.
        placeholders = sorted(
            {
                str(h.get("ip") or h.get("name") or "")
                for h in hosts
                if _is_documentation_ip(str(h.get("ip") or h.get("name") or ""))
            }
        )
        if placeholders:
            result.warn(
                f"{inv_label}  still points at the example address "
                f"{', '.join(placeholders)} -- replace it with your server"
            )


# ── Schema validation ───────────────────────────────────────────────────

@functools.lru_cache(maxsize=1)
def _load_schema() -> dict[str, Any]:
    """Load the services.yml JSON schema from package data."""
    schema_path = Path(__file__).parent.parent / "schemas" / "services.schema.json"
    if not schema_path.is_file():
        raise BayError(f"Schema file not found: {schema_path}")
    return json.loads(schema_path.read_text())


@functools.lru_cache(maxsize=1)
def _services_validator() -> Any:
    from jsonschema import Draft202012Validator

    return Draft202012Validator(_load_schema())


def _validate_services_schema(
    root: Path,
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> dict[str, Any] | None:
    """Validate services.yml against the JSON schema.

    Returns the plain-dict version of services data for use by later checks,
    or None if services.yml was not found / not parsed.
    """
    console.header("Service Schema")

    # Find services.yml in parsed files
    services_data = None
    services_rel = None
    for rel_path, data in parsed_files.items():
        if rel_path.endswith("services.yml") and "services" in (data or {}):
            services_data = data
            services_rel = rel_path
            break

    if services_data is None:
        result.warn("services.yml  not found or not parsed, skipping schema validation")
        return None

    # Convert ruamel CommentedMap to plain dict for jsonschema
    plain_data = _to_plain(services_data)

    validator = _services_validator()
    errors = sorted(validator.iter_errors(plain_data), key=lambda e: list(e.path))

    if not errors:
        svc_count = len(plain_data.get("services", {}))
        acc_count = len(plain_data.get("accessories", {}))
        result.ok(
            f"{services_rel}  schema valid "
            f"({svc_count} service{'s' if svc_count != 1 else ''}, "
            f"{acc_count} accessor{'ies' if acc_count != 1 else 'y'})"
        )
    else:
        for error in errors:
            path = ".".join(str(p) for p in error.absolute_path) if error.absolute_path else "(root)"
            # Simplify common error messages
            msg = _format_schema_error(error, path)
            result.fail(f"{services_rel}  {msg}")

    # Additional cross-field validations that JSON schema can't express
    _validate_cross_references(plain_data, services_rel or "", result)
    _validate_service_links(plain_data, services_rel or "", result)
    _validate_accessory_bindings(plain_data, services_rel or "", result)
    _validate_link_target_exposure(plain_data, services_rel or "", result)
    _validate_expose_host_ack(plain_data, services_rel or "", result)

    return plain_data


def _validate_accessory_bindings(
    data: dict[str, Any],
    rel_path: str,
    result: ValidationResult,
) -> None:
    """Pre-deploy binding-IP validator.

    Asserts that each accessory's `port:` string is consistent with its
    declared (or defaulted) `expose:` mode. Catches:
      - expose: loopback but port has a non-loopback IP
      - expose: host but port has a non-0.0.0.0 IP
      - expose: tailnet with a hardcoded IP (the tailnet IP is
        injected at render time, so the operator shouldn't prefix)
      - no expose: set + explicit 0.0.0.0 IP prefix (suspicious —
        operator probably meant expose: host)
      - any unexpected IP prefix that isn't one of the three sanctioned
        forms

    The goal is to catch the *next* variant of the 2026-04-22 incident
    shape before any role, macro, or template accidentally ships a
    port binding outside the three sanctioned patterns.
    """
    import re

    accessories = data.get("accessories") or {}
    if not isinstance(accessories, dict):
        return

    _ip_prefix_re = re.compile(r"^(\d{1,3}(?:\.\d{1,3}){3}):")

    for name, acc in accessories.items():
        if not isinstance(acc, dict):
            continue
        port = acc.get("port")
        if not port:
            continue
        expose = acc.get("expose")

        port_str = str(port)
        m = _ip_prefix_re.match(port_str)
        ip = m.group(1) if m else None

        if expose == "loopback":
            if ip and ip != "127.0.0.1":
                result.fail(
                    f"{rel_path}  accessory '{name}' has port binding "
                    f"'{port_str}' which does not match expose: loopback "
                    f"(expected '127.0.0.1:<port>' or no IP prefix). "
                    f"Remove the IP prefix, or change expose: to 'host' "
                    f"or 'tailnet' if the non-loopback bind is intentional."
                )
        elif expose == "host":
            if ip and ip != "0.0.0.0":
                result.fail(
                    f"{rel_path}  accessory '{name}' has port binding "
                    f"'{port_str}' which does not match expose: host "
                    f"(expected '0.0.0.0:<port>' or no IP prefix)."
                )
        elif expose == "tailnet":
            if ip is not None:
                result.fail(
                    f"{rel_path}  accessory '{name}' has port binding "
                    f"'{port_str}' but expose: tailnet renders the "
                    f"tailnet IP at deploy time. Remove the '{ip}:' "
                    f"prefix — use port: '<host_port>:<container_port>'."
                )
        elif expose is None:
            # expose: not declared. Unprefixed (loopback default via
            # shim/S7-removal path) is fine; explicit 0.0.0.0 is
            # suspicious because it bypasses the declared-exposure
            # contract established by S2.
            if ip == "0.0.0.0":
                result.fail(
                    f"{rel_path}  accessory '{name}' has port binding "
                    f"'{port_str}' with an explicit 0.0.0.0 prefix but "
                    f"no expose: field. Add expose: host to make the "
                    f"public bind explicit and auditable."
                )
            elif ip and ip not in ("127.0.0.1", "0.0.0.0"):
                # Hardcoded non-sanctioned IP (e.g., the operator typed
                # the tailnet IP literally). Not a security issue today
                # but breaks the S10 drift-check invariant.
                result.fail(
                    f"{rel_path}  accessory '{name}' has port binding "
                    f"'{port_str}' with a hardcoded IP prefix. Use "
                    f"expose: tailnet / loopback / host instead so the "
                    f"bind IP is resolved per host."
                )


def _validate_expose_host_ack(
    data: dict[str, Any],
    rel_path: str,
    result: ValidationResult,
) -> None:
    """`expose: host` must carry an explicit `expose_host_ack: true`.

    A host-published port (``0.0.0.0:<port>``) is DNAT'd by Docker in
    PREROUTING and never reaches the nftables ``input`` chain — which is
    where the CrowdSec bouncer set lives.  Bay deliberately does not
    manage a DOCKER-USER chain, so such a port has no firewall in front
    of it at all.  That is a legitimate choice for some workloads, but it
    must be a deliberate, recorded one rather than a one-word default, so
    the sibling boolean ``expose_host_ack`` is required alongside it.

    Applies to both shapes: an accessory's top-level ``expose:`` and a
    service's ``ports.expose:``.  Every other expose mode (loopback,
    gateway, tailnet) needs no acknowledgement.
    """
    _why = (
        "A host-published port is DNAT'd in PREROUTING and never reaches the "
        "nftables input chain, so it is never seen by the CrowdSec bouncer and "
        "no firewall rule applies to it (Bay deliberately manages no "
        "DOCKER-USER chain). "
    )

    accessories = data.get("accessories") or {}
    if isinstance(accessories, dict):
        for name, acc in accessories.items():
            if not isinstance(acc, dict):
                continue
            if acc.get("expose") != "host":
                continue
            if acc.get("expose_host_ack") is True:
                continue
            result.fail(
                f"{rel_path}  accessory '{name}' sets expose: host without "
                "expose_host_ack: true. " + _why + "Add "
                "'expose_host_ack: true' next to 'expose: host' to record "
                "that you accept the bypass, or use expose: loopback / "
                "gateway instead."
            )

    services = data.get("services") or {}
    if isinstance(services, dict):
        for name, svc in services.items():
            if not isinstance(svc, dict):
                continue
            ports = svc.get("ports")
            if not isinstance(ports, dict):
                continue
            if ports.get("expose") != "host":
                continue
            if ports.get("expose_host_ack") is True:
                continue
            result.fail(
                f"{rel_path}  service '{name}' sets ports.expose: host "
                "without ports.expose_host_ack: true. " + _why + "Add "
                "'expose_host_ack: true' under 'ports:' to record that you "
                "accept the bypass, or drop the host binding and let Traefik "
                "front the service."
            )


def _validate_link_target_exposure(
    data: dict[str, Any],
    rel_path: str,
    result: ValidationResult,
) -> None:
    """Cross-region link target must declare host exposure.

    A service in region X that declares ``links: { foo: { region: Y } }``
    needs ``foo`` to be reachable on host Y's tailnet interface — otherwise
    the consumer container resolves ``LINKS_FOO_HOST/PORT`` correctly but no
    daemon is listening (the user's bug from issue #7).

    For services, the declaration is ``ports.expose: tailnet`` (or ``host``).
    For accessory link targets, ``expose: tailnet`` (top-level shape).
    Same-region links are unaffected — containers reach each other inside
    the docker network by container name.
    """
    services = data.get("services") or {}
    accessories = data.get("accessories") or {}
    if not isinstance(services, dict):
        return

    for src_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        links = svc.get("links")
        if not isinstance(links, dict):
            continue
        src_regions = svc.get("regions") or []

        for tgt_name, link_cfg in links.items():
            if not isinstance(link_cfg, dict):
                continue
            tgt_region = link_cfg.get("region")
            if not tgt_region:
                continue

            # Same-region link → no host binding needed
            if src_regions and tgt_region in src_regions and len(src_regions) == 1:
                continue

            target = services.get(tgt_name) or accessories.get(tgt_name)
            if not isinstance(target, dict):
                # Missing target is reported separately by _validate_service_links
                continue

            # Determine declared exposure
            if tgt_name in services:
                ports = target.get("ports") or {}
                expose = ports.get("expose") if isinstance(ports, dict) else None
                expose_path = "ports.expose"
            else:
                expose = target.get("expose")
                expose_path = "expose"

            if expose not in ("tailnet", "host"):
                result.fail(
                    f"{rel_path}  service '{src_name}' has cross-region link to "
                    f"'{tgt_name}' (region: {tgt_region}) but '{tgt_name}' does "
                    f"not declare {expose_path}: tailnet (or host). Without it, "
                    f"the link target has no host-port binding on region "
                    f"'{tgt_region}' and the consumer will resolve "
                    f"LINKS_{tgt_name.upper().replace('-', '_')}_HOST/PORT but "
                    f"connect to nothing. Add {expose_path}: tailnet to "
                    f"'{tgt_name}'."
                )


def _validate_service_links(
    data: dict[str, Any],
    rel_path: str,
    result: ValidationResult,
) -> None:
    """Run the Python link validator against services/accessories.

    Catches the same-stack link trap that lets a stray `links:`
    entry silently expose an accessory via the deploy_stack port
    rewrite. Running here blocks `bay deploy` at its pre-deploy
    validation step.
    """
    from bay_cli.links import validate_links

    services = data.get("services") or {}
    accessories = data.get("accessories") or {}
    if not isinstance(services, dict) or not isinstance(accessories, dict):
        return

    errors = validate_links(services, accessories)
    for err in errors:
        result.fail(f"{rel_path}  {err}")


# A backup S3 value may come from the shared secret of the same meaning.
_BACKUP_S3_SHARED = {
    "backup_s3_endpoint": "S3_ENDPOINT",
    "backup_s3_bucket": "S3_BUCKET",
    "backup_s3_access_key_id": "S3_ACCESS_KEY_ID",
    "backup_s3_secret_access_key": "S3_SECRET_ACCESS_KEY",
}


def _validate_backup_config(
    services_data: dict[str, Any],
    parsed_files: dict[str, Any],
    result: ValidationResult,
    chain: Sequence[str] | None = None,
) -> None:
    """Check backup configuration consistency.

    Warns when accessories define ``backup:`` blocks but
    ``backup_enabled`` is not set (defaults to false), and checks for
    required S3/restic credentials when backups are enabled.
    """
    console.header("Backup Configuration")

    accessories = services_data.get("accessories", {}) or {}

    # Find accessories with backup: blocks
    backup_accessories: list[str] = []
    for acc_name, acc in accessories.items():
        if not isinstance(acc, dict):
            continue
        if acc.get("backup"):
            backup_accessories.append(acc_name)

    if not backup_accessories:
        result.ok("Backup config      no accessories have backup configured")
        return

    values, _origin = _effective_vars(parsed_files, chain)
    backup_enabled: bool | None = None
    if "backup_enabled" in values:
        backup_enabled = bool(values["backup_enabled"])

    acc_list = ", ".join(sorted(backup_accessories))
    count = len(backup_accessories)
    acc_noun = "accessories" if count != 1 else "accessory"

    pitr_accessories = sorted(
        name for name, acc in accessories.items()
        if isinstance(acc, dict) and isinstance(acc.get("backup"), dict)
        and "pitr" in acc["backup"]
    )
    if pitr_accessories and not backup_enabled:
        # pitr archives every WAL file into a spool that only the backup role
        # empties: without it the spool fills the disk. The plan blocks and the
        # deploy refuses the same case.
        result.fail(
            f"Backup config      {', '.join(pitr_accessories)} set pitr, but backup_enabled "
            f"is {'not set (defaults to false)' if backup_enabled is None else 'false'} "
            f"-- nothing would ship the WAL and the spool would fill the disk. Set "
            f"backup_enabled: true (with the S3 settings) or remove pitr"
        )
    if not backup_enabled:
        reason = (
            "not set (defaults to false)" if backup_enabled is None else "false"
        )
        result.warn(
            f"Backup config      {count} {acc_noun} ({acc_list}) "
            f"define backup: blocks, but backup_enabled is {reason} "
            f"-- backups will not run. Set backup_enabled: true in "
            f"group_vars/all/main.yml and add S3 credentials to vault"
        )
        return

    # backup_enabled is true — check for required credentials in vault
    _backup_required_keys = [
        "backup_s3_endpoint",
        "backup_s3_bucket",
        "backup_s3_access_key_id",
        "backup_s3_secret_access_key",
        "backup_restic_password",
    ]

    vault_data, vault_rel = _effective_vault(parsed_files, chain)

    if vault_data is None:
        result.ok(
            f"Backup config      {count} {acc_noun} ({acc_list}) "
            f"with backup_enabled=true"
        )
        result.warn(
            "Backup config      vault not decryptable -- "
            "cannot verify S3/restic credentials"
        )
        return

    # The role reads each S3 value from secrets.backup_s3_*, then from a
    # top-level S3_* var, then from the shared secrets.S3_* (roles/backup/defaults).
    def _present(key: str) -> bool:
        shared = _BACKUP_S3_SHARED.get(key)
        return bool(
            vault_data.get(key)
            or (shared and (vault_data.get(shared) or values.get(shared)))
        )

    missing = [k for k in _backup_required_keys if not _present(k)]
    if missing:
        result.ok(
            f"Backup config      {count} {acc_noun} ({acc_list}) "
            f"with backup_enabled=true"
        )
        for key in missing:
            shared = _BACKUP_S3_SHARED.get(key)
            either = f" (or the shared '{shared}')" if shared else ""
            result.fail(
                f"Backup config      missing secret: '{key}'{either} "
                f"-- not in {vault_rel}, add it via 'bay vault edit <env>'"
            )
    else:
        result.ok(
            f"Backup config      {count} {acc_noun} ({acc_list}) "
            f"with backup_enabled=true, S3 credentials present"
        )


_ALERT_LEVELS = ("debug", "info", "warn", "critical")
_ALERT_ADAPTERS = ("telegram", "webhook")
# Reserved for a later phase. Validated-but-rejected so that turning
# them on is purely additive and nobody ships config that silently does nothing.
_ALERT_RESERVED_KEYS = ("include", "exclude")


def _validate_alert_recipients(
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Check the alert recipient list, and the two migration traps.

    Trap 1 - duplicate delivery. Legacy `alert_webhook_url` /
    `docker_monitor_telegram_*` desugar into implicit recipients that still
    fire. The first thing an operator does when trying the new syntax is add an
    explicit recipient pointing at the same chat, and then every alert arrives
    twice.

    Trap 2 - group_vars precedence. Both real consumers set
    `alert_webhook_url` in `group_vars/<env>/main.yml` (env level) while the
    CLI writes `group_vars/all/alerts.yml`. Ansible precedence puts env above
    all, so legacy config silently wins over the new list.
    """
    console.header("Alert Recipients")

    merged: dict[str, Any] = {}
    origin: dict[str, str] = {}
    for rel, data in (parsed_files or {}).items():
        if not isinstance(data, dict):
            continue
        for key, value in data.items():
            merged[key] = value
            origin[key] = rel

    recipients = merged.get("alert_recipients")
    legacy_url = merged.get("alert_webhook_url") or ""
    legacy_token = merged.get("docker_monitor_telegram_bot_token") or ""

    if not recipients and not legacy_url and not legacy_token:
        console.info("No alert recipients configured")
        return

    if recipients is not None and not isinstance(recipients, list):
        result.fail("alert_recipients must be a list")
        return

    seen_names: set[str] = set()
    targets: dict[str, str] = {}

    for index, recipient in enumerate(recipients or []):
        label = f"alert_recipients[{index}]"
        if not isinstance(recipient, dict):
            result.fail(f"{label} must be a mapping")
            continue

        name = recipient.get("name")
        if not name:
            result.fail(f"{label} has no name")
            name = label
        elif name in seen_names:
            result.fail(f"Duplicate recipient name: {name}")
        seen_names.add(name)

        adapter = recipient.get("adapter", "webhook")
        if adapter not in _ALERT_ADAPTERS:
            result.fail(
                f"{name}: unknown adapter {adapter!r} "
                f"(expected one of {', '.join(_ALERT_ADAPTERS)})"
            )

        min_level = recipient.get("min_level", "info")
        if min_level not in _ALERT_LEVELS:
            result.fail(
                f"{name}: unknown min_level {min_level!r} "
                f"(expected one of {', '.join(_ALERT_LEVELS)})"
            )

        for reserved in _ALERT_RESERVED_KEYS:
            if reserved in recipient:
                result.fail(
                    f"{name}: per-recipient {reserved!r} is reserved and not yet "
                    f"implemented. Use min_level, or alerts_disabled for a "
                    f"global mute — a reserved key here would silently do nothing."
                )

        config = recipient.get("config") or {}
        if not isinstance(config, dict):
            result.fail(f"{name}: config must be a mapping")
            continue

        if adapter == "telegram":
            if not (config.get("bot_token") or config.get("token_env")):
                result.fail(f"{name}: telegram recipient needs bot_token or token_env")
            if not (config.get("chat_id") or config.get("chat_id_env")):
                result.fail(f"{name}: telegram recipient needs chat_id or chat_id_env")
            target = "telegram:" + str(config.get("chat_id", ""))
        else:
            if not (config.get("url") or config.get("url_env")):
                result.fail(f"{name}: webhook recipient needs url or url_env")
            target = "webhook:" + str(config.get("url", ""))

        if target not in ("telegram:", "webhook:"):
            if target in targets:
                result.fail(
                    f"{name} and {targets[target]} both deliver to the same "
                    f"target - every alert would arrive twice"
                )
            else:
                targets[target] = name

    # Trap 1: an explicit recipient pointing where the legacy vars already point.
    if legacy_url and ("webhook:" + str(legacy_url)) in targets:
        result.fail(
            f"{targets['webhook:' + str(legacy_url)]} points at the same URL as "
            f"the legacy alert_webhook_url, so every alert is delivered twice. "
            f"Remove alert_webhook_url, or point the recipient elsewhere."
        )

    # Trap 2: legacy config at env level outranks the new list at all level.
    if recipients and legacy_url:
        legacy_origin = origin.get("alert_webhook_url", "")
        list_origin = origin.get("alert_recipients", "")
        if "/all/" in list_origin and "/all/" not in legacy_origin:
            result.warn(
                f"alert_webhook_url is set in {legacy_origin} (env level) while "
                f"alert_recipients is in {list_origin} (all level). Ansible "
                f"precedence puts env above all, so the legacy sink keeps firing "
                f"alongside the new list."
            )

    count = len(recipients or [])
    legacy_count = (1 if legacy_url else 0) + (1 if legacy_token else 0)
    result.ok(f"{count} explicit recipient(s), {legacy_count} legacy sink(s)")


def _validate_cross_references(
    data: dict[str, Any],
    rel_path: str,
    result: ValidationResult,
) -> None:
    """Validate cross-references: database.accessory must exist, etc."""
    accessories = data.get("accessories", {}) or {}
    services = data.get("services", {}) or {}

    for svc_name, svc in (services or {}).items():
        if not isinstance(svc, dict):
            continue

        # Database binding must reference an existing accessory
        db = svc.get("database")
        if isinstance(db, dict):
            acc_name = db.get("accessory", "")
            if acc_name and acc_name not in accessories:
                result.fail(
                    f"{rel_path}  services.{svc_name}.database.accessory "
                    f"references '{acc_name}' which is not defined in accessories"
                )

        # Build strategy validation
        build = svc.get("build")
        if isinstance(build, dict):
            strategy = build.get("strategy", "")
            if strategy == "registry" and not svc.get("image"):
                result.fail(
                    f"{rel_path}  services.{svc_name}.build.strategy is 'registry' "
                    f"but no image: field is defined -- registry strategy requires "
                    f"an image to pull"
                )
            if strategy in ("remote", "push") and not svc.get("image"):
                result.fail(
                    f"{rel_path}  services.{svc_name}.build.strategy is '{strategy}' "
                    f"but no image: field -- remote strategy requires an image "
                    f"reference (e.g., registry.example.com/stack/service:latest)"
                )

        # Build paths validation
        if isinstance(build, dict):
            build_paths = build.get("paths")
            if isinstance(build_paths, dict):
                for key in ("include", "exclude"):
                    val = build_paths.get(key)
                    if val is not None and not isinstance(val, list):
                        result.fail(
                            f"{rel_path}  services.{svc_name}.build.paths.{key} "
                            f"must be a list of glob patterns"
                        )
                    elif isinstance(val, list):
                        for i, pattern in enumerate(val):
                            if not isinstance(pattern, str) or not pattern.strip():
                                result.fail(
                                    f"{rel_path}  services.{svc_name}.build.paths.{key}[{i}] "
                                    f"must be a non-empty string"
                                )
                if not build_paths.get("include") and not build_paths.get("exclude"):
                    result.warn(
                        f"{rel_path}  services.{svc_name}.build.paths is defined "
                        f"but has neither 'include' nor 'exclude'"
                    )

        # image + build without strategy:registry or strategy:remote/push is an error
        if svc.get("image") and isinstance(svc.get("build"), dict):
            build_strategy = svc["build"].get("strategy", "")
            if build_strategy not in ("registry", "remote", "push"):
                result.fail(
                    f"{rel_path}  services.{svc_name} has both 'image' and 'build' "
                    f"-- set build.strategy: registry (or remote) or remove one"
                )

    # ── Webhook + strategy drift detection ──
    webhook_cfg = data.get("webhook")
    if webhook_cfg:
        build_services = {
            name: svc
            for name, svc in services.items()
            if isinstance(svc, dict) and isinstance(svc.get("build"), dict)
        }
        local_build_services = [
            name
            for name, svc in build_services.items()
            if svc["build"].get("strategy", "") in ("", "local")
        ]

        # Per-service warning: registry + webhook won't auto-build
        # (remote/push strategies now support auto-builds via build server webhook)
        registry_build_services = [
            name
            for name, svc in build_services.items()
            if svc["build"].get("strategy", "") == "registry"
        ]
        for svc_name in registry_build_services:
            result.warn(
                f"{rel_path}  services.{svc_name} uses strategy 'registry' "
                f"with webhook configured -- webhook pushes will notify but "
                f"not auto-build. Use external CI or 'bay deploy'."
            )

        # Global warning: all build services use registry strategy
        if build_services and not local_build_services and registry_build_services and len(registry_build_services) == len(build_services):
            result.warn(
                f"{rel_path}  all build services use registry strategy "
                f"({', '.join(registry_build_services)}) but webhook is "
                f"configured -- the webhook receiver will be deployed but "
                f"no auto-builds will trigger"
            )


def _format_schema_error(error: Any, path: str) -> str:
    """Format a jsonschema ValidationError into a readable message."""
    if error.validator == "required":
        missing = error.message.split("'")[1] if "'" in error.message else error.message
        return f"{path}: missing required field '{missing}'"

    if error.validator == "enum":
        return f"{path}: {error.message}"

    if error.validator == "type":
        expected = error.validator_value
        return f"{path}: expected {expected}, got {type(error.instance).__name__}"

    if error.validator == "minLength":
        return f"{path}: must not be empty"

    if error.validator == "minItems":
        return f"{path}: must not be empty"

    if error.validator == "minimum":
        return f"{path}: must be >= {error.validator_value}"

    if error.validator == "additionalProperties":
        return f"{path}: {error.message}"

    if error.validator == "oneOf":
        return f"{path}: must match exactly one of the allowed types"

    if error.validator == "anyOf":
        # This is typically for image/build mutual exclusion
        return f"{path}: must have either 'image' or 'build' (one is required)"

    if error.validator == "not":
        return f"{path}: 'image' and 'build' are mutually exclusive"

    return f"{path}: {error.message}"


def _to_plain(obj: Any) -> Any:
    """Recursively convert ruamel CommentedMap/Seq to plain dict/list."""
    if isinstance(obj, dict):
        return {str(k): _to_plain(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_to_plain(item) for item in obj]
    if isinstance(obj, bool):
        return obj
    if isinstance(obj, (int, float)):
        return obj
    if obj is None:
        return obj
    return str(obj)


# ── Connectivity and access pre-checks (S3) ─────────────────────────────

def _validate_connectivity(
    root: Path,
    services_data: dict[str, Any],
    parsed_files: dict[str, Any],
    result: ValidationResult,
    probe_cache: ProbeCache | None = None,
    views: Sequence[EnvView] | None = None,
) -> None:
    """Run connectivity and access pre-checks on service definitions.

    Checks: git repo accessibility, Docker image existence, vault key
    presence, depends_on references, and domain uniqueness.
    """
    console.header("Connectivity & References")

    services = services_data.get("services", {}) or {}
    accessories = services_data.get("accessories", {}) or {}

    # ── Domain uniqueness ──────────────────────────────────────────────
    _check_domain_uniqueness(services, result)

    # ── depends_on references ──────────────────────────────────────────
    _check_depends_on(services, accessories, result)

    # ── Vault keys and build tokens ────────────────────────────────────
    # Per box group, with the vault that Ansible gives its hosts. Vault keys:
    # empty values only. Whether a name is present at all is the env-aware
    # "Secret Names" check (_validate_secret_names).
    for chain, groups in views or [(None, None)]:
        mine = _entries_of(services_data, groups)
        _check_vault_keys(
            mine["services"],
            mine["accessories"],
            parsed_files,
            result,
            check_missing=False,
            chain=chain,
        )
        vault_data, vault_rel = _effective_vault(parsed_files, chain)
        _validate_build_tokens(
            mine["services"], mine["accessories"], vault_data, vault_rel, result
        )

    # ── Git repo accessibility (build services) ────────────────────────
    _check_git_repos(services, accessories, result, probe_cache)

    # ── Docker image existence (image services) ────────────────────────
    _check_docker_images(services, accessories, result, probe_cache)

    if probe_cache is not None:
        probe_cache.flush()


TAILNET_ALLOWLIST_WARNING = "[tailnet] allowlist replaces vpn_allowed_ips from group_vars"


def _validate_tailnet_allowlist(
    services_data: dict[str, Any], parsed: dict[str, Any], result: ValidationResult
) -> None:
    """Warn when the fleet allowlist and group_vars ``vpn_allowed_ips`` are both set.

    The access gateway makes the compiled ``tailnet_allowlist`` the enforced
    ``vpn_allowed_ips`` (roles/access_gateway/tasks/allowlist.yml), so the
    group_vars list no longer reaches Traefik.
    """
    if services_data.get("tailnet_allowlist") is None:
        return
    files = sorted(
        rel for rel, data in parsed.items()
        if "group_vars" in rel and isinstance(data, dict) and "vpn_allowed_ips" in data
    )
    if files:
        result.warn(f"{TAILNET_ALLOWLIST_WARNING} ({', '.join(files)})")


def _check_domain_uniqueness(
    services: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Verify no two services claim the same domain (with region overlap).

    A service with ``path`` (bay.toml: routed by path on the main domain)
    claims the pair (domain, path), so it shares the domain with the main
    container. Two services with the same domain and the same path collide.
    """
    # Map: (domain, path) -> list of (svc_name, regions)
    domain_map: dict[tuple[str, str], list[tuple[str, list[str]]]] = {}

    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        domains = svc.get("domains", [])
        regions = list(svc.get("regions", []))
        # /api and /api/ are the same route (the router rule strips the slash).
        path = str(svc.get("path") or "")
        path = (path.rstrip("/") or "/") if path else ""
        for domain in domains:
            domain_map.setdefault((str(domain), path), []).append((svc_name, regions))
        # A tailnet-only host is a name of its own: no other router may claim it.
        for domain in svc.get("tailnet_domains") or []:
            domain_map.setdefault((str(domain), ""), []).append((svc_name, regions))

    has_dups = False
    for (domain, path), owners in domain_map.items():
        if len(owners) < 2:
            continue
        what = f"Domain '{domain}'" + (f" with path '{path}'" if path else "")
        # Check for region overlap among the owners
        for i, (name_a, regions_a) in enumerate(owners):
            for name_b, regions_b in owners[i + 1:]:
                if _regions_overlap(regions_a, regions_b):
                    result.fail(
                        f"{what} is claimed by both '{name_a}' and '{name_b}' "
                        f"(overlapping regions) -- this causes silent Traefik routing conflicts"
                    )
                    has_dups = True

    if not has_dups:
        result.ok("Domain uniqueness  no duplicates found")


def _regions_overlap(a: list[str], b: list[str]) -> bool:
    """Check if two region lists overlap (empty = all = overlaps with anything)."""
    if not a or not b:
        return True
    return bool(set(a) & set(b))


def _check_depends_on(
    services: dict[str, Any],
    accessories: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Verify depends_on entries reference existing services or accessories."""
    all_names = set(services.keys()) | set(accessories.keys())
    all_entries = {**services, **accessories}
    has_errors = False

    for entry_name, entry in all_entries.items():
        if not isinstance(entry, dict):
            continue
        deps = entry.get("depends_on", [])
        if not deps:
            continue
        for dep in deps:
            if dep not in all_names:
                result.fail(
                    f"'{entry_name}'.depends_on references '{dep}' "
                    f"which is not defined in services or accessories"
                )
                has_errors = True

    if not has_errors:
        result.ok("depends_on refs    all references valid")


def _check_vault_keys(
    services: dict[str, Any],
    accessories: dict[str, Any],
    parsed_files: dict[str, Any],
    result: ValidationResult,
    *,
    check_missing: bool = True,
    chain: Sequence[str] | None = None,
) -> None:
    """Verify env.secret keys exist in the decrypted vault and are not empty.

    If vault was not decryptable (not in parsed_files), skip with warning.
    ``check_missing=False`` checks emptiness only; ``run_validation`` passes
    it because ``_validate_secret_names`` owns presence.
    """
    # Collect all required secret key names from services + accessories
    required_keys: dict[str, list[str]] = {}  # key_name -> [svc_names]
    all_entries = {**services, **accessories}

    for entry_name, entry in all_entries.items():
        if not isinstance(entry, dict):
            continue
        env = entry.get("env")
        if not isinstance(env, dict):
            continue
        secret = env.get("secret")
        if isinstance(secret, list):
            # List form: env.j2 auto-prefixes with SERVICE_NAME_SECRET_NAME
            prefix = entry_name.upper().replace("-", "_")
            for key_name in secret:
                vault_key = f"{prefix}_{key_name}"
                required_keys.setdefault(vault_key, []).append(entry_name)
        elif isinstance(secret, dict):
            for vault_key in secret.values():
                required_keys.setdefault(str(vault_key), []).append(entry_name)

        # Database binding: vault key is SERVICE_POSTGRES_PASSWORD
        db = entry.get("database")
        if isinstance(db, dict):
            db_user = db.get("user") or entry_name
            db_vault_key = db_user.upper().replace("-", "_") + "_POSTGRES_PASSWORD"
            required_keys.setdefault(db_vault_key, []).append(entry_name)

    if not required_keys:
        result.ok("Vault keys         no secret references to check")
        return

    # Vault files define a top-level `secrets` dict (referenced as secrets.KEY)
    vault_data, vault_rel = _effective_vault(parsed_files, chain)

    if vault_data is None:
        result.warn(
            f"Vault keys         {len(required_keys)} secret(s) referenced but vault "
            f"not decryptable -- skipping key validation"
        )
        return

    # Check each required key against vault contents. Presence is not
    # enough: a scaffolded `KEY: ""` used to pass here and then hand the
    # container an empty password, which reads as "auth is broken" days
    # later instead of "you never filled this in".
    missing: list[str] = []
    empty: list[str] = []
    for key_name in sorted(required_keys.keys()):
        users = ", ".join(sorted(set(required_keys[key_name])))
        if key_name not in vault_data:
            if check_missing:
                missing.append(f"'{key_name}' (used by {users})")
            continue
        value = vault_data[key_name]
        if value is None or (isinstance(value, str) and not value.strip()):
            empty.append(f"'{key_name}' (used by {users})")

    if missing or empty:
        for m in missing:
            result.fail(f"Vault keys         missing: {m} in {vault_rel}")
        for e in empty:
            result.fail(
                f"Vault keys         empty: {e} in {vault_rel} -- generate one with 'bay secret'"
            )
    elif check_missing:
        result.ok(f"Vault keys         all {len(required_keys)} referenced secret(s) present")
    else:
        result.ok(f"Vault keys         no referenced secret is empty ({len(required_keys)} checked)")


def _validate_secret_names(
    root: Path,
    bay_dir: Path | None,
    env: str,
    services_data: dict[str, Any],
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Fail for every secret NAME a service of ``env`` needs that its vault lacks.

    Names only (src/bay_cli/secrets_check.py): no value is read into a
    message. Reuses the vault the YAML pass already decrypted when it is
    there; otherwise decrypts it once more. No vault password is a warning.
    """
    from bay_cli import secrets_check

    console.header("Secret Names")
    cx = Context.for_fleet_root(root, bay_dir)
    mine = _entries_of(services_data, secrets_check.env_groups(root, env))
    required = secrets_check.required_secrets(
        mine["services"],
        mine["accessories"],
        include_build_token=False,
    )
    if not required:
        result.ok("Secret names       no secret references to check")
        return

    held: set[str] | None = None
    path = secrets_check.secrets_file_for(cx, env)
    if path is not None:
        rel = str(path.relative_to(root))
        if rel in parsed_files:
            held = secrets_check.names_in(parsed_files[rel])
    try:
        if held is None:
            held = secrets_check.vault_names(cx, env)
    except secrets_check.SecretsUncheckable as exc:
        result.warn(f"Secret names       cannot check: {exc}")
        return

    missing = secrets_check.compare(required, held)
    for item in missing:
        result.fail(
            f"Secret names       missing in {env}: {item.name} "
            f"(used by {', '.join(item.used_by)})"
        )
    if not missing:
        result.ok(f"Secret names       all {len(required)} needed name(s) present in {env}")


def _validate_build_tokens(
    services: dict,
    accessories: dict,
    vault_data: dict | None,
    secrets_path: str,
    result: ValidationResult,
) -> None:
    """Check that build.token vault key references exist and are non-empty.

    If vault_data is None (vault not decryptable), emits a visible warning
    and returns — never silently skips, because that would be a false-negative.
    """
    if vault_data is None:
        result.warn("build.token vault presence check skipped — vault not decryptable")
        return

    all_entries = {**services, **accessories}
    errors: list[str] = []
    checked = 0

    for name, entry in all_entries.items():
        if not isinstance(entry, dict):
            continue
        build = entry.get("build")
        if not isinstance(build, dict):
            continue
        token = build.get("token")
        if token is None:
            continue

        checked += 1
        token_str = str(token)
        m = _TOKEN_RE.search(token_str)
        if not m:
            errors.append(
                f"services.{name}.build.token: unrecognised format — "
                f"expected '{{{{ secrets.KEY }}}}' "
                f"(hint: the token comes from repo_tokens in bay.fleet.toml, a repo URL prefix mapped to a secret name; fix it there and run bay compile)"
            )
            continue

        key = m.group(1)
        if key not in vault_data:
            errors.append(
                f"services.{name}.build.token: references {key} — "
                f"not found in vault ({secrets_path})"
            )
        elif vault_data[key] == "" or vault_data[key] is None:
            errors.append(
                f"services.{name}.build.token: references {key} — "
                f"value is empty in vault ({secrets_path})"
            )

    if not checked:
        result.ok("Build tokens       no build.token references to check")
        return

    if errors:
        for err in errors:
            result.fail(err)
    else:
        result.ok(f"Build tokens       all {checked} build.token reference(s) valid")


# ── Network probe cache ──────────────────────────────────────────────────

# Same TTL as the rig-state cache (`_RIG_CACHE_MAX_AGE` in
# bay_cli/commands/ops.py) — one hour. Deliberately not imported from there:
# ops.py pulls in the deploy machinery, and validate must stay cheap.
_PROBE_CACHE_MAX_AGE = 3600  # 1 hour — mirrors _RIG_CACHE_MAX_AGE in ops.py

#: Sibling dotfile of ``.rig-state-cache``, in the fleet's ``.bay-cache`` directory.
_PROBE_CACHE_FILENAME = ".validate-probe-cache"

#: Overrides the directory the probe cache is written to. Set it to a scratch
#: directory in tests: a test that runs validate through a ``.bay`` symlink to
#: the checkout would otherwise drop the cache file into the framework repo,
#: and a warm cache there hides a broken image reference from the next run.
PROBE_CACHE_DIR_ENV = "BAY_PROBE_CACHE_DIR"


def _strip_url_credentials(url: str) -> str:
    """Drop any ``user:password@`` (or ``x-access-token:<pat>@``) from a URL.

    Build repos routinely carry a token in the URL. The cache is a plain file,
    so the credential is removed before the URL is used as a key or written."""
    return re.sub(r"(?<=://)[^/@]*@", "", url)


class ProbeCache:
    """TTL cache for validate's outbound network probes.

    Keys are ``git:<url>@<branch>`` and ``image:<name>:<tag>``. Only
    **successful** probes are stored — caching a failure would hide a fix, and
    a green validate is the thing operators act on. Entries older than
    ``_PROBE_CACHE_MAX_AGE`` are misses and are dropped on the next write.

    A missing, unreadable or corrupt cache file is an empty cache, never an
    error — same posture as ``_read_rig_cache``.
    """

    def __init__(self, cache_dir: Path | None, *, enabled: bool = True) -> None:
        override = os.environ.get(PROBE_CACHE_DIR_ENV, "").strip()
        directory = Path(override) if override else cache_dir
        self._path = (directory / _PROBE_CACHE_FILENAME) if directory is not None else None
        #: When False every probe runs; results are still recorded, so
        #: ``--no-probe-cache`` refreshes the cache rather than bypassing it.
        self.enabled = enabled
        self._lock = threading.Lock()
        self._entries: dict[str, dict[str, Any]] = self._load()
        self._dirty = False

    def _load(self) -> dict[str, dict[str, Any]]:
        if self._path is None or not self._path.exists():
            return {}
        try:
            data = json.loads(self._path.read_text())
            entries = data.get("entries")
            if not isinstance(entries, dict):
                return {}
            return {k: v for k, v in entries.items() if isinstance(v, dict)}
        except (json.JSONDecodeError, ValueError, OSError):
            return {}  # corrupt or unreadable — behave as a cold cache

    @staticmethod
    def git_key(repo: str, branch: str | None) -> str:
        return f"git:{_strip_url_credentials(repo)}@{branch or ''}"

    @staticmethod
    def image_key(image_name: str, tag: str) -> str:
        return f"image:{image_name}:{tag}"

    def get(self, key: str) -> str | None:
        """The cached success detail for ``key``, or None on miss/stale/disabled."""
        if not self.enabled:
            return None
        with self._lock:
            entry = self._entries.get(key)
        if not entry or entry.get("result") != "ok":
            return None
        try:
            age = time.time() - float(entry["checked_at"])
        except (KeyError, TypeError, ValueError):
            return None
        if age < 0 or age > _PROBE_CACHE_MAX_AGE:
            return None
        detail = entry.get("detail")
        return detail if isinstance(detail, str) else ""

    def put(self, key: str, result: str, detail: str = "") -> None:
        """Record a probe outcome. Anything other than ``ok`` is dropped."""
        with self._lock:
            if result != "ok":
                self._entries.pop(key, None)
                self._dirty = True
                return
            self._entries[key] = {
                "result": "ok",
                "detail": detail,
                "checked_at": time.time(),
            }
            self._dirty = True

    def flush(self) -> None:
        """Persist the cache, dropping expired entries. Never fatal."""
        if self._path is None or not self._dirty:
            return
        now = time.time()
        with self._lock:
            fresh = {
                k: v for k, v in self._entries.items()
                if isinstance(v.get("checked_at"), (int, float))
                and now - float(v["checked_at"]) <= _PROBE_CACHE_MAX_AGE
            }
            payload = json.dumps({"version": 1, "entries": fresh})
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(payload)
            self._path.chmod(0o600)
        except OSError:
            pass  # non-fatal — the cache is an optimisation, never a gate


def _check_git_repos(
    services: dict[str, Any],
    accessories: dict[str, Any],
    result: ValidationResult,
    probe_cache: ProbeCache | None = None,
) -> None:
    """Check git repo accessibility for build-from-source services."""
    all_entries = {**services, **accessories}
    build_services: list[tuple[str, dict[str, Any]]] = []

    for name, entry in all_entries.items():
        if not isinstance(entry, dict):
            continue
        build = entry.get("build")
        if isinstance(build, dict) and build.get("repo"):
            build_services.append((name, build))

    if not build_services:
        return  # no build services, nothing to check

    from concurrent.futures import ThreadPoolExecutor, as_completed

    def _check_one_repo(svc_name: str, build: dict[str, Any]) -> tuple[str, str, str]:
        """Check a single git repo. Returns (level, svc_name, message)."""
        repo = str(build["repo"])
        branch = build.get("branch")
        branch_info = f" (branch: {branch})" if branch else ""
        ok_msg = f"Git repo           '{svc_name}'{branch_info} accessible"

        key = ProbeCache.git_key(repo, branch)
        if probe_cache is not None and probe_cache.get(key) is not None:
            return ("ok", svc_name, ok_msg)

        try:
            proc = subprocess.run(
                ["git", "ls-remote", "--exit-code", repo],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode != 0:
                hint = ""
                if "could not read Username" in (proc.stderr or ""):
                    hint = " -- set up a deploy token or add build.token"
                elif "not found" in (proc.stderr or "").lower():
                    hint = " -- check the repo URL"
                return ("warn", svc_name,
                    f"Git repo           '{svc_name}' repo unreachable: {repo}{hint}")

            if branch:
                refs = proc.stdout or ""
                branch_pattern = f"refs/heads/{branch}"
                if branch_pattern not in refs:
                    return ("warn", svc_name,
                        f"Git repo           '{svc_name}' branch '{branch}' not found in {repo}")

            if probe_cache is not None:
                probe_cache.put(key, "ok", "repo accessible")
            return ("ok", svc_name, ok_msg)

        except subprocess.TimeoutExpired:
            return ("warn", svc_name,
                f"Git repo           '{svc_name}' timed out reaching {repo}")
        except FileNotFoundError:
            return ("skip", svc_name,
                "Git repo           git command not found, skipping repo checks")

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = {
            pool.submit(_check_one_repo, name, build): name
            for name, build in build_services
        }
        for future in as_completed(futures):
            level, _name, msg = future.result()
            if level == "ok":
                result.ok(msg)
            elif level == "warn":
                result.warn(msg)
            elif level == "skip":
                result.warn(msg)
                return


def _check_docker_images(
    services: dict[str, Any],
    accessories: dict[str, Any],
    result: ValidationResult,
    probe_cache: ProbeCache | None = None,
) -> None:
    """Check Docker image tag existence via registry API or docker manifest."""
    all_entries = {**services, **accessories}
    image_entries: list[tuple[str, str]] = []

    for name, entry in all_entries.items():
        if not isinstance(entry, dict):
            continue
        image = entry.get("image")
        if image and not entry.get("build"):
            image_entries.append((name, str(image)))

    if not image_entries:
        return  # no image services

    from concurrent.futures import ThreadPoolExecutor, as_completed

    # Check if skopeo or docker CLI is available for manifest inspection
    has_skopeo = _command_exists("skopeo")

    with ThreadPoolExecutor(max_workers=5) as pool:
        futures = {
            pool.submit(_check_single_image, name, ref, has_skopeo, probe_cache): name
            for name, ref in image_entries
        }
        for future in as_completed(futures):
            level, msg = future.result()
            if level == "ok":
                result.ok(msg)
            else:
                result.warn(msg)


def _command_exists(cmd: str) -> bool:
    """Check if a command exists on the system."""
    try:
        proc = subprocess.run(
            ["which", cmd],
            capture_output=True,
            timeout=5,
        )
        return proc.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return False


def _check_single_image(
    svc_name: str,
    image_ref: str,
    has_skopeo: bool,
    probe_cache: ProbeCache | None = None,
) -> tuple[str, str]:
    """Check a single Docker image tag. Returns (level, message)."""
    # Parse image reference into registry/repo:tag
    tag = "latest"
    image_name = image_ref
    if ":" in image_ref:
        # Handle port numbers in registry (e.g., registry:5000/image:tag)
        last_colon = image_ref.rfind(":")
        potential_tag = image_ref[last_colon + 1:]
        # If the part after the last colon looks like a tag (no slashes), split
        if "/" not in potential_tag:
            tag = potential_tag
            image_name = image_ref[:last_colon]

    ok_msg = f"Image              '{svc_name}' {image_name}:{tag} exists"
    key = ProbeCache.image_key(image_name, tag)
    if probe_cache is not None and probe_cache.get(key) is not None:
        return ("ok", ok_msg)

    if has_skopeo:
        try:
            proc = subprocess.run(
                ["skopeo", "inspect", "--raw", f"docker://{image_name}:{tag}"],
                capture_output=True,
                text=True,
                timeout=5,
            )
            if proc.returncode == 0:
                if probe_cache is not None:
                    probe_cache.put(key, "ok", "image reference resolved")
                return ("ok", ok_msg)
            stderr = (proc.stderr or "").strip().split("\n")[0]
            return ("warn",
                f"Image              '{svc_name}' {image_name}:{tag} "
                f"not verified -- {stderr}")
        except subprocess.TimeoutExpired:
            return ("warn",
                f"Image              '{svc_name}' {image_name}:{tag} "
                f"registry check timed out")

    # Fallback: try Docker Hub API for Docker Hub images
    if _is_docker_hub_image(image_name):
        level, msg = _check_dockerhub_image(svc_name, image_name, tag)
        if level == "ok" and probe_cache is not None:
            probe_cache.put(key, "ok", "image reference resolved")
        return (level, msg)

    return ("warn",
        f"Image              '{svc_name}' {image_name}:{tag} "
        f"skipped (install skopeo to verify non-Hub images)")


def _is_docker_hub_image(image_name: str) -> bool:
    """Check if an image reference points to Docker Hub."""
    # Docker Hub images have no registry prefix, or use docker.io / registry.hub.docker.com
    if "/" not in image_name:
        return True  # e.g., "nginx" -> library/nginx on Docker Hub
    first_part = image_name.split("/")[0]
    # If first part has a dot or colon, it's a custom registry
    if "." in first_part or ":" in first_part:
        return False
    # Otherwise it's a Docker Hub org/repo (e.g., "library/nginx", "vaultwarden/server")
    return True


def _check_dockerhub_image(
    svc_name: str,
    image_name: str,
    tag: str,
) -> tuple[str, str]:
    """Check Docker Hub image tag existence via the registry API. Returns (level, message)."""
    import urllib.request
    import urllib.error

    # Normalize Docker Hub image name
    if "/" not in image_name:
        api_name = f"library/{image_name}"
    else:
        api_name = image_name

    url = f"https://registry.hub.docker.com/v2/repositories/{api_name}/tags/{tag}"

    try:
        req = urllib.request.Request(url, method="GET")
        req.add_header("Accept", "application/json")
        with urllib.request.urlopen(req, timeout=10) as resp:
            if resp.status == 200:
                return ("ok", f"Image              '{svc_name}' {image_name}:{tag} exists")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return ("warn",
                f"Image              '{svc_name}' {image_name}:{tag} "
                f"tag not found on Docker Hub")
        return ("warn",
            f"Image              '{svc_name}' {image_name}:{tag} "
            f"Docker Hub API error: HTTP {e.code}")
    except (urllib.error.URLError, OSError, TimeoutError):
        return ("warn",
            f"Image              '{svc_name}' {image_name}:{tag} "
            f"Docker Hub unreachable")

    return ("warn",
        f"Image              '{svc_name}' {image_name}:{tag} "
        f"could not verify")


# ── Registry configuration checks ────────────────────────────────────────

def _validate_registry_config(
    services_data: dict[str, Any],
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Validate docker_registries config and remote/push strategy requirements."""
    console.header("Registry Configuration")

    # Collect docker_registries from parsed files
    registries: list[dict[str, Any]] = []
    for _rel, data in parsed_files.items():
        if isinstance(data, dict) and "docker_registries" in data:
            registries = data["docker_registries"]
            break

    # Validate docker_registries entries
    if registries:
        if not isinstance(registries, list):
            result.fail(
                "Registry config    docker_registries must be a list"
            )
            return
        registry_domains: list[str] = []
        for i, entry in enumerate(registries):
            if not isinstance(entry, dict):
                result.fail(
                    f"Registry config    docker_registries[{i}] must be a mapping"
                )
                continue
            domain = entry.get("domain", "")
            if not domain:
                result.fail(
                    f"Registry config    docker_registries[{i}] missing 'domain'"
                )
            else:
                registry_domains.append(str(domain))
            if not entry.get("username"):
                result.warn(
                    f"Registry config    docker_registries[{i}] ({domain}) "
                    f"has no username -- anonymous access only"
                )
    else:
        registry_domains = []

    # Check remote/push strategy services have a matching registry
    services = services_data.get("services", {}) or {}
    remote_services = []
    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        build = svc.get("build")
        if isinstance(build, dict) and build.get("strategy") in ("remote", "push"):
            remote_services.append(svc_name)

    if remote_services and not registries:
        result.fail(
            f"Registry config    services ({', '.join(remote_services)}) use "
            f"strategy 'remote' but no docker_registries configured -- "
            f"add docker_registries to group_vars"
        )
    elif remote_services and registries:
        for svc_name in remote_services:
            image = services[svc_name].get("image", "")
            if not image:
                continue
            # Extract domain from image reference (everything before first /)
            image_domain = image.split("/")[0] if "/" in image else ""
            if image_domain and image_domain not in registry_domains:
                result.warn(
                    f"Registry config    services.{svc_name} image '{image}' "
                    f"references registry '{image_domain}' but no matching "
                    f"docker_registries entry found"
                )

    # Check Zot role has matching docker_registries entry
    zot_enabled = False
    zot_domain = ""
    for _rel, data in parsed_files.items():
        if not isinstance(data, dict):
            continue
        if "zot_enabled" in data and data["zot_enabled"]:
            zot_enabled = True
        if "zot_domain" in data and data["zot_domain"]:
            zot_domain = str(data["zot_domain"])

    if zot_enabled and zot_domain:
        if zot_domain not in registry_domains:
            result.fail(
                f"Registry config    zot_enabled is true and zot_domain is "
                f"'{zot_domain}' but no matching docker_registries entry — "
                f"add an entry with domain: {zot_domain} to docker_registries"
            )

    _reg_issues = (
        any("Registry config" in f for f in result.failed)
        or any("Registry config" in w for w in result.warnings)
    )
    if not _reg_issues:
        if not registries and not remote_services:
            result.ok("Registry config    no remote services, no registries configured")
        else:
            parts = []
            if registries:
                count = len(registries)
                parts.append(f"{count} registr{'ies' if count != 1 else 'y'} configured")
            if remote_services:
                parts.append(f"{len(remote_services)} remote service{'s' if len(remote_services) != 1 else ''}")
            result.ok(f"Registry config    {', '.join(parts)}")


# ── Deprecation checks ───────────────────────────────────────────────────

def _validate_deprecations(
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Warn about deprecated configuration variables."""
    console.header("Deprecations")

    has_deprecations = False

    _deprecated = {
        "app_build_strategy": "use per-service build.strategy or git_deploy_build_strategy instead",
        "docker_registry_org": "use docker_registries list in registry.yml instead",
        "docker_registry_username": "use docker_registries list in registry.yml instead",
        "docker_registry_token": "use docker_registries list in registry.yml instead",
    }

    for rel_path, data in parsed_files.items():
        if not isinstance(data, dict):
            continue
        for var_name, guidance in _deprecated.items():
            if var_name in data:
                result.warn(
                    f"Deprecated         {rel_path} sets '{var_name}' -- {guidance}"
                )
                has_deprecations = True

    if not has_deprecations:
        result.ok("Deprecations       no deprecated variables found")


# ── Netplan checks ──────────────────────────────────────────────────────

_PLACEHOLDER_MAC = "92:00:00:00:00:00"


def _validate_netplan(
    root: Path,
    env: str,
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Check netplan configuration when netplan_enabled is set."""
    console.header("Netplan")

    # Find netplan_enabled across all parsed files
    netplan_enabled = False
    has_network_yml = False
    netplan_vars: dict[str, Any] = {}

    for rel_path, data in parsed_files.items():
        if not isinstance(data, dict):
            continue
        if "netplan_enabled" in data:
            netplan_enabled = bool(data["netplan_enabled"])
        if "network.yml" in rel_path:
            has_network_yml = True
            netplan_vars.update(data)

    if not netplan_enabled:
        result.ok("Netplan             not enabled — skipped")
        return

    if not has_network_yml:
        result.warn(
            "Netplan             netplan_enabled is set but no network.yml found "
            f"— create group_vars/{env}/network.yml or run: bay server inspect {env}"
        )
        return

    has_errors = False
    for required in ("netplan_mac", "netplan_address", "netplan_gateway"):
        val = netplan_vars.get(required)
        if not val:
            result.fail(
                f"Netplan             {required} is not defined "
                f"— set it in group_vars/{env}/network.yml"
            )
            has_errors = True

    mac = netplan_vars.get("netplan_mac", "")
    if str(mac) == _PLACEHOLDER_MAC:
        result.warn(
            f"Netplan             netplan_mac is set to placeholder value ({_PLACEHOLDER_MAC}) "
            f"— run: bay server inspect {env}"
        )
    elif not has_errors:
        result.ok("Netplan             configuration looks good")


def _validate_headscale_oidc(
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Headscale OIDC must carry an enrolment allowlist.

    Headscale applies no allowlist of its own.  With an issuer configured
    and ``allowed_domains`` / ``allowed_users`` / ``allowed_groups`` all
    empty, every account the issuer will authenticate can enrol a node —
    with a public issuer that is the whole internet.  A mis-set allowlist
    is indistinguishable from an absent one at runtime, so this is a hard
    failure rather than a warning.

    Separately, warns when OIDC is on and ``headscale_acl_policy`` is
    undefined.  Bay ships no default ACL on purpose (a policy flips the
    whole tailnet to default-deny), but open enrolment into an allow-all
    tailnet is the combination worth naming out loud.
    """
    console.header("Headscale OIDC")

    issuer = ""
    allow: dict[str, list[Any]] = {
        "headscale_oidc_allowed_domains": [],
        "headscale_oidc_allowed_users": [],
        "headscale_oidc_allowed_groups": [],
    }
    acl_defined = False

    for _rel_path, data in parsed_files.items():
        if not isinstance(data, dict):
            continue
        if "headscale_oidc_issuer" in data:
            issuer = str(data.get("headscale_oidc_issuer") or "").strip()
        for key in allow:
            if key in data:
                val = data.get(key)
                allow[key] = list(val) if isinstance(val, (list, tuple)) else []
        if "headscale_acl_policy" in data and data.get("headscale_acl_policy"):
            acl_defined = True

    if not issuer:
        result.ok("Headscale OIDC      not enabled — skipped")
        return

    if not any(allow.values()):
        result.fail(
            "Headscale OIDC      headscale_oidc_issuer is set but no enrolment "
            "allowlist is configured — ANY account the issuer will authenticate "
            "can enrol a node onto your tailnet, and with a public issuer "
            "(Google, GitHub, …) that is the whole internet. Set at least one of "
            "headscale_oidc_allowed_domains, headscale_oidc_allowed_users, "
            "headscale_oidc_allowed_groups, then re-render the config with "
            "'bay deploy <env> --tags headscale'. Audit 'bay gateway nodes' for "
            "unexpected entries before you do."
        )
    else:
        _set = ", ".join(k.replace("headscale_oidc_", "") for k, v in allow.items() if v)
        result.ok(f"Headscale OIDC      enrolment allowlist set ({_set})")

    if not acl_defined:
        result.warn(
            "Headscale OIDC      headscale_oidc_issuer is set but "
            "headscale_acl_policy is undefined — the tailnet stays in Headscale's "
            "default ALLOW-ALL mode, so any node that does enrol reaches every "
            "node and port, including every 'access: vpn' service. Bay ships no "
            "default ACL on purpose (a policy flips the tailnet to default-deny "
            "and every required flow must be enumerated first). See "
            "docs/networking.md."
        )


def _tag_owner_problems(owners: Any) -> list[str]:
    """What is wide about the owners of one ACL tag. An empty list is fine."""
    if isinstance(owners, str):
        owners = [owners]
    if not isinstance(owners, (list, tuple)):
        return []
    names = [str(o) for o in owners]
    problems: list[str] = []
    if len(names) > 1:
        problems.append(f"it has {len(names)} owners ({', '.join(names)})")
    for name in names:
        if name == "*":
            problems.append("its owner is '*', which is every user")
        elif name.startswith("autogroup:"):
            problems.append(f"its owner '{name}' is a built-in group")
        elif name.startswith("group:"):
            problems.append(f"its owner '{name}' is a group")
    return problems


def _validate_acl_tag_owners(
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Warn when an ACL tag has wide owners (never a failure).

    ``tagOwners`` maps a tag to the users who may apply it. Whoever owns a tag
    can enrol a node with it, and that node gets every grant of the tag. More
    than one owner, a group, ``autogroup:*`` or ``*`` widens that set. A wide
    set can be on purpose, so this only warns.
    """
    policy: Any = None
    for _rel_path, data in parsed_files.items():
        if isinstance(data, dict) and data.get("headscale_acl_policy"):
            policy = data["headscale_acl_policy"]
            break
    if not isinstance(policy, dict):
        return
    tag_owners = policy.get("tagOwners")
    if not isinstance(tag_owners, dict) or not tag_owners:
        return
    console.header("Headscale ACL tag owners")
    wide = 0
    for tag, owners in tag_owners.items():
        problems = _tag_owner_problems(owners)
        if not problems:
            continue
        wide += 1
        result.warn(
            f"ACL tag owners      {tag}: {'; '.join(problems)}. Every owner can "
            f"enrol a node with that tag and so gets every grant of the tag. "
            "Name one user in tagOwners unless this is on purpose. "
            "See docs/networking.md."
        )
    if not wide:
        result.ok(f"ACL tag owners      {len(tag_owners)} tag(s), one user each")


def _validate_tailnet_routes(
    root: Path,
    parsed_files: dict[str, Any],
    result: ValidationResult,
) -> None:
    """``[tailnet.routes]`` in bay.fleet.toml: the compile checks, plus the ACL.

    Fails on what the compile refuses (domain outside cert_domain, a duplicate
    domain, an upstream that is not on the tailnet, no ingress box). Warns
    when ``headscale_acl_policy`` has no rule with the ingress box as its only
    ``src`` for a route's upstream port. No policy means allow-all, which is
    legal, so there is no warning then.
    """
    import tomllib

    from bay_cli import routes
    from bay_cli.fleet import FLEET_FILE

    path = root / FLEET_FILE
    if not path.is_file():
        return
    try:
        fleet = tomllib.loads(path.read_text())
    except (OSError, tomllib.TOMLDecodeError):
        return  # the compile reports an unreadable fleet file
    table = routes.table(fleet)
    if not table:
        return
    console.header("Tailnet Routes")
    _, errors = routes.compile_routes(fleet)
    for line in errors:
        result.fail(f"Tailnet routes      {line}")
    if (root / routes.OLD_FILE).is_file():
        result.fail(
            f"Tailnet routes      {routes.OLD_FILE} still defines tailnet_proxies; "
            "bay compile refuses both. Run `bay route import`."
        )
    policy = routes.acl_policy_of(_to_plain(parsed_files))
    warnings = routes.acl_warnings(fleet, policy)
    for line in warnings:
        result.warn(f"Tailnet routes      {line}")
    if not errors and not warnings:
        mode = "ACL checked" if policy is not None else "no ACL policy (allow-all)"
        result.ok(f"Tailnet routes      {len(table)} route(s), {mode}")


def _source_built_repos(doc: dict[str, Any]) -> list[str | None]:
    """One entry per source-built container of a bay.toml: the repo it names, or None.

    The main container builds when no ``image`` is set at the top or in some
    ``[deploy.<env>]``. A service builds when it has a ``[services.<n>.build]``
    table, or when it has no ``image`` and shares the main build, or when it
    has no ``image``, no ``build`` and ``inherit = false`` (the compile builds
    it from the project ``[build]`` table even if the main container pulls an
    image). A service with its own ``image`` never builds. The compile takes
    the repo from the entry's own ``build`` table, then from the project
    ``[build]`` table.
    """
    project = doc.get("build") if isinstance(doc.get("build"), dict) else {}
    deploys = [d for d in (doc.get("deploy") or {}).values() if isinstance(d, dict)] or [{}]
    main_builds = "image" not in doc and any("image" not in d for d in deploys)
    found: list[str | None] = []
    if main_builds:
        found.append(project.get("repo"))
    for svc in (doc.get("services") or {}).values():
        if not isinstance(svc, dict) or "image" in svc:
            continue
        if isinstance(svc.get("build"), dict):
            found.append(svc["build"].get("repo") or project.get("repo"))
        elif main_builds or svc.get("inherit") is False:
            found.append(project.get("repo"))
    return found


def _load_fleet_toml(root: Path) -> dict[str, Any] | None:
    """``bay.fleet.toml`` as a dict; None when there is none or it does not parse."""
    import tomllib

    from bay_cli.fleet import FLEET_FILE

    path = root / FLEET_FILE
    if not path.is_file():
        return None
    try:
        return tomllib.loads(path.read_text())
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None  # the compile reports an unreadable fleet file


def _fleet_boxes(fleet: dict[str, Any]) -> dict[str, dict[str, Any]]:
    raw = fleet.get("boxes")
    if not isinstance(raw, dict):
        return {}
    return {str(k): v for k, v in raw.items() if isinstance(v, dict)}


def _inventory_names(path: Path) -> tuple[set[str], set[str]]:
    """``(hosts, groups)`` named in an INI inventory file.

    A group is a ``[name]`` section, the parent of a ``[name:children]``
    section, or a child listed under one: Ansible knows all three as groups.
    """
    hosts: set[str] = set()
    groups: set[str] = set()
    section = ""
    for raw in path.read_text(errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            name, _, kind = section.partition(":")
            if kind in ("", "children"):
                groups.add(name)
            continue
        name = line.split()[0]
        if section.endswith(":children"):
            groups.add(name)
        elif not section.endswith(":vars"):
            hosts.add(name)
    return hosts, groups


def _validate_box_inventory(root: Path, result: ValidationResult) -> None:
    """The box names of ``bay.fleet.toml`` against the inventory of their box env.

    * The box env is the Ansible host pattern (``bay deploy <box env>``,
      ``ansible <box env>``): ``hosts/<box env>`` must name a host or a group
      after it, else the deploy matches no host.
    * The box ``group`` is where the box's containers go: it must be a group
      in ``hosts/<box env>``.
    * The box name only names receipts. A box name that is neither a host nor
      a group there is a warning.
    """
    fleet = _load_fleet_toml(root)
    boxes = _fleet_boxes(fleet or {})
    if not boxes:
        return
    console.header("Boxes")
    problems = 0
    by_env: dict[str, list[str]] = {}
    for name, box in sorted(boxes.items()):
        env = box.get("env")
        if isinstance(env, str) and env:
            by_env.setdefault(env, []).append(name)
    for env, names in sorted(by_env.items()):
        inv = _resolve_inventory(root, env)
        if inv is None:
            result.warn(
                f"Boxes               box {', '.join(names)}: no inventory for box env {env} "
                f"(hosts/{env})"
            )
            problems += 1
            continue
        label = inv.relative_to(root)
        hosts, groups = _inventory_names(inv)
        if env not in hosts and env not in groups:
            result.fail(
                f"Boxes               {label} has no host or group named {env}; Ansible gets "
                f"that name as its host pattern. Add [{env}:children] and list the groups "
                "under it"
            )
            problems += 1
        for name in names:
            group = boxes[name].get("group")
            if isinstance(group, str) and group and group not in groups:
                result.fail(f"Boxes               box {name}: group {group} is not in {label}")
                problems += 1
            if name not in hosts and name not in groups:
                result.warn(
                    f"Boxes               box {name} is neither a host nor a group in {label}; "
                    "the receipt `box` field prints the host name instead"
                )
                problems += 1
    if not problems:
        result.ok(f"Boxes               {len(boxes)} box(es) match the inventory")


def _group_vars_value(parsed_files: dict[str, Any], group: str, key: str) -> Any:
    """``key`` from the parsed files of ``group_vars/<group>/``; None when unset."""
    prefix = f"group_vars/{group}/"
    for rel, data in sorted(parsed_files.items()):
        if rel.startswith(prefix) and isinstance(data, dict) and key in data:
            return _to_plain(data[key])
    return None


def _validate_ingress_box(
    root: Path,
    parsed_files: dict[str, Any],
    bay_dir: Path | None,
    result: ValidationResult,
) -> None:
    """``[tailnet] ingress_box`` must be the box that runs Headscale.

    The deploy picks the Headscale host by vars, not by box:
    ``access_gateway: headscale`` and, with ``headscale_control_region`` set,
    the host whose ``region`` equals it. The ingress box's region is
    ``region`` from ``group_vars/<box group>/``, else the box group, else the
    box name.
    """
    from bay_cli.config import access_gateway_type
    from bay_cli.context import package_root

    fleet = _load_fleet_toml(root)
    if fleet is None:
        return
    tailnet = fleet.get("tailnet")
    ingress = tailnet.get("ingress_box") if isinstance(tailnet, dict) else None
    if not isinstance(ingress, str) or not ingress:
        return
    box = _fleet_boxes(fleet).get(ingress)
    if box is None:
        return  # the compile reports an ingress_box that is not in [boxes]
    console.header("Ingress Box")
    try:
        gateway = access_gateway_type(root, bay_dir or package_root())
    except BayError as exc:
        result.fail(f"Ingress box         {exc}")
        return
    if gateway != "headscale":
        result.fail(
            f"Ingress box         ingress_box {ingress} is not the Headscale host "
            f"(access_gateway = {gateway})"
        )
        return
    control = _group_vars_value(parsed_files, "all", "headscale_control_region")
    if control is None or control == "":
        result.ok(f"Ingress box         {ingress} (no headscale_control_region: every host)")
        return
    group = box.get("group")
    group = group if isinstance(group, str) and group else ingress
    region = _group_vars_value(parsed_files, group, "region")
    region = str(region) if region not in (None, "") else group
    if region != str(control):
        result.fail(
            f"Ingress box         ingress_box {ingress} is not the Headscale host "
            f"(headscale_control_region = {control})"
        )
        return
    result.ok(f"Ingress box         {ingress} runs Headscale (region {region})")


def _validate_build_repos(root: Path, result: ValidationResult) -> None:
    """A project in the fleet that builds from source names its repo.

    The compile takes ``[build] repo`` from the bay.toml, then ``repo`` from
    the lock. It refuses a build that has neither. This says so before a deploy.
    """
    import tomllib

    from bay_cli import lockfile
    from bay_cli.fleet import PROJECTS_DIR

    projects = root / PROJECTS_DIR
    if not projects.is_dir():
        return
    missing: list[str] = []
    checked = 0
    for toml in sorted(projects.glob("*/bay.toml")):
        try:
            doc = tomllib.loads(toml.read_text())
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue  # the compile reports an unreadable bay.toml
        repos = _source_built_repos(doc)
        if not repos:
            continue
        checked += 1
        name = toml.parent.name
        try:
            raw = lockfile.read(lockfile.lock_path(root, name)) or {}
        except (OSError, ValueError):
            raw = {}
        if not raw.get("repo") and not all(repos):
            missing.append(name)
    if not checked:
        return
    console.header("Build Repos")
    for name in missing:
        result.fail(
            f"Build repo          {name}: builds from source, but neither [build] repo in "
            f"projects/{name}/bay.toml nor projects/{name}/bay.lock names a repo"
        )
    if not missing:
        result.ok(f"Build repo          {checked} project(s) in the fleet name their repo")


# ── Core validation logic ────────────────────────────────────────────────

def _probe_token_scope(
    services: dict,
    vault_data: dict | None,
    result: ValidationResult,
) -> None:
    """Probe GitHub API to verify each build.token has sufficient scope.

    Only called when --check-token-scope is passed — never runs implicitly.
    Only probes services with strategy == 'remote' (or push) and build.token set.

    The resolved token value NEVER appears in any error message — only the
    vault key name is logged.
    """
    import requests

    if vault_data is None:
        result.warn("Token scope check skipped — vault not decryptable")
        return

    console.header("Token Scope (GitHub API)")

    to_probe: list[tuple[str, str, str, str]] = []  # (svc_name, key_name, token_value, owner_repo)

    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        build = svc.get("build")
        if not isinstance(build, dict):
            continue
        token_ref = build.get("token")
        if not token_ref:
            continue

        # Only probe remote strategy services
        raw_strategy = build.get("strategy", "local")
        if raw_strategy not in ("remote", "push"):
            continue

        # Extract vault key name
        m = _TOKEN_RE.search(str(token_ref))
        if not m:
            continue
        key_name = m.group(1)
        token_value = vault_data.get(key_name)
        if not token_value:
            continue  # Already caught by _validate_build_tokens

        # Parse owner/repo from build.repo
        repo_url = build.get("repo", "")
        owner_repo: str | None = None
        if "github.com" in repo_url:
            # Handles: https://github.com/Org/repo.git  and  git@github.com:Org/repo.git
            if "://" in repo_url:
                # https://github.com/Org/repo.git
                after = repo_url.split("github.com/", 1)[-1]
            else:
                # git@github.com:Org/repo.git
                after = repo_url.split("github.com:", 1)[-1]
            # Strip .git suffix and trailing slashes
            owner_repo = after.rstrip("/").removesuffix(".git")
        else:
            result.warn(
                f"services.{svc_name}.build.token: cannot parse owner/repo from "
                f"'{repo_url}' — only github.com repos are probed"
            )
            continue

        to_probe.append((svc_name, key_name, token_value, owner_repo))

    if not to_probe:
        result.ok("Token scope         no remote build services to probe")
        return

    errors = False
    for svc_name, key_name, token_value, owner_repo in to_probe:
        api_url = f"https://api.github.com/repos/{owner_repo}"
        try:
            resp = requests.get(
                api_url,
                headers={"Authorization": f"Bearer {token_value}"},
                timeout=10,
            )
        except requests.RequestException as exc:
            result.warn(
                f"services.{svc_name}.build.token: GitHub API unreachable "
                f"({type(exc).__name__}) — skipping scope check"
            )
            continue

        if resp.status_code == 200:
            pass  # counted in summary at end of loop
        elif resp.status_code == 403:
            result.fail(
                f"services.{svc_name}.build.token: {key_name} lacks read access "
                f"to {owner_repo} (HTTP 403) — fine-grained PATs need "
                f"'Contents: Read'; classic PATs need 'repo' scope"
            )
            errors = True
        elif resp.status_code == 404:
            result.fail(
                f"services.{svc_name}.build.token: {key_name} cannot see "
                f"{owner_repo} (HTTP 404) — repo not found or token lacks read access"
            )
            errors = True
        else:
            result.fail(
                f"services.{svc_name}.build.token: GitHub API returned "
                f"HTTP {resp.status_code} for {owner_repo} — check token and repo URL"
            )
            errors = True

    if not errors:
        result.ok(f"Token scope         all {len(to_probe)} token(s) verified")



# ── Webhook health probe (opt-in) ─────────────────────────────────────────

def _webhook_vault_token(parsed_files: dict[str, Any], env: str) -> str | None:
    """github_admin_token from the vault files that validate already read (no new decrypt).

    ``group_vars/<env>/secrets.yml`` first, then ``group_vars/all/secrets.yml``.
    """
    for rel in (f"group_vars/{env}/secrets.yml", "group_vars/all/secrets.yml"):
        data = parsed_files.get(rel)
        if not isinstance(data, dict):
            continue
        secrets = data.get("secrets") if isinstance(data.get("secrets"), dict) else data
        value = secrets.get("github_admin_token")
        if value:
            return str(value)
    return None


def _probe_webhook_health(
    root: Path,
    env: str,
    parsed_files: dict[str, Any],
    result: ValidationResult,
    *,
    bay_dir: Path | None = None,
    http: Any = None,
    gh_run: Any = None,
) -> None:
    """Check the GitHub push hook of every build container of the env (since 2.28.0).

    Opt-in via ``--check-webhook-health``. Never runs automatically.

    The expected hooks are the hook targets that ``bay service add-webhook``
    builds (``github_webhook.fleet_hook_targets``), for every pinned project
    whose box is in ``env``: the domain of the box for a local build, the
    domain of the build server for a remote build, one hook for the extra
    services of one bay.toml, no hook for a ``registry`` build or a repo
    outside github.com. Each target gets the judgement of ``add-webhook
    --check``: missing, wrong settings and a last answer that is not 200
    fail; a hook with no delivery yet is a note. Orphan hooks (a hook under
    a webhook domain of the fleet that no target of the fleet claims) warn.
    ``http`` and ``gh_run`` replace requests and the gh call (tests).
    """
    from bay_cli.context import Context
    from bay_cli.errors import BayError, ErrorCode
    from bay_cli.github_webhook import (
        GitHubHooks,
        claimed_urls,
        find_orphan_hooks,
        fleet_hook_targets,
        fleet_webhook_domains,
        health_of,
        resolve_github_token,
        unjudged_names,
    )

    label = "Webhook health     "
    console.header("Webhook Health (GitHub API)")

    # 1. The fleet's webhook: [webhook] in bay.fleet.toml
    if not (root / "bay.fleet.toml").is_file():
        result.warn(f"{label}no bay.fleet.toml, so no webhook receiver; skipping probe")
        return
    cx = Context.for_fleet_root(root, bay_dir)
    try:
        from bay_cli import plan as planmod

        fleet_doc = planmod.load_fleet_doc(cx)
    except BayError as exc:
        result.warn(f"{label}cannot read bay.fleet.toml ({exc}); skipping probe")
        return
    domains = fleet_webhook_domains(fleet_doc)
    if not domains:
        result.warn(
            f"{label}bay.fleet.toml has no [webhook] table, so no box runs a webhook "
            "receiver; skipping probe"
        )
        return

    # 2. The hook targets: the same code as bay service add-webhook
    try:
        all_hooks, problems = fleet_hook_targets(cx)
    except BayError as exc:
        result.fail(f"{label}cannot tell the hook targets: {exc}")
        return
    for problem in problems:
        result.warn(f"{label}cannot tell the hooks of {problem}")
    mine = [ph for ph in all_hooks if ph.box_env == env]
    probes = [(ph, t) for ph in mine for t in ph.targets]
    if not probes:
        result.ok(f"{label}no build container in {env} needs a GitHub push hook")
        return

    # 3. The token: the gh login first, else the vault
    try:
        token = resolve_github_token(
            lambda: _webhook_vault_token(parsed_files, env), env=env, need="read", run=gh_run
        )
    except BayError as exc:
        result.warn(f"{label}{exc}; skipping probe. {exc.hint}")
        return
    result.ok(f"{label}token: {token.label}")
    client = GitHubHooks(token, http=http, need="read")

    # 4. Probe each target; one GET per repo
    listed: dict[str, list[dict[str, Any]] | None] = {}
    for ph, target in probes:
        if target.repo not in listed:
            try:
                listed[target.repo] = client.list_hooks(target.owner, target.name)
            except BayError as exc:
                listed[target.repo] = None
                line = f"{label}{exc}" + (f". {exc.hint}" if exc.hint else "")
                if exc.code == ErrorCode.CONFIG_ERROR:
                    result.fail(line)
                else:
                    result.warn(f"{line}; skipping {target.repo}")
        hooks = listed[target.repo]
        if hooks is None:
            continue
        for probe in health_of(target, hooks, project=ph.project, env=ph.env):
            if probe.status == "ok":
                result.ok(f"{label}{probe.message}")
            elif probe.status == "note":
                result.warn(f"{label}note: {probe.message}")
            elif probe.status == "warn":
                result.warn(f"{label}{probe.message}")
            else:
                result.fail(f"{label}{probe.message}")

    # 5. Orphans: once per repo, against every target of the fleet
    claimed = claimed_urls([t for ph in all_hooks for t in ph.targets])
    keep = unjudged_names(all_hooks)
    for repo_key, hooks in sorted(listed.items()):
        if hooks is None or problems:
            continue
        for orphan in find_orphan_hooks(hooks, domains, claimed, keep):
            orphan_url = (orphan.get("config") or {}).get("url", "(unknown)")
            result.warn(
                f"{label}orphan hook on {repo_key}: {orphan_url} "
                f"— run 'bay service prune-webhooks {repo_key}' to remove"
            )

# ── Identifier safety ────────────────────────────────────────────────────

_SERVICE_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")
_SQL_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ROUTE_RE = re.compile(r"^/[A-Za-z0-9._~%+/*-]*$")


def _validate_identifier_safety(
    services_data: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Every consumer-supplied name that Bay interpolates into SQL or a shell.

    The schema (services.schema.json) already rejects these shapes, but it
    reports them as a JSON-pointer path with a raw regex, which is unhelpful
    at 2 a.m. This restates the same contract in words, names the offender,
    and adds the one rule a regex cannot express: a bare ``/`` in
    ``public_routes`` is syntactically fine and semantically catastrophic —
    it makes the entire ``access: vpn`` service public.

    Where these values land:

      * service / accessory key -> container name, Traefik router name,
        the default database and role name, and a shell word in rebuild.sh
      * database.name / database.user -> psql identifiers
      * env.clear / env.secret keys -> env-file lines and, historically,
        shell parameter expansions
      * public_routes / vpn_routes -> inside a Traefik backquoted string,
        which has no escape sequence for a backtick
    """
    console.header("Identifier Safety")

    issues = 0

    def _fail(msg: str) -> None:
        nonlocal issues
        issues += 1
        result.fail(msg)

    def _check_env(kind: str, name: str, block: Any) -> None:
        if not isinstance(block, dict):
            return
        clear = block.get("clear")
        if isinstance(clear, dict):
            for key in clear:
                if not _ENV_KEY_RE.match(str(key)):
                    _fail(
                        f"{kind}.{name}.env.clear: environment variable name "
                        f"'{key}' is not a POSIX name "
                        f"(^[A-Za-z_][A-Za-z0-9_]*$)"
                    )
        secret = block.get("secret")
        secret_keys: list[Any] = []
        if isinstance(secret, dict):
            secret_keys = list(secret.keys())
        elif isinstance(secret, list):
            secret_keys = list(secret)
        for key in secret_keys:
            if not _ENV_KEY_RE.match(str(key)):
                _fail(
                    f"{kind}.{name}.env.secret: environment variable name "
                    f"'{key}' is not a POSIX name "
                    f"(^[A-Za-z_][A-Za-z0-9_]*$)"
                )

    def _check_database(kind: str, name: str, db: Any) -> None:
        if not isinstance(db, dict):
            return
        for field, pattern, label in (
            ("name", _SQL_IDENT_RE, "database name"),
            ("user", _SQL_IDENT_RE, "database user"),
            ("accessory", _SERVICE_NAME_RE, "accessory reference"),
        ):
            value = db.get(field)
            if value is None:
                continue
            if not pattern.match(str(value)):
                _fail(
                    f"{kind}.{name}.database.{field}: {label} '{value}' is "
                    f"not a safe identifier — it is interpolated into SQL run "
                    f"as the postgres superuser"
                )

    def _check_routes(kind: str, name: str, svc: dict[str, Any]) -> None:
        for field in ("public_routes", "vpn_routes"):
            routes = svc.get(field)
            if not isinstance(routes, list):
                continue
            for route in routes:
                text = str(route)
                if not _ROUTE_RE.match(text):
                    _fail(
                        f"{kind}.{name}.{field}: route '{text}' contains a "
                        f"character Traefik cannot escape inside a rule "
                        f"(allowed: ^/[A-Za-z0-9._~%+/*-]*$)"
                    )
                elif field == "public_routes" and text == "/":
                    _fail(
                        f"services.{name}.public_routes: a bare '/' exempts "
                        f"every path from the VPN restriction, which makes "
                        f"the whole service public. If that is what you want, "
                        f"set access: public deliberately; otherwise list the "
                        f"specific paths."
                    )

    for kind, key in (("services", "services"), ("accessories", "accessories")):
        entries = services_data.get(key) or {}
        if not isinstance(entries, dict):
            continue
        for name, entry in entries.items():
            if str(name).startswith("_"):
                continue
            if not _SERVICE_NAME_RE.match(str(name)):
                _fail(
                    f"{kind}: name '{name}' is not a safe identifier "
                    f"(^[a-z0-9][a-z0-9_-]{{0,62}}$) — it becomes a container "
                    f"name, a Traefik router name and a shell word"
                )
            if not isinstance(entry, dict):
                continue
            _check_env(kind, str(name), entry.get("env"))
            _check_database(kind, str(name), entry.get("database"))
            if kind == "services":
                _check_routes(kind, str(name), entry)

    if issues == 0:
        result.ok(
            "Identifier safety  all names, env keys and routes are safe to "
            "interpolate"
        )


# Router-name endings Bay appends itself (filter_plugins/bay_filters.py and
# the tailnet-proxies template). A service name ending in one of these would
# produce a router name that looks like Bay's own.
_RESERVED_NAME_SUFFIXES: dict[str, str] = {
    "-vpn": (
        "Bay names the VPN router '<service>-vpn', and the CrowdSec whitelist "
        "trusts routers with that ending, so on a public service with this "
        "name a 403 answered by Traefik middleware would be ignored"
    ),
    "-public": "Bay names the public-route router '<service>-public'",
    "-health": "Bay names the health-check router '<service>-health'",
    "-tailnet": "Bay names the tailnet proxy router '<name>-tailnet'",
    "-release": (
        "Bay names the one-shot release container '<service>-release', so a "
        "service with this name would own a container name a release run uses"
    ),
}

# Suffix of the zero-downtime canary container. This mirrors the
# container_lifecycle_canary_suffix role default.
_CANARY_SUFFIX = "-new"


def _validate_reserved_names(
    services_data: dict[str, Any],
    result: ValidationResult,
) -> None:
    """Service names that collide with names Bay derives from other names.

    Two collisions, both silent:

      * Router names. Bay derives ``<svc>``, ``<svc>-vpn``, ``<svc>-public``
        and ``<svc>-health`` from the service name. A service that is itself
        named ``foo-vpn`` gets the router ``foo-vpn@docker``, which is the name
        the CrowdSec VPN-refusal whitelist trusts.
      * Canary containers. A zero-downtime deploy of ``foo`` starts a container
        named ``foo-new``. A service or accessory named ``foo-new`` owns that
        container name already.

    ``tailnet_proxies`` names get the router ``<name>-tailnet``, but validate
    does not read that variable, so they are not checked here.
    """
    console.header("Reserved Names")

    issues = 0
    services = services_data.get("services") or {}
    accessories = services_data.get("accessories") or {}
    if not isinstance(services, dict):
        return
    if not isinstance(accessories, dict):
        accessories = {}

    service_names = [str(n) for n in services if not str(n).startswith("_")]
    all_names = service_names + [
        str(n) for n in accessories if not str(n).startswith("_")
    ]

    for name in service_names:
        for suffix, why in _RESERVED_NAME_SUFFIXES.items():
            if name.endswith(suffix):
                issues += 1
                result.fail(
                    f"services.{name}: a service name must not end in "
                    f"'{suffix}'. {why}. Rename the service."
                )

    for name in all_names:
        if not name.endswith(_CANARY_SUFFIX):
            continue
        base = name[: -len(_CANARY_SUFFIX)]
        if base in service_names:
            kind = "services" if name in service_names else "accessories"
            issues += 1
            result.fail(
                f"{kind}.{name}: this name is the canary container of service "
                f"'{base}' ('{base}{_CANARY_SUFFIX}'). A zero-downtime deploy "
                f"of '{base}' would collide with it. Rename '{name}'."
            )

    if issues == 0:
        result.ok("Reserved names  no service name collides with a router or canary name")


_MEM_UNITS = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}
_MEM_RE = re.compile(r"^(\d+)([bkmg]?)$", re.IGNORECASE)


def _parse_mem_bytes(value: Any) -> int | None:
    """Bytes in a Docker memory string such as ``512m`` or ``1g``, else None.

    Docker reads a bare number as bytes and ``k``, ``m``, ``g`` as powers of
    1024. ``-1`` and anything this cannot read return None, and the caller
    skips the size comparison for them.
    """
    match = _MEM_RE.match(str(value).strip())
    if match is None:
        return None
    return int(match.group(1)) * _MEM_UNITS[(match.group(2) or "b").lower()]


def _validate_memswap_limits(
    services_data: dict[str, Any],
    result: ValidationResult,
) -> None:
    """``memswap_limit`` needs ``mem_limit`` and must not be smaller than it.

    Docker refuses to create a container that has a swap limit and no memory
    limit, and one whose memory-plus-swap limit is below its memory limit.
    The reconciler would hit that error mid-deploy, so say it here.
    """
    console.header("Memory Limits")

    issues = 0
    checked = 0
    for kind in ("services", "accessories"):
        block = services_data.get(kind) or {}
        if not isinstance(block, dict):
            continue
        for name, cfg in block.items():
            if str(name).startswith("_") or not isinstance(cfg, dict):
                continue
            if cfg.get("memswap_limit") is None:
                continue
            checked += 1
            if cfg.get("mem_limit") is None:
                issues += 1
                result.fail(
                    f"{kind}.{name}: memswap_limit is set without mem_limit. "
                    f"Docker rejects a swap limit with no memory limit. "
                    f"Set mem_limit, and set memswap_limit equal to it for no swap."
                )
                continue
            mem = _parse_mem_bytes(cfg["mem_limit"])
            swap = _parse_mem_bytes(cfg["memswap_limit"])
            if mem is not None and swap is not None and swap < mem:
                issues += 1
                result.fail(
                    f"{kind}.{name}: memswap_limit ({cfg['memswap_limit']}) is "
                    f"smaller than mem_limit ({cfg['mem_limit']}). It counts "
                    f"memory plus swap, so set it equal to mem_limit for no "
                    f"swap, or larger to allow some."
                )

    if issues == 0:
        result.ok(f"Memory limits  {checked} memswap_limit setting(s) consistent with mem_limit")


def _config_file_places(
    root: Path, rel: str, files_root: Path | None
) -> list[Path]:
    """The places a ``config_files`` entry may live, in the order the deploy reads them.

    The entry is ``<name>/<from>``. The compile and the deploy take it from
    the scratch compile's ``files/<name>/<from>`` (where a file mounted from
    beside a project's ``bay.toml`` is placed, :func:`bay_cli.plan._map_files`),
    then from ``projects/<name>/<from>`` at the fleet root, then from the
    deprecated ``files/<name>/<from>``. ``bay validate`` has no scratch compile,
    so it uses the last two.
    """
    places: list[Path] = []
    if files_root is not None:
        places.append(files_root / rel)
    places.append(root / "projects" / rel)
    places.append(root / "files" / rel)
    return places


def _show_place(root: Path, files_root: Path | None, place: Path) -> str:
    """A place as the error text names it: relative to the fleet, or the scratch ``files/``."""
    if files_root is not None and place.is_relative_to(files_root):
        return f"the compile's files/{place.relative_to(files_root).as_posix()}"
    if place.is_relative_to(root):
        return place.relative_to(root).as_posix()
    return str(place)


def _validate_config_files(
    root: Path,
    services_data: dict[str, Any],
    result: ValidationResult,
    files_root: Path | None = None,
) -> None:
    """Every ``config_files`` entry must exist where the deploy reads it from.

    deploy_stack copies each entry ``<name>/<from>`` to
    ``<stack_dir>/config/<entry>``, and a service that mounts a config it
    never received starts and immediately dies. This used to be found on
    the server, mid-deploy; the default (Gatus) project shipped that way.

    The entry is looked up as :func:`_config_file_places` lists: the compile's
    files root when ``bay up`` passes one, then ``projects/<name>/<from>``
    (Bay 2.1: a file beside the project's ``bay.toml``), then the deprecated
    ``files/<name>/<from>``. The first place that has the file is enough.
    """
    console.header("Config Files")

    missing: list[str] = []
    total = 0
    for kind in ("services", "accessories"):
        entries = services_data.get(kind) or {}
        if not isinstance(entries, dict):
            continue
        for name, entry in entries.items():
            if not isinstance(entry, dict):
                continue
            config_files = entry.get("config_files")
            if not isinstance(config_files, list):
                continue
            for rel in config_files:
                total += 1
                places = _config_file_places(root, str(rel), files_root)
                if not any(p.is_file() for p in places):
                    looked = ", ".join(_show_place(root, files_root, p) for p in places)
                    missing.append(
                        f"{kind}.{name}.config_files: '{rel}' has no file at "
                        f"{looked}"
                        f" -- create it, or drop the entry"
                    )

    if missing:
        for m in missing:
            result.fail(f"Config files       {m}")
    elif total:
        result.ok(f"Config files       all {total} declared file(s) present")
    else:
        result.ok("Config files       no config_files declared")


def _validate_admin_ssh_keys(
    parsed_files: dict[str, Any],
    result: ValidationResult,
    chain: Sequence[str] | None = None,
) -> None:
    """Refuse a user in the ``ssh-access`` group with no SSH key.

    Provisioning runs the ``users`` role first, then hardening that sets
    ``PermitRootLogin no`` and ``PasswordAuthentication no``. A user whose
    ``keys`` list is empty is skipped silently by the role (it uses
    ``subelements(..., skip_missing=True)``), so the run stays green and
    the server ends up with no way in at all.
    """
    console.header("Admin Access")

    values, origin = _effective_vars(parsed_files, chain)
    users_data = values.get("users") if isinstance(values.get("users"), list) else None
    users_rel = origin.get("users", "")

    if users_data is None:
        result.warn("Admin SSH keys     no 'users' list found, skipping")
        return

    keyless: list[str] = []
    placeholders: list[str] = []
    checked = 0
    for user in users_data:
        if not isinstance(user, dict):
            continue
        groups = user.get("groups") or []
        if not isinstance(groups, list) or "ssh-access" not in groups:
            continue
        checked += 1
        keys = user.get("keys")
        cleaned = [str(k).strip() for k in keys if str(k).strip()] if isinstance(keys, list) else []
        if not cleaned:
            keyless.append(str(user.get("name", "<unnamed>")))
        elif any("change-me" in k.lower() for k in cleaned):
            placeholders.append(str(user.get("name", "<unnamed>")))

    if keyless:
        for name in keyless:
            result.fail(
                f"Admin SSH keys     {users_rel}: user '{name}' is in the "
                f"ssh-access group with no keys -- provisioning disables root "
                f"login and password auth, so this locks you out of the server"
            )
    elif placeholders:
        for name in placeholders:
            result.warn(
                f"Admin SSH keys     {users_rel}: user '{name}' still has a "
                f"placeholder SSH key -- replace CHANGE-ME before provisioning"
            )
    elif checked:
        result.ok(f"Admin SSH keys     {checked} ssh-access user(s) have keys")
    else:
        result.warn("Admin SSH keys     no user is in the ssh-access group")


#: Values that parse as a string but are not an address anyone owns. The
#: example tree ships the first one so a copied config fails loudly here
#: instead of silently at the ACME challenge.
_LETSENCRYPT_PLACEHOLDERS = ("change-me@example.com", "changeme@example.com", "you@example.com")


def _validate_letsencrypt_email(
    parsed_files: dict[str, Any],
    result: ValidationResult,
    chain: Sequence[str] | None = None,
) -> None:
    """Refuse an empty or placeholder ``letsencrypt_email``.

    Traefik uses it unconditionally for the ACME resolver -- there is no
    ``acme_enabled`` opt-out in the framework, so every routed service asks
    Let's Encrypt for a certificate on the first deploy. An empty value is
    always a broken SSL config, never a deliberate choice.
    """
    console.header("SSL Certificate")

    values, origins = _effective_vars(parsed_files or {}, chain)
    value: Any = values.get("letsencrypt_email")
    origin = origins.get("letsencrypt_email", "")

    if not origin:
        result.fail(
            "letsencrypt_email   not set in any group_vars file -- Traefik needs "
            "it for the ACME resolver, so SSL certificates will fail"
        )
        return

    text = str(value).strip() if value is not None else ""
    if not text:
        result.fail(
            f"letsencrypt_email   {origin}: empty -- Traefik needs it for the "
            f"ACME resolver, so SSL certificates will fail"
        )
        return
    if text.lower() in _LETSENCRYPT_PLACEHOLDERS:
        result.fail(
            f"letsencrypt_email   {origin}: still the placeholder {text!r} -- "
            f"replace it with an address you can receive mail on"
        )
        return
    if "@" not in text:
        result.fail(f"letsencrypt_email   {origin}: {text!r} is not an email address")
        return

    result.ok(f"letsencrypt_email   {text} ({origin})")


def run_validation(
    root: Path,
    env: str,
    *,
    bay_dir: Path | None = None,
    show_banner: bool = True,
    check_token_scope: bool = False,
    check_webhook_health: bool = False,
    use_probe_cache: bool = True,
    config_files_root: Path | None = None,
) -> ValidationResult:
    """Run all validation checks and return the result.

    This is the shared entry point used by both ``bay validate`` and
    ``bay deploy`` (pre-deploy gate).

    Args:
        root: Fleet root directory.
        env: Target environment (e.g., ``"production"``).
        bay_dir: Path to the framework checkout.  When
            ``None`` the version drift check is skipped silently (for
            unit tests that don't set up a framework directory).
        show_banner: Whether to print the Bay banner header.
        check_token_scope: When True, probe the GitHub API for each
            remote-strategy service's build.token to verify scope.
            Never runs automatically — caller must opt in.
        check_webhook_health: When True, probe GitHub webhook health for
            all build services. Never runs automatically — caller must opt in.
        use_probe_cache: When True (default) a successful git/image probe
            recorded in ``<fleet>/.bay-cache/.validate-probe-cache`` less than an hour
            ago is reused instead of re-run. Failures are never cached.
            ``bay validate --no-probe-cache`` sets this False, which re-runs
            every probe and refreshes the cache. Set ``BAY_PROBE_CACHE_DIR``
            to write the cache somewhere else, for example a scratch
            directory in a test.
        config_files_root: The ``files/`` of the scratch compile ``bay up``
            deploys from (``bay_config_files_root``). The config-files check
            looks there first. ``None`` (``bay validate``) checks
            ``projects/<name>/<from>`` and then ``files/<name>/<from>``.

    Returns:
        A ValidationResult with all checks applied.
    """
    if show_banner:
        banner_cx = Context.for_fleet_root(root, bay_dir) if bay_dir is not None else None
        console.show_banner(banner_cx, subtitle="Validate")

    result = ValidationResult()

    # 1. YAML syntax validation
    parsed = _validate_yaml_files(root, env, result)

    # 2. Inventory validation
    _validate_inventory(root, env, result)

    # 3. Schema validation (only if YAML parsed OK)
    services_data = _validate_services_schema(root, parsed, result)

    # The vars that Ansible gives the hosts of this env, per box group
    views = _env_views(root, env, parsed)

    # 3b. Identifier safety (names that reach SQL and shells)
    if services_data is not None:
        _validate_identifier_safety(services_data, result)
        _validate_reserved_names(services_data, result)
        _validate_memswap_limits(services_data, result)

    # 3c. Declared config files exist where the deploy reads them
    if services_data is not None:
        _validate_config_files(root, services_data, result, config_files_root)

    # 3d. The admin account can still get in after hardening
    for chain, _groups in views:
        _validate_admin_ssh_keys(parsed, result, chain)

    # 4. Backup configuration consistency
    if services_data is not None:
        for chain, groups in views:
            _validate_backup_config(_entries_of(services_data, groups), parsed, result, chain)

    # 5. Registry configuration
    if services_data is not None:
        _validate_registry_config(services_data, parsed, result)

    # 5b. Alert recipients
    _validate_alert_recipients(parsed, result)

    # 5c. Let's Encrypt email (Traefik has no ACME opt-out)
    for chain, _groups in views:
        _validate_letsencrypt_email(parsed, result, chain)

    # 6. Connectivity and reference checks (only if schema passed)
    if services_data is not None:
        probe_cache = ProbeCache(cache_dir_for(root), enabled=use_probe_cache)
        _validate_connectivity(root, services_data, parsed, result, probe_cache, views)

    # 6b. Every secret name the services need exists in this env's vault
    if services_data is not None:
        _validate_secret_names(root, bay_dir, env, services_data, parsed, result)

    # 7. Deprecation warnings
    _validate_deprecations(parsed, result)

    # 8. Netplan configuration
    _validate_netplan(root, env, parsed, result)

    # 8b. Headscale OIDC enrolment allowlist
    _validate_headscale_oidc(parsed, result)

    # 8c. Tailnet routes in bay.fleet.toml, and the ACL that guards their upstreams
    _validate_tailnet_routes(root, parsed, result)

    # 8c1. Wide tagOwners in the ACL policy (warn only)
    _validate_acl_tag_owners(parsed, result)

    # 8c2. The ingress box is the Headscale host
    _validate_ingress_box(root, parsed, bay_dir, result)

    # 8c3. Box names, box groups and box envs against the inventory
    _validate_box_inventory(root, result)

    # 8d. A project in the fleet that builds from source names its repo
    _validate_build_repos(root, result)

    # 8e. The fleet tailnet allowlist replaces vpn_allowed_ips from group_vars
    if services_data is not None:
        _validate_tailnet_allowlist(services_data, parsed, result)

    # 9. Token scope probe (opt-in, never runs automatically)
    if check_token_scope and services_data is not None:
        for chain, groups in views:
            vault_data, _rel = _effective_vault(parsed, chain)
            _probe_token_scope(_entries_of(services_data, groups)["services"], vault_data, result)

    # 10. Webhook health probe (opt-in, never runs automatically)
    if check_webhook_health and services_data is not None:
        _probe_webhook_health(root, env, parsed, result, bay_dir=bay_dir)

    return result


# ── Main command ─────────────────────────────────────────────────────────


def _default_env(root: Path) -> str:
    """Pick a sensible default env based on hosts/ contents.

    - If hosts/production exists, use it (covers every multi-env and
      production-default consumer).
    - Otherwise, if hosts/ has exactly one entry (file or dir), use it
      (covers single-env consumers like sandbox).
    - Fall back to "production" so the downstream error message stays
      consistent for consumers with no hosts/ at all.
    """
    hosts_dir = root / "hosts"
    if (hosts_dir / "production").exists():
        return "production"
    if hosts_dir.is_dir():
        entries = [p.name for p in hosts_dir.iterdir() if not p.name.startswith(".")]
        if len(entries) == 1:
            return entries[0]
    return "production"


def validate(
    ctx: typer.Context,
    env: str | None = typer.Option(
        None,
        "--env",
        "-e",
        help=(
            "Target environment. Defaults to 'production' if hosts/production "
            "exists, otherwise the single env under hosts/ if there is one."
        ),
    ),
    check_token_scope: bool = typer.Option(
        False,
        "--check-token-scope",
        help=(
            "Probe the GitHub API for each remote-strategy service with "
            "build.token set. Verifies the token has sufficient scope "
            "('Contents: Read' for fine-grained PATs, 'repo' for classic). "
            "Opt-in only — makes outbound HTTPS calls to api.github.com."
        ),
    ),
    check_config_age: bool = typer.Option(
        False,
        "--check-config-age",
        help=(
            "SSH to the target host and verify git_deploy config files "
            "(rebuild.sh, webhook configs) are newer than the last git_deploy "
            "run. Warns on stale configs caused by partial deploys "
            "(e.g., --tags deploy_stack without git_deploy)."
        ),
    ),
    check_webhook_health: bool = typer.Option(
        False,
        "--check-webhook-health",
        help=(
            "Check the GitHub push hook of every build container of the env, with "
            "the same rules as `bay service add-webhook --check`, and flag orphan "
            "hooks. The token comes from your gh login, else from github_admin_token "
            "in the vault; it needs read access to webhooks. "
            "Opt-in only — makes outbound HTTPS calls to api.github.com."
        ),
    ),
    region: str | None = typer.Option(
        None,
        "--region",
        "-r",
        help="Limit --check-config-age to a specific region (ansible --limit).",
    ),
    no_probe_cache: bool = typer.Option(
        False,
        "--no-probe-cache",
        help=(
            "Re-run every git and image reachability probe instead of reusing "
            "a successful result cached within the last hour. Failures are "
            "never cached, so this only matters when something that used to "
            "resolve has since disappeared."
        ),
    ),
    as_json: Annotated[
        bool,
        typer.Option("--json", help="Output structured JSON instead of human-readable text."),
    ] = False,
) -> None:
    """Validate configuration files before deploying.

    Runs automatically before every deploy; run it standalone to iterate
    on config. Checks framework version drift, YAML syntax, the services
    schema, inventory, backup/registry config, cross-references, vault
    keys, deprecations, and netplan. The GitHub probes and the remote
    config-age check are opt-in flags — they make network calls.

    Examples:

        bay validate
        bay validate --env testing
        bay validate --check-token-scope --check-webhook-health
        bay validate --check-config-age --region eu
    """
    json_out = console.want_json(as_json)
    prev_json = console.is_json_mode()
    if json_out and not prev_json:
        console.set_json_mode(True)
    try:
        cx = context_from(ctx)
        bay_dir, root = cx.framework_root, cx.fleet_root

        if env is None:
            env = _default_env(root)

        limit: str | None = None
        if region is not None:
            from bay_cli.commands.ops import resolve_region_limit

            limit = resolve_region_limit(cx, env, region)  # unknown region: refuse

        result = run_validation(
            root,
            env,
            bay_dir=bay_dir,
            check_token_scope=check_token_scope,
            check_webhook_health=check_webhook_health,
            use_probe_cache=not no_probe_cache,
        )

        # ── Optional remote config-age check ────────────────────────────────
        if check_config_age:
            _check_config_age_remote(root, env, bay_dir, result, limit=limit)

        # ── Summary ──────────────────────────────────────────────────────
        console.header("Summary")

        if json_out:
            console.emit_result(result.to_dict(), command="validate", ok=not result.failed)
            if result.total_issues:
                raise typer.Exit(code=1)
            return

        total = len(result.passed) + len(result.failed) + len(result.warnings)
        console.console.print(
            f"  {len(result.passed)} passed, "
            f"{len(result.failed)} failed, "
            f"{len(result.warnings)} warnings "
            f"({total} checks)"
        )
        console.console.print()

        if result.total_issues:
            console.error(
                f"{result.total_issues} issue{'s' if result.total_issues != 1 else ''} found. "
                "Fix the above before deploying."
            )
            raise typer.Exit(code=1)
        else:
            console.success("All validation checks passed!")
    finally:
        if json_out and not prev_json:
            console.set_json_mode(prev_json)
