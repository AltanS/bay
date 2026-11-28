"""The health check (``bay validate --check-webhook-health``) and ``bay service prune-webhooks``.

Since 2.28.0 both get their expected hooks from the hook targets that
``bay service add-webhook`` builds, read every webhook domain from
bay.fleet.toml, and take the GitHub token from the gh login first.

No test reaches GitHub, a host or the real ``gh``: ``FakeGitHub`` stands in
for ``requests`` and ``FakeGh`` for the gh call (tests/conftest.py makes
every other test see "no gh").
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import requests
import yaml
from typer.testing import CliRunner

from bay_cli import github_webhook as gh
from bay_cli import lockfile, receipts
from bay_cli.cli import app
from bay_cli.fleet import GENERATED_SERVICES
from bay_cli.github_webhook import find_orphan_hooks, parse_repo_owner_name

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from test_add_webhook import FakeGh, FakeGitHub, FakeResp, bay_hook  # noqa: E402

runner = CliRunner()
VAULT_TOKEN = "fake-vault-token-for-probe-tests"
GH_TOKEN = "fake-gh-token-for-probe-tests"
HOOK_SECRET = "fake-hook-secret-for-probe-tests"

# ── parse_repo_owner_name ─────────────────────────────────────────────────


def test_parse_https_with_git_suffix():
    assert parse_repo_owner_name("https://github.com/MyOrg/myapp.git") == ("MyOrg", "myapp")


def test_parse_https_without_git_suffix():
    assert parse_repo_owner_name("https://github.com/MyOrg/myapp") == ("MyOrg", "myapp")


def test_parse_https_trailing_slash():
    assert parse_repo_owner_name("https://github.com/MyOrg/myapp/") == ("MyOrg", "myapp")


def test_parse_ssh_with_git_suffix():
    assert parse_repo_owner_name("git@github.com:MyOrg/myapp.git") == ("MyOrg", "myapp")


def test_parse_ssh_without_git_suffix():
    assert parse_repo_owner_name("git@github.com:MyOrg/myapp") == ("MyOrg", "myapp")


def test_parse_non_github_returns_none():
    assert parse_repo_owner_name("https://gitlab.com/Org/repo.git") is None


def test_parse_empty_returns_none():
    assert parse_repo_owner_name("") is None


def test_parse_bitbucket_returns_none():
    assert parse_repo_owner_name("https://bitbucket.org/Org/repo") is None



# ── find_orphan_hooks ─────────────────────────────────────────────────────

DOMAINS = ["deploy.acme.example", "deploy.eu2.acme.example"]


def _h(hook_id: int, url: str) -> dict:
    return {"id": hook_id, "config": {"url": url}}


def test_an_orphan_is_under_a_fleet_domain_and_claimed_by_no_target():
    claimed = {"https://deploy.acme.example/webhook/shop"}
    hooks = [
        _h(1, "https://deploy.acme.example/webhook/shop"),
        _h(2, "https://deploy.acme.example/webhook/old"),
        _h(3, "https://deploy.eu2.acme.example/webhook/gone"),
        _h(4, "https://deploy.other.example/webhook/old"),  # another fleet
        _h(5, "https://hooks.slack.example/services/abc"),
        _h(6, "https://evil-deploy.acme.example/webhook/old"),  # holds the domain, is not it
        _h(7, "https://deploy.acme.example/webhook/old/extra"),  # not the Bay path
        _h(8, "https://deploy.acme.example.evil.example/webhook/old"),
    ]
    assert [h["id"] for h in find_orphan_hooks(hooks, DOMAINS, claimed)] == [2, 3]


def test_a_hook_of_a_target_on_another_fleet_domain_is_an_orphan():
    """The push of shop lands on eu2 now; its hook on the default domain is left over."""
    claimed = {"https://deploy.eu2.acme.example/webhook/shop"}
    hooks = [_h(1, "https://deploy.acme.example/webhook/shop"),
             _h(2, "https://Deploy.EU2.acme.example/webhook/shop/")]
    assert [h["id"] for h in find_orphan_hooks(hooks, DOMAINS, claimed)] == [1]


def test_a_hook_bay_cannot_judge_is_kept():
    hooks = [_h(1, "https://deploy.acme.example/webhook/jinja")]
    assert find_orphan_hooks(hooks, DOMAINS, set(), {"jinja"}) == []


def test_fleet_webhook_domains_reads_the_table_and_every_box():
    doc = {
        "webhook": {"domain": "Deploy.Acme.Example/", "secret": "S"},
        "boxes": {
            "a": {"webhook_domain": "deploy.eu2.acme.example"},
            "b": {"webhook_domain": "deploy.acme.example"},
            "c": {"webhook_domain": "{{ x }}"},
            "d": {},
        },
    }
    assert gh.fleet_webhook_domains(doc) == ["deploy.acme.example", "deploy.eu2.acme.example"]
    assert gh.fleet_webhook_domains({"boxes": doc["boxes"]}) == []


# ── a v2 fleet with four kinds of build ───────────────────────────────────

FLEET_TOML = """\
name = "acme"
default_box = "eu-1"
default_domain = "acme.example"
primary_env = "production"

[boxes.eu-1]
env = "production"
group = "eu1"

[boxes.eu-2]
env = "production"
group = "eu2"
webhook_domain = "deploy.eu2.acme.example"

[boxes.infra]
env = "production"
group = "infra"
webhook_domain = "deploy.infra.acme.example"

[boxes.stage-1]
env = "staging"
group = "stage"
webhook_domain = "deploy.stage.acme.example"

[webhook]
domain = "deploy.acme.example"
secret = "WEBHOOK_SECRET"
"""

#: project -> (box, extra services)
PROJECTS = {
    "shop": ("eu-1", []),       # local build on the default domain
    "blog": ("eu-2", []),       # local build on a box with its own domain
    "api": ("eu-1", []),        # remote build: lands on the build server (infra)
    "tool": ("eu-1", ["echo"]),  # a sibling group: tool + tool-echo, one hook
    "feed": ("eu-1", []),       # registry: an outside CI builds, no hook
    "docs": ("stage-1", []),    # another box env
}


def _build(project: str, strategy: str | None = None) -> dict:
    build: dict[str, Any] = {"repo": "https://github.com/acme/shop", "branch": "main",
                             "bay_project": project}
    if strategy:
        build["strategy"] = strategy
    return {"build": build}


SERVICES = {
    "shop": _build("shop"),
    "blog": _build("blog"),
    "api": _build("api", "remote"),
    "tool": _build("tool"),
    "tool-echo": _build("tool"),
    "feed": _build("feed", "registry"),
    # Not the primary env: the container is <project>-<env>.
    "docs-staging": _build("docs"),
}

#: The URL each target must be probed at.
TARGET_URLS = {
    "shop": "https://deploy.acme.example/webhook/shop",
    "blog": "https://deploy.eu2.acme.example/webhook/blog",
    "api": "https://deploy.infra.acme.example/webhook/api",
    "tool": "https://deploy.acme.example/webhook/tool",
}
DOCS_URL = "https://deploy.stage.acme.example/webhook/docs-staging"

INVENTORY = {
    "production": ["eu1-host", "eu2-host", "infra-host"],
    "staging": ["stage-host"],
    "eu1": ["eu1-host"], "eu2": ["eu2-host"], "infra": ["infra-host"], "stage": ["stage-host"],
    "eu1-host": ["eu1-host"], "eu2-host": ["eu2-host"], "infra-host": ["infra-host"],
    "stage-host": ["stage-host"],
}


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@acme.example", *args],
        capture_output=True, text=True, check=True,
    ).stdout.strip()


def _write_vault(root: Path, token: str | None) -> None:
    values = {"WEBHOOK_SECRET": HOOK_SECRET}
    if token:
        values["github_admin_token"] = token
    (root / "group_vars" / "production" / "secrets.yml").write_text(
        yaml.safe_dump({"secrets": values})
    )


@pytest.fixture
def fleet(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "fleet"
    for sub in ("production", "staging", "all"):
        (root / "group_vars" / sub).mkdir(parents=True)
    (root / "group_vars" / "production" / "main.yml").write_text(
        "---\nbuild_server: infra-host\n"
    )
    (root / "hosts").mkdir()
    (root / "hosts" / "production").write_text("[production]\neu1-host\n")
    (root / "bay.fleet.toml").write_text(FLEET_TOML)
    for name, (_box, extra) in PROJECTS.items():
        (root / "projects" / name).mkdir(parents=True)
        env = "staging" if name == "docs" else "production"
        text = f'name = "{name}"\nfleet = "acme"\nport = 3000\n\n[deploy.{env}]\n'
        for service in extra:
            text += f"\n[services.{service}]\nport = 3001\n"
        (root / "projects" / name / "bay.toml").write_text(text)
    (root / GENERATED_SERVICES).write_text(yaml.safe_dump({"services": SERVICES}))
    (root / ".vault_pass").write_text("not-used\n")
    _write_vault(root, VAULT_TOKEN)
    _git(root, "init", "-q")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "fleet")
    head = _git(root, "rev-parse", "HEAD")
    for name, (box, _extra) in PROJECTS.items():
        env = "staging" if name == "docs" else "production"
        lock = lockfile.new_lock(name, repo=None)
        lock["commit"] = head
        lock["envs"] = {env: {"box": box, "commit": head}}
        lockfile.write(lockfile.lock_path(root, name), lock)
    monkeypatch.setattr(receipts, "inventory_names", lambda *a, **k: INVENTORY)
    monkeypatch.chdir(tmp_path)
    return root


def _healthy() -> list[dict]:
    return [bay_hook(i, url) for i, url in enumerate(TARGET_URLS.values(), start=1)]


def _probe(fleet: Path, hooks: list[dict], *, env: str = "production", gh_run: Any = None,
           parsed: dict | None = None):
    from bay_cli.commands.validate import ValidationResult, _probe_webhook_health
    from bay_cli.console.output import set_json_mode

    fake = FakeGitHub(hooks)
    if parsed is None:
        parsed = {"group_vars/production/secrets.yml": {"secrets": {
            "github_admin_token": VAULT_TOKEN}}}
    set_json_mode(True)
    try:
        result = ValidationResult()
        _probe_webhook_health(fleet, env, parsed, result, http=fake, gh_run=gh_run)
    finally:
        set_json_mode(False)
    return result, fake


def _lines(result) -> str:
    return "\n".join([*result.passed, *result.warnings, *result.failed])


# ── the health check ──────────────────────────────────────────────────────


def test_each_target_is_probed_at_its_own_url(fleet: Path):
    result, fake = _probe(fleet, _healthy())
    assert not result.failed, result.failed
    for name in TARGET_URLS:
        assert any(f"webhook for '{name}' is healthy" in o for o in result.passed), name
    assert any("also builds 'tool-echo'" in o for o in result.passed)
    # One GET for the repo; no probe for feed (registry) or docs (another env).
    assert [c["method"] for c in fake.calls] == ["GET"]
    assert "feed" not in _lines(result) and "docs" not in _lines(result)
    assert any("token: vault github_admin_token" in o for o in result.passed)


@pytest.mark.parametrize("name", list(TARGET_URLS))
def test_a_hook_on_the_old_single_domain_does_not_count(fleet: Path, name: str):
    """Each target wants its own domain: a hook on another fleet domain is missing + orphan."""
    hooks = _healthy()
    wrong = "deploy.eu2.acme.example" if name != "blog" else "deploy.acme.example"
    hooks[list(TARGET_URLS).index(name)]["config"]["url"] = f"https://{wrong}/webhook/{name}"
    result, _ = _probe(fleet, hooks)
    assert any(f"no webhook found for '{name}' at {TARGET_URLS[name]}" in f
               for f in result.failed), result.failed
    assert any(f"orphan hook on acme/shop: https://{wrong}/webhook/{name}" in w
               for w in result.warnings)


def test_missing_broken_never_delivered_and_failing(fleet: Path):
    hooks = [
        bay_hook(1, TARGET_URLS["shop"], content_type="form"),   # wrong settings
        bay_hook(2, TARGET_URLS["blog"], code=None),             # never delivered
        bay_hook(3, TARGET_URLS["api"], code=401),               # last answer not 200
        # tool: missing
    ]
    result, _ = _probe(fleet, hooks)
    fails = "\n".join(result.failed)
    assert "'shop'" in fails and "content type is form, not json" in fails
    assert "'api' returned HTTP 401" in fails and "signature refused" in fails
    assert "no webhook found for 'tool'" in fails and "'tool', 'tool-echo'" in fails
    assert "bay service add-webhook tool --env production" in fails
    assert "'blog'" not in fails
    assert any("note: hook for 'blog'" in w and "never received a delivery" in w
               for w in result.warnings)
    assert len(result.failed) == 3


def test_a_group_hook_on_any_member_counts_and_two_warn(fleet: Path):
    hooks = _healthy()
    hooks[3]["config"]["url"] = "https://deploy.acme.example/webhook/tool-echo"
    result, _ = _probe(fleet, hooks)
    assert not result.failed and any("'tool-echo' is healthy" in o for o in result.passed)
    hooks = [*_healthy(), bay_hook(9, "https://deploy.acme.example/webhook/tool-echo")]
    result, _ = _probe(fleet, hooks)
    assert any("Keep one hook" in w and "'tool', 'tool-echo'" in w for w in result.warnings)
    assert not any("orphan" in w for w in result.warnings)


def test_orphans_warn_and_foreign_hooks_are_ignored(fleet: Path):
    hooks = [
        *_healthy(),
        bay_hook(20, "https://deploy.eu2.acme.example/webhook/gone"),
        bay_hook(21, "https://deploy.other.example/webhook/gone"),
        bay_hook(22, DOCS_URL),  # a target of the staging env: claimed by the fleet
    ]
    result, _ = _probe(fleet, hooks)
    assert result.total_issues == 0
    orphans = [w for w in result.warnings if "orphan" in w]
    assert len(orphans) == 1 and "deploy.eu2.acme.example/webhook/gone" in orphans[0]


def test_the_other_env_probes_only_its_own_targets(fleet: Path):
    result, _ = _probe(fleet, [bay_hook(1, DOCS_URL)], env="staging",
                       parsed={"group_vars/all/secrets.yml": {"github_admin_token": VAULT_TOKEN}})
    assert any("webhook for 'docs-staging' is healthy" in o for o in result.passed)
    assert "'shop'" not in _lines(result)


def test_no_webhook_table_skips_with_the_new_words(fleet: Path):
    text = (fleet / "bay.fleet.toml").read_text()
    (fleet / "bay.fleet.toml").write_text(text.split("[webhook]")[0])
    result, fake = _probe(fleet, _healthy())
    assert result.total_issues == 0 and fake.calls == []
    assert any("bay.fleet.toml has no [webhook] table" in w and "skipping" in w
               for w in result.warnings)
    assert "webhook_domain not configured" not in _lines(result)


def test_a_fleet_with_webhook_never_says_webhook_domain_not_configured(fleet: Path):
    # No webhook_domain key in any group_vars file, as in a real v2 fleet.
    assert not any("webhook_domain" in p.read_text() for p in (fleet / "group_vars").rglob("*.yml"))
    result, fake = _probe(fleet, _healthy())
    assert fake.calls and "not configured" not in _lines(result)


def test_the_health_check_uses_the_gh_login_first(fleet: Path):
    fake_gh = FakeGh(out=GH_TOKEN + "\n")
    result, fake = _probe(fleet, _healthy(), gh_run=fake_gh)
    assert any("token: gh login" in o for o in result.passed)
    assert all(c["headers"]["Authorization"] == f"Bearer {GH_TOKEN}" for c in fake.calls)
    assert fake_gh.calls[0][0] == ["gh", "auth", "token", "--hostname", "github.com"]


def test_no_token_at_all_skips_naming_both_ways(fleet: Path):
    result, fake = _probe(fleet, _healthy(), parsed={})
    assert result.total_issues == 0 and fake.calls == []
    text = _lines(result)
    assert "gh auth login" in text and "github_admin_token" in text and "read access" in text


@pytest.mark.parametrize("status", [401, 403, 404])
def test_an_access_error_fails_and_names_the_source(fleet: Path, status: int):
    from bay_cli.commands.validate import ValidationResult, _probe_webhook_health

    for gh_run, label in ((None, "vault github_admin_token"), (FakeGh(out=GH_TOKEN), "gh login")):
        fake = FakeGitHub()
        fake.fail[("GET", "/hooks")] = status
        fake.fail_body = {"message": f"echo {GH_TOKEN} {VAULT_TOKEN}"}
        result = ValidationResult()
        _probe_webhook_health(
            fleet, "production",
            {"group_vars/production/secrets.yml": {"secrets": {"github_admin_token": VAULT_TOKEN}}},
            result, http=fake, gh_run=gh_run,
        )
        assert len(result.failed) == 1 and label in result.failed[0]
        assert GH_TOKEN not in _lines(result) and VAULT_TOKEN not in _lines(result)


def test_validate_cli_never_prints_a_token(fleet: Path, monkeypatch: pytest.MonkeyPatch):
    """The full verb, JSON and human, with the token from gh and from the vault."""
    from bay_cli.commands import validate as validate_mod

    real = validate_mod._probe_webhook_health
    for gh_run in (None, FakeGh(out=GH_TOKEN)):
        for fail in (None, 403):
            fake = FakeGitHub(_healthy())
            if fail:
                fake.fail[("GET", "/hooks")] = fail
            monkeypatch.setattr(
                validate_mod, "_probe_webhook_health",
                lambda *a, _f=fake, _g=gh_run, **k: real(*a, **{**k, "http": _f, "gh_run": _g}),
            )
            for mode in ([], ["--json"]):
                result = runner.invoke(app, ["--fleet", str(fleet), *mode, "validate",
                                             "--check-webhook-health"])
                text = result.output + str(result.exception or "")
                assert "Webhook health" in text or "webhook" in text.lower()
                assert GH_TOKEN not in text and VAULT_TOKEN not in text
                assert HOOK_SECRET not in text


# ── prune-webhooks ────────────────────────────────────────────────────────


def _prune(fleet: Path, monkeypatch: pytest.MonkeyPatch, hooks: list[dict], *args: str,
           gh_run: Any = None):
    fake = FakeGitHub(hooks)
    monkeypatch.setattr(requests, "request", fake.request)
    if gh_run is not None:
        monkeypatch.setattr(gh, "gh_run", gh_run)
    result = runner.invoke(app, ["--fleet", str(fleet), *args, "service", "prune-webhooks",
                                 "acme/shop", *([] if "--json" in args else [])])
    return result, fake


ORPHAN = "https://deploy.eu2.acme.example/webhook/gone"
FOREIGN = "https://deploy.other.example/webhook/gone"


def _prune_hooks() -> list[dict]:
    return [*_healthy(), bay_hook(30, ORPHAN), bay_hook(31, FOREIGN), bay_hook(32, DOCS_URL)]


def test_prune_finds_an_orphan_under_a_box_domain(fleet: Path, monkeypatch: pytest.MonkeyPatch):
    fake = FakeGitHub(_prune_hooks())
    monkeypatch.setattr(requests, "request", fake.request)
    result = runner.invoke(app, ["--fleet", str(fleet), "--json", "--yes", "service",
                                 "prune-webhooks", "acme/shop"])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.stdout)["data"]
    assert [o["url"] for o in doc["orphans"]] == [ORPHAN]
    assert doc["deleted"] == [30] and doc["token_source"] == "vault"
    # The foreign hook, the claimed hooks and the staging target stay.
    assert set(fake.hooks) == {1, 2, 3, 4, 31, 32}
    (delete,) = [c for c in fake.calls if c["method"] == "DELETE"]
    assert delete["url"] == "https://api.github.com/repos/acme/shop/hooks/30"
    assert delete["allow_redirects"] is False and delete["timeout"] == gh.API_TIMEOUT


def test_prune_json_without_yes_deletes_nothing(fleet: Path, monkeypatch: pytest.MonkeyPatch):
    """--json cannot ask, so without --yes it stops before any DELETE."""
    fake = FakeGitHub(_prune_hooks())
    monkeypatch.setattr(requests, "request", fake.request)
    result = runner.invoke(app, ["--fleet", str(fleet), "--json", "service",
                                 "prune-webhooks", "acme/shop"])
    assert result.exit_code == 1, result.output
    text = result.output + str(result.exception or "")
    assert "only with --yes" in text
    assert [c["method"] for c in fake.calls] == ["GET"]
    assert len(fake.hooks) == 7


def test_prune_dry_run_deletes_nothing(fleet: Path, monkeypatch: pytest.MonkeyPatch):
    fake = FakeGitHub(_prune_hooks())
    monkeypatch.setattr(requests, "request", fake.request)
    result = runner.invoke(app, ["--fleet", str(fleet), "service", "prune-webhooks",
                                 "acme/shop", "--dry-run"])
    assert result.exit_code == 0, result.output
    assert "30" in result.output and "token: vault github_admin_token" in result.output
    assert [c["method"] for c in fake.calls] == ["GET"]
    assert len(fake.hooks) == 7


def test_prune_keeps_hooks_the_targets_claim(fleet: Path, monkeypatch: pytest.MonkeyPatch):
    fake = FakeGitHub([*_healthy(), bay_hook(9, "https://deploy.acme.example/webhook/tool-echo")])
    monkeypatch.setattr(requests, "request", fake.request)
    result = runner.invoke(app, ["--fleet", str(fleet), "--yes", "service", "prune-webhooks",
                                 "acme/shop"])
    assert result.exit_code == 0, result.output
    assert "No orphan webhooks" in result.output
    assert not [c for c in fake.calls if c["method"] == "DELETE"]


def test_prune_without_webhook_table_says_so(fleet: Path, monkeypatch: pytest.MonkeyPatch):
    text = (fleet / "bay.fleet.toml").read_text()
    (fleet / "bay.fleet.toml").write_text(text.split("[webhook]")[0])
    fake = FakeGitHub(_prune_hooks())
    monkeypatch.setattr(requests, "request", fake.request)
    result = runner.invoke(app, ["--fleet", str(fleet), "service", "prune-webhooks", "acme/shop"])
    assert result.exception.exit_code == 4
    text = result.output + str(result.exception or "")
    assert "[webhook]" in text and "group_vars/all/main.yml" not in text
    assert fake.calls == []


def test_prune_stops_when_a_project_cannot_be_read(fleet: Path, monkeypatch: pytest.MonkeyPatch):
    """Its hooks would look like orphans: prune deletes nothing."""
    (fleet / "group_vars" / "production" / "main.yml").write_text("---\n")  # no build_server
    fake = FakeGitHub(_prune_hooks())
    monkeypatch.setattr(requests, "request", fake.request)
    result = runner.invoke(app, ["--fleet", str(fleet), "--yes", "service", "prune-webhooks",
                                 "acme/shop"])
    assert result.exit_code != 0
    assert "api" in (result.output + str(result.exception or ""))
    assert fake.calls == []


def test_prune_uses_the_gh_login_and_names_it_on_403(
    fleet: Path, monkeypatch: pytest.MonkeyPatch
):
    fake_gh = FakeGh(out=GH_TOKEN)
    monkeypatch.setattr(gh, "gh_run", fake_gh)
    fake = FakeGitHub(_prune_hooks())
    fake.fail[("GET", "/hooks")] = 403
    fake.fail_body = {"message": f"echo {GH_TOKEN}"}
    monkeypatch.setattr(requests, "request", fake.request)
    result = runner.invoke(app, ["--fleet", str(fleet), "service", "prune-webhooks", "acme/shop",
                                 "--dry-run"])
    assert result.exception.exit_code == 4
    text = result.output + str(result.exception or "") + repr(result.exception)
    assert "gh login cannot read the webhooks of acme/shop (HTTP 403)" in text
    assert GH_TOKEN not in text
    assert fake_gh.calls and fake.calls[0]["headers"]["Authorization"] == f"Bearer {GH_TOKEN}"


def test_prune_404_keeps_its_not_found_exit(fleet: Path, monkeypatch: pytest.MonkeyPatch):
    fake = FakeGitHub()
    fake.fail[("GET", "/hooks")] = 404
    monkeypatch.setattr(requests, "request", fake.request)
    result = runner.invoke(app, ["--fleet", str(fleet), "service", "prune-webhooks", "acme/shop"])
    assert result.exception.exit_code == 1 and "HTTP 404" in str(result.exception)


@pytest.mark.parametrize("source", ["gh", "vault"])
@pytest.mark.parametrize("mode", [[], ["--json"]])
def test_prune_never_prints_a_token(
    fleet: Path, monkeypatch: pytest.MonkeyPatch, source: str, mode: list[str]
):
    if source == "gh":
        monkeypatch.setattr(gh, "gh_run", FakeGh(out=GH_TOKEN))
    used = GH_TOKEN if source == "gh" else VAULT_TOKEN
    for fail in (None, 403, 500, requests.ConnectionError(f"x {used}")):
        fake = FakeGitHub(_prune_hooks())
        if fail is not None:
            fake.fail[("DELETE", "/hooks/30")] = fail
            fake.fail_body = {"message": f"echo {used}"}
        monkeypatch.setattr(requests, "request", fake.request)
        result = runner.invoke(app, ["--fleet", str(fleet), *mode, "--yes", "service",
                                     "prune-webhooks", "acme/shop"])
        text = result.output + str(result.exception or "") + repr(result.exception)
        assert "acme/shop" in text
        assert GH_TOKEN not in text and VAULT_TOKEN not in text and HOOK_SECRET not in text
        if mode and fail is None:
            assert json.loads(result.stdout)["data"]["token_source"] == source


# ── the sibling rule matches the receiver ─────────────────────────────────


def _group_services_data() -> dict:
    def svc(dockerfile: str, **extra) -> dict:
        build = {
            "repo": "git@github.com:Org/shop.git",
            "branch": "main",
            "bay_toml_path": "bay.toml",
            "dockerfile": dockerfile,
            "strategy": "remote",
        }
        build.update(extra)
        return {"build": build, "access": "public"}

    return {
        "services": {
            "shop": svc("Dockerfile"),
            "shop-app": svc("Dockerfile.app"),
            "shop-ping": svc("Dockerfile.app"),
            # Shares the main build: probed on its own, as before.
            "shop-admin": svc("Dockerfile", shared_from="shop"),
        },
        "accessories": {},
    }



def test_push_sibling_groups_match_the_receiver_filter():
    """Same groups as filter_plugins `bay_push_siblings`, which the receiver uses."""
    import sys

    from bay_cli.github_webhook import push_sibling_groups

    sys.path.insert(0, str(Path(__file__).parent.parent / "filter_plugins"))
    from bay_filters import bay_push_siblings

    services = _group_services_data()["services"]
    services["docs"] = {"build": {"repo": "git@github.com:Org/shop.git", "bay_toml_path": "docs/bay.toml"}}
    services["other"] = {"build": {"repo": "git@github.com:Org/shop.git", "branch": "dev",
                                   "bay_toml_path": "bay.toml"}}
    # In-fleet projects (bay_project): two from the same repo and branch.
    for name, project, dockerfile in (
        ("tool", "tool", "Dockerfile"), ("tool-echo", "tool", "Dockerfile.echo"),
        ("probe", "probe", "Dockerfile.probe"), ("probe-sink", "probe", "Dockerfile.sink"),
    ):
        services[name] = {"build": {"repo": "git@github.com:Org/tools.git", "bay_project": project,
                                    "dockerfile": dockerfile, "strategy": "remote"}}
    # Same name as a bay_toml_path value: never the same project.
    services["odd"] = {"build": {"repo": "git@github.com:Org/shop.git", "bay_project": "bay.toml",
                                 "strategy": "remote"}}
    groups = push_sibling_groups(services)
    assert groups == [["probe", "probe-sink"], ["shop", "shop-app", "shop-ping"], ["tool", "tool-echo"]]
    for group in groups:
        for name in group:
            assert bay_push_siblings(services, name) == [n for n in group if n != name]
    for name in ("shop-admin", "docs", "other", "odd"):
        assert not any(name in g for g in groups)
