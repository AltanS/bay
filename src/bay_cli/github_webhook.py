"""GitHub webhook helpers for the three hook verbs.

``bay service add-webhook``, ``bay validate --check-webhook-health`` and
``bay service prune-webhooks`` share this module: the GitHub token source,
the API calls, the hook targets of a project and the orphan rule.

Token values are NEVER included in any log or error message: only the name
of their source (the gh login, or the vault key github_admin_token).
"""

from __future__ import annotations

import dataclasses
import re
from typing import Any

import requests

# ── Repo URL parser ───────────────────────────────────────────────────────

#: ``<owner>/<name>``: a name may hold dots (``example.com``, ``.github``); ``.git`` is cut.
_OWNER_NAME = r"([^/:@?#\s]+)/([^/?#\s]+?)(?:\.git)?/?"
#: The user part of an ``https://user:token@`` URL is matched and never captured.
_HTTPS_RE = re.compile(rf"https?://(?:[^/@\s]+@)?github\.com/{_OWNER_NAME}")
_SSH_RE = re.compile(rf"git@github\.com:{_OWNER_NAME}")
_SSH_URL_RE = re.compile(rf"ssh://(?:[^/@\s]+@)?(?:ssh\.)?github\.com(?::\d+)?/{_OWNER_NAME}")
#: Not a repo name, and a path step in an API URL.
_NOT_A_NAME = (".", "..", ".git")


def parse_repo_owner_name(repo_url: str) -> tuple[str, str] | None:
    """Parse a GitHub repo URL into (owner, name).

    Handles:
    - https://github.com/Org/repo.git
    - https://github.com/Org/repo
    - git@github.com:Org/repo.git
    - git@github.com:Org/repo
    - ssh://git@github.com/Org/repo.git (with or without a port)

    A name with a dot (``Org/example.com``) is a name. A user or token in the URL
    is not in the result. Returns None for non-github.com URLs, for a URL with
    more path parts (``/tree/main``) and for unparseable inputs.
    """
    if not repo_url:
        return None
    url = repo_url.strip()
    m = _HTTPS_RE.fullmatch(url) or _SSH_RE.fullmatch(url) or _SSH_URL_RE.fullmatch(url)
    if not m or m.group(1) in _NOT_A_NAME or m.group(2) in _NOT_A_NAME:
        return None
    return m.group(1), m.group(2)


# ── Probe result ──────────────────────────────────────────────────────────


@dataclasses.dataclass
class ProbeResult:
    """One line of the health check of ``bay validate --check-webhook-health``."""

    service: str
    status: str   # "ok" | "fail" | "warn" | "note"
    message: str


def _normalise_url(url: str) -> str:
    """Strip trailing slash and lowercase for comparison."""
    return url.rstrip("/").lower()


# ── Extra services of one bay.toml ────────────────────────────────────────


def push_sibling_groups(services: dict[str, Any]) -> list[list[str]]:
    """The groups of services that one push builds together, two or more each.

    Same rule as ``bay_push_siblings`` in filter_plugins/bay_filters.py, which
    writes ``siblings`` into the webhook receiver's config: a ``build`` with
    the same repo and branch (default ``main``), the same project (the same
    non-empty ``bay_toml_path``, or else the same non-empty ``bay_project``),
    and no ``shared_from``. The receiver fans a push posted for any member out
    to the others, so the group needs one GitHub hook, on any member. A
    local alias (``bay_push_siblings`` leaves it out of the fan-out, as the
    alias fan-out of rebuild.sh reaches it) is still a member: a hook on it
    builds its primary and the rest. Each group is sorted; the groups are
    sorted by their first name.
    """
    groups: dict[tuple[str, ...], list[str]] = {}
    for name, svc in (services or {}).items():
        build = svc.get("build") if isinstance(svc, dict) else None
        if not isinstance(build, dict) or build.get("shared_from"):
            continue
        repo = str(build.get("repo") or "")
        path = str(build.get("bay_toml_path") or "")
        project = str(build.get("bay_project") or "")
        which = ("toml", path) if path else ("project", project) if project else None
        if not repo or which is None:
            continue
        key = (repo, str(build.get("branch", "main")), *which)
        groups.setdefault(key, []).append(str(name))
    return sorted(sorted(g) for g in groups.values() if len(g) > 1)


# ── Orphan detection ──────────────────────────────────────────────────────

_HOOK_PATH_RE = re.compile(r"/webhook/([^/?#]+)/?$")


def fleet_webhook_domains(fleet_doc: dict[str, Any]) -> list[str]:
    """Every webhook domain of the fleet: ``[webhook] domain`` and each box ``webhook_domain``.

    Empty when the fleet has no ``[webhook]`` table (no box runs a receiver).
    A Jinja value is left out: Bay cannot tell its host name.
    """
    hook = fleet_doc.get("webhook")
    if not isinstance(hook, dict) or not hook.get("domain"):
        return []
    found = [str(hook["domain"])]
    for _name, box in sorted((fleet_doc.get("boxes") or {}).items()):
        if isinstance(box, dict) and box.get("webhook_domain"):
            found.append(str(box["webhook_domain"]))
    out: list[str] = []
    for domain in found:
        norm = domain.rstrip("/").lower()
        if "{{" not in norm and norm not in out:
            out.append(norm)
    return out


def bay_hook_name(url: str, domains: list[str]) -> str | None:
    """The ``<name>`` of ``https://<domain>/webhook/<name>`` when the host is a fleet domain.

    None for any other URL: another host (a foreign fleet, Slack, a CI), or
    another path. The host must be the domain itself, not a name that only
    holds it.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(str(url).strip())
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme.lower() not in ("https", "http") or host not in domains:
        return None
    match = _HOOK_PATH_RE.fullmatch(parts.path) if parts.path else None
    if match is None or parts.query or parts.fragment:
        return None
    return match.group(1)


def claimed_urls(targets: list[HookTarget]) -> set[str]:
    """The payload URLs that the hook targets claim: one per member of each target."""
    return {_normalise_url(t.url(m)) for t in targets for m in t.members}


def find_orphan_hooks(
    hooks: list[dict[str, Any]],
    domains: list[str],
    claimed: set[str],
    keep_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    """The hooks of a repo that are Bay hooks of this fleet and that no hook target claims.

    An orphan is a hook whose URL is ``https://<domain>/webhook/<name>`` with
    ``<domain>`` one of ``domains`` (every webhook domain of the fleet), and
    whose URL is not in ``claimed`` (:func:`claimed_urls` of every hook
    target of the fleet). A hook under any other domain is never an orphan:
    it may belong to another fleet. ``keep_names`` are containers whose
    hook Bay cannot judge (a Jinja build strategy); their hooks are kept.
    """
    keep = keep_names or set()
    out: list[dict[str, Any]] = []
    for hook in hooks:
        url = str((hook.get("config") or {}).get("url", ""))
        name = bay_hook_name(url, domains)
        if name is None or name in keep or _normalise_url(url) in claimed:
            continue
        out.append(hook)
    return out


# ── The GitHub token (2.28.0) ─────────────────────────────────────────────
#
# Bay reads the token from the local gh login first, so the token stays on
# the operator machine. Else it reads github_admin_token from the vault.
# Bay never stores it: the value goes only into the Authorization header of
# a call to https://api.github.com. It is never written to a file, a log, an
# error text, the JSON output, a command line or a child's environment.

#: The one gh call: the token of the gh login for github.com, on stdout.
GH_TOKEN_ARGS = ("gh", "auth", "token", "--hostname", "github.com")
GH_TIMEOUT = 10

SOURCE_GH = "gh"
SOURCE_VAULT = "vault"
SOURCE_LABELS = {SOURCE_GH: "gh login", SOURCE_VAULT: "vault github_admin_token"}

WRITE_ACCESS_HINT = (
    "The token needs write access to the webhooks of the repo: a classic token needs the "
    "scope repo or admin:repo_hook, a fine-grained token needs the repository permission "
    "Webhooks: Read and write."
)
READ_ACCESS_HINT = (
    "The token needs read access to the webhooks of the repo: a classic token needs the "
    "scope repo or admin:repo_hook, a fine-grained token needs the repository permission "
    "Webhooks: Read."
)


def access_hint(need: str) -> str:
    return WRITE_ACCESS_HINT if need == "write" else READ_ACCESS_HINT


@dataclasses.dataclass(frozen=True)
class GitHubToken:
    """A GitHub token and where it came from. Its repr never shows the value."""

    value: str = dataclasses.field(repr=False)
    #: ``gh`` or ``vault``.
    source: str

    @property
    def label(self) -> str:
        """``gh login`` or ``vault github_admin_token``: what the output names."""
        return SOURCE_LABELS[self.source]

    def __str__(self) -> str:
        return self.label


def _default_run(*args: Any, **kwargs: Any) -> Any:
    import subprocess

    return subprocess.run(*args, **kwargs)


#: The runner for the gh call. Tests replace it; tests/conftest.py makes it
#: report "no gh" for every test that does not set its own.
gh_run: Any = _default_run


def gh_login_token(run: Any = None) -> str | None:
    """The token of the local gh login for github.com, or None when there is none.

    An argument list, no shell, a short timeout, stdout captured, stderr
    discarded. A missing gh, a non-zero exit, a timeout or empty output all
    mean "no gh login". Output that is not one token (white space inside)
    counts as none too, so nothing odd reaches a header.
    """
    import subprocess

    runner = run if run is not None else gh_run
    try:
        proc = runner(
            list(GH_TOKEN_ARGS),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=GH_TIMEOUT,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if getattr(proc, "returncode", 1) != 0:
        return None
    value = str(getattr(proc, "stdout", "") or "").strip()
    if not value or any(ch.isspace() for ch in value):
        return None
    return value


def no_token_error(env: str, need: str) -> Any:
    """The one error when neither the gh login nor the vault gives a token."""
    from bay_cli.errors import BayError

    why = (
        "add-webhook and prune-webhooks need write access to webhooks"
        if need == "write"
        else "the health check needs read access to webhooks"
    )
    return BayError.config(
        "no GitHub token: there is no gh login, and the vault has no github_admin_token",
        hint=f"Log in with `gh auth login`, or add github_admin_token to the vault with "
        f"`bay vault edit {env}`. {why[0].upper()}{why[1:]}: a classic token needs repo or "
        "admin:repo_hook, a fine-grained token needs Webhooks: "
        + ("Read and write." if need == "write" else "Read."),
    )


def resolve_github_token(
    read_vault: Any, *, env: str, need: str = "write", run: Any = None
) -> GitHubToken:
    """The token for the hook calls: the gh login first, else the vault.

    ``read_vault()`` returns the vault value of ``github_admin_token`` or
    None; it is called only when gh gave no token, so a gh login means no
    needless decrypt. Neither source: :func:`no_token_error`.
    """
    value = gh_login_token(run)
    if value:
        return GitHubToken(value, SOURCE_GH)
    value = read_vault()
    if value and str(value).strip():
        return GitHubToken(str(value).strip(), SOURCE_VAULT)
    raise no_token_error(env, need)


def token_fix_hint(source: str, repo: str, verb: str, need: str) -> str:
    """Which login to fix after a 401, 403 or 404, for the source that was used."""
    if source == SOURCE_GH:
        head = (
            f"The token came from your gh login. Log in with an account that can {verb} the "
            f"webhooks of {repo} (`gh auth login`), or add github_admin_token to the vault and "
            "log out of gh (`gh auth logout`)."
        )
    else:
        head = (
            "The token came from github_admin_token in the vault (there is no gh login). "
            f"Replace it with one that can {verb} the webhooks of {repo} (`bay vault edit "
            "<env>`), or log in with `gh auth login`: Bay uses the gh login first."
        )
    return f"{head} {access_hint(need)}"


# ── Creating and repairing the push hook (bay service add-webhook, 2.27.0) ─
#
# Secret handling. The token goes only into the Authorization header and the
# webhook secret only into the JSON body of a POST or PATCH to
# https://api.github.com. No error text carries a request body, a header or
# a response body: GitHub's own error messages are scrubbed of both values
# before they are quoted. Every call has a timeout and follows no redirect.

GITHUB_API = "https://api.github.com"
API_TIMEOUT = 10
#: The push and the ping the verb sends; the receiver ignores any event
#: without a ``ref`` (a ping included) after the signature check.
HOOK_EVENTS = ["push"]

#: Verification words (the ``verification`` field of a hook row).
VERIFIED = "verified"
UNKNOWN_SERVICE = "receiver does not know the service"
SIGNATURE_REFUSED = "signature refused"
NOT_VERIFIED = "not verified yet"


def webhook_url(domain: str, container: str) -> str:
    """The one payload URL of a push hook: ``https://<domain>/webhook/<container>``."""
    return f"https://{domain.rstrip('/').lower()}/webhook/{container}"


def hook_config(url: str, secret: str) -> dict[str, str]:
    """The FULL config of a push hook. A PATCH replaces the whole config object.

    A PATCH with only ``url`` deletes the secret and resets ``content_type``
    to form: the hook still delivers and the receiver answers 401. So every
    write sends all four keys.
    """
    return {"url": url, "content_type": "json", "secret": secret, "insecure_ssl": "0"}


def _domain_overrides(fleet_doc: dict[str, Any]) -> dict[str, str]:
    """``{group: webhook domain}`` from the boxes' ``webhook_domain``, as the compiler reads it."""
    out: dict[str, str] = {}
    for _name, box in sorted((fleet_doc.get("boxes") or {}).items()):
        if not isinstance(box, dict):
            continue
        own, group = box.get("webhook_domain"), box.get("group")
        if own and group:
            out.setdefault(str(group), str(own))
    return out


def _fleet_webhook(fleet_doc: dict[str, Any]) -> dict[str, Any]:
    from bay_cli.errors import BayError

    hook = fleet_doc.get("webhook")
    if not isinstance(hook, dict) or not hook.get("domain"):
        raise BayError.config(
            "bay.fleet.toml has no [webhook] domain, so no box runs a webhook receiver",
            hint='Add [webhook] with domain = "deploy.acme.example" and secret = '
            '"WEBHOOK_SECRET", then run bay up.',
        )
    return hook


def domain_for_groups(fleet_doc: dict[str, Any], groups: list[str]) -> str:
    """The webhook domain of a host in ``groups``, as the receiver's Traefik router picks it.

    The compiler renders the domain per host: the first group (sorted by
    name) of the host that has a box with ``webhook_domain``, else
    ``[webhook] domain``. Same rule here.
    """
    from bay_cli.errors import BayError

    default = str(_fleet_webhook(fleet_doc)["domain"])
    overrides = _domain_overrides(fleet_doc)
    chosen = next((d for g, d in sorted(overrides.items()) if g in groups), default)
    if "{{" in chosen:
        raise BayError.config(
            f"the webhook domain {chosen} is a Jinja value; Bay cannot tell the payload URL",
            hint="Write the domain itself in bay.fleet.toml.",
        )
    return chosen.rstrip("/").lower()


def domain_for_box(fleet_doc: dict[str, Any], box: str) -> str:
    """The webhook domain of the receiver on ``box``.

    The domain of the box's group, else ``[webhook] domain``.
    """
    entry = (fleet_doc.get("boxes") or {}).get(box) or {}
    group = entry.get("group") if isinstance(entry, dict) else None
    return domain_for_groups(fleet_doc, [str(group)] if group else [])


@dataclasses.dataclass
class HookTarget:
    """One hook that a push must reach: one per build container, one per sibling group."""

    #: The container the hook URL names (the first member with a hook, or the main one).
    container: str
    #: Every container this hook builds (a sibling group, else the container alone).
    members: list[str]
    owner: str
    name: str
    domain: str
    #: The box env whose vault holds the secret of the receiver that the hook reaches.
    secret_env: str

    @property
    def repo(self) -> str:
        return f"{self.owner}/{self.name}"

    def url(self, container: str | None = None) -> str:
        return webhook_url(self.domain, container or self.container)


def hook_problems(hook: dict[str, Any]) -> list[str]:
    """What is wrong with the settings of a Bay push hook. Empty when they are right.

    The secret value cannot be read back (GitHub shows ``********``): only a
    delivery that the receiver answers with 200 proves it.
    """
    config = hook.get("config") or {}
    out: list[str] = []
    if hook.get("active") is not True:
        out.append("the hook is not active")
    events = hook.get("events") or []
    if "push" not in events and "*" not in events:
        out.append("push is not in its events")
    if config.get("content_type") != "json":
        out.append(f"content type is {config.get('content_type') or 'form'}, not json")
    if str(config.get("insecure_ssl", "0")) != "0":
        out.append("the TLS check is off (insecure_ssl)")
    if not config.get("secret"):
        out.append("it has no secret")
    return out


def last_code(hook: dict[str, Any]) -> int | None:
    """``last_response.code`` of a hook; None before the first delivery."""
    last = hook.get("last_response")
    code = last.get("code") if isinstance(last, dict) else None
    return code if isinstance(code, int) else None


def verification_of(code: int | None) -> str:
    """The verification word for the receiver's HTTP answer to a delivery."""
    if code is None or code == 0:
        return NOT_VERIFIED
    if code == 200:
        return VERIFIED
    if code == 404:
        return UNKNOWN_SERVICE
    if code in (401, 403):
        # 401: GitHub sent no signature (no secret); 403: the signature does not match.
        return SIGNATURE_REFUSED
    return f"receiver answered HTTP {code}"


def _scrub(text: str, values: tuple[str, ...]) -> str:
    for value in values:
        if value:
            text = text.replace(value, "***")
    return text


class GitHubHooks:
    """The few calls to the GitHub REST API that the hook verbs make.

    ``token`` is a :class:`GitHubToken` (or a bare value, read as a vault
    token). ``http`` is the ``requests`` module (tests pass a fake with the
    same ``request`` function). ``secrets`` are the values no error text may
    hold. ``need`` (``write`` or ``read``) picks the access hint of an error.
    """

    def __init__(
        self,
        token: GitHubToken | str,
        *,
        http: Any = None,
        timeout: int = API_TIMEOUT,
        secrets: tuple[str, ...] = (),
        need: str = "write",
    ) -> None:
        if not isinstance(token, GitHubToken):
            token = GitHubToken(str(token), SOURCE_VAULT)
        self._token = token.value
        self.source = token.source
        self._http = http if http is not None else requests
        self._timeout = timeout
        self._secrets = (token.value, *secrets)
        self._need = need

    def __repr__(self) -> str:
        return f"GitHubHooks(source={self.source!r})"

    def _access_error(self, message: str, *, status: int, repo: str, verb: str) -> Any:
        from bay_cli.errors import BayError, ErrorCode

        err = BayError(
            message,
            code=ErrorCode.CONFIG_ERROR,
            hint=token_fix_hint(self.source, repo, verb, self._need),
        )
        err.http_status = status  # type: ignore[attr-defined]
        return err

    def _call(
        self, method: str, path: str, *, repo: str, body: dict[str, Any] | None = None
    ) -> Any:
        from bay_cli.errors import BayError, ErrorCode

        write = method != "GET"
        what = f"{method} {path}"
        try:
            resp = self._http.request(
                method,
                GITHUB_API + path,
                headers={
                    "Authorization": f"Bearer {self._token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                json=body,
                timeout=self._timeout,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            # The exception text may quote the request; only its type is safe.
            # Raised outside this block, so no __context__ keeps the original.
            failed = type(exc).__name__
        else:
            failed = None
        if failed is not None:
            raise BayError(
                f"the GitHub API call {what} failed ({failed})",
                code=ErrorCode.REMOTE_ERROR,
                hint="Check the network and the GitHub status, then run it again.",
            )
        code = int(getattr(resp, "status_code", 0) or 0)
        if 200 <= code < 300:
            if code == 204 or not getattr(resp, "content", b""):
                return None
            try:
                return resp.json()
            except ValueError:
                raise BayError(
                    f"the GitHub API answered {what} with no JSON", code=ErrorCode.REMOTE_ERROR
                ) from None
        if 300 <= code < 400:
            raise BayError(
                f"the GitHub API answered {what} with a redirect (HTTP {code}); Bay does not "
                "follow it with the token",
                code=ErrorCode.REMOTE_ERROR,
                hint=f"Check that the repo {repo} was not moved or renamed, and use its new name.",
            )
        label = SOURCE_LABELS[self.source]
        verb = "write" if write else "read"
        if code == 401:
            raise self._access_error(
                f"GitHub refused the token of the {label} (HTTP 401) on {repo}: it is not "
                "valid or it expired",
                status=code, repo=repo, verb=verb,
            )
        if code in (403, 404):
            err = self._access_error(
                f"the {label} cannot {verb} the webhooks of {repo} (HTTP {code})",
                status=code, repo=repo, verb=verb,
            )
            if code == 404:
                err.hint = "GitHub answers 404 also for a repo the token cannot see. " + (
                    err.hint or ""
                )
            raise err
        if code == 422:
            raise BayError(
                f"GitHub refused the hook for {repo} (HTTP 422: {self._reasons(resp)})",
                code=ErrorCode.REMOTE_ERROR,
            )
        raise BayError(
            f"the GitHub API answered {what} with HTTP {code}", code=ErrorCode.REMOTE_ERROR
        )

    def _reasons(self, resp: Any) -> str:
        """GitHub's validation messages, scrubbed of the token and the secret."""
        try:
            data = resp.json()
        except ValueError:
            return "no details"
        if not isinstance(data, dict):
            return "no details"
        parts = [str(data.get("message") or "")]
        for err in data.get("errors") or []:
            if isinstance(err, dict) and err.get("message"):
                parts.append(str(err["message"]))
            elif isinstance(err, str):
                parts.append(err)
        text = "; ".join(p for p in parts if p) or "no details"
        return _scrub(text, self._secrets)[:300]

    def list_hooks(self, owner: str, name: str) -> list[dict[str, Any]]:
        repo = f"{owner}/{name}"
        data = self._call("GET", f"/repos/{repo}/hooks?per_page=100", repo=repo)
        return [h for h in data or [] if isinstance(h, dict)]

    def create(self, owner: str, name: str, url: str, secret: str) -> dict[str, Any]:
        body = {
            "name": "web",
            "active": True,
            "events": list(HOOK_EVENTS),
            "config": hook_config(url, secret),
        }
        repo = f"{owner}/{name}"
        return self._call("POST", f"/repos/{repo}/hooks", repo=repo, body=body) or {}

    def repair(
        self, owner: str, name: str, hook: dict[str, Any], url: str, secret: str
    ) -> dict[str, Any]:
        """ONE PATCH with the full config, ``active`` and ``events`` (push added)."""
        events = sorted({*(str(e) for e in hook.get("events") or []), *HOOK_EVENTS})
        body = {"active": True, "events": events, "config": hook_config(url, secret)}
        repo = f"{owner}/{name}"
        return self._call("PATCH", f"/repos/{repo}/hooks/{hook['id']}", repo=repo, body=body) or {}

    def ping(self, owner: str, name: str, hook_id: Any) -> None:
        self._call("POST", f"/repos/{owner}/{name}/hooks/{hook_id}/pings", repo=f"{owner}/{name}")

    def get(self, owner: str, name: str, hook_id: Any) -> dict[str, Any]:
        repo = f"{owner}/{name}"
        return self._call("GET", f"/repos/{repo}/hooks/{hook_id}", repo=repo) or {}

    def delete(self, owner: str, name: str, hook_id: Any) -> None:
        repo = f"{owner}/{name}"
        self._call("DELETE", f"/repos/{repo}/hooks/{hook_id}", repo=repo)


#: How often and how long the verb waits for the ping's answer: 10 x 1 s.
PING_POLLS = 10
PING_INTERVAL = 1.0


def verify_ping(
    client: GitHubHooks,
    target: HookTarget,
    hook_id: Any,
    *,
    sleep: Any,
    polls: int = PING_POLLS,
    interval: float = PING_INTERVAL,
) -> int | None:
    """Ping the hook, then poll it until ``last_response.code`` holds an answer.

    The PATCH and the POST that come before the ping leave no delivery, so a
    code read after the ping is the ping's answer. A repaired hook still
    shows the code of its last delivery before the ping, so a code that is
    the same as that one is taken only on the last poll. Returns None when
    no answer came in time.
    """
    before = last_code(client.get(target.owner, target.name, hook_id))
    client.ping(target.owner, target.name, hook_id)
    code: int | None = None
    for attempt in range(polls):
        sleep(interval)
        code = last_code(client.get(target.owner, target.name, hook_id))
        if code is not None and (code != before or before is None):
            return code
        if attempt == polls - 1:
            return code
    return code


def _exact(hooks: list[dict[str, Any]], url: str) -> list[dict[str, Any]]:
    want = _normalise_url(url)
    return [h for h in hooks if _normalise_url(str((h.get("config") or {}).get("url", ""))) == want]


def _stale_urls(hooks: list[dict[str, Any]], target: HookTarget) -> list[str]:
    """Other hooks that name ``/webhook/<member>`` on another domain (an old domain)."""
    wanted = {_normalise_url(target.url(m)) for m in target.members}
    out = []
    for hook in hooks:
        url = str((hook.get("config") or {}).get("url", ""))
        match = re.search(r"/webhook/([^/?#]+)/?$", url)
        if match and match.group(1) in target.members and _normalise_url(url) not in wanted:
            out.append(url)
    return sorted(out)


def _next_for(verification: str, project: str, env: str) -> str | None:
    if verification == UNKNOWN_SERVICE:
        return (
            f"the receiver does not know the service yet: run `bay up {env} --project {project}` "
            "first, then run this again (the hook stays)"
        )
    if verification == SIGNATURE_REFUSED:
        return (
            "the receiver refused the signature; the box may run an older secret: run "
            f"`bay up {env} --project {project}`, then run this again"
        )
    if verification.startswith("receiver answered"):
        return "read `docker logs bay-webhook` on the box that the domain points at"
    return None


def ensure_hook(
    client: GitHubHooks,
    target: HookTarget,
    secret: str,
    hooks: list[dict[str, Any]],
    *,
    project: str,
    env: str,
    check: bool,
    sleep: Any,
    polls: int = PING_POLLS,
) -> dict[str, Any]:
    """Check, create or repair the hook of one target. Returns its row (no secret in it).

    ``hooks`` is the GET of the repo's hooks. A sibling group takes the first
    member with a hook; with none, the hook goes on ``target.container``.
    """
    found: dict[str, Any] | None = None
    extra: list[str] = []
    for member in target.members:
        own = _exact(hooks, target.url(member))
        if own and found is None:
            found, target = own[0], dataclasses.replace(target, container=member)
            extra += [target.url(member)] * (len(own) - 1)
        elif own:
            extra += [target.url(member)] * len(own)
    url = target.url()
    row: dict[str, Any] = {
        "container": target.container,
        "members": list(target.members),
        "repo": target.repo,
        "url": url,
        "hook_id": found.get("id") if found else None,
        "action": None,
        "verification": None,
        "problems": [],
        "next": None,
        "detail": None,
        "redundant_hooks": extra,
        "stale_hooks": _stale_urls(hooks, target),
    }
    problems = hook_problems(found) if found else []
    code = last_code(found) if found else None
    if found is not None and code != 200:
        problems.append(
            "it has no delivery yet" if code is None else f"its last delivery got HTTP {code}"
        )
    row["problems"] = problems

    if check:
        if found is None:
            row["action"] = "missing"
            row["next"] = f"run `bay service add-webhook {project} --env {env}`"
            return row
        row["action"] = "broken" if problems else "ok"
        row["verification"] = verification_of(code)
        if problems:
            # Right settings and a 404: only bay up helps. Anything else: the verb repairs it.
            fixed_by_up = not hook_problems(found) and row["verification"] == UNKNOWN_SERVICE
            row["next"] = (
                _next_for(UNKNOWN_SERVICE, project, env)
                if fixed_by_up
                else f"run `bay service add-webhook {project} --env {env}`"
            )
        return row

    if found is not None and not problems:
        row["action"] = "ok"
        row["verification"] = VERIFIED
        return row
    if found is None:
        made = client.create(target.owner, target.name, url, secret)
        row["action"] = "created"
    else:
        made = client.repair(target.owner, target.name, found, url, secret)
        row["action"] = "repaired"
    hook_id = made.get("id", found.get("id") if found else None)
    row["hook_id"] = hook_id
    answer = verify_ping(client, target, hook_id, sleep=sleep, polls=polls)
    row["verification"] = verification_of(answer)
    row["next"] = _next_for(row["verification"], project, env)
    if row["verification"] == NOT_VERIFIED:
        row["detail"] = "no answer to the ping in time; the first push will show it"
    return row


#: Strategies whose push reaches a Bay receiver. ``registry``: an outside CI builds.
PUSH_STRATEGIES = ("local", "remote")


def hook_targets(
    fleet_doc: dict[str, Any],
    services: dict[str, Any],
    containers: list[str],
    *,
    main: str | None,
    box: str,
    box_env: str,
    strategy_of: Any,
    build_server: Any,
) -> tuple[list[HookTarget], list[dict[str, str]]]:
    """``(targets, skipped)``: the hooks the build containers of one project need.

    ``strategy_of(entry)`` is the resolved build strategy (None: a Jinja
    value). ``build_server()`` returns ``(groups of the build server host,
    its box env)``; it is called only for a ``remote`` build.

    Where a push must land:

    * ``local``: the receiver of the box that runs the container. It writes
      the trigger, and the box builds.
    * ``remote``: the receiver of the build server. Only there is
      ``IS_BUILD_SERVER`` set: it builds, pushes to the registry and sends
      the pull signal to the boxes.

    The extra services of one bay.toml (``push_sibling_groups``) need one
    hook: the receiver fans a push out to the siblings.
    """
    from bay_cli.errors import BayError
    from bay_cli.reposource import redact_url

    eligible: dict[str, dict[str, Any]] = {}
    places: dict[str, tuple[str, str]] = {}
    repos: dict[str, tuple[str, str]] = {}
    skipped: list[dict[str, str]] = []
    server: tuple[list[str], str] | None = None
    for name in sorted(containers):
        entry = services.get(name)
        if not isinstance(entry, dict):
            continue
        build = entry.get("build")
        if not isinstance(build, dict):
            continue
        if build.get("shared_from"):
            skipped.append(
                {"container": name, "reason": f"it shares the build of {build['shared_from']}; "
                 "the hook of that container builds it"}
            )
            continue
        strategy = strategy_of(entry)
        if strategy is None:
            skipped.append(
                {"container": name, "reason": "its build strategy is a Jinja value, so Bay "
                 "cannot tell where a push must land"}
            )
            continue
        if strategy not in PUSH_STRATEGIES:
            skipped.append(
                {"container": name, "reason": f"strategy {strategy}: an outside CI builds the "
                 "image, so a push needs no Bay hook"}
            )
            continue
        repo_url = str(build.get("repo") or "")
        parsed = parse_repo_owner_name(repo_url)
        if parsed is None:
            raise BayError.config(
                f"{name} builds from {redact_url(repo_url) or 'no repo'}: only github.com repos are "
                "supported",
                hint="Register the hook of another git host by hand: payload URL "
                "https://<webhook domain>/webhook/<container>, the [webhook] secret, "
                "JSON, push events.",
            )
        if strategy == "remote":
            if server is None:
                server = build_server()
            groups, env = server
            places[name] = (domain_for_groups(fleet_doc, groups), env)
        else:
            places[name] = (domain_for_box(fleet_doc, box), box_env)
        eligible[name] = entry
        repos[name] = parsed

    targets: list[HookTarget] = []
    grouped: set[str] = set()
    for group in push_sibling_groups(eligible):
        if len({places[m] for m in group}) > 1:
            raise BayError.config(
                f"the services {', '.join(group)} of one bay.toml build from one push, but "
                "their pushes must land on different receivers (a local and a remote build)",
                hint="Give them one build strategy, or register their hooks by hand.",
            )
        first = main if main in group else group[0]
        domain, env = places[first]
        owner, repo = repos[first]
        members = [first, *[m for m in group if m != first]]
        targets.append(HookTarget(first, members, owner, repo, domain, env))
        grouped.update(group)
    for name in sorted(eligible):
        if name in grouped:
            continue
        domain, env = places[name]
        owner, repo = repos[name]
        targets.append(HookTarget(name, [name], owner, repo, domain, env))
    targets.sort(key=lambda t: t.container)
    return targets, skipped


# ── The hook targets of a project and of the fleet (2.28.0) ──────────────
#
# One code path for all three verbs: add-webhook (one project), the health
# check of bay validate (every project of a box env) and prune-webhooks
# (every project of the fleet).


def build_server_place(cx: Any, fleet_doc: dict[str, Any], box_env: str) -> tuple[list[str], str]:
    """``(inventory groups of the build server host, its box env)``."""
    from bay_cli import plan as planmod
    from bay_cli import receipts
    from bay_cli.errors import BayError

    server = planmod._group_var(cx, box_env, "build_server")
    if not server:
        raise BayError.config(
            f"a remote build needs build_server, and group_vars of {box_env} do not set it",
            hint="Set build_server to the inventory host that builds.",
        )
    if "{{" in str(server):
        raise BayError.config(
            f"build_server is a Jinja value ({server}); Bay cannot tell where a push must land",
            hint="Set build_server to the inventory host name itself.",
        )
    try:
        names = receipts.inventory_names(cx.fleet_root, cx.framework_root)
    except RuntimeError as exc:
        raise BayError(f"cannot read the inventory to find the build server: {exc}") from None
    host = str(server)
    groups = sorted(g for g, hosts in names.items() if host in hosts and g != host)
    if host not in names:
        raise BayError.config(
            f"build_server {host} is not a host of the inventory",
            hint="Set build_server to a host in hosts/<env>.",
        )
    envs = sorted({str(b.get("env")) for b in (fleet_doc.get("boxes") or {}).values()
                   if isinstance(b, dict) and b.get("env")})
    env = box_env if box_env in groups else next((e for e in envs if e in groups), None)
    if env is None:
        raise BayError.config(
            f"build_server {host} is in no box env of bay.fleet.toml, so Bay cannot tell "
            "which vault holds the secret of its receiver",
        )
    return groups, env


@dataclasses.dataclass
class ProjectHooks:
    """The hook targets of one project in one env."""

    project: str
    env: str
    box: str
    box_env: str
    targets: list[HookTarget]
    skipped: list[dict[str, str]]


#: The reason words of a skipped container whose hook Bay cannot judge.
JINJA_STRATEGY = "its build strategy is a Jinja value"
#: The same for a container of services.yml that no pinned project claims.
NO_PINNED_PROJECT = "no pinned project claims it"


def project_hook_targets(
    cx: Any,
    proj: Any,
    env: str,
    *,
    services: dict[str, Any],
    build_server: Any,
    pinned: dict[str, Any] | None = None,
) -> ProjectHooks:
    """The hooks that the pinned build containers of ``proj`` in ``env`` need.

    ``proj`` is a ``plan.ProjectRef``. ``services`` is the compiled
    ``services`` map. ``build_server(box_env)`` returns the place of the
    build server (:func:`build_server_place`); the caller may cache it.
    ``pinned`` is the bay.toml at the env's pin, when the caller has read it.
    """
    from bay_cli import lockfile
    from bay_cli import plan as planmod
    from bay_cli.errors import BayError, ErrorCode

    project = proj.name
    if pinned is None:
        pinned = planmod.doc_at(proj, lockfile.env_pin(proj.lock, env))
    if pinned is None:
        raise BayError(
            f"{project} has no pinned bay.toml for {env}, so Bay does not know its containers yet",
            hint=f"Run `bay up {env} --project {project}` first, then run this again.",
        )
    names = planmod.project_containers(project, pinned, proj.lock, proj.primary_env).get(env)
    if not names:
        raise BayError(
            f"{project} has no [deploy.{env}] in its pinned bay.toml", code=ErrorCode.NOT_FOUND
        )
    box, box_env = planmod.resolve_box(proj, env, pinned)
    if box is None or box_env is None:
        raise BayError.config(f"{project} {env}: box {box} is not in bay.fleet.toml [boxes]")
    default = planmod._group_var(cx, box_env, "git_deploy_build_strategy")
    targets, skipped = hook_targets(
        proj.fleet,
        services,
        sorted(set(names.values())),
        main=names.get("web"),
        box=box,
        box_env=box_env,
        strategy_of=lambda entry: planmod.build_strategy(entry, default),
        build_server=lambda: build_server(box_env),
    )
    return ProjectHooks(project, env, box, box_env, targets, skipped)


def cached_build_server(cx: Any, fleet_doc: dict[str, Any]) -> Any:
    """:func:`build_server_place` per box env, read once each (it runs ansible-inventory)."""
    memo: dict[str, tuple[list[str], str]] = {}

    def place(box_env: str) -> tuple[list[str], str]:
        if box_env not in memo:
            memo[box_env] = build_server_place(cx, fleet_doc, box_env)
        return memo[box_env]

    return place


def fleet_hook_targets(cx: Any) -> tuple[list[ProjectHooks], list[str]]:
    """``(hooks, problems)``: the hook targets of every pinned project env of the fleet.

    A project env counts when the lock pins it and its pinned bay.toml has
    ``[deploy.<env>]``: only then does a receiver know its containers.
    ``problems`` names each project or env whose targets Bay could not
    tell (``<project>: <why>``); its hooks are then unknown. "No pin" is not
    a problem: the env never deployed. A pin whose commit cannot be read is
    one, and so is a services.yml that is missing or edited by hand.

    A services.yml that Bay never wrote (``foreign``) is not a problem: it is
    the normal state before the first ``bay compile``. Its containers have
    live hooks that no pin explains, so every container of services.yml that
    no project claims comes back as ``skipped`` in one last entry
    (:data:`NO_PINNED_PROJECT`), and :func:`unjudged_names` keeps its hook.
    """
    from bay_cli import lockfile
    from bay_cli import plan as planmod
    from bay_cli.errors import BayError

    fleet_doc = planmod.load_fleet_doc(cx)
    current, state = planmod.current_services(cx)
    services = current.get("services") or {}
    server = cached_build_server(cx, fleet_doc)
    out: list[ProjectHooks] = []
    problems: list[str] = []
    if state not in ("generated", "foreign"):
        why = "is missing" if state == "missing" else "was edited by hand"
        problems.append(f"{planmod.GENERATED_SERVICES} {why}: run `bay compile`")
    for name in planmod.fleet_projects(cx):
        try:
            proj = planmod.load_project(cx, name, fetch=False)
        except BayError as exc:
            problems.append(f"{name}: {exc}")
            continue
        # doc_at gives None for "no pin" and for "cannot read the commit", so the
        # pin is read first. The project pin also gives the list of envs.
        project_pin = proj.lock.get("commit")
        base = planmod.doc_at(proj, project_pin)
        if project_pin and base is None:
            problems.append(f"{name}: cannot read commit {str(project_pin)[:12]}")
        envs = set(proj.lock.get("envs") or {}) | set((base or {}).get("deploy") or {})
        for env in sorted(envs):
            pin = lockfile.env_pin(proj.lock, env)
            if pin is None:
                continue
            pinned = planmod.doc_at(proj, pin)
            if pinned is None:
                problems.append(f"{name} {env}: cannot read commit {pin[:12]}")
                continue
            if env not in (pinned.get("deploy") or {}):
                continue
            try:
                out.append(
                    project_hook_targets(
                        cx, proj, env, services=services, build_server=server, pinned=pinned
                    )
                )
            except BayError as exc:
                problems.append(f"{name} {env}: {exc}")
    judged = {m for ph in out for t in ph.targets for m in t.members}
    judged |= {s["container"] for ph in out for s in ph.skipped}
    rest = sorted(str(n) for n in services if str(n) not in judged)
    if rest:
        out.append(ProjectHooks(
            "", "", "", "", [], [{"container": n, "reason": NO_PINNED_PROJECT} for n in rest]
        ))
    return out, problems


def unjudged_names(hooks: list[ProjectHooks]) -> set[str]:
    """Containers whose push target Bay cannot tell: never orphans.

    A Jinja build strategy, or a container of services.yml with no pinned project.
    """
    return {
        s["container"]
        for ph in hooks
        for s in ph.skipped
        if s.get("reason", "").startswith((JINJA_STRATEGY, NO_PINNED_PROJECT))
    }


def health_of(
    target: HookTarget, hooks: list[dict[str, Any]], *, project: str, env: str
) -> list[ProbeResult]:
    """The health check of one target: the judgement of ``add-webhook --check``.

    Missing, wrong settings and a last answer that is not 200 fail. A hook
    that never had a delivery is a note. A second hook in a group and an
    old hook of the same container warn.
    """
    row = ensure_hook(
        None,  # type: ignore[arg-type]  # check mode makes no call
        target, "", hooks, project=project, env=env, check=True, sleep=None,
    )
    name = row["container"]
    url = row["url"]
    nxt = f"; next: {row['next']}" if row["next"] else ""
    out: list[ProbeResult] = []
    if row["action"] == "missing":
        builds = (
            " (one hook, for any of " + ", ".join(f"'{m}'" for m in target.members) + ")"
            if len(target.members) > 1 else ""
        )
        out.append(
            ProbeResult(name, "fail", f"no webhook found for '{name}' at {url}{builds}{nxt}")
        )
        return out
    found = next(h for h in hooks if h.get("id") == row["hook_id"])
    settings = hook_problems(found)
    code = last_code(found)
    if settings:
        out.append(ProbeResult(
            name, "fail", f"webhook for '{name}' at {url} is broken: {'; '.join(settings)}{nxt}"
        ))
    elif code is None:
        out.append(ProbeResult(
            name, "note",
            f"hook for '{name}' at {url} has never received a delivery; the first push "
            "will validate it end to end",
        ))
    elif code != 200:
        out.append(ProbeResult(
            name, "fail",
            f"webhook for '{name}' returned HTTP {code} on its last delivery "
            f"({row['verification']}){nxt}",
        ))
    else:
        out.append(ProbeResult(name, "ok", f"webhook for '{name}' is healthy (last HTTP 200)"))
    others = [m for m in target.members if m != name]
    if others and not row["redundant_hooks"] and out[0].status != "fail":
        out.append(ProbeResult(
            name, "ok",
            f"the hook for '{name}' also builds " + ", ".join(f"'{m}'" for m in others)
            + " (same bay.toml)",
        ))
    if row["redundant_hooks"]:
        out.append(ProbeResult(
            name, "warn",
            "the services " + ", ".join(f"'{m}'" for m in target.members) + " of one bay.toml "
            f"have more than one hook ({', '.join([url, *row['redundant_hooks']])}). Keep one "
            "hook: a second one is redundant, and the receiver does not always drop the repeat",
        ))
    # A hook of the same container on another fleet domain shows up as an orphan.
    return out
