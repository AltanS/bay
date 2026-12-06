"""Post-deploy reachability audit.

Hits every public service's `domains:` with an HTTPS GET in parallel and
reports 2xx/3xx as pass, 4xx/5xx/timeout/TLS-error as fail. Designed to
run right after `ansible-playbook` exits zero, so `bay deploy` can
bubble up user-visible outages that ansible's container-level health
doesn't catch.

Probes retry inside a wall-clock budget sized by *how* the attempt failed —
see the readiness-window comment below. A healthy service passes on attempt 1,
so a green deploy costs nothing extra.

This module is the pure-logic layer. The CLI wiring (bay healthcheck)
lives in `src/bay_cli/commands/healthcheck.py`.
"""

from __future__ import annotations

import concurrent.futures
import json
import re
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

if TYPE_CHECKING:  # pragma: no cover - typing only
    import requests

# `requests` costs ~60 ms to import and this module is on the `bay_cli.cli`
# import path (via commands/healthcheck.py). It is imported inside the two
# functions that actually issue HTTP, so `bay --help` never pays for it.
# See tests/test_cli_import_time.py.


# Connect timeout. Read timeout stays low too — a healthy service's root
# path should respond quickly; waiting 30s for a slow upstream just hides
# a slow backend.
CONNECT_TIMEOUT_S = 3.0
READ_TIMEOUT_S = 5.0

# ── Readiness windows ─────────────────────────────────────────────────
#
# A probe retries until its *budget of wall-clock* is spent, not for a fixed
# number of attempts. The budget is the number an operator can reason about
# ("a dead service is reported within ~90s") and it stays honest whether each
# attempt returns in 5ms or burns 8s on a timeout.
#
# The budget depends on WHAT the failure says, because "not listening yet" and
# "answering wrongly" are different problems and deserve different patience:
#
#   starting   — no TCP connection at all, or 502/503/504. Traefik is up and
#                has a router for the host, but the upstream is not accepting
#                connections: that is precisely the shape of a container that
#                is still booting. Gets the full startup budget.
#   definitive — the app itself answered (4xx, or a 5xx that isn't a gateway
#                error) or TLS failed. Waiting rarely changes any of these, but
#                a recreate does briefly drop the Traefik router (→ 404), so a
#                short retry is kept. This is the legacy ~10s window.
#   fatal      — the hostname does not resolve. No amount of waiting invents a
#                DNS record; retrying only burns the window for nothing.
#
# 90s is not arbitrary: it is `git_deploy_health_check_timeout`, the framework's
# existing answer to "how long may a service take to come up after a restart"
# (roles/git_deploy/defaults/main.yml, docs/build-pipeline.md). The post-deploy
# probe and rebuild.sh's health poll are asking the same question, so they use
# the same default and the same per-service override.
STARTUP_BUDGET_S = 90.0
DEFINITIVE_BUDGET_S = 10.0

# Backoff grows 2 → 4 → 8 → 10 → 10 … so a slow starter is re-probed sooner
# than the old fixed 5s (a service ready at t=3s now passes at t=2s instead of
# t=5s), while a service down for the whole window costs ~11 requests, not ~18.
RETRY_BACKOFF_S = 2.0
RETRY_BACKOFF_MAX_S = 10.0

# Belt-and-braces termination guard, not the real bound — the budget is. This
# only binds if the clock barely moves between attempts. It is a floor, not a
# ceiling: `_attempt_cap` scales it with the budget so a widened window
# (health_check_timeout: 240) can't hit the cap before it spends its time.
MAX_ATTEMPTS = 20

# Traefik answers 502/503/504 when it has a router for the host but the
# upstream refuses/never answers. 500 is deliberately NOT here: that is the
# app itself erroring, which is a definitive answer.
_STARTING_STATUSES = frozenset({502, 503, 504})


@dataclass
class CheckResult:
    service: str
    domain: str
    status: int | None  # HTTP status, or None if the request never completed
    ok: bool
    redirect_chain: list[str] = field(default_factory=list)
    error: str | None = None
    attempts: int = 1
    elapsed_ms: int = 0
    skipped: bool = False
    skip_reason: str | None = None
    probed_url: str | None = None
    gated: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "service": self.service,
            "domain": self.domain,
            "probed_url": self.probed_url,
            "status": self.status,
            "ok": self.ok,
            "redirect_chain": self.redirect_chain,
            "error": self.error,
            "attempts": self.attempts,
            "elapsed_ms": self.elapsed_ms,
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "gated": self.gated,
        }


def display_label(result: "CheckResult") -> str:
    """Operator-facing identifier for a probe result.

    Bare domain when the probed path is `/` (or unset) — preserves the
    previous layout. Full URL when `healthcheck_path` puts the probe on
    a non-root route, so operators see exactly which path was checked."""
    if result.probed_url is None:
        return result.domain
    parsed = urlparse(result.probed_url)
    if parsed.path in ("", "/"):
        return result.domain
    return result.probed_url


def readiness_note(result: CheckResult) -> str:
    """Suffix for a service that needed the retry window to come up.

    Empty for the normal case (passed on attempt 1). The window is wide enough
    (90s) to swallow a cold start silently; printing what it swallowed keeps a
    service creeping toward the ceiling visible, instead of letting it read as
    instantly-green until the day it tips over."""
    if result.attempts <= 1:
        return ""
    return f" (ready after {result.elapsed_ms / 1000:.0f}s, {result.attempts} attempts)"


def _under(path: str, route: str) -> bool:
    """True when ``path`` is ``route`` or below it on a ``/`` boundary."""
    prefix = route.rstrip("/")
    return not prefix or path == prefix or path.startswith(prefix + "/")


def _path_covered_by_public_routes(path: str, public_routes: list[str]) -> bool:
    """Return True iff `path` is publicly reachable through any route.
    Traefik matches public_routes with PathPrefix, so /foo covers /foo
    and /foo/bar but not /food."""
    for route in public_routes:
        route = route.rstrip("/") or "/"
        if path == route:
            return True
        prefix = route if route.endswith("/") else route + "/"
        if path.startswith(prefix):
            return True
    return False


def should_skip_vpn_only(service: dict[str, Any], include_vpn: bool) -> tuple[bool, str | None]:
    """Return (skip?, reason). Skip VPN-gated probes unless --include-vpn.

    A service with `access: vpn` AND `public_routes` exposes only those
    specific paths publicly. The probe target (healthcheck_path or "/")
    must be covered by one of those prefixes to be reachable from
    outside the VPN — otherwise Traefik's IPAllowList returns 403 and
    the CLI reports a false-positive failure."""
    if include_vpn:
        return False, None
    access = service.get("access")
    if access != "vpn":
        return False, None
    public_routes = service.get("public_routes") or []
    if not public_routes:
        return True, "VPN-only"
    probe_path = service.get("healthcheck_path") or "/"
    if _path_covered_by_public_routes(probe_path, public_routes):
        return False, None
    return True, "VPN-only (healthcheck_path not in public_routes)"


_GATED_REASON = "gated -- basicauth, no healthcheck_path"


def is_gated(service: dict[str, Any]) -> tuple[bool, str | None]:
    """Return (gated?, reason) for a service we cannot verify past its door.

    Traefik's basicauth answers before the request reaches the backend, so an
    unauthenticated probe of a password-protected service tells us only that
    Traefik is up. It cannot distinguish a healthy app from a dead one.

    When the service declares `healthcheck_path`, the framework carves that
    one path out of the basicauth chain (`bay_traefik_labels`), so the
    probe reaches the real backend and this returns False — a normal check,
    and a 401 there is a genuine failure meaning the labels did not apply.

    Without `healthcheck_path` there is nothing to carve out and nothing to
    learn. That is reported as `gated`: never a pass, never a failure, and
    never silent. The fix is to declare the path, and the reason says so."""
    mw = service.get("middleware") or {}
    if "basic_auth" not in mw:
        return False, None
    if service.get("healthcheck_path"):
        return False, None
    return True, _GATED_REASON


# requests folds DNS failure into ConnectionError, so the only way to tell
# "host does not exist" from "host refused the connection" is the wrapped
# resolver message. Matching is deliberately one-way safe: an unrecognised
# message falls through to the *retrying* classification, so a new libc
# wording costs a wasted wait, never a false FAIL.
_DNS_FAILURE_MARKERS = (
    "name or service not known",
    "nodename nor servname",
    "temporary failure in name resolution",
    "no address associated with hostname",
    "nameresolutionerror",
    "getaddrinfo failed",
)


def _check_once(url: str, *, session: requests.Session) -> tuple[int | None, list[str], str | None]:
    """Single HTTP GET attempt. Returns (status, redirect_chain, error).
    Status is None only if no response was received.

    Error strings carry a stable `<kind>: <detail>` prefix — `classify_failure`
    matches on it, and the CLI renders `error.split(":")[0]` as the badge."""
    from requests.exceptions import (
        ConnectionError as RequestsConnectionError,
        RequestException,
        SSLError,
        Timeout,
    )

    try:
        resp = session.get(
            url,
            timeout=(CONNECT_TIMEOUT_S, READ_TIMEOUT_S),
            allow_redirects=True,
        )
        chain = [h.url for h in resp.history] + ([] if not resp.history else [resp.url])
        return resp.status_code, chain, None
    except Timeout:
        return None, [], "timeout"
    except SSLError as e:
        return None, [], f"TLS error: {e}"
    except RequestsConnectionError as e:
        text = str(e).lower()
        if any(marker in text for marker in _DNS_FAILURE_MARKERS):
            return None, [], f"DNS failure: {e}"
        return None, [], f"connection refused: {e}"
    except RequestException as e:
        return None, [], f"request error: {e}"


def classify_failure(status: int | None, error: str | None) -> str:
    """Bucket a failed attempt into `starting` / `definitive` / `fatal`.

    Only ever called on a non-2xx/3xx outcome. See the readiness-window
    comment at the top of this module for why each bucket exists."""
    if status is not None:
        return "starting" if status in _STARTING_STATUSES else "definitive"
    kind = (error or "").split(":", 1)[0].strip().lower()
    if kind == "dns failure":
        return "fatal"
    if kind in ("timeout", "connection refused"):
        return "starting"
    # "TLS error", "request error", and anything unforeseen: the connection got
    # far enough to fail in a specific way, so give it the short window only.
    return "definitive"


def _backoff_for(attempt: int) -> float:
    """Sleep before attempt N+1. Doubles from RETRY_BACKOFF_S, capped."""
    return min(RETRY_BACKOFF_S * (2 ** (attempt - 1)), RETRY_BACKOFF_MAX_S)


def _attempt_cap(startup_budget_s: float) -> int:
    """Hard attempt ceiling for one probe.

    Sized to stay comfortably above the number of attempts the elapsed-time
    budget can actually fund (budget / max backoff), so it never truncates a
    legitimate wait — it exists only so the loop is provably finite."""
    return MAX_ATTEMPTS + int(max(startup_budget_s, 0.0) / RETRY_BACKOFF_MAX_S)


def check_domain(
    service_name: str,
    domain: str,
    path: str = "/",
    *,
    startup_budget_s: float = STARTUP_BUDGET_S,
) -> CheckResult:
    """Probe a single domain with retry. Pass = last attempt returned 2xx/3xx.

    `path` is appended verbatim to `https://{domain}` — it must already start
    with a slash (the schema enforces `^/.+` for `healthcheck_path`).

    Retries are bounded by elapsed wall-clock, and the bound depends on how the
    attempt failed: `startup_budget_s` for a still-booting upstream, a fixed
    ~10s for a definitive answer, none at all for an unresolvable host. A
    healthy service returns on attempt 1 and costs nothing extra."""
    url = f"https://{domain}{path}"
    start = time.monotonic()
    import requests

    session = requests.Session()
    # A vanilla User-Agent avoids triggering WAF rules on some services.
    session.headers["User-Agent"] = "bay-healthcheck/1.0"

    status: int | None = None
    chain: list[str] = []
    error: str | None = None
    attempts = 0

    for attempt in range(1, _attempt_cap(startup_budget_s) + 1):
        attempts = attempt
        status, chain, error = _check_once(url, session=session)
        if status is not None and 200 <= status < 400:
            break
        kind = classify_failure(status, error)
        if kind == "fatal":
            break
        # Re-read the budget every attempt: a probe that starts as
        # "connection refused" and later gets a 404 has stopped being a
        # cold start, and the shorter window then applies retroactively.
        budget = startup_budget_s if kind == "starting" else DEFINITIVE_BUDGET_S
        backoff = _backoff_for(attempt)
        if (time.monotonic() - start) + backoff >= budget:
            break
        time.sleep(backoff)

    elapsed_ms = int((time.monotonic() - start) * 1000)
    ok = status is not None and 200 <= status < 400
    return CheckResult(
        service=service_name,
        domain=domain,
        status=status,
        ok=ok,
        redirect_chain=chain,
        error=error,
        attempts=attempts,
        elapsed_ms=elapsed_ms,
        probed_url=url,
    )


# `{{ domain_base }}` is the documented multi-region idiom (services.yml tells
# operators to use it, with the value set per-region in group_vars/<region>/
# main.yml). But healthcheck parses services.yml as plain YAML — nothing here
# renders Jinja — so the template used to reach `check_domain` verbatim and get
# probed as `https://status.{{ domain_base }}/`, a guaranteed DNS failure
# reported as a red. Substitution is a literal regex ON PURPOSE: standing up a
# Jinja2 Environment to resolve these would drag in the filter-shadowing
# footgun (ansible's `default` shadows Jinja's and returns empty) for no gain.
#
# ANY per-region variable is resolved, not just domain_base. Hardcoding the one
# name meant a consumer who introduced a second per-region domain variable got
# its endpoints silently skipped: a consumer added `domain_base_next` for the
# domain migration, and `status.{{ domain_base_next }}` — a real, live,
# public endpoint — reported "unresolved template" on every deploy instead of
# being probed. A skipped check reads like a passing one at a glance, which is
# the worst way for a health probe to fail.
_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z_][A-Za-z0-9_]*)\s*\}\}")
_UNRENDERED_RE = re.compile(r"\{\{")

_UNRESOLVED_REASON = "unresolved template in domain"


def expand_domain(
    domain: str,
    svc_regions: list[str] | None,
    region_vars: dict[str, dict[str, str]],
) -> list[str]:
    """Expand `{{ var }}` references into one domain per applicable region.

    A domain that references no variable comes back unchanged — it must never
    be duplicated just because the service spans regions. A service with no
    `regions:` key deploys everywhere (docs/services.md), so it expands across
    every region that defines the variables it needs.

    A region that cannot resolve every reference in the domain is skipped, so a
    variable defined for `eu` but not `na` yields the eu domain rather than a
    half-substituted string. Anything still templated is returned as-is and
    caught by the caller's unresolved-template backstop, which skips rather
    than probes it.
    """
    names = set(_TEMPLATE_VAR_RE.findall(domain))
    if not names:
        return [domain]

    regions = list(svc_regions) if svc_regions else list(region_vars)
    expanded: list[str] = []
    for region in regions:
        values = region_vars.get(region)
        if not values or not names.issubset(values):
            continue
        candidate = _TEMPLATE_VAR_RE.sub(lambda m, vals=values: vals[m.group(1)], domain)
        if candidate not in expanded:
            expanded.append(candidate)
    return expanded or [domain]


TAILNET_HOST_REASON = "tailnet-only host; not probed from the public side"


def _collect_targets(
    services: dict[str, Any],
    include_vpn: bool,
    only: str | None = None,
    region_vars: dict[str, dict[str, str]] | None = None,
) -> list[tuple[str, str, str, bool, str | None]]:
    """Flatten services.yml into (service_name, domain, path, should_skip, skip_reason) tuples.

    `path` defaults to `/` when the service has no `healthcheck_path` set —
    preserving the previous behaviour. When set, it's the operator-declared
    route that exercises the dynamic backend."""
    rvars = region_vars or {}
    targets: list[tuple[str, str, str, bool, str | None]] = []
    for name, svc in services.items():
        if only is not None and name != only:
            continue
        if not isinstance(svc, dict):
            continue
        domains = svc.get("domains") or []
        if not domains:
            continue
        path = svc.get("healthcheck_path") or "/"
        route = svc.get("path")
        if route and not _under(path, str(route)):
            # A service routed by path on the main domain: only paths under
            # its own reach it through the route; others reach the main one.
            path = str(route)
        skip, reason = should_skip_vpn_only(svc, include_vpn)
        # A gated service is not probed at all. We already know the answer is
        # 401 and that it means nothing, so spending the retry budget to
        # rediscover that on every deploy would be pure cost.
        if not skip:
            gated, gated_reason = is_gated(svc)
            if gated:
                skip, reason = True, gated_reason
        regions = svc.get("regions")
        for domain in domains:
            for candidate in expand_domain(domain, regions, rvars):
                # Backstop: a typo, or a region that defines none of the
                # referenced variables, still arrives here templated.
                # Skipping keeps a config defect visible without inventing a
                # network failure for a hostname that never existed.
                if _UNRENDERED_RE.search(candidate):
                    targets.append((name, candidate, path, True, _UNRESOLVED_REASON))
                    continue
                targets.append((name, candidate, path, skip, reason))
        # A tailnet-only host (bay.toml tailnet_hosts) has no router on the
        # public listener: probed from here it is Traefik's 404 by design. It
        # is listed as skipped, never probed, with or without --include-vpn.
        for host in svc.get("tailnet_domains") or []:
            targets.append((name, str(host), path, True, TAILNET_HOST_REASON))
    return targets


def startup_budget_for(service: dict[str, Any]) -> float:
    """Per-service readiness budget for the URL probe.

    Reuses `health_check_timeout` — the same services.yml knob rebuild.sh uses
    for its post-restart health poll (docs/build-pipeline.md). A service that
    declares 180 there because it is JVM/DB-warmup heavy is exactly the service
    whose URL needs more than 90s after a recreate, so a second, near-homonym
    key (`healthcheck_timeout`) would be a permanent typo trap for no gain.

    The override can only WIDEN the window. A consumer that set a *small* value
    for rebuild.sh's rollback poll must not silently make the post-deploy probe
    stricter than the framework default — that would re-introduce exactly the
    false-positive this budget exists to prevent."""
    raw = service.get("health_check_timeout")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return STARTUP_BUDGET_S
    return max(STARTUP_BUDGET_S, float(raw))


def run_healthcheck(
    services: dict[str, Any],
    *,
    include_vpn: bool = False,
    only: str | None = None,
    max_workers: int = 16,
    region_vars: dict[str, dict[str, str]] | None = None,
) -> list[CheckResult]:
    """Run the healthcheck in parallel. Returns one CheckResult per
    (service, domain) pair, in the order targets were collected.

    `region_vars` maps region -> its group_vars scalars
    (StackConfig.resolve_region_vars); without it, templated domains can't
    resolve and are skipped rather than probed.
    """
    targets = _collect_targets(
        services, include_vpn=include_vpn, only=only, region_vars=region_vars
    )
    if not targets:
        return []

    to_check = [(name, domain, path) for (name, domain, path, skip, _) in targets if not skip]

    budgets = {
        name: startup_budget_for(svc)
        for name, svc in services.items()
        if isinstance(svc, dict)
    }

    probe_by_domain: dict[tuple[str, str], CheckResult] = {}
    if to_check:
        with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
            futures = {
                pool.submit(
                    check_domain,
                    name,
                    domain,
                    path,
                    startup_budget_s=budgets.get(name, STARTUP_BUDGET_S),
                ): (name, domain)
                for name, domain, path in to_check
            }
            for fut in concurrent.futures.as_completed(futures):
                name, domain = futures[fut]
                probe_by_domain[(name, domain)] = fut.result()

    # Rebuild in original target order so output is deterministic.
    out: list[CheckResult] = []
    for name, domain, _path, skip, reason in targets:
        if skip:
            out.append(
                CheckResult(
                    service=name,
                    domain=domain,
                    status=None,
                    ok=True,
                    skipped=True,
                    skip_reason=reason,
                    gated=(reason == _GATED_REASON),
                )
            )
        else:
            out.append(probe_by_domain[(name, domain)])
    return out


_LABEL_MIN_WIDTH = 40


def _render_table(results: list[CheckResult], *, indent: str = "  ") -> None:
    """The per-probe lines. Shared by the flat and the grouped output so the
    two can never drift apart the way the two commands once did."""
    from bay_cli import console

    labels = [display_label(r) for r in results]
    width = max([_LABEL_MIN_WIDTH, *(len(s) for s in labels)]) if labels else _LABEL_MIN_WIDTH

    for r, label in zip(results, labels, strict=True):
        padded = f"{label:<{width}s}"
        if r.gated:
            # Not a pass. Traefik answered; the app was never reached.
            console.warning(f"{indent}{padded} {'--':14s} [gated] {r.skip_reason}")
        elif r.skipped:
            console.info(f"{indent}{padded} (skipped -- {r.skip_reason})")
        elif r.ok:
            status = f"{r.status} OK" if r.status is not None else "OK"
            console.success(f"{indent}{padded} {status:14s} [pass]{readiness_note(r)}")
        else:
            tag = (r.error.split(":")[0] if r.error else str(r.status))[:24]
            console.error(f"{indent}{padded} {tag:14s} [FAIL]")


def _render_totals(results: list[CheckResult]) -> dict[str, int]:
    from bay_cli import console

    summary = summarize(results)
    console.console.print()
    console.console.print(
        f"  {summary['total']} checks: {summary['passed']} passed, "
        f"{summary['failed']} failed, {summary['gated']} gated, "
        f"{summary['skipped']} skipped"
    )
    return summary


def _render_failures(results: list[CheckResult], *, headline: str, summary: dict[str, int]) -> None:
    from bay_cli import console

    console.console.print()
    n = summary["failed_services"]
    console.warning(f"{n} service{'' if n == 1 else 's'} failed. {headline}")
    for r in results:
        if r.ok or r.skipped:
            continue
        what = f"HTTP {r.status}" if r.status is not None else (r.error or "unknown error")
        console.console.print(f"  [red]x[/red] {display_label(r)}  {what}")
        console.console.print(
            f"    -> Run: [cyan]ssh debugbot@<host> \"docker logs {r.service} --tail 50\"[/cyan]"
        )


def render_results(
    results: list[CheckResult],
    *,
    headline: str,
    touched: set[str] | None = None,
) -> None:
    """Print the probe table, the totals line and the failure block.

    ONE renderer, deliberately. `bay healthcheck` and the post-deploy
    summary used to keep separate copies of this loop, and they had already
    drifted apart on glyphs and on the wording of the headline — so the same
    fleet could be described two different ways depending on which command
    the operator happened to run. `headline` is the only intended difference.

    Every number printed here carries its unit, because the totals line is
    domain-grained and the headline is service-grained. A bare number next to
    another bare number of a different kind is how an operator misreads a
    summary at 2am.

    `touched` names the services THIS deploy changed, or is None when there is
    nothing to attribute against — then the output is flat, exactly as before.

    Note what grouping does NOT do: it never narrows the probe set. Probing
    only the touched containers was the obvious design and it is wrong. A
    deploy can break something it never touched — an accessory recreated under
    a NoOp app, a Traefik config change, a link moving — and hiding those is a
    worse failure than the noise this started from."""
    if touched is not None:
        _render_grouped(results, headline=headline, touched=touched)
        return

    _render_table(results)
    summary = _render_totals(results)
    if summary["failed"]:
        _render_failures(results, headline=headline, summary=summary)


def _render_grouped(
    results: list[CheckResult], *, headline: str, touched: set[str]
) -> None:
    """Attributed output: this deploy's services first, everything else after.

    The headline and the outage warning are driven by the touched group only.
    That is the whole point — an operator reading a deploy summary is asking
    "did I break something", and a service this deploy never went near cannot
    answer that question."""
    from bay_cli import console

    mine = [r for r in results if r.service in touched]
    theirs = [r for r in results if r.service not in touched]

    if mine:
        console.console.print("  Changed by this deploy")
        _render_table(mine, indent="    ")
    else:
        # Distinct from "no report": the reconciler ran and every container
        # already matched, so nothing here is this deploy's doing.
        console.info("  This deploy changed no containers.")

    if theirs:
        # Collapse a green untouched group only when there is a touched group
        # to contrast it against. A deploy that changed nothing puts EVERY
        # service in this group, and collapsing then leaves the operator with
        # no table at all — strictly less than they saw before grouping.
        other_summary = summarize(theirs)
        if other_summary["failed"] or not mine:
            console.console.print()
            console.console.print("  Not part of this deploy")
            _render_table(theirs, indent="    ")
        else:
            console.console.print()
            console.info(
                f"  Not part of this deploy: {len(theirs)} check"
                f"{'' if len(theirs) == 1 else 's'}, none failing."
            )

    _render_totals(results)

    mine_summary = summarize(mine)
    if mine_summary["failed"]:
        _render_failures(mine, headline=headline, summary=mine_summary)

    if theirs:
        stale = summarize(theirs)
        if stale["failed"]:
            console.console.print()
            n = stale["failed_services"]
            console.warning(
                f"{n} other service{'' if n == 1 else 's'} also failing."
            )
            console.info("  Pre-existing or collateral, not this deploy.")
            for r in theirs:
                if r.ok or r.skipped:
                    continue
                what = (
                    f"HTTP {r.status}" if r.status is not None
                    else (r.error or "unknown error")
                )
                console.console.print(f"  [red]x[/red] {display_label(r)}  {what}")


# ── Which services did THIS deploy touch? ─────────────────────────────
# The reconciler already knows. It computes the exact list, prints it into an
# Ansible `debug` message, and that is where the knowledge used to die: the
# playbook's stdout goes straight to the terminal (runner.py hands over the
# fd), so there is nothing for the CLI to parse. So the reconciler also writes
# its report to a control-node file, one per host and per reconcile pass
# (``<host>.<pass>.json``), and this reads them all back and merges them. A run
# can reconcile a host several times (the narrow headscale, tailnet-identity and
# webhook passes, then deploy_stack); the touched set is the union.
#
# Absence is normal, not an error. `--check`, a tags-filtered run, an older
# framework on the server: all produce no report, and the caller then prints
# today's ungrouped summary. Returning None for "no report" is deliberately
# NOT the same as returning an empty set, which means "the deploy ran and
# touched nothing".

REPORT_DIRNAME = ".reconcile-report"
#: Extra var that points the reconciler's report hand-off at a directory
#: (roles/container_lifecycle/tasks/reconcile.yml). Without it the playbook
#: falls back to ``<playbook_dir>/.reconcile-report``, inside the framework
#: checkout, so every CLI deploy passes one.
REPORT_DIR_VAR = "bay_reconciler_report_dir"

# Every action but NoOp mutates the container.
_UNTOUCHED_KINDS = {"NoOp"}


def purge_reconcile_reports(bay_dir: Path) -> None:
    """Delete last run's reports. Called BEFORE the playbook, so a report that
    is present afterwards can only be this run's. Without this a tags-filtered
    or failed deploy would silently inherit the previous run's touched list."""
    report_dir = bay_dir / REPORT_DIRNAME
    try:
        for f in report_dir.glob("*.json"):
            f.unlink(missing_ok=True)
    except OSError:
        pass


def new_report_dir() -> Path:
    """A fresh, empty report directory outside every working tree.

    ``tempfile.mkdtemp`` (mode 0700, under the system temp dir). The caller
    removes it when the deploy is done. Fresh means a report found in it can
    only be this run's.
    """
    return Path(tempfile.mkdtemp(prefix="bay-reconcile-report-"))


def report_dir_vars(report_dir: Path) -> list[str]:
    """The ``-e`` arguments that send the reconciler's report to ``report_dir``."""
    return ["-e", json.dumps({REPORT_DIR_VAR: str(report_dir)})]


def read_touched_services(bay_dir: Path, *, report_dir: Path | None = None) -> set[str] | None:
    """Names of the services this deploy changed, merged across hosts.

    ``report_dir`` is the directory the deploy was told to write to
    (:func:`report_dir_vars`); without it, ``<bay_dir>/.reconcile-report``.

    None means the result cannot be known: no report was written at all, or a
    report file is unreadable (it may hold a recreate, so a smaller set would be
    a false statement). An empty set means every reconcile pass ran and every
    container was already correct."""
    report_dir = report_dir if report_dir is not None else bay_dir / REPORT_DIRNAME
    try:
        files = sorted(report_dir.glob("*.json"))
    except OSError:
        return None
    if not files:
        return None

    touched: set[str] = set()
    for f in files:
        try:
            data = json.loads(f.read_text())
        except (OSError, ValueError):
            # A truncated or unreadable file is not a reason to fail a deploy
            # that already succeeded. But what it held is unknown, and a
            # smaller set would claim containers were not touched. Say nothing.
            return None
        if not isinstance(data, dict):
            return None
        for entry in data.get("results") or []:
            kind = entry.get("kind")
            name = entry.get("name")
            if name and kind not in _UNTOUCHED_KINDS:
                touched.add(name)
    return touched


def summarize(results: list[CheckResult]) -> dict[str, int]:
    """Counts for the operator-facing summary.

    `total`, `passed`, `failed`, `skipped` and `gated` are DOMAIN-grained —
    one service with two domains contributes two. They partition the results:
    passed + failed + skipped + gated == total.

    `failed_services` is the only SERVICE-grained figure, and it exists because
    the headline sentence says "service(s)". Counting probe targets there
    reported one two-domain service as two failures. `failed` keeps
    its per-target meaning because it is part of the `--json` payload."""
    total = len(results)
    gated = sum(1 for r in results if r.gated)
    skipped = sum(1 for r in results if r.skipped and not r.gated)
    passed = sum(1 for r in results if r.ok and not r.skipped)
    failed = sum(1 for r in results if not r.ok)
    failed_services = len({r.service for r in results if not r.ok})
    return {
        "total": total,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "gated": gated,
        "failed_services": failed_services,
    }
