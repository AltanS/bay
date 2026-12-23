"""Security regression tests: signed approvals, `bay logs` quoting, SSH bridge injection.

Each test hands a hostile value to the public entry point and checks what would
reach the next interpreter (the shell, Ansible, ssh, or Python on the box).
Where it is safe, the composed command really runs in a temporary directory: a
successful injection would leave a `pwned` file there.
"""
from __future__ import annotations

import base64
import json
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import typer
from helpers import patch_fleet
from jinja2 import Environment
from typer.testing import CliRunner

from bay_cli.commands import ops
from bay_cli.errors import BayError
from bay_cli.v3_client import SshBridgeClient
from bay_cli.v3_control import (
    KEYS_PUBLIC_FILE,
    add_signer_key,
    create_approval_record,
    default_box_client,
    direct_plan,
    direct_up,
    init_v3_keys,
    load_local_signing_key,
    verify_approval,
)
from bay_spec import PolicySpec, generate_signing_keypair

DIGEST = "sha256:" + "a" * 64
NEEDS_APPROVAL = PolicySpec(auto_allowed_risks=(), require_human_approval=("low",))
AUTO_APPROVED = PolicySpec()


# ── Signed approvals: verify_approval ────────────────────────────────────────


def _record(
    private_key_b64: str | None = None,
    *,
    digest: str = DIGEST,
    signer_key_id: str = "",
) -> dict[str, Any]:
    return create_approval_record(
        {"approval_digest": digest, "env": "prod"},
        private_key_b64=private_key_b64,
        approver="ops@example.com",
        signer_key_id=signer_key_id,
    )


def _as_token(record: dict[str, Any], *, encoded: bool) -> str:
    raw = json.dumps(record)
    return base64.urlsafe_b64encode(raw.encode()).decode() if encoded else raw


def test_signers_only_fleet_refuses_bare_digest_and_unsigned_record() -> None:
    pub, _priv = generate_signing_keypair()
    signers = {"alice": pub}

    ok, reason = verify_approval(DIGEST, approval_token=DIGEST, authorized_signers=signers)
    assert ok is False
    assert "signed approval record required" in reason

    unsigned = _record(signer_key_id="alice")
    ok, reason = verify_approval(DIGEST, approval_record=unsigned, authorized_signers=signers)
    assert ok is False
    assert "missing Ed25519 signature" in reason

    for encoded in (False, True):
        ok, _ = verify_approval(
            DIGEST,
            approval_token=_as_token(unsigned, encoded=encoded),
            authorized_signers=signers,
        )
        assert ok is False


# "" = no key id in the record, "renamed" = an id the fleet does not know.
@pytest.mark.parametrize("key_id", ["bob", "", "renamed"])
def test_signature_from_any_authorized_signer_is_accepted(key_id: str) -> None:
    alice_pub, _ = generate_signing_keypair()
    bob_pub, bob_priv = generate_signing_keypair()
    signers = {"alice": alice_pub, "bob": bob_pub}
    record = _record(bob_priv, signer_key_id=key_id)

    ok, reason = verify_approval(
        DIGEST, approval_record=record, authorized_signers=signers, require_signed=True
    )
    assert ok is True
    # The reason names the key that verified, not only the self-declared approver.
    assert "signer=bob" in reason

    for encoded in (False, True):
        ok, _ = verify_approval(
            DIGEST,
            approval_token=_as_token(record, encoded=encoded),
            authorized_signers=signers,
            require_signed=True,
        )
        assert ok is True


def test_unknown_signer_forged_identity_and_tampering_are_refused() -> None:
    alice_pub, alice_priv = generate_signing_keypair()
    _mallory_pub, mallory_priv = generate_signing_keypair()
    signers = {"alice": alice_pub}
    good = _record(alice_priv, signer_key_id="alice")

    hostile_records = {
        "unknown key": _record(mallory_priv, signer_key_id="mallory"),
        "unknown key that claims to be alice": _record(mallory_priv, signer_key_id="alice"),
        "approver changed after signing": {**good, "approver": "someone-else"},
        "env changed after signing": {**good, "env": "staging"},
        "signature is not base64": {**good, "signature": "***"},
        "signature is too short": {**good, "signature": base64.b64encode(b"x").decode()},
        "signature is not a string": {**good, "signature": True},
    }
    for label, record in hostile_records.items():
        ok, reason = verify_approval(DIGEST, approval_record=record, authorized_signers=signers)
        assert ok is False, label
        assert "signature verification failed" in reason, label

    # A valid signature for another plan does not carry over.
    other_plan = _record(alice_priv, digest="sha256:" + "b" * 64, signer_key_id="alice")
    ok, reason = verify_approval(DIGEST, approval_record=other_plan, authorized_signers=signers)
    assert ok is False
    assert "digest does not match" in reason


def test_legacy_fleet_key_works_next_to_authorized_signers() -> None:
    """Same trust set as bayd: verify_manifest_any also falls back to the legacy key."""
    alice_pub, alice_priv = generate_signing_keypair()
    legacy_pub, legacy_priv = generate_signing_keypair()
    _, mallory_priv = generate_signing_keypair()

    def verify(private_key: str) -> bool:
        return verify_approval(
            DIGEST,
            approval_record=_record(private_key),
            signing_public_key_b64=legacy_pub,
            authorized_signers={"alice": alice_pub},
        )[0]

    assert verify(alice_priv) is True
    assert verify(legacy_priv) is True
    assert verify(mallory_priv) is False


def test_malformed_signer_key_never_opens_the_gate() -> None:
    alice_pub, alice_priv = generate_signing_keypair()
    unsigned = _record()
    for broken in ({"alice": ""}, {"alice": "not base64!"}, {"alice": "AAAA"}):
        assert verify_approval(DIGEST, approval_token=DIGEST, authorized_signers=broken)[0] is False
        assert (
            verify_approval(DIGEST, approval_record=unsigned, authorized_signers=broken)[0] is False
        )
    # A broken entry does not lock out the signers that are fine.
    ok, _ = verify_approval(
        DIGEST,
        approval_record=_record(alice_priv),
        authorized_signers={"aaa-broken": "not base64!", "alice": alice_pub},
    )
    assert ok is True


def test_require_signed_without_any_signer_key_refuses_everything() -> None:
    _, priv = generate_signing_keypair()
    attempts: list[dict[str, Any]] = [
        {},
        {"approval_token": DIGEST},
        {"approval_record": _record()},
        {"approval_record": _record(priv)},
    ]
    for kwargs in attempts:
        ok, reason = verify_approval(DIGEST, require_signed=True, **kwargs)
        assert ok is False
        assert "no usable signer key" in reason


def test_fleet_without_keys_keeps_the_legacy_digest_approval() -> None:
    assert verify_approval(DIGEST, approval_token=DIGEST)[0] is True
    assert verify_approval(DIGEST, approval_record=_record())[0] is True
    assert verify_approval(DIGEST)[0] is False
    assert verify_approval(DIGEST, approval_token="sha256:wrong")[0] is False
    # A non-ASCII digest is a refusal, not a TypeError from compare_digest().
    assert verify_approval(DIGEST, approval_token="sha256:é")[0] is False


# ── Signed approvals: direct_up ──────────────────────────────────────────────


class _FakeBox:
    """Plans one container create and counts the applies that get through."""

    def __init__(self) -> None:
        self.applied = 0

    def plan(self, manifest: Any, *, remove_orphans: bool = False) -> dict[str, Any]:
        del manifest, remove_orphans
        return {
            "ok": True,
            "actions": [{"kind": "Create", "name": "web"}],
            "summary": {"create": 1},
        }

    def apply(self, manifest: Any, **_kwargs: Any) -> dict[str, Any]:
        del manifest
        self.applied += 1
        return {"ok": True, "changed": True}


@pytest.fixture
def fleet(tmp_path: Path) -> Path:
    # `internal`: `direct_up` refuses to create a routed app before it asks for an approval.
    root = tmp_path / "fleet"
    project = root / "projects" / "web"
    project.mkdir(parents=True)
    (root / "bay.fleet.toml").write_text(
        'name = "demo-fleet"\nformat = 2\ndefault_box = "box1"\n'
        'default_domain = "example.com"\n\n'
        '[boxes.box1]\nenv = "prod"\ntailnet_ip = "192.0.2.10"\n',
        encoding="utf-8",
    )
    (project / "bay.toml").write_text(
        'name = "web"\nfleet = "demo-fleet"\nimage = "ghcr.io/example/web:v1"\nport = 8080\n\n'
        '[access]\nmode = "internal"\n\n'
        '[deploy.prod]\nboxes = ["box1"]\ndomain = "web.example.com"\n',
        encoding="utf-8",
    )
    return root


def _up(fleet: Path, box: _FakeBox, **kwargs: Any) -> dict[str, Any]:
    kwargs.setdefault("policy", NEEDS_APPROVAL)
    return direct_up(fleet, "prod", box_clients={"box1": box}, **kwargs)


def _plan(fleet: Path) -> dict[str, Any]:
    plan = direct_plan(
        fleet, "prod", policy=NEEDS_APPROVAL, box_clients={"box1": _FakeBox()}
    )
    assert plan["policy_evaluation"]["requires_human_approval"] is True
    return plan


def _assert_refused(result: dict[str, Any], box: _FakeBox) -> None:
    assert result["ok"] is False
    assert result["policy_refused"] is True
    assert box.applied == 0


@pytest.mark.parametrize("require_signed", [False, True])
def test_direct_up_on_signers_only_fleet_needs_a_real_signature(
    fleet: Path, require_signed: bool
) -> None:
    add_signer_key(fleet, "alice", generate=True)
    keys = json.loads((fleet / KEYS_PUBLIC_FILE).read_text(encoding="utf-8"))
    assert keys["signing_public_key_b64"] == ""  # only authorized_signers is set

    plan = _plan(fleet)
    digest = plan["policy_evaluation"]["approval_digest"]
    _, mallory_priv = generate_signing_keypair()
    box = _FakeBox()

    refused_approvals: list[dict[str, Any]] = [
        {},
        {"approval_token": digest},
        {"approval_record": create_approval_record(plan)},
        {
            "approval_record": create_approval_record(
                plan, private_key_b64=mallory_priv, signer_key_id="alice"
            )
        },
    ]
    for approval in refused_approvals:
        _assert_refused(_up(fleet, box, require_signed=require_signed, **approval), box)

    local_key = load_local_signing_key(fleet, "alice")
    assert local_key is not None
    signed = create_approval_record(plan, private_key_b64=local_key[0], signer_key_id="alice")
    result = _up(fleet, box, require_signed=require_signed, approval_record=signed)
    assert result["ok"] is True
    assert "signer=alice" in result["approval"]
    assert box.applied == 1


@pytest.mark.parametrize("policy", [NEEDS_APPROVAL, AUTO_APPROVED])
def test_direct_up_require_signed_fails_closed_without_a_fleet_key(
    fleet: Path, policy: PolicySpec
) -> None:
    plan = _plan(fleet)
    digest = plan["policy_evaluation"]["approval_digest"]
    box = _FakeBox()
    attempts: list[dict[str, Any]] = [
        {},
        {"approval_token": digest},
        {"approval_record": create_approval_record(plan)},
    ]
    for approval in attempts:
        result = _up(fleet, box, policy=policy, require_signed=True, **approval)
        _assert_refused(result, box)
        assert "no usable signer key" in result["error"]
        # The refusal must not print the digest as a ready-to-use approval, nor a
        # command that lets the caller generate its own signer key.
        argv = [arg for action in result["next_actions"] for arg in action["argv"]]
        assert digest not in argv
        assert "--generate" not in argv


def test_direct_up_without_require_signed_keeps_the_keyless_behavior(fleet: Path) -> None:
    digest = _plan(fleet)["policy_evaluation"]["approval_digest"]
    box = _FakeBox()
    _assert_refused(_up(fleet, box), box)
    assert _up(fleet, box, approval_token=digest)["ok"] is True
    assert box.applied == 1


def test_direct_up_require_signed_checks_an_approval_on_an_auto_approved_plan(
    fleet: Path,
) -> None:
    init_v3_keys(fleet)
    digest = _plan(fleet)["policy_evaluation"]["approval_digest"]
    box = _FakeBox()
    refused = _up(
        fleet, box, policy=AUTO_APPROVED, require_signed=True, approval_token=digest
    )
    _assert_refused(refused, box)

    result = _up(fleet, box, policy=AUTO_APPROVED, require_signed=True)
    assert result["ok"] is True
    assert result["approval"] == "auto_approved"


@pytest.mark.parametrize("signers", [["alice"], {"alice": {"public_key_b64": ""}}, "alice"])
def test_direct_up_treats_malformed_signers_as_signature_required(
    fleet: Path, signers: Any
) -> None:
    (fleet / KEYS_PUBLIC_FILE).write_text(
        json.dumps({"schema_version": 3, "authorized_signers": signers}), encoding="utf-8"
    )
    plan = _plan(fleet)
    box = _FakeBox()
    digest = plan["policy_evaluation"]["approval_digest"]
    _assert_refused(_up(fleet, box, approval_token=digest), box)
    _assert_refused(_up(fleet, box, approval_record=create_approval_record(plan)), box)


# ── bay logs / bay restart: no shell or Jinja injection ──────────────────────


HOSTILE_SINCE = [
    "; id",
    "1h; id",
    "1h && id",
    "1h | id",
    "1h\nid",
    "1h\n",
    " 1h",
    "$(id)",
    "`id`",
    "1h'$(id)'",
    "{{ lookup('pipe', 'id') }}",
    "--follow",
    "-1h",
    "1h --details",
    "2026-04-01T10:00:00Z; id",
    "2026-04-01\n",
    "１h",  # full-width digit: \d would match it
    "1",
    "yesterday",
]


def _logs_fleet(tmp_path: Path, service: str = "web") -> Path:
    root = tmp_path / "logs-fleet"
    (root / "group_vars" / "all").mkdir(parents=True)
    (root / "hosts").mkdir()
    (root / "hosts" / "production").write_text("[production]\n192.0.2.10\n")
    (root / "group_vars" / "all" / "main.yml").write_text("---\nstack_name: demo\n")
    (root / "group_vars" / "all" / "services.yml").write_text(
        json.dumps({"services": {service: {"image": "example/web:v1"}}, "accessories": {}})
    )
    return root


def _run_ops(command: Callable[..., None], root: Path, args: list[str]) -> tuple[Any, list[str]]:
    """Invoke one ops command. Returns the CLI result and the remote shell strings."""
    app = typer.Typer()
    app.command()(command)
    sent: list[str] = []

    def fake_run_on_host(
        env: str, cmd: str, **_kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        del env
        sent.append(cmd)
        return subprocess.CompletedProcess(
            [], 0, stdout=f"box1 | CHANGED | rc=0 >>\n{ops._SCRUB_MARKER}\nlive.log\t2\n", stderr=""
        )

    with patch_fleet(root), patch.object(ops, "_run_on_host", fake_run_on_host):
        result = CliRunner().invoke(app, args)
    return result, sent


@pytest.mark.parametrize("extra", [[], ["--path"]])
@pytest.mark.parametrize("since", HOSTILE_SINCE)
def test_logs_refuses_hostile_since(tmp_path: Path, since: str, extra: list[str]) -> None:
    result, sent = _run_ops(ops.logs, _logs_fleet(tmp_path), ["web", f"--since={since}", *extra])
    assert result.exit_code != 0
    assert isinstance(result.exception, BayError)
    assert result.exception.field == "since"
    assert sent == []
    # --path prints a pipeline to copy, so a hostile value must not reach it either.
    assert "zcat" not in result.output


@pytest.mark.parametrize(
    "since",
    [
        "1h",
        "30m",
        "2d",
        "1h30m",
        "1.5h",
        "500ms",
        "2026-04-01T10:00",
        "2026-04-01T10:00:00Z",
        "2026-04-01T10:00:00.123456789+02:00",
    ],
)
def test_logs_forwards_valid_since_unchanged(tmp_path: Path, since: str) -> None:
    result, sent = _run_ops(
        ops.logs, _logs_fleet(tmp_path), ["web", "--since", since, "--tail", "5", "-f"]
    )
    assert result.exit_code == 0, result.output
    assert sent == [f"docker logs --tail 5 --follow --since {since} web"]


@pytest.mark.parametrize("name", ["web; touch pwned", "$(touch pwned)", "{{ 7 * 7 }}"])
def test_service_names_stay_one_shell_word(tmp_path: Path, name: str) -> None:
    root = _logs_fleet(tmp_path, service=name)
    _, logs_sent = _run_ops(ops.logs, root, [name])
    _, restart_sent = _run_ops(ops.restart, root, [name])
    assert [shlex.split(c) for c in logs_sent] == [["docker", "logs", "--tail", "100", name]]
    assert [shlex.split(c) for c in restart_sent] == [["docker", "restart", name]]


HOSTILE_WORDS = [
    "; touch pwned",
    "$(touch pwned)",
    "`touch pwned`",
    "' ; touch pwned ; '",
    '" ; touch pwned ; "',
    "{{ 7 * 7 }}",
    "{% raw %}x{% endraw %}",
    "{# comment #}",
    "{{{ 7 }}}",
    "a'{{ 7 }}'b",
    "chdir=/nonexistent",
    "-rf",
    "",
    "line1\nline2",
]


@pytest.mark.parametrize("word", HOSTILE_WORDS)
def test_shell_arg_survives_ansible_templating_and_the_shell(tmp_path: Path, word: str) -> None:
    quoted = ops._shell_arg(word)
    # Ansible renders the command string first: nothing in it may be a template.
    assert Environment().from_string(quoted).render() == quoted
    # Ansible would take a bare chdir=... word as a module option.
    assert not quoted.startswith("chdir=")
    # Then the shell runs it and must hand over exactly the original value.
    proc = subprocess.run(
        ["sh", "-c", f"printf %s {quoted}"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    assert proc.stdout == word
    assert not (tmp_path / "pwned").exists()


def test_scrub_passes_the_pattern_as_data(tmp_path: Path) -> None:
    pattern = "'; touch pwned; '{{ 7 * 7 }}"
    with patch.object(ops, "_operator_identity", return_value="ops@example.com"):
        result, sent = _run_ops(
            ops.logs, _logs_fleet(tmp_path), ["web", "--scrub", "--pattern", pattern, "--yes"]
        )
    assert result.exit_code == 0, result.output
    count_cmd, scrub_cmd, timer_cmd = sent
    assert "{{" not in count_cmd
    assert shlex.split(count_cmd).count(pattern) == 2  # zgrep and grep
    assert "{{" not in scrub_cmd
    assert shlex.split(scrub_cmd) == [
        "/opt/demo/bin/scrub-logs.sh",
        "web",
        "/opt/demo",
        pattern,
        "ops@example.com",
    ]
    assert timer_cmd == "systemctl start bay-logarchive@web.timer"


# ── SSH bridge: no option injection, no code injection ───────────────────────


class _SshRecorder:
    """Stands in for subprocess.run and records each ssh argv."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        self.calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout='{"ok": true, "receipt": null}')


@pytest.mark.parametrize(
    "user",
    ["-oProxyCommand=touch pwned", "-l", "", " root", "root\n", "ro ot", "a;b", "$(id)", "a@b"],
)
def test_ssh_bridge_refuses_hostile_user(user: str) -> None:
    with pytest.raises(BayError) as exc:
        SshBridgeClient(host="192.0.2.10", user=user)
    assert exc.value.field == "ssh_user"

    # The dataclass is mutable, so a later assignment is caught as well.
    recorder = _SshRecorder()
    client = SshBridgeClient(host="192.0.2.10", runner=recorder)
    client.user = user
    with pytest.raises(BayError):
        client.health()
    assert recorder.calls == []


@pytest.mark.parametrize(
    "host", ["-oProxyCommand=id", "", "a b", "a\nb", "a;id", "$(id)", "root@192.0.2.1", "a/b"]
)
def test_ssh_bridge_refuses_hostile_host(host: str) -> None:
    with pytest.raises(BayError) as exc:
        SshBridgeClient(host=host)
    assert exc.value.field == "ssh_host"


def test_fleet_config_cannot_smuggle_ssh_options() -> None:
    hostile = {"ssh_user": "-oProxyCommand=touch pwned", "tailnet_ip": "192.0.2.10"}
    with pytest.raises(BayError) as exc:
        default_box_client("box1", hostile)
    assert exc.value.field == "ssh_user"


@pytest.mark.parametrize("user", ["root", "bay-admin", "deploy_1", "first.last"])
@pytest.mark.parametrize(
    "host", ["192.0.2.10", "box-1.example.com", "my_alias", "2001:db8::1", "fe80::1%eth0"]
)
def test_ssh_argv_ends_options_before_the_destination(user: str, host: str) -> None:
    client = SshBridgeClient(host=host, user=user, identity_file="/tmp/example-key")
    argv = client.build_ssh_argv("echo hi")
    assert argv[-3:] == ["--", f"{user}@{host}", "echo hi"]
    assert argv.count("--") == 1


@pytest.mark.parametrize(
    "env",
    [
        "'\"); import os; os.system('touch pwned'); (\"",
        "'); import os; os.system('touch pwned'); ('",
        "x'; touch pwned; '",
        "$(touch pwned)",
        "`touch pwned`",
        "-c",
        "a\nimport os",
    ],
)
def test_ssh_status_passes_env_as_data(tmp_path: Path, env: str) -> None:
    recorder = _SshRecorder()
    client = SshBridgeClient(host="192.0.2.10", python_bin=sys.executable, runner=recorder)
    assert client.status(env=env)["env"] == env

    remote_cmd = recorder.calls[0][-1]
    python_bin, flag, source, arg = shlex.split(remote_cmd)
    assert (python_bin, flag, arg) == (sys.executable, "-c", env)

    # The Python source is the same for every env: none of it comes from the caller.
    client.status(env="prod")
    assert shlex.split(recorder.calls[1][-1])[2] == source

    # Run what the box would run. It must only look for a receipt file.
    proc = subprocess.run(
        ["sh", "-c", remote_cmd], cwd=tmp_path, capture_output=True, text=True, check=True
    )
    assert json.loads(proc.stdout) == {"ok": True, "receipt": None}
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("env", ["../../../etc/example", "/etc/example", "a\0b"])
def test_ssh_status_refuses_env_outside_the_receipts_directory(env: str) -> None:
    recorder = _SshRecorder()
    client = SshBridgeClient(host="192.0.2.10", runner=recorder)
    with pytest.raises(BayError) as exc:
        client.status(env=env)
    assert exc.value.field == "env"
    assert recorder.calls == []
