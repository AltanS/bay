#!/usr/bin/env python3
"""Bay webhook receiver — validates GitHub push events and writes trigger files."""

import hashlib
import hmac
import json
import os
import re
import sys
import threading
import urllib.request
import uuid
from collections import OrderedDict
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pathspec

from bay_alert import (
    bay_alert_muted,
    bay_html_escape,
    bay_route_to_recipients,
    bay_send_telegram,
    bay_send_webhook,
)

WEBHOOK_SECRET = os.environ.get("WEBHOOK_SECRET", "")
TRIGGER_DIR = Path(os.environ.get("TRIGGER_DIR", "/triggers"))
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
HOSTNAME = os.environ.get("HOSTNAME", "unknown")
MSG_HEADER = os.environ.get("TELEGRAM_HEADER", "")
LOCAL_REGION = os.environ.get("LOCAL_REGION", "")
PEER_TIMEOUT = float(os.environ.get("WEBHOOK_PEER_TIMEOUT", "10"))
IS_BUILD_SERVER = os.environ.get("IS_BUILD_SERVER", "").lower() in ("1", "true", "yes")

# Header used to break fan-out loops. When a webhook forwards a push to a peer,
# it sets this header to "1"; the receiving peer writes its local trigger but
# must not forward again. Without this, services that run in multiple regions
# would bounce forever between peers.
FORWARD_HEADER = "X-Bay-Webhook-Forwarded"
# A peer still running the pre-1.0 receiver forwards under the old header
# name; accept it on receive so a half-upgraded fleet cannot bounce forever.
LEGACY_FORWARD_HEADER = "X-Argo-Webhook-Forwarded"  # kept-argo: dual-read, remove in a future major release

# Header sent by the build server after a successful remote build+push.
# When a deployment server receives this, it skips branch/path filtering
# and writes "pull" to the trigger file, which tells rebuild.sh to
# pull the image and restart the container (no build).
# Pull signals are inherently terminal — they are NEVER forwarded again.
PULL_SIGNAL_HEADER = "X-Bay-Pull-Signal"
# A build server still on the pre-1.0 rebuild.sh sends the old header.
LEGACY_PULL_SIGNAL_HEADER = "X-Argo-Pull-Signal"  # kept-argo: dual-read, remove in a future major release

# Line 2 of a trigger for a push that changes none of the project's build
# inputs (push_filter). rebuild.sh re-checks the diff and, when it agrees,
# tags the previous commit's image with the pushed commit instead of building.
# A rebuild.sh from before 2.5.1 reads any line 2 but "pull" as a normal push.
NO_INPUT_CHANGE = "no_input_change"

CONFIG_FILE = Path(os.environ.get("CONFIG_FILE", "/config/services.json"))
IMAGE_MAP_FILE = Path(os.environ.get("IMAGE_MAP_FILE", "/config/image-map.json"))
ALERT_WEBHOOK_URL = os.environ.get("ALERT_WEBHOOK_URL", "")
ALERT_WEBHOOK_FORMAT = os.environ.get("ALERT_WEBHOOK_FORMAT", "campfire")
ALERT_WEBHOOK_TIMEOUT = float(os.environ.get("ALERT_WEBHOOK_TIMEOUT", "10"))
ALERT_WEBHOOK_MAX_CHARS = int(os.environ.get("ALERT_WEBHOOK_MAX_CHARS", "3500"))
TELEGRAM_FAILURES_LOG = Path(
    os.environ.get("TELEGRAM_FAILURES_LOG", "/state/telegram-failures.log")
)

# Operator mutes (roles/alert_policy). The host directory holding the file is
# mounted read-only, not the file itself: Ansible replaces the file by rename,
# and a single-file bind mount would keep showing the old inode until the
# container restarted. Read at CALL time, parsed and never executed, and
# fail-open: unset, missing or malformed means no mute. See bay_alert_muted.
ALERT_POLICY_PATH = os.environ.get("ALERT_POLICY_PATH", "")


def _load_alert_routing(raw: str) -> list[dict]:
    """Parse BAY_ALERT_ROUTING, the explicit-recipient routing table.

    Rendered by deploy_stack into bay-webhook.env from the same
    bay_alert_routing filter docker-monitor uses: one entry per
    alert_recipients item, with the alert IDs it receives and its non-secret
    config. No credential is in it. Literal tokens and URLs arrive as
    BAY_RC_<n>_TOKEN / BAY_RC_<n>_URL, and headers as BAY_RC_<n>_HEADERS.

    Unset means a legacy consumer: no explicit recipients. A malformed value
    is reported and treated the same way; the legacy pair still fires.
    """
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except ValueError as e:
        print(f"[webhook] WARNING: BAY_ALERT_ROUTING is not valid JSON: {e}", flush=True)
        return []
    if not isinstance(data, list):
        print("[webhook] WARNING: BAY_ALERT_ROUTING is not a list", flush=True)
        return []
    return [entry for entry in data if isinstance(entry, dict)]


BAY_RECIPIENTS: list[dict] = _load_alert_routing(os.environ.get("BAY_ALERT_ROUTING", ""))

# Hard cap on a request body, enforced by the SERVER, not by the client's own
# Content-Length header. Without it the only bound on how much this process
# will read into memory is a number the attacker supplies. GitHub push
# payloads are orders of magnitude below 1 MiB; a fan-out peer sending more
# than this needs investigating, not a bigger cap.
MAX_BODY_BYTES = 1048576  # 1 MiB

# Replay protection. A captured request is valid forever otherwise: the HMAC
# covers the body, and the body never changes, so anyone who can record one
# delivery can force rebuilds indefinitely. Remembering the delivery IDs we
# have already acted on makes a replay a no-op — and makes GitHub's own
# retries idempotent, which they were not before.
#
# In-memory on purpose: the receiver is a single container, a restart losing
# the cache costs at most one duplicate build, and a persistent store would be
# new state to back up. 256 entries is far more than the number of deliveries
# in flight during any plausible replay window.
DELIVERY_CACHE_SIZE = 256
_delivery_seen: "OrderedDict[str, None]" = OrderedDict()
_delivery_lock = threading.Lock()


def _delivery_is_duplicate(delivery_id: str, service: str = "") -> bool:
    """True when this X-GitHub-Delivery was already accepted for this service.

    An empty/absent ID is never a duplicate: peers and hand-rolled callers do
    not always set the header, and refusing them would break fan-out.

    The key carries the service path, not the GUID alone. GitHub sends ONE
    GUID to every hook configured on a repo, so two services fed by the same
    repo receive the same GUID on two different paths. Keyed by GUID alone,
    the second path was dropped as a replay and never built.
    """
    if not delivery_id:
        return False
    key = f"{delivery_id}:{service}"
    with _delivery_lock:
        if key in _delivery_seen:
            _delivery_seen.move_to_end(key)
            return True
        _delivery_seen[key] = None
        while len(_delivery_seen) > DELIVERY_CACHE_SIZE:
            _delivery_seen.popitem(last=False)
        return False


def _delivery_forget(delivery_id: str, service: str = "") -> None:
    """Drop a replay key, so "Redeliver" on GitHub runs the delivery again.

    The key goes in before any work, so two equal deliveries in parallel give
    one trigger. It comes out again when that work failed.
    """
    with _delivery_lock:
        _delivery_seen.pop(f"{delivery_id}:{service}", None)


# Trigger writers run on the server's threads. The lock makes "is a push
# waiting?" and the write that follows one step.
_trigger_lock = threading.Lock()


def _write_trigger(service: str, text: str, *, replace: bool = True) -> bool:
    """Put a trigger file in place in one step: a reader never sees it half written.

    The text goes to a temp file first (its name does not end in `.trigger`, so
    no path unit or watchdog takes it). `replace=True` moves it over a waiting
    trigger. `replace=False` links it and returns False when one already waits.
    """
    TRIGGER_DIR.mkdir(parents=True, exist_ok=True)
    trigger_path = TRIGGER_DIR / f"{service}.trigger"
    tmp_path = TRIGGER_DIR / f".{service}.{uuid.uuid4().hex}.tmp"
    try:
        tmp_path.write_text(text)
        if replace:
            os.replace(tmp_path, trigger_path)
        else:
            try:
                os.link(tmp_path, trigger_path)
            except FileExistsError:
                return False
        return True
    finally:
        tmp_path.unlink(missing_ok=True)


def _push_waits(service: str) -> bool:
    """True when the waiting trigger of `service` is a normal push (it builds)."""
    try:
        lines = (TRIGGER_DIR / f"{service}.trigger").read_text().split("\n")
    except FileNotFoundError:
        return False
    mode = lines[1].strip() if len(lines) > 1 else ""
    # A pre-1.0 pull trigger is the single line "pull".
    return mode == "" and lines[0].strip() != "pull"


def _write_pull_trigger(service: str, text: str) -> bool:
    """Write a pull trigger, unless a normal push waits (then return False).

    Replacing that push would lose its commit: it is never built. Its build
    ends in a new pull signal, so the box still gets the image. A waiting pull
    is replaced by the newer one. A waiting `no_input_change` trigger is
    replaced too: it starts no build, so keeping it would drop this pull.
    """
    with _trigger_lock:
        if _write_trigger(service, text, replace=False):
            return True
        if _push_waits(service):
            return False
        return _write_trigger(service, text)


# Service config: {service_name: {"branch": "main", "paths": {"exclude": [...]}}}
SERVICE_CONFIG: dict[str, dict] = {}

# Image-to-services map: {"image_ref": ["svc1", "svc2", ...]}
# Used by the image-level pull signal handler to know which local containers
# to restart when a new image is pulled. Rendered at deploy time.
IMAGE_MAP: dict[str, list[str]] = {}


def _load_config() -> dict[str, dict]:
    """Load service config from JSON file, falling back to SERVICE_BRANCHES env var."""
    # Try JSON config file first
    if CONFIG_FILE.is_file():
        try:
            with CONFIG_FILE.open() as f:
                config = json.load(f)
            if isinstance(config, dict):
                print(f"[webhook] Loaded config from {CONFIG_FILE}", flush=True)
                return config
        except (json.JSONDecodeError, OSError) as e:
            print(
                f"[webhook] WARNING: Failed to load {CONFIG_FILE}: {e} "
                f"— falling back to SERVICE_BRANCHES env var",
                flush=True,
            )

    # Fall back to SERVICE_BRANCHES env var (backwards compat)
    config = {}
    for entry in os.environ.get("SERVICE_BRANCHES", "").split(","):
        entry = entry.strip()
        if ":" in entry:
            svc, branch = entry.split(":", 1)
            config[svc.strip()] = {"branch": branch.strip()}
    if config:
        print(
            f"[webhook] DEPRECATION: Using SERVICE_BRANCHES env var. "
            f"Mount a config file at {CONFIG_FILE} instead.",
            flush=True,
        )
    return config


def _load_image_map() -> dict[str, list[str]]:
    """Load image-to-services mapping from JSON file.

    Returns a dict mapping image refs to lists of local service names.
    Empty dict if the file doesn't exist (backwards compatible with
    deployments that predate image-level pull signals).
    """
    if IMAGE_MAP_FILE.is_file():
        try:
            with IMAGE_MAP_FILE.open() as f:
                data = json.load(f)
            if isinstance(data, dict):
                print(f"[webhook] Loaded image map from {IMAGE_MAP_FILE}", flush=True)
                return data
        except (json.JSONDecodeError, OSError) as e:
            print(
                f"[webhook] WARNING: Failed to load {IMAGE_MAP_FILE}: {e}",
                flush=True,
            )
    return {}


def _extract_changed_files(payload: dict) -> set[str]:
    """Aggregate all changed file paths from all commits in the push payload."""
    changed = set()
    for commit in payload.get("commits", []):
        changed.update(commit.get("added", []))
        changed.update(commit.get("removed", []))
        changed.update(commit.get("modified", []))
    return changed


def _matching(changed_files: set[str], entries: list | None) -> list[str]:
    """The changed files that equal a listed path or sit under a listed directory."""
    paths = [
        e.strip("/") for e in entries or [] if isinstance(e, str) and e.strip("/")
    ]
    if not paths:
        return []
    return sorted(
        f for f in changed_files
        if any(f == p or f.startswith(p + "/") for p in paths)
    )


def _own_config_files(changed_files: set[str], svc_config: dict) -> list[str]:
    toml_path = svc_config.get("bay_toml_path")
    own = [toml_path] if isinstance(toml_path, str) else []
    return _matching(changed_files, own + list(svc_config.get("bay_toml_files") or []))


def config_files_changed(changed_files: set[str], svc_config: dict | None) -> list[str]:
    """The pushed files that are the project's bay.toml or a file its mounts read.

    `bay_toml_path` and `bay_toml_files` come from the compiled hold keys
    (compiler.py `_hold_keys`), repo-relative. A mount `from` can be a
    directory, so a file under a listed path counts too. A push of these files
    must reach rebuild.sh, where the config-only rule and the hold guard decide
    what it does. The `watch` filter does not know them, so this check runs
    before it.

    `shared_toml_paths` are the bay.toml files of the other projects that
    build from the same repo and branch (bay_filters `bay_shared_toml_paths`).
    `bay up` pins every project of the repo at its head, so a push of one of
    them must reach rebuild.sh for this project too: its config-only rule
    gives this image the new commit tag. `push_filter` lets such a push pass
    only when it carries no code of another project.
    """
    if not svc_config or not changed_files:
        return []
    return sorted(
        set(_own_config_files(changed_files, svc_config))
        | set(_matching(changed_files, svc_config.get("shared_toml_paths")))
    )


def push_filter(changed_files: set[str], svc_config: dict | None) -> tuple[bool, str]:
    """Decide whether a (not forced, not truncated) push changes a build input.

    True: the push writes a normal trigger. False: it changes none of the
    project's build inputs, and the receiver writes a `no_input_change`
    trigger instead (`do_POST`), so rebuild.sh tags the image of the previous
    commit with the pushed one (gap 39). The reason says why either way.

    A push that changes the project's own bay.toml or a mounted file always
    passes, whatever `watch` (`paths.include`) and `ignore` (`paths.exclude`)
    say. A push that changes the bay.toml of a sibling project (same app repo
    and branch) passes when every other file it changes is also a config file
    or counts for this project's `watch`. `rebuild.sh` then sees a config-only
    push and tags the image. With sibling code outside this project's `watch`
    in the same push, it changes no input of this project. Every other push
    goes through `input_filter`.
    """
    if svc_config and changed_files:
        own = _own_config_files(changed_files, svc_config)
        shared = _matching(changed_files, svc_config.get("shared_toml_paths"))
        if own:
            return True, f"config file changed: {', '.join(sorted(set(own) | set(shared)))}"
        if shared:
            others = changed_files - set(shared)
            if not others:
                return True, f"config file changed: {', '.join(shared)}"
            ok, reason = input_filter(others, svc_config)
            if ok:
                return True, f"config file changed: {', '.join(shared)}; {reason}"
            return False, (
                f"bay.toml of another project changed with files outside the watch: {reason}"
            )
    return input_filter(changed_files, svc_config)


def _clean_dir(path) -> str:
    """A repo-relative directory without `./` and slashes at the ends; "" is the root."""
    path = (path if isinstance(path, str) else "").strip()
    while path.startswith("./"):
        path = path[2:]
    path = path.strip("/")
    return "" if path == "." else path


def input_filter(changed_files: set[str], svc_config: dict | None) -> tuple[bool, str]:
    """`should_rebuild`, with the build context as the input set when there is no `watch`.

    The receiver config carries `context` and `dockerfile` only for a project
    whose `[build]` context is narrower than the repo root and that has no
    `watch` (bay_filters `bay_build_context`). Then a file counts when it is
    under the context, or is the Dockerfile or its `<Dockerfile>.dockerignore`;
    `ignore` drops files after that. A project with neither `watch` nor a
    narrower context counts every file, as before. Same rule as
    `bay_reconcile.pushinputs`, which rebuild.sh runs to check the push itself.
    """
    cfg = svc_config or {}
    paths = cfg.get("paths")
    ctx = _clean_dir(cfg.get("context"))
    if ctx and not (paths or {}).get("include"):
        dockerfile = _clean_dir(cfg.get("dockerfile"))
        own = {dockerfile, f"{dockerfile}.dockerignore"} if dockerfile else set()
        inside = {
            f for f in changed_files
            if f == ctx or f.startswith(ctx + "/") or f in own
        }
        if not inside:
            return False, (
                f"0/{len(changed_files)} file(s) under the build context {ctx}"
            )
        if not (paths or {}).get("exclude"):
            return True, f"{len(inside)} file(s) under the build context {ctx}"
        return should_rebuild(inside, paths)
    return should_rebuild(changed_files, paths)


def should_rebuild(
    changed_files: set[str], paths_config: dict | None
) -> tuple[bool, str]:
    """Determine if a rebuild should be triggered based on changed files.

    Returns (should_rebuild, reason).

    Semantics:
    - include only: rebuild if ANY file matches an include pattern
    - exclude only: rebuild unless ALL files match exclude patterns
    - both: include first (must match), then exclude removes matches;
            rebuild if any files remain after both filters
    """
    if not paths_config:
        return True, "no path filtering configured"

    include = paths_config.get("include")
    exclude = paths_config.get("exclude")

    if not include and not exclude:
        return True, "no path filter patterns configured"

    if not changed_files:
        return False, "no files changed"

    relevant = set(changed_files)

    # Include filter: keep only files matching at least one include pattern
    if include:
        try:
            include_spec = pathspec.PathSpec.from_lines("gitignore", include)
        except Exception as e:
            print(f"[webhook] WARNING: Invalid include patterns: {e}", flush=True)
            return True, f"invalid include patterns: {e}"
        relevant = {f for f in relevant if include_spec.match_file(f)}
        if not relevant:
            return False, (
                f"0/{len(changed_files)} file(s) matched include patterns"
            )

    # Exclude filter: remove files matching any exclude pattern
    if exclude:
        try:
            exclude_spec = pathspec.PathSpec.from_lines("gitignore", exclude)
        except Exception as e:
            print(f"[webhook] WARNING: Invalid exclude patterns: {e}", flush=True)
            return True, f"invalid exclude patterns: {e}"
        relevant = {f for f in relevant if not exclude_spec.match_file(f)}

    if relevant:
        return True, f"{len(relevant)} file(s) matched after filtering"
    return False, f"all {len(changed_files)} file(s) filtered out"


def compute_routing(
    local_region: str,
    service_regions: list,
    peer_urls: dict,
    is_forwarded: bool = False,
) -> tuple[bool, list]:
    """Decide whether to write a trigger locally and which peers to forward to.

    Returns (write_local, forward_targets) where forward_targets is a list of
    (peer_region, peer_base_url) tuples. A forwarded request (is_forwarded=True)
    never fans out again — that breaks loops for services running in multiple
    regions whose peer maps reference each other.

    An empty `local_region` means the consumer is single-region (no `region`
    variable defined) — stay in legacy behaviour: always write local, never
    fan out. This keeps upgrades from v0.63.x safe for single-region consumers.
    """
    if not local_region:
        return True, []
    if not service_regions:
        service_regions = [local_region]
    write_local = local_region in service_regions
    if is_forwarded:
        return write_local, []
    forward_targets = [
        (region, url)
        for region, url in peer_urls.items()
        if region != local_region and region in service_regions
    ]
    return write_local, forward_targets


def _push_siblings(service: str) -> list[str]:
    """The other services that a push posted for ``service`` must build too.

    From the config entry's ``siblings`` (bay_filters `bay_push_siblings`):
    the extra services of the same bay.toml, same repo and branch. GitHub has
    one hook per repo, on one of them. Only names this receiver has a config
    entry for count; order kept, each name once, never ``service`` itself.
    """
    out: list[str] = []
    for name in (SERVICE_CONFIG.get(service) or {}).get("siblings") or []:
        if isinstance(name, str) and name in SERVICE_CONFIG and name != service and name not in out:
            out.append(name)
    return out


def _target_error(service: str, corr_id: str, exc: Exception) -> dict:
    """The response entry of a push target whose handling raised."""
    print(
        f"[webhook] [{corr_id}] {service}: push handling failed: "
        f"{type(exc).__name__}: {exc}",
        flush=True,
    )
    return {
        "status": "error",
        "service": service,
        "corr_id": corr_id,
        "reason": f"{type(exc).__name__}: {exc}",
    }


def format_timestamp():
    return datetime.now(timezone.utc).strftime("%b %d, %H:%M UTC")


def _record_telegram_failure(reason: str) -> None:
    """Best-effort append to the Telegram failures log — never raises.

    Observability contract Phase 1: every Telegram send failure must be
    recorded so operators can detect alert-pipeline outages. See
    docs/alerting.md and docs/build-pipeline.md.
    """
    try:
        TELEGRAM_FAILURES_LOG.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat()
        with TELEGRAM_FAILURES_LOG.open("a") as f:
            f.write(f"[{ts}] send_alert failed on {HOSTNAME}: {reason}\n")
    except OSError:
        pass


def _record_webhook_failure(reason: str) -> None:
    """Same best-effort record as Telegram, for the generic sink."""
    try:
        TELEGRAM_FAILURES_LOG.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat()
        with TELEGRAM_FAILURES_LOG.open("a") as f:
            f.write(f"[{ts}] webhook send failed on {HOSTNAME}: {reason}\n")
    except OSError:
        pass


def _record_recipient_failure(label: str, reason: str) -> None:
    """Same best-effort record, for an explicit alert_recipients entry."""
    try:
        TELEGRAM_FAILURES_LOG.parent.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat()
        with TELEGRAM_FAILURES_LOG.open("a") as f:
            f.write(f"[{ts}] recipient {label} send failed on {HOSTNAME}: {reason}\n")
    except OSError:
        pass


def send_alert(alert_id, message):
    """Fan one alert out to every configured sink (best-effort, never blocks).

    `alert_id` is the alert's registry ID from alerts/registry.yml, and must be
    a literal at every call site — tests/test_alert_registry.py enforces that,
    because the drift check scans for literals and a variable would make it
    under-report silently.

    Same order and rules as bay_notify in _notify.sh.j2 and send_alert in
    docker-monitor.py.j2:

      1. An operator mute (ALERT_POLICY_PATH) suppresses every sink, legacy
         included.
      2. The LEGACY pair (TELEGRAM_* and ALERT_WEBHOOK_URL) fires
         unconditionally, exactly as before: it never consults the registry.
      3. Each explicit recipient in BAY_RECIPIENTS whose render-time ID set
         contains alert_id gets it through its own adapter.

    See roles/alert_channel/files/bay_alert.py for the shared adapters.
    """
    try:
        if ALERT_POLICY_PATH and bay_alert_muted(alert_id, ALERT_POLICY_PATH):
            return
    except Exception as e:  # noqa: BLE001 — a broken mute check must not mute
        print(f"[webhook] alert override read failed: {e}", flush=True)

    body = MSG_HEADER + message

    def _on_telegram_error(reason: str) -> None:
        print(f"[webhook] Telegram send failed: {reason}", flush=True)
        _record_telegram_failure(reason)

    bay_send_telegram(
        body,
        TELEGRAM_BOT_TOKEN,
        TELEGRAM_CHAT_ID,
        timeout=10,
        on_error=_on_telegram_error,
    )

    def _on_webhook_error(reason: str) -> None:
        print(f"[webhook] alert webhook send failed: {reason}", flush=True)
        _record_webhook_failure(reason)

    bay_send_webhook(
        body,
        ALERT_WEBHOOK_URL,
        ALERT_WEBHOOK_FORMAT,
        timeout=ALERT_WEBHOOK_TIMEOUT,
        max_chars=ALERT_WEBHOOK_MAX_CHARS,
        on_error=_on_webhook_error,
    )

    def _on_recipient_error(label: str, reason: str) -> None:
        print(f"[webhook] alert recipient {label} send failed: {reason}", flush=True)
        _record_recipient_failure(label, reason)

    bay_route_to_recipients(
        alert_id,
        body,
        BAY_RECIPIENTS,
        os.environ,
        timeout=ALERT_WEBHOOK_TIMEOUT,
        max_chars=ALERT_WEBHOOK_MAX_CHARS,
        on_error=_on_recipient_error,
    )


class WebhookHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Health endpoint
        if self.path.rstrip("/") == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            # A count, not the names. This endpoint is unauthenticated;
            # the names are the consumer's app surface and there is no reason
            # to publish them. The count keeps it useful as a probe.
            body = json.dumps({
                "status": "ok",
                "services": len(SERVICE_CONFIG),
            })
            self.wfile.write(body.encode())
            return

        self.send_error(404, "Not found")

    def do_POST(self):
        # Parse path: /webhook/<service> or /webhook/pull-image
        parts = self.path.strip("/").split("/")
        if len(parts) != 2 or parts[0] != "webhook":
            self.send_error(404, "Not found")
            return

        target = parts[1]
        corr_id = str(uuid.uuid4())

        # ── Image-level pull signal: /webhook/pull-image ──
        # Build server POSTs here after a successful remote build+push.
        # Body contains {"image": "<image_ref>"}.
        # The handler pulls the image once, then looks up all local
        # containers using that image and writes trigger files for each.
        if target == "pull-image":
            self._handle_pull_image()
            return

        service = target
        if service not in SERVICE_CONFIG:
            self.send_error(404, f"Unknown service: {service}")
            return

        verified = self._read_verified_body(service)
        if verified is None:
            return
        body, signature_header = verified

        try:
            self._handle_service_post(service, body, signature_header, corr_id)
        except BaseException:
            _delivery_forget(self.headers.get("X-GitHub-Delivery", ""), service)
            raise

    def _handle_service_post(
        self, service: str, body: bytes, signature_header: str, corr_id: str
    ) -> None:
        """Handle one verified delivery on /webhook/<service> and respond."""
        delivery_id = self.headers.get("X-GitHub-Delivery", "")

        # ── Per-service pull signal (legacy): build server notifying for one service ──
        # Skips branch matching, path filtering, and fan-out routing.
        # Writes "pull" to the trigger file so rebuild.sh runs the pull-only path.
        if (
            self.headers.get(PULL_SIGNAL_HEADER) == "1"
            or self.headers.get(LEGACY_PULL_SIGNAL_HEADER) == "1"  # kept-argo: dual-read, remove in a future major release
        ):
            if not _write_pull_trigger(service, f"{corr_id}\npull"):
                print(
                    f"[webhook] [{corr_id}] Pull signal for {service}: a push "
                    f"trigger is waiting; kept it",
                    flush=True,
                )
                self._respond_json(200, {
                    "status": "push_waiting",
                    "service": service,
                    "corr_id": corr_id,
                })
                return

            print(
                f"[webhook] [{corr_id}] Pull signal received for {service} — "
                f"trigger written",
                flush=True,
            )
            send_alert(
                "webhook.pull_signal_received",
                "\U0001f4e6 <b>Pull signal received</b>\n\n"
                f"\u25b8 Host:       <code>{HOSTNAME}</code>\n"
                f"\u25b8 Service:    <code>{service}</code>\n"
                f"\u25b8 Time:       {format_timestamp()}\n\n"
                "Pulling new image from registry."
            )

            self._respond_json(200, {
                "status": "pull_triggered",
                "service": service,
                "corr_id": corr_id,
            })
            return

        # Parse payload
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            self.send_error(400, "Invalid JSON")
            return

        is_forwarded = (
            self.headers.get(FORWARD_HEADER) == "1"
            or self.headers.get(LEGACY_FORWARD_HEADER) == "1"  # kept-argo: dual-read, remove in a future major release
        )

        # The extra services of the same bay.toml build from this push too
        # (`siblings`, bay_filters `bay_push_siblings`). A forwarded request
        # handles its own service only: the receiver that forwarded it has
        # already handled the siblings, and fanning out again on the peer
        # would build them twice or bounce between regions.
        siblings = [] if is_forwarded else _push_siblings(service)
        if not siblings:
            response = self._push_target(
                service, payload, body, signature_header, is_forwarded, corr_id
            )
            if response["status"] == "forward_failed":
                _delivery_forget(delivery_id, service)
            self._respond_json(200, response)
            return

        # Each target runs on its own config entry with its own correlation
        # id. A failure of one target does not stop the others.
        url_failed = False
        try:
            response = self._push_target(
                service, payload, body, signature_header, is_forwarded, corr_id
            )
        except Exception as exc:  # noqa: BLE001 - the siblings must still run
            url_failed = True
            response = _target_error(service, corr_id, exc)

        results: dict[str, dict] = {}
        for sibling in siblings:
            # Same replay key as the front door (delivery and service). A
            # second hook on the sibling, with the same delivery id, then
            # finds it taken and does not build it again.
            if _delivery_is_duplicate(delivery_id, sibling):
                results[sibling] = {"status": "duplicate", "service": sibling}
                continue
            sibling_corr_id = str(uuid.uuid4())
            try:
                results[sibling] = self._push_target(
                    sibling, payload, body, signature_header, False, sibling_corr_id
                )
            except Exception as exc:  # noqa: BLE001 - the other siblings must still run
                results[sibling] = _target_error(sibling, sibling_corr_id, exc)
        response["siblings"] = results

        # "Redeliver" must reach every target that failed. It enters through the
        # URL service's key, so that one is dropped when a sibling failed too.
        failed = [
            name for name, result in results.items()
            if result.get("status") in ("error", "forward_failed")
        ]
        for name in failed:
            _delivery_forget(delivery_id, name)
        if url_failed or failed or response["status"] == "forward_failed":
            _delivery_forget(delivery_id, service)

        accepted = any(
            r.get("status") in ("triggered", "forwarded") for r in results.values()
        )
        self._respond_json(500 if url_failed and not accepted else 200, response)

    def _push_target(
        self,
        service: str,
        payload: dict,
        body: bytes,
        signature_header: str,
        is_forwarded: bool,
        corr_id: str,
    ) -> dict:
        """Handle one authenticated push for one service. Returns the response body.

        ``service`` is the service of the hook URL, or one of its siblings.
        Every check reads that service's own SERVICE_CONFIG entry: branch,
        push_filter, input_filter, regions and peer_urls. Writes the trigger,
        forwards to the peers and sends the alerts; sends no HTTP response.
        """
        svc_config = SERVICE_CONFIG[service]
        expected_branch = svc_config.get("branch", "main")

        # Branch deletion — skip entirely
        if payload.get("deleted"):
            return {
                "status": "skipped",
                "reason": "branch deleted",
                "service": service,
            }

        ref = payload.get("ref", "")
        if ref != f"refs/heads/{expected_branch}":
            return {
                "status": "ignored",
                "reason": f"push to {ref}, tracking {expected_branch}",
                "service": service,
            }

        # Safety heuristics — always rebuild for force pushes and truncated commits
        force_rebuild = False
        force_reason = ""

        if payload.get("forced"):
            force_rebuild = True
            force_reason = "force push detected, rebuilding regardless of path filters"

        commits = payload.get("commits", [])
        if len(commits) >= 20 and not force_rebuild:
            force_rebuild = True
            force_reason = "large push (20+ commits), rebuilding to be safe — file list may be incomplete"

        # Path filtering (skip if force_rebuild is set). A push of the
        # bay.toml or a mounted file passes before the filter (push_filter).
        # A push that changes no build input of this project is not skipped:
        # `bay up` pins every project of the repo at its head, so this
        # project's image needs the pushed commit's tag too (gap 39). It gets
        # a trigger with the NO_INPUT_CHANGE marker; rebuild.sh checks the
        # diff itself and tags the previous image, or builds when it finds an
        # input change after all.
        changed_files = _extract_changed_files(payload)
        mode = ""

        if not force_rebuild:
            rebuild, reason = push_filter(changed_files, svc_config)
            if not rebuild:
                mode = NO_INPUT_CHANGE
                print(
                    f"[webhook] no input change for {service}: tag only ({reason}; "
                    f"files: {sorted(changed_files)})",
                    flush=True,
                )
            elif reason.startswith("config file changed"):
                print(f"[webhook] {service}: {reason}", flush=True)
        else:
            reason = force_reason
            print(f"[webhook] {service}: {force_reason}", flush=True)

        # Decide local-write vs cross-region fan-out.
        # Build server always writes a local trigger and never does
        # region-based fan-out — rebuild.sh handles post-build fan-out
        # via pull signals after the image is built and pushed.
        if IS_BUILD_SERVER:
            write_local = True
            forward_targets = []
        else:
            service_regions = svc_config.get("regions") or [LOCAL_REGION]
            peer_urls = svc_config.get("peer_urls") or {}
            write_local, forward_targets = compute_routing(
                LOCAL_REGION, service_regions, peer_urls, is_forwarded
            )

        if not write_local and not forward_targets:
            print(
                f"[webhook] {service}: not in region {LOCAL_REGION!r} "
                f"and no peer URL configured — dropping",
                flush=True,
            )
            return {
                "status": "ignored",
                "reason": (
                    f"service not in region {LOCAL_REGION!r} and no peer URL"
                ),
                "service": service,
            }

        # Extract commit context once for notifications.
        head_commit = payload.get("head_commit", {})
        commit_sha = head_commit.get("id", "unknown")[:7]
        commit_msg = (head_commit.get("message", "") or "").split("\n")[0][:80]
        pusher = payload.get("pusher", {}).get("name", "unknown")
        repo = payload.get("repository", {}).get("full_name", "unknown")

        # Text from the payload goes into Telegram HTML: escape it, or Telegram
        # answers 400 and the alert is lost. Escape after the cut above, so an
        # entity is never split.
        commit_html = bay_html_escape(commit_msg)
        pusher_html = bay_html_escape(pusher)
        repo_html = bay_html_escape(repo)
        branch_html = bay_html_escape(expected_branch)

        if write_local and mode:
            # Tag only: no build and no recreate follow, so no alert either.
            # A trigger that is already waiting is never replaced: it is a
            # normal push (or a manual rebuild) whose build covers this one,
            # or a tag-only one that rebuild.sh checks over the same range.
            with _trigger_lock:
                written = _write_trigger(service, f"{corr_id}\n{mode}", replace=False)
            if written:
                print(
                    f"[webhook] [{corr_id}] Triggered {mode} for {service} "
                    f"(branch: {expected_branch}, files: {len(changed_files)})",
                    flush=True,
                )
            else:
                print(
                    f"[webhook] [{corr_id}] {service}: a trigger is already waiting; "
                    f"kept it, {mode} not written",
                    flush=True,
                )
        elif write_local:
            with _trigger_lock:
                _write_trigger(service, f"{corr_id}\n")

            send_alert(
                "webhook.received",
                "\U0001f514 <b>Webhook received</b>\n\n"
                f"\u25b8 Host:       <code>{HOSTNAME}</code>\n"
                f"\u25b8 Service:    <code>{service}</code>\n"
                f"\u25b8 Repo:       <code>{repo_html}</code>\n"
                f"\u25b8 Branch:     <code>{branch_html}</code>\n"
                f"\u25b8 Commit:     <code>{commit_sha}</code> {commit_html}\n"
                f"\u25b8 Pusher:     <code>{pusher_html}</code>\n"
                f"\u25b8 Time:       {format_timestamp()}"
            )
            print(
                f"[webhook] [{corr_id}] Triggered rebuild for {service} "
                f"(branch: {expected_branch}, files: {len(changed_files)})",
                flush=True,
            )

        forwarded_ok: list[str] = []
        forwarded_fail: list[str] = []
        for peer_region, peer_base_url in forward_targets:
            peer_url = f"{peer_base_url.rstrip('/')}/webhook/{service}"
            try:
                peer_req = urllib.request.Request(
                    peer_url,
                    data=body,
                    headers={
                        "Content-Type": self.headers.get(
                            "Content-Type", "application/json"
                        ),
                        "X-Hub-Signature-256": signature_header,
                        "X-GitHub-Event": self.headers.get(
                            "X-GitHub-Event", "push"
                        ),
                        "X-GitHub-Delivery": self.headers.get(
                            "X-GitHub-Delivery", ""
                        ),
                        FORWARD_HEADER: "1",
                    },
                    method="POST",
                )
                with urllib.request.urlopen(peer_req, timeout=PEER_TIMEOUT) as resp:
                    status = resp.status
                print(
                    f"[fanout] forwarded {service} to {peer_region} "
                    f"({peer_url}) — {status}",
                    flush=True,
                )
                forwarded_ok.append(peer_region)
            except Exception as exc:
                print(
                    f"[fanout] forward failed {peer_region} ({peer_url}): {exc}",
                    flush=True,
                )
                forwarded_fail.append(peer_region)
                send_alert(
                    "webhook.fanout_failed",
                    "\u26a0\ufe0f <b>Webhook fan-out failed</b>\n\n"
                    f"\u25b8 Host:       <code>{HOSTNAME}</code>\n"
                    f"\u25b8 Service:    <code>{service}</code>\n"
                    f"\u25b8 Peer:       <code>{peer_region}</code>\n"
                    f"\u25b8 URL:        <code>{bay_html_escape(peer_url)}</code>\n"
                    f"\u25b8 Error:      <code>{bay_html_escape(exc)}</code>"
                )

        if write_local:
            status = "triggered"
        elif forwarded_ok:
            status = "forwarded"
        else:
            status = "forward_failed"

        response = {
            "status": status,
            "service": service,
            "corr_id": corr_id,
            "files_changed": len(changed_files),
            "local": write_local,
            "forwarded": forwarded_ok,
            "forward_failures": forwarded_fail,
        }
        if mode:
            response["mode"] = mode
            response["reason"] = reason
        return response

    def _handle_pull_image(self):
        """Handle image-level pull signal at /webhook/pull-image.

        The build server POSTs here after a successful remote build+push
        with the image ref in the JSON body. This handler:
        1. Validates the HMAC signature
        2. Extracts the image ref from the body
        3. Looks up all local services using that image (from IMAGE_MAP)
        4. Writes "pull" trigger files for each matching service
        5. Sends a consolidated Telegram notification
        """
        corr_id = str(uuid.uuid4())

        verified = self._read_verified_body("pull-image")
        if verified is None:
            return
        body, _signature_header = verified

        try:
            self._trigger_image_pull(body, corr_id)
        except BaseException:
            _delivery_forget(self.headers.get("X-GitHub-Delivery", ""), "pull-image")
            raise

    def _trigger_image_pull(self, body: bytes, corr_id: str) -> None:
        """Write the pull triggers for one verified image signal and respond."""

        # Parse JSON body for image ref
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            self.send_error(400, "Invalid JSON body")
            return

        image_ref = payload.get("image", "")
        if not image_ref:
            self.send_error(400, "Missing 'image' field in body")
            return

        # Look up local services using this image
        local_services = IMAGE_MAP.get(image_ref, [])
        if not local_services:
            print(
                f"[webhook] Image-level pull signal for {image_ref} — "
                f"no local services use this image, ignoring",
                flush=True,
            )
            self._respond_json(200, {
                "status": "ignored",
                "reason": "no local services use this image",
                "image": image_ref,
            })
            return

        # Optional build metadata from the build server. Validated before it
        # reaches the trigger file: a newline in a value would forge extra
        # lines. Invalid or absent values are dropped (old build servers send
        # neither), and rebuild.sh then skips its revision check.
        revision = payload.get("revision", "")
        if not (isinstance(revision, str) and re.fullmatch(r"[0-9a-fA-F]{7,64}", revision)):
            revision = ""
        built_at = payload.get("built_at")
        if isinstance(built_at, bool) or not isinstance(built_at, int) or built_at < 0:
            built_at = None

        # Trigger format: corr_id, "pull", then (optional) revision, built_at.
        trigger_text = f"{corr_id}\npull"
        if revision:
            trigger_text += f"\n{revision}"
            if built_at is not None:
                trigger_text += f"\n{built_at}"

        # Write "pull" trigger for each local service
        triggered = []
        kept = []
        for svc_name in local_services:
            if _write_pull_trigger(svc_name, trigger_text):
                triggered.append(svc_name)
            else:
                kept.append(svc_name)

        print(
            f"[webhook] [{corr_id}] Image-level pull signal for {image_ref} — "
            f"triggered {len(triggered)} services: {', '.join(triggered)}",
            flush=True,
        )
        if kept:
            print(
                f"[webhook] [{corr_id}] A push trigger is waiting, kept it: "
                f"{', '.join(kept)}",
                flush=True,
            )

        if triggered:
            svc_list = ", ".join(f"<code>{s}</code>" for s in triggered)
            send_alert(
                "webhook.image_pull_signal_received",
                "\U0001f4e6 <b>Image pull signal received</b>\n\n"
                f"\u25b8 Host:       <code>{HOSTNAME}</code>\n"
                f"\u25b8 Image:      <code>{image_ref}</code>\n"
                f"\u25b8 Services:   {svc_list}\n"
                f"\u25b8 Time:       {format_timestamp()}\n\n"
                f"Pulling image and restarting {len(triggered)} container(s)."
            )

        response = {
            "status": "pull_triggered",
            "image": image_ref,
            "services": triggered,
            "corr_id": corr_id,
        }
        if kept:
            response["push_waiting"] = kept
        self._respond_json(200, response)

    def _read_verified_body(self, service: str):
        """Bounded read + HMAC check + replay check. The single front door.

        ``service`` is the path segment this delivery arrived on. It joins the
        delivery GUID in the replay key, so one GUID fanned out by GitHub to
        two hooks on one repo gets an independent first look per service.

        Returns ``(body, signature_header)`` when the request may proceed, or
        ``None`` when a response has already been sent and the caller must
        return immediately.

        Every POST handler goes through here. The push handler and the
        pull-image handler used to carry byte-for-byte copies of this preamble,
        which is exactly how a cap added in one place silently misses the other.

        Order is deliberate: the size cap runs BEFORE any read, and the replay
        check runs AFTER the signature check, so an unauthenticated caller can
        never poison the delivery cache.
        """
        raw_length = self.headers.get("Content-Length", "0")
        try:
            content_length = int(raw_length)
        except (TypeError, ValueError):
            self.send_error(400, "Invalid Content-Length")
            return None
        if content_length < 0:
            self.send_error(400, "Invalid Content-Length")
            return None
        if content_length > MAX_BODY_BYTES:
            # Refused on the header alone — nothing is read off the socket.
            self.send_error(413, "Payload too large")
            return None

        body = self.rfile.read(content_length)

        signature_header = self.headers.get("X-Hub-Signature-256")
        if not signature_header:
            self.send_error(401, "Missing signature")
            return None

        expected = "sha256=" + hmac.new(
            WEBHOOK_SECRET.encode(), body, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(expected, signature_header):
            self.send_error(403, "Invalid signature")
            return None

        delivery_id = self.headers.get("X-GitHub-Delivery", "")
        if _delivery_is_duplicate(delivery_id, service):
            print(
                f"[webhook] Duplicate delivery {delivery_id} ignored",
                flush=True,
            )
            # 200, not 4xx: GitHub retries anything that is not a success, and
            # a replay that gets a 200 and does nothing is the goal.
            self._respond_json(200, {
                "status": "duplicate",
                "delivery": delivery_id,
            })
            return None

        return body, signature_header

    def _respond_json(self, code: int, body: dict) -> None:
        """Send a JSON response."""
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(body).encode())

    def log_message(self, format, *args):
        print(f"[webhook] {args[0]}", flush=True)


def main():
    global SERVICE_CONFIG, IMAGE_MAP

    if not WEBHOOK_SECRET:
        print("ERROR: WEBHOOK_SECRET environment variable is required", file=sys.stderr)
        sys.exit(1)

    if not LOCAL_REGION:
        print(
            "[webhook] LOCAL_REGION not set — running in single-region mode "
            "(all pushes write local triggers, no cross-region fan-out). "
            "Set LOCAL_REGION in the consumer's group_vars/<region>/main.yml "
            "to enable fan-out.",
            flush=True,
        )

    SERVICE_CONFIG = _load_config()
    if not SERVICE_CONFIG:
        print("ERROR: No services configured", file=sys.stderr)
        sys.exit(1)

    IMAGE_MAP = _load_image_map()
    if IMAGE_MAP:
        print(f"Image map: {len(IMAGE_MAP)} image(s) mapped", flush=True)
        for img, svcs in IMAGE_MAP.items():
            print(f"  {img}: {', '.join(svcs)}", flush=True)

    port = int(os.environ.get("PORT", "9000"))
    server = ThreadingHTTPServer(("0.0.0.0", port), WebhookHandler)
    print(f"Webhook receiver listening on :{port}", flush=True)
    print(f"Local region: {LOCAL_REGION}", flush=True)
    print(f"Services: {', '.join(SERVICE_CONFIG.keys())}", flush=True)
    for svc_name, svc_conf in SERVICE_CONFIG.items():
        regions = svc_conf.get("regions") or []
        peers = svc_conf.get("peer_urls") or {}
        if regions:
            print(f"  {svc_name}: regions={regions} peers={list(peers)}", flush=True)
    for svc_name, svc_conf in SERVICE_CONFIG.items():
        paths = svc_conf.get("paths", {})
        if paths.get("exclude"):
            print(
                f"  {svc_name}: exclude {paths['exclude']}",
                flush=True,
            )
    server.serve_forever()


if __name__ == "__main__":
    main()
