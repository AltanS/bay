"""The publish gates must fail closed, and must read more than file contents.

P3-53: a push over an unknown remote commit scanned nothing and passed, and
`leak-scan.sh <bad ref>` printed "clean", because a git error looks the same as
"no match" to a pipeline.

P3-54: a client name in a commit message, a tag message, an author address or a
file name went public, because only file contents were read. The host check also
knew few TLDs.

Planted values are assembled from fragments, so this file passes the scan that
it tests.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOK = _REPO_ROOT / ".githooks" / "pre-push"
_SCAN = _REPO_ROOT / "scripts" / "leak-scan.sh"

IDENTIFIER = "test" + "lab"
LEAKED_IP = "45.33." + "32.156"
CLIENT_NAME = "Jane Client"
CLIENT_EMAIL = "jane@" + "kunde-firma" + ".de"
HEX_SECRET = "9f2c1ab47de03516" + "82bc4409ff17ea2d5c60b731"


def _run(cmd: list[str], cwd: Path, stdin: str | None = None, **env: str):
    return subprocess.run(
        cmd,
        cwd=cwd,
        env={**os.environ, **env},
        input=stdin,
        capture_output=True,
        text=True,
    )


def _git(repo: Path, *args: str, **env: str) -> str:
    result = _run(["git", *args], repo, **env)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout.strip()


def _commit(repo: Path, message: str, name: str = "", content: str = "x\n", **env: str) -> str:
    if name:
        (repo / name).write_text(content)
        _git(repo, "add", "-A")
    _git(repo, "commit", "--allow-empty", "-m", message, **env)
    return _git(repo, "rev-parse", "HEAD")


def _push(repo: Path, *args: str):
    return _run(["git", "push", *(args or ("origin", "main"))], repo)


def _scan(repo: Path, *args: str, stdin: str | None = None):
    return _run(["bash", "scripts/leak-scan.sh", *args], repo, stdin)


def _assert_denied(result, *needles: str) -> None:
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "DENIED" in out
    for needle in needles:
        assert needle in out


@pytest.fixture(autouse=True)
def _isolated_git_config(tmp_path, monkeypatch):
    """A global hooksPath, signing key or identity must not steer these tests."""
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture()
def repo(tmp_path: Path) -> Path:
    """A repo with the hook on, and one clean commit already on the remote."""
    bare = tmp_path / "remote.git"
    work = tmp_path / "work"
    _git(tmp_path, "init", "--bare", "-b", "main", str(bare))
    _git(tmp_path, "init", "-b", "main", str(work))
    _git(work, "config", "user.name", "Dev")
    _git(work, "config", "user.email", "dev@example.com")
    (work / ".githooks").mkdir()
    (work / "scripts").mkdir()
    shutil.copy2(_HOOK, work / ".githooks" / "pre-push")
    shutil.copy2(_SCAN, work / "scripts" / "leak-scan.sh")
    (work / ".githooks" / "pre-push").chmod(0o755)
    _git(work, "config", "core.hooksPath", ".githooks")
    _git(work, "remote", "add", "origin", str(bare))
    _commit(work, "chore: initial", "README.md")
    first = _push(work)
    assert first.returncode == 0, first.stdout + first.stderr
    assert "guards passed" in first.stdout
    return work


def _advance_remote_behind_our_back(repo: Path, tmp_path: Path) -> None:
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(tmp_path / "remote.git"), str(other))
    _git(other, "config", "user.name", "Dev")
    _git(other, "config", "user.email", "dev@example.com")
    _commit(other, "docs: from another machine", "other.md")
    _git(other, "push", "origin", "main")


# ── P3-53: fail closed ──────────────────────────────────────────────────


def test_forced_push_over_an_unknown_remote_commit_is_scanned(repo, tmp_path):
    _advance_remote_behind_our_back(repo, tmp_path)
    bad = _commit(repo, "docs: oops", "notes.md", f"server {LEAKED_IP}\n")
    _assert_denied(_push(repo, "--force", "origin", "main"), bad, LEAKED_IP)


def test_clean_forced_push_over_an_unknown_remote_commit_passes(repo, tmp_path):
    _advance_remote_behind_our_back(repo, tmp_path)
    _commit(repo, "docs: fine", "notes.md")
    result = _push(repo, "--force", "origin", "main")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "leak-scan 1 commit(s)" in result.stdout


def test_push_is_refused_when_the_commits_cannot_be_listed(repo):
    """A ref that is not a commit (here a tree) used to list nothing and pass."""
    tree = _git(repo, "rev-parse", "HEAD^{tree}")
    _assert_denied(_push(repo, "origin", f"{tree}:refs/tags/tree"), "cannot list the commits")


@pytest.mark.parametrize("ref", ["no-such-ref", "0" * 39 + "1", "", "--bogus"])
def test_bad_ref_exits_2(repo, ref):
    result = _scan(repo, ref)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "clean" not in result.stdout


@pytest.mark.parametrize("ref_type", ["commit", "tree"])
def test_valid_refs_still_scan(repo, ref_type):
    result = _scan(repo, _git(repo, "rev-parse", f"HEAD^{{{ref_type}}}"))
    assert result.returncode == 0, result.stdout + result.stderr
    assert "clean" in result.stdout


def test_a_failing_git_grep_is_not_clean(repo):
    """Break one pathspec, as a bad edit of the script would."""
    script = repo / "scripts" / "leak-scan.sh"
    text = script.read_text()
    assert "EXCLUDES=(':!.venv'" in text
    script.write_text(text.replace("EXCLUDES=(':!.venv'", "EXCLUDES=(':(bogus)x'", 1))
    result = _scan(repo)
    assert result.returncode == 2, result.stdout + result.stderr
    assert "clean" not in result.stdout


def test_an_unreadable_object_is_not_clean(repo):
    """git grep reports this with exit 1, the same code as "no match"."""
    _commit(repo, "docs: notes", "notes.md", "unique content\n")
    blob = _git(repo, "rev-parse", "HEAD:notes.md")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    result = _scan(repo, "HEAD")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "clean" not in result.stdout


# ── P3-54: messages, identities, names ──────────────────────────────────


def test_leak_in_a_commit_message_is_denied(repo):
    bad = _commit(repo, f"fix: deploy for {IDENTIFIER}")
    _commit(repo, "docs: a clean tip")
    _assert_denied(_push(repo), f"message of commit {bad}", IDENTIFIER)


def test_leak_in_a_tag_message_is_denied_on_a_published_commit(repo):
    """The tag adds no commit, so the commit loop alone never sees it."""
    _git(repo, "tag", "-a", "v1", "-m", f"release for {IDENTIFIER}")
    _assert_denied(_push(repo, "origin", "v1"), "message of tag v1", IDENTIFIER)


def test_leak_in_a_nested_tag_is_denied(repo):
    _git(repo, "tag", "-a", "inner", "-m", f"for {IDENTIFIER}")
    _git(repo, "tag", "-a", "outer", "-m", "fine", "inner")
    _assert_denied(_push(repo, "origin", "outer"), "message of tag inner")


def test_clean_and_signed_tags_pass(repo):
    signature = "aB3xY9zQ7wE2rT5yU8iO" + "1pA4sD6fG0hJ" + "kLmN8"
    message = f"v2\n-----BEGIN PGP SIGNATURE-----\n\n{signature}\n-----END PGP SIGNATURE-----"
    _git(repo, "tag", "-a", "v1", "-m", "release v1")
    _git(repo, "tag", "-a", "v2", "-m", message)
    _git(repo, "tag", "light")
    result = _push(repo, "origin", "v1", "v2", "light")
    assert result.returncode == 0, result.stdout + result.stderr


def test_leak_in_a_ref_name_is_denied(repo):
    result = _push(repo, "origin", f"main:refs/heads/fix/{IDENTIFIER}")
    _assert_denied(result, "ref names", IDENTIFIER)


def test_leak_in_a_file_name_is_denied(repo):
    bad = _commit(repo, "docs: add a runbook", f"{IDENTIFIER}-runbook.md")
    _git(repo, "mv", f"{IDENTIFIER}-runbook.md", "runbook.md")
    _commit(repo, "docs: rename it")
    assert _scan(repo).returncode == 0
    _assert_denied(_push(repo), bad, "file NAME", IDENTIFIER)


def test_leak_in_a_file_name_is_red_in_a_worktree_scan(repo):
    _commit(repo, "docs: add", f"{IDENTIFIER}.md")
    result = _scan(repo)
    assert result.returncode == 1
    assert "file NAME" in result.stdout


@pytest.mark.parametrize("role", ["AUTHOR", "COMMITTER"])
def test_new_identity_is_denied_until_it_is_allowed(repo, role):
    env = {f"GIT_{role}_NAME": CLIENT_NAME, f"GIT_{role}_EMAIL": CLIENT_EMAIL}
    _commit(repo, "docs: fine", "notes.md", **env)
    _assert_denied(_push(repo), "new identity", CLIENT_EMAIL, "bay.publicIdentity")

    _git(repo, "config", "--add", "bay.publicIdentity", f"{CLIENT_NAME} <{CLIENT_EMAIL}>")
    result = _push(repo)
    assert result.returncode == 0, result.stdout + result.stderr


def test_new_tagger_identity_is_denied(repo):
    env = {"GIT_COMMITTER_NAME": CLIENT_NAME, "GIT_COMMITTER_EMAIL": CLIENT_EMAIL}
    _git(repo, "tag", "-a", "v1", "-m", "release", **env)
    _assert_denied(_push(repo, "origin", "v1"), "tag v1", CLIENT_EMAIL)


def test_identity_that_the_remote_carries_needs_no_entry(repo):
    env = {"GIT_AUTHOR_NAME": CLIENT_NAME, "GIT_AUTHOR_EMAIL": CLIENT_EMAIL}
    _commit(repo, "docs: one", **env)
    _git(repo, "push", "--no-verify", "origin", "main")
    _commit(repo, "docs: two", **env)
    result = _push(repo)
    assert result.returncode == 0, result.stdout + result.stderr


def test_identity_known_to_another_remote_only_is_denied(repo, tmp_path):
    """A private remote must not vouch for a push to the public one."""
    _git(tmp_path, "init", "--bare", str(tmp_path / "private.git"))
    _git(repo, "remote", "add", "private", str(tmp_path / "private.git"))
    env = {"GIT_AUTHOR_NAME": CLIENT_NAME, "GIT_AUTHOR_EMAIL": CLIENT_EMAIL}
    _commit(repo, "docs: one", **env)
    _git(repo, "push", "--no-verify", "private", "main")
    _assert_denied(_push(repo), "new identity")


def test_first_push_to_an_empty_remote_does_not_trust_local_history(repo, tmp_path):
    """No tracking ref matches: git must not fall back to HEAD."""
    _git(tmp_path, "init", "--bare", str(tmp_path / "fork.git"))
    _git(repo, "remote", "add", "fork", str(tmp_path / "fork.git"))
    env = {"GIT_AUTHOR_NAME": CLIENT_NAME, "GIT_AUTHOR_EMAIL": CLIENT_EMAIL}
    _commit(repo, "docs: one", **env)
    _assert_denied(_push(repo, "fork", "main"), "new identity")


def test_ordinary_message_trailers_pass(repo):
    """A revert quotes a full SHA, and these addresses exist to be published."""
    sha = _git(repo, "rev-parse", "HEAD")
    _commit(
        repo,
        f"Revert a change\n\nThis reverts commit {sha}.\n\n"
        "Co-Authored-By: Claude <noreply@anthropic.com>\n"
        "Co-Authored-By: Dev <1234+dev@users.noreply.github.com>",
    )
    result = _push(repo)
    assert result.returncode == 0, result.stdout + result.stderr


def test_hex_that_is_no_commit_is_red_in_a_message(repo):
    _commit(repo, f"This reverts commit {HEX_SECRET}.")
    _assert_denied(_push(repo), HEX_SECRET)


# ── P3-54: TLD tiers ────────────────────────────────────────────────────


@pytest.mark.parametrize("tld", ["ch", "uk", "xyz", "biz", "tech"])
def test_apex_tier_matches_a_bare_domain(repo, tld):
    host = "firma." + tld
    result = _scan(repo, "--stdin", "text", stdin=f"see {host} for it\n")
    assert result.returncode == 1, result.stdout + result.stderr
    assert host in result.stderr


@pytest.mark.parametrize("tld", ["eu", "at", "fr", "nl", "shop", "store", "info"])
def test_chain_tier_needs_three_labels(repo, tld):
    host = "kunde." + tld
    red = _scan(repo, "--stdin", "text", stdin=f"see api.{host} for it\n")
    assert red.returncode == 1, red.stdout + red.stderr
    assert host in red.stderr
    # The documented limit: two labels look like code.
    assert _scan(repo, "--stdin", "text", stdin=f"see {host} for it\n").returncode == 0


def test_code_that_looks_like_a_domain_stays_green(repo):
    code = "console.info(x)\nrebuild.sh\nself.store\nlogger.info('x')\n${var.at}\n"
    result = _scan(repo, "--stdin", "text", stdin=code)
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_real_file_passes_its_own_scan(repo):
    text = Path(__file__).read_text() + _HOOK.read_text()
    (repo / "copy.txt").write_text(text)
    _git(repo, "add", "-A")
    result = _scan(repo)
    assert result.returncode == 0, result.stdout + result.stderr
