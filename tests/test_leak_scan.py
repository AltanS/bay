"""`scripts/leak-scan.sh` must actually go RED.

This repo has been bitten by a green guard once already: the first version of
leak-scan matched a lowercase denylist case-sensitively against occurrences
that were all uppercase, and had no credential check at all, so it reported
"clean" for its entire life while a live API key sat in `tests/`. It had no
test. This is that test.

Every case below plants ONE shape into an otherwise clean scratch repo, runs
the real script against it, and asserts a non-zero exit AND that the offending
value is named in the output. The re-injection discipline: a guard nobody has
watched go red is not a guard.

Reproduce any single case by hand with, e.g.:

    tmp=$(mktemp -d) && cd "$tmp" && git init -q . && mkdir scripts \\
      && cp ~/projects/bay-public/scripts/leak-scan.sh scripts/ \\
      && printf 'key = "%s"\\n' "$(LC_ALL=C tr -dc 'a-z0-9' </dev/urandom | head -c40)" \\
        > planted.py \\
      && git add -A && bash scripts/leak-scan.sh; echo "exit=$?"

No planted value in this file is a literal: each is either ASSEMBLED FROM
FRAGMENTS at import time or generated at random. A literal here would make this
file fail the very scan it is testing.
"""

from __future__ import annotations

import random
import shutil
import string
import subprocess
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCAN = _REPO_ROOT / "scripts" / "leak-scan.sh"

# ── planted shapes, all assembled from fragments ────────────────────────
# 40 chars of [a-z0-9]. This is the shape tier (b2) was added for: tier (b)
# requires an uppercase character, so this used to walk straight through.
# Generated per run rather than written down. A literal here would be a real
# high-entropy blob in the tree, and this repo's own scan would (correctly)
# fail on it. 40 draws from a 36-symbol alphabet land near 4.7 bits/char, well
# above the scan's 3.6 floor, so the shape is stable even though the value is not.
LOWER_KEY = "".join(random.choices(string.ascii_lowercase + string.digits, k=40))
# Mixed case + digits: the original tier (b).
MIXED_KEY = "aB3xY9zQ7wE2rT5yU8iO" + "1pA4sD6fG0hJ"
# 40 hex chars: tier (c).
HEX_BLOB = "9f2c1ab47de03516" + "82bc4409ff17ea2d5c60b731"
# Section 1 denylist.
IDENTIFIER = "test" + "lab"
# Section 2: a real-looking public address, not RFC 5737 / RFC 1918 / CGNAT
# and not a well-known resolver.
LEAKED_IP = "45.33." + "32.156"


def _git(*args: str, cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


@pytest.fixture()
def scratch(tmp_path: Path) -> Path:
    """A clean git repo carrying a copy of the real scan script."""
    repo = tmp_path / "work"
    (repo / "scripts").mkdir(parents=True)
    subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "init", str(repo)],
        check=True,
        capture_output=True,
    )
    _git("config", "user.email", "dev@example.com", cwd=repo)
    _git("config", "user.name", "Dev", cwd=repo)
    _git("config", "commit.gpgsign", "false", cwd=repo)
    shutil.copy2(_SCAN, repo / "scripts" / "leak-scan.sh")
    (repo / "README.md").write_text(
        "# scratch\n\nDocs use 192.0.2.1 and example.com, as they should.\n"
    )
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", "chore: initial", cwd=repo)
    return repo


def _scan(repo: Path, ref: str | None = None) -> subprocess.CompletedProcess:
    cmd = ["bash", "scripts/leak-scan.sh"]
    if ref:
        cmd.append(ref)
    return subprocess.run(cmd, cwd=repo, capture_output=True, text=True)


def _plant(repo: Path, name: str, content: str) -> None:
    (repo / name).write_text(content)
    _git("add", "-A", cwd=repo)
    _git("commit", "-m", f"test: plant {name}", cwd=repo)


def test_clean_tree_is_green(scratch):
    """The negative control. Without it, a scan that always fails looks perfect."""
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "clean" in result.stdout


def test_lowercase_digit_key_is_red(scratch):
    """The S14 gap: [a-z0-9] only, so tier (b)'s uppercase requirement misses it."""
    _plant(scratch, "planted.py", f'API_KEY = "{LOWER_KEY}"\n')
    result = _scan(scratch)
    assert result.returncode != 0, result.stdout + result.stderr
    assert LOWER_KEY in result.stdout + result.stderr


def test_mixed_case_blob_is_red(scratch):
    _plant(scratch, "planted.py", f'TOKEN = "{MIXED_KEY}"\n')
    result = _scan(scratch)
    assert result.returncode != 0
    assert MIXED_KEY in result.stdout + result.stderr


def test_bare_hex_blob_is_red(scratch):
    _plant(scratch, "planted.py", f'SECRET = "{HEX_BLOB}"\n')
    result = _scan(scratch)
    assert result.returncode != 0
    assert HEX_BLOB in result.stdout + result.stderr


def test_hex_with_digest_context_is_green(scratch):
    """A `sha256:` digest is a pin, not a secret — the context allowlist."""
    _plant(scratch, "planted.yml", f"image: example/app@sha256:{HEX_BLOB}\n")
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr


def test_hex_with_frozen_spec_hash_context_is_green(scratch):
    """A frozen `bay_spec_hash` output in a test is a digest of public shape."""
    _plant(scratch, "planted.py", f'_FROZEN_SPEC_HASH = "{HEX_BLOB}"\n')
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr


def test_frozen_spec_hash_context_does_not_absolve_a_neighbour(scratch):
    """Control: the allowlist is the exact assignment, not the whole file.

    Without this, adding the context above could quietly green a real secret
    that happened to share a file with a frozen hash.
    """
    other = "3c9d18fe74b25a60" + "91ad72bb08e6fc4a1d55e0c3"
    _plant(
        scratch,
        "planted.py",
        f'_FROZEN_SPEC_HASH = "{HEX_BLOB}"\nAPI_KEY = "{other}"\n',
    )
    result = _scan(scratch)
    assert result.returncode != 0
    assert other in result.stdout + result.stderr


def test_denylisted_identifier_is_red(scratch):
    _plant(scratch, "planted.md", f"Deployed for {IDENTIFIER} last week.\n")
    result = _scan(scratch)
    assert result.returncode != 0
    assert IDENTIFIER in (result.stdout + result.stderr).lower()


def test_denylisted_identifier_is_red_in_any_case(scratch):
    """The original bug: a lowercase denylist grepped case-sensitively."""
    _plant(scratch, "planted.md", f"Deployed for {IDENTIFIER.upper()} last week.\n")
    result = _scan(scratch)
    assert result.returncode != 0


def test_real_public_ip_is_red(scratch):
    _plant(scratch, "planted.yml", f"ansible_host: {LEAKED_IP}\n")
    result = _scan(scratch)
    assert result.returncode != 0
    assert LEAKED_IP in result.stdout + result.stderr


def test_documentation_ip_stays_green(scratch):
    _plant(scratch, "planted.yml", "ansible_host: 203.0.113.9\n")
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr


# IANA special-purpose addresses (RFC 6890). None can name a real host, and
# the egress block list names them. Assembled from fragments, like the rest.
SPECIAL_PURPOSE_IPS = [
    "169.254." + "169.254",
    "192.0." + "0.0",
    "198.18." + "0.0",
    "198.19." + "255.1",
    "224.0." + "0.0",
    "240.0." + "0.1",
    "254.1." + "1.1",
]
# Real-looking public addresses one step outside those ranges.
NEIGHBOUR_IPS = [
    "198.20." + "0.1",
    "169.253." + "1.1",
    "192.0." + "1.1",
    "223.255." + "255.1",
]


@pytest.mark.parametrize("ip", SPECIAL_PURPOSE_IPS)
def test_special_purpose_ip_stays_green(scratch, ip):
    _plant(scratch, "planted.yml", f"blocked: {ip}\n")
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize("ip", NEIGHBOUR_IPS)
def test_public_ip_next_to_a_special_purpose_range_is_red(scratch, ip):
    _plant(scratch, "planted.yml", f"ansible_host: {ip}\n")
    result = _scan(scratch)
    assert result.returncode != 0
    assert ip in result.stdout + result.stderr


def test_untracked_file_is_noted_but_does_not_change_the_status(scratch):
    (scratch / "new.txt").write_text("not added yet\n")
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "1 untracked file(s) were not scanned" in result.stderr
    assert "leak-scan: clean" in result.stdout


def test_no_untracked_note_when_everything_is_tracked(scratch):
    result = _scan(scratch)
    assert "untracked" not in result.stdout + result.stderr


def test_scan_of_a_past_ref_sees_a_leak_the_worktree_no_longer_has(scratch):
    """The pre-push hook depends on this: history, not worktree."""
    _plant(scratch, "planted.py", f'API_KEY = "{LOWER_KEY}"\n')
    bad = _git("rev-parse", "HEAD", cwd=scratch).stdout.strip()
    _plant(scratch, "planted.py", 'API_KEY = "redacted"\n')

    assert _scan(scratch).returncode == 0
    stale = _scan(scratch, bad)
    assert stale.returncode != 0
    assert LOWER_KEY in stale.stdout + stale.stderr


# ── the 0.3.0 history fixture allowlist ─────────────────────────────────
# Two credential-shaped literals sit in already-written 0.3.0 commits, from
# before the assemble-from-fragments discipline landed. `scripts/leak-scan.sh`
# absolves them BY EXACT VALUE so the pre-push per-commit gate can pass without
# a history rewrite. These tests pin both halves of that bargain: the fixtures
# are green, and they do NOT shield a real secret sharing their line.
#
# Both are assembled from fragments here, same rule as every other value in
# this file — a literal would put the value back in the tree at HEAD.
HISTORIC_LOWER_FIXTURE = "kaqs5jwr4rzaug5" + "jlv5cvj9agu8olh4s05clrx5t"
HISTORIC_PEM_FIXTURE = "-----BEGIN " + "OPENSSH PRIVATE KEY" + "-----"
# A real GitHub PAT is ghp_ + exactly 36 chars; assembled, never a literal.
REAL_PAT = "ghp_" + "".join(random.choices(string.ascii_letters + string.digits, k=36))


def test_historic_lowercase_fixture_is_allowlisted(scratch):
    _plant(scratch, "planted.py", f'EXAMPLE = "{HISTORIC_LOWER_FIXTURE}"\n')
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr


def test_historic_pem_fixture_is_allowlisted(scratch):
    _plant(scratch, "planted.py", f'BANNER = "{HISTORIC_PEM_FIXTURE}"\n')
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr


def test_lowercase_fixture_does_not_shield_a_secret_on_its_line(scratch):
    """The allowlist is anchored to one exact candidate, not to the line."""
    _plant(
        scratch,
        "planted.py",
        f'EXAMPLE = "{HISTORIC_LOWER_FIXTURE}"  # real: {LOWER_KEY}\n',
    )
    result = _scan(scratch)
    assert result.returncode != 0, result.stdout + result.stderr
    assert LOWER_KEY in result.stdout + result.stderr


def test_pem_fixture_does_not_shield_a_secret_on_its_line(scratch):
    """The PEM banner is stripped as a SUBSTRING, then the line is re-tested."""
    _plant(
        scratch,
        "planted.py",
        f'answers = ["{HISTORIC_PEM_FIXTURE}", "{REAL_PAT}"]\n',
    )
    result = _scan(scratch)
    assert result.returncode != 0, result.stdout + result.stderr
    out = result.stdout + result.stderr
    assert REAL_PAT in out
    # Named by section 3(a) specifically — the entropy tiers would also catch a
    # PAT, so without this the test would pass even if the strip broke 3(a).
    assert "Credential-shaped token found" in out


def test_pem_fixture_does_not_shield_another_pem_banner(scratch):
    """Only the OPENSSH banner is blessed; every other PRIVATE KEY banner fails."""
    other = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"
    _plant(scratch, "planted.py", f'a = ["{HISTORIC_PEM_FIXTURE}", "{other}"]\n')
    result = _scan(scratch)
    assert result.returncode != 0, result.stdout + result.stderr


def test_public_docs_host_is_allowlisted(scratch):
    """Exact host bay.sprqvntrs.com is allowed in README and docs."""
    org_apex = "sprq" + "vntrs" + "." + "com"
    _plant(scratch, "README.md", f"Docs: https://bay.{org_apex}/docs/onboarding\n")
    result = _scan(scratch)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "prefix",
    [
        "eu.bay.",
        "deploy.infra.bay.",
        "",
        "other.",
    ],
)
def test_public_docs_host_does_not_shield_subdomains_or_apex(scratch, prefix):
    """Allowlisting the public docs host must never hide infra subdomains or apex."""
    org_apex = "sprq" + "vntrs" + "." + "com"
    _plant(scratch, "README.md", f"Host: https://{prefix}{org_apex}/\n")
    result = _scan(scratch)
    assert result.returncode != 0, result.stdout + result.stderr
