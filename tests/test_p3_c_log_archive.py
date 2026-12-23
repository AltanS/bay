"""Log archive: scrub, classify, rotate and prune without losing or keeping the wrong lines.

Every test runs the rendered script. `systemctl` and `docker` are stubs that
come first on PATH; the text tools are the real ones, except where a test
makes `gzip` or `grep` fail on purpose.
"""

from __future__ import annotations

import gzip
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ROLES = _REPO_ROOT / "roles"
_TEMPLATES = _ROLES / "log_archive" / "templates"

_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from helpers import make_ansible_env  # noqa: E402

_SVC = "api"
_TIMER = f"bay-logarchive@{_SVC}.timer"
_SECRET = "jane@example.com"


class Box:
    """One archived service in a scratch folder, plus the stub tools."""

    def __init__(self, tmp_path: Path):
        self.stack = tmp_path / "stack"
        self.dir = self.stack / "logs" / "services" / _SVC
        self.dir.mkdir(parents=True)
        self.live = self.dir / "live.log"
        self.prune_log = self.dir / ".prune-log"
        self.bin = tmp_path / "stubs"
        self.bin.mkdir()
        self.calls = tmp_path / "systemctl.calls"
        self.calls.write_text("")
        self.stub("systemctl", f'echo "$*" >>"{self.calls}"')

    def stub(self, name: str, body: str) -> None:
        path = self.bin / name
        path.write_text(f"#!{shutil.which('bash')}\n{body}\n")
        path.chmod(0o755)

    def break_gzip_compression(self) -> None:
        """Compression writes a few bytes and fails, as on a full disk. Reading works."""
        real = shutil.which("gzip")
        self.stub(
            "gzip",
            'case " $* " in *" -9 "*) printf partial; echo "disk full" >&2; exit 1 ;; esac\n'
            f'exec "{real}" "$@"',
        )

    def retention(self, **values) -> None:
        body = {"mode": "normal", "days": "", "max_total_size": "", "compress": "true", **values}
        (self.dir / ".retention").write_text("".join(f"{k}='{v}'\n" for k, v in body.items()))

    def run(self, template: str, *args: str) -> subprocess.CompletedProcess[str]:
        rendered = make_ansible_env(_TEMPLATES).get_template(template).render(
            ansible_managed="test",
            app_user="nobody",
            log_archive_group="nogroup",
            inventory_hostname="host1",
            region="",
        )
        script = self.bin.parent / template.removesuffix(".j2")
        script.write_text(rendered)
        return subprocess.run(
            ["bash", str(script), _SVC, str(self.stack), *args],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=60,
            env={**os.environ, "PATH": f"{self.bin}:{os.environ['PATH']}"},
        )

    def scrub(self, pattern: str = "jane@example\\.com") -> subprocess.CompletedProcess[str]:
        return self.run("scrub-logs.sh.j2", pattern, "tester")

    def rotate(self) -> subprocess.CompletedProcess[str]:
        return self.run("rotate-logs.sh.j2")

    def archive(self, name: str, content: bytes, *, age_days: int = 0) -> Path:
        path = self.dir / name
        path.write_bytes(gzip.compress(content) if name.endswith(".gz") else content)
        if age_days:
            stamp = time.time() - age_days * 86400 - 3600
            os.utime(path, (stamp, stamp))
        return path

    def sidecar(self, name: str, target: Path) -> Path:
        path = self.dir / name
        path.write_text(f"{_sha256(target)}  {target.name}\n")
        return path

    def assert_timer_runs(self) -> None:
        calls = self.calls.read_text().splitlines()
        assert f"stop {_TIMER}" in calls
        assert calls[-1] == f"start {_TIMER}", f"the archiver stays off: {calls}"

    def assert_no_work_files(self) -> None:
        assert [p.name for p in self.dir.iterdir() if ".scrub." in p.name] == []


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def box(tmp_path: Path) -> Box:
    return Box(tmp_path)


def _log(*messages: bytes) -> bytes:
    return b"".join(b"2026-01-02T03:04:%02d.5Z %s\n" % (i, m) for i, m in enumerate(messages))


# A log that `grep` without -a treats as binary.
_KEPT = (b"start", b"nul \x00 byte", b"bad utf8 \xff\xfe", b"end")
_MIXED = _log(_KEPT[0], b"login " + _SECRET.encode(), *_KEPT[1:])
_MIXED_CLEAN = b"".join(line for line in _MIXED.splitlines(True) if _SECRET.encode() not in line)


# ── P3-04: a NUL byte must not empty the log ─────────────────────────────


def test_scrub_removes_only_the_matching_line_from_logs_with_nul_bytes(box: Box):
    box.live.write_bytes(_MIXED)
    gz = box.archive("2026-01-01.log.gz", _MIXED)

    result = box.scrub()

    assert result.returncode == 0, result.stderr
    assert box.live.read_bytes() == _MIXED_CLEAN
    assert gzip.decompress(gz.read_bytes()) == _MIXED_CLEAN
    assert (box.dir / "2026-01-01.log.gz.sha256").read_text() == f"{_sha256(gz)}  {gz.name}\n"
    assert "total lines removed = 2" in result.stdout
    audit = box.prune_log.read_text().splitlines()
    assert len(audit) == 2
    for line in audit:
        assert "reason=scrub" in line and "lines_removed=1" in line and "operator=tester" in line
    box.assert_no_work_files()
    box.assert_timer_runs()


def test_scrub_can_remove_every_line(box: Box):
    """`grep -v` exits 1 when it keeps nothing. That is a good result here."""
    box.live.write_bytes(_log(_SECRET.encode(), _SECRET.encode()))
    gz = box.archive("2026-01-01.log.gz", _log(_SECRET.encode()))

    result = box.scrub()

    assert result.returncode == 0, result.stderr
    assert box.live.read_bytes() == b""
    assert gzip.decompress(gz.read_bytes()) == b""


def test_scrub_counts_a_last_line_without_a_newline(box: Box):
    box.live.write_bytes(_log(b"keep") + _SECRET.encode())

    result = box.scrub()

    assert result.returncode == 0, result.stderr
    assert box.live.read_bytes() == _log(b"keep")
    assert "total lines removed = 1" in result.stdout


def test_scrub_without_a_match_changes_nothing(box: Box):
    box.live.write_bytes(_MIXED)
    gz = box.archive("2026-01-01.log.gz", _MIXED)
    before = gz.read_bytes()

    result = box.scrub("no-such-person")

    assert result.returncode == 0, result.stderr
    assert "no matches" in result.stdout
    assert box.live.read_bytes() == _MIXED
    assert gz.read_bytes() == before
    assert not box.prune_log.exists()


@pytest.mark.parametrize("name", ["live.log", "2026-01-01.log.gz", "2026-01-01.log"])
def test_scrub_refuses_when_the_filter_drops_other_lines(box: Box, name: str):
    """The count guard: a filter that loses lines and exits 0 must not win."""
    real = shutil.which("grep")
    box.stub(
        "grep",
        f'case " $* " in *" -vE "*) cat >/dev/null; exit 0 ;; esac\nexec "{real}" "$@"',
    )
    target = box.archive(name, _MIXED)
    before = target.read_bytes()

    result = box.scrub()

    assert result.returncode != 0
    assert "file not changed" in result.stderr
    assert target.read_bytes() == before
    assert not box.prune_log.exists()
    box.assert_no_work_files()
    box.assert_timer_runs()


def test_every_grep_that_reads_a_log_in_the_scrub_uses_text_mode():
    source = (_TEMPLATES / "scrub-logs.sh.j2").read_text()
    code = [line for line in source.splitlines() if not line.lstrip().startswith("#")]
    greps = re.findall(r"\| grep\b.*", "\n".join(code))
    assert greps
    assert all(g.startswith("| grep -a ") for g in greps), greps


# ── P3-24: a failed pipe is an error, not "no matches" ───────────────────


def test_scrub_fails_when_gzip_cannot_write(box: Box):
    box.break_gzip_compression()
    box.live.write_bytes(_MIXED)
    gz = box.archive("2026-01-01.log.gz", _MIXED)
    before = gz.read_bytes()

    result = box.scrub()

    assert result.returncode != 0
    assert "no matches" not in result.stdout
    assert "INCOMPLETE" in result.stderr
    assert gz.read_bytes() == before
    box.assert_no_work_files()
    box.assert_timer_runs()


def test_scrub_reports_a_corrupt_archive_and_still_scrubs_the_others(box: Box):
    bad = box.archive("2026-01-01.log.gz", _MIXED * 200)
    bad.write_bytes(bad.read_bytes()[:-20])
    before = bad.read_bytes()
    good = box.archive("2026-01-02.log.gz", _MIXED)

    result = box.scrub()

    assert result.returncode != 0
    assert "2026-01-01.log.gz" in result.stderr
    assert "INCOMPLETE" in result.stderr
    assert bad.read_bytes() == before
    assert gzip.decompress(good.read_bytes()) == _MIXED_CLEAN
    box.assert_no_work_files()
    box.assert_timer_runs()


def test_scrub_fails_on_an_invalid_pattern(box: Box):
    box.live.write_bytes(_MIXED)

    result = box.scrub("jane[")

    assert result.returncode != 0
    assert "no matches" not in result.stdout
    assert box.live.read_bytes() == _MIXED
    box.assert_timer_runs()


# ── P3-05: the classifier works on an awk without interval expressions ───


@pytest.mark.parametrize("tool", ["awk", "mawk"])
def test_archiver_classifies_docker_lines_with_any_awk(box: Box, tool: str):
    """Only the old mawk can fail here. On a newer awk the static test below is the guard."""
    if shutil.which(tool) is None:
        pytest.skip(f"{tool} is not installed")
    clean = (
        "2026-01-02T03:04:05.123456789Z one\n"
        "2026-01-02T03:04:06Z two\n"
        "2026-01-02T03:04:07.5+00:00 three\n"
    )
    broken = "026-01-02T03:04:05Z cut\nno timestamp\n2026-01-02T03:04Z short\n"
    feed = box.bin / "feed"
    feed.write_text(clean + broken)
    box.stub("docker", f'[[ "$1" == logs ]] && cat "{feed}"')
    box.stub("awk", f'exec "{shutil.which(tool)}" "$@"')
    (box.dir / ".cursor").write_text("2026-01-01T00:00:00Z\n")

    result = box.run("archive-logs.sh.j2")

    assert result.returncode == 0, result.stderr
    assert box.live.read_text() == clean
    assert (box.dir / ".cursor").read_text() == "2026-01-02T03:04:07.5+00:00\n"
    (malformed,) = (box.dir / ".malformed").iterdir()
    body = [line for line in malformed.read_text().splitlines(True) if not line.startswith("#")]
    assert "".join(body) == broken


_AWK_CALL = re.compile(r"(?:^|[\s|(`;&])[mg]?awk(?=\s)", re.MULTILINE)
_SHELL_WORD = re.compile(r"""(?:'[^']*'|"(?:\\.|[^"\\])*"|\\.|[^\s'"\\])+""", re.DOTALL)
_GAP = re.compile(r"(?:\s|\\\n)*")
# `${1}` is a shell parameter, not an interval.
_INTERVAL = re.compile(r"(?<!\$)\{[0-9]+(?:,[0-9]*)?\}")


def _awk_programs(source: str) -> list[str]:
    """The program argument of every awk call in a shell template."""
    source = re.sub(r"^[ \t]*#.*$", "", source, flags=re.MULTILINE)
    programs = []
    for call in _AWK_CALL.finditer(source):
        pos = call.end()
        skip_value = False
        while word := _SHELL_WORD.match(source, _GAP.match(source, pos).end()):
            pos = word.end()
            if skip_value:
                skip_value = False
            elif word[0] in ("-v", "-F"):
                skip_value = True
            elif not word[0].startswith("-"):
                programs.append(word[0])
                break
    return programs


def test_the_interval_check_finds_an_interval():
    assert _awk_programs("x | awk '{print $1}'") == ["'{print $1}'"]
    old = "awk '\n/^[0-9]{4}-/ {\n  print >\"'\"$out\"'\"; next\n}\n' \"$in\""
    assert [bool(_INTERVAL.search(p)) for p in _awk_programs(old)] == [True]
    options = "awk -F '\\t' -v a=\"x ${1} y\" '/a{2,}/ { print }' f"
    assert [bool(_INTERVAL.search(p)) for p in _awk_programs(options)] == [True]
    assert not _INTERVAL.search("{ print \"${1}\" }")


def test_no_awk_program_in_a_role_template_uses_an_interval():
    """mawk 1.3.4-20200120 (Debian 12, Ubuntu 22.04) never matches `[0-9]{4}`."""
    seen = 0
    bad = []
    for path in sorted(_ROLES.rglob("*.j2")):
        for program in _awk_programs(path.read_text()):
            seen += 1
            if _INTERVAL.search(program):
                bad.append(f"{path.relative_to(_REPO_ROOT)}: {program[:80]}")
    assert seen >= 10, "the search no longer finds the awk calls"
    assert bad == [], f"write the classes out, mawk has no intervals: {bad}"


# ── P3-25: a failed rotation starts the archiver again ───────────────────


def test_failed_rotation_restarts_the_archiver_and_keeps_the_exit_code(box: Box):
    box.retention()
    box.live.write_bytes(_MIXED)
    box.stub("gzip", "exit 7")

    result = box.rotate()

    assert result.returncode == 7
    box.assert_timer_runs()
    (kept,) = box.dir.glob("20*.log")
    assert kept.read_bytes() == _MIXED


def test_good_rotation_starts_the_archiver_once(box: Box):
    box.retention()
    box.live.write_bytes(_MIXED)

    result = box.rotate()

    assert result.returncode == 0, result.stderr
    assert box.calls.read_text().splitlines() == [f"stop {_TIMER}", f"start {_TIMER}"]
    (gz,) = box.dir.glob("20*.log.gz")
    assert gzip.decompress(gz.read_bytes()) == _MIXED
    assert box.live.read_bytes() == b""


# ── P3-26: `compress: false` leaves plain files ──────────────────────────


def test_scrub_covers_a_plain_rotated_file(box: Box):
    plain = box.archive("2026-01-01.log", _MIXED)
    sidecar = box.sidecar("2026-01-01.log.gz.sha256", plain)

    result = box.scrub()

    assert result.returncode == 0, result.stderr
    assert plain.read_bytes() == _MIXED_CLEAN
    assert sidecar.read_text() == f"{_sha256(plain)}  2026-01-01.log\n"
    assert not (box.dir / "2026-01-01.log.sha256").exists()
    assert f"{_SVC}/2026-01-01.log " in box.prune_log.read_text()


def test_rotation_and_scrub_agree_on_the_plain_checksum_file(box: Box):
    box.retention(compress="false")
    box.live.write_bytes(_MIXED)
    assert box.rotate().returncode == 0
    (plain,) = box.dir.glob("20*.log")
    (sidecar,) = box.dir.glob("*.sha256")

    result = box.scrub()

    assert result.returncode == 0, result.stderr
    assert list(box.dir.glob("*.sha256")) == [sidecar]
    assert sidecar.read_text() == f"{_sha256(plain)}  {plain.name}\n"


def test_age_prune_deletes_plain_and_compressed_files_with_their_checksums(box: Box):
    box.retention(days="7", compress="false")
    plain = box.archive("2026-01-01.log", b"x\n", age_days=20)
    packed = box.archive("2026-01-02.log.gz", b"x\n", age_days=19)
    old = [
        plain,
        packed,
        box.sidecar("2026-01-01.log.gz.sha256", plain),
        box.sidecar("2026-01-02.log.gz.sha256", packed),
    ]
    recent = box.archive("2026-01-15.log", b"x\n", age_days=2)
    # An old, idle live.log and a file that is not Bay's: never candidates.
    box.archive("live.log", b"", age_days=30)
    other = box.archive("notes.log", b"mine\n", age_days=30)

    result = box.rotate()

    assert result.returncode == 0, result.stderr
    assert [p.name for p in old if p.exists()] == []
    assert recent.exists() and other.exists() and box.live.exists()
    audit = box.prune_log.read_text()
    assert audit.count("reason=age") == 4
    assert "live.log" not in audit


def test_size_prune_deletes_the_oldest_plain_files_first(box: Box):
    box.retention(max_total_size="2k", compress="false")
    oldest = box.archive("2026-01-01.log", b"a" * 1024, age_days=3)
    sidecar = box.sidecar("2026-01-01.log.gz.sha256", oldest)
    middle = box.archive("2026-01-02.log", b"b" * 1024, age_days=2)
    newest = box.archive("2026-01-03.log", b"c" * 1024, age_days=1)
    box.archive("live.log", b"", age_days=30)

    result = box.rotate()

    assert result.returncode == 0, result.stderr
    assert not oldest.exists() and not sidecar.exists()
    assert middle.exists() and newest.exists() and box.live.exists()
    audit = box.prune_log.read_text()
    assert audit.count("reason=size") == 2
    assert "live.log" not in audit
