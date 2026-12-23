"""Custom Ansible filters for the Bay framework."""

import hashlib
import importlib.util
import posixpath
import re
from pathlib import Path

# The alert adapters are loaded from their canonical location rather than
# reimplemented here. The same file is included into docker-monitor.py.j2 and
# imported by the webhook receiver, so the control-node `uri` tasks that send
# "deploy complete"/"deploy failed" adapt their bodies with identical rules.
# Two implementations that drift is the failure mode this avoids.
_ALERT_MODULE_PATH = (
    Path(__file__).resolve().parent.parent
    / "roles"
    / "alert_channel"
    / "files"
    / "bay_alert.py"
)
_alert_spec = importlib.util.spec_from_file_location(
    "bay_alert", _ALERT_MODULE_PATH
)
_bay_alert = importlib.util.module_from_spec(_alert_spec)
_alert_spec.loader.exec_module(_bay_alert)

# The egress network names, bridge names and blocked ranges come from the one
# module that also runs on the box (src/bay_reconcile/egressnet.py), so the
# firewall, the spec builder and rebuild.sh can never disagree with the network
# the box created. Loaded on first use: a copy of filter_plugins/ without the
# framework's src/ beside it must still load every other filter.
_EGRESS_MODULE_PATH = (
    Path(__file__).resolve().parent.parent / "src" / "bay_reconcile" / "egressnet.py"
)
_egressnet_module = None


def _egressnet():
    global _egressnet_module
    if _egressnet_module is None:
        spec = importlib.util.spec_from_file_location("bay_egressnet", _EGRESS_MODULE_PATH)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        _egressnet_module = module
    return _egressnet_module

bay_alert_body = _bay_alert.bay_alert_body
bay_alert_content_type = _bay_alert.bay_alert_content_type
bay_desugar_legacy = _bay_alert.bay_desugar_legacy
bay_recipient_alert_ids = _bay_alert.bay_recipient_alert_ids
bay_recipient_target = _bay_alert.bay_recipient_target
bay_transform_body = _bay_alert.bay_transform_body

# The alert registry is the render-time input to routing: Jinja resolves each
# recipient's min_level against it and emits a flat `case` per recipient, so
# the host never compares levels. Loaded once at import — it is a framework
# file, not consumer config, and cannot change mid-run.
_REGISTRY_PATH = Path(__file__).resolve().parent.parent / "alerts" / "registry.yml"


def _load_registry():
    """Read alerts/registry.yml. Never raises — a broken registry must not
    take down a deploy, and an empty one simply routes nothing new."""
    try:
        from ruamel.yaml import YAML

        with _REGISTRY_PATH.open() as handle:
            data = YAML(typ="safe").load(handle)
        return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 - fail-open by design
        return {}


_ALERT_REGISTRY = _load_registry()


def bay_alert_registry(_=None):
    """The parsed alert registry, for templates and the CLI."""
    return _ALERT_REGISTRY


def bay_alert_recipients(
    recipients,
    webhook_url="",
    webhook_format="campfire",
    telegram_token="",
    telegram_chat="",
):
    """Resolve explicit recipients + legacy vars into one normalized list."""
    return bay_desugar_legacy(
        recipients=recipients,
        webhook_url=webhook_url,
        webhook_format=webhook_format,
        telegram_token=telegram_token,
        telegram_chat=telegram_chat,
    )


def bay_alert_recipient(recipient):
    """Normalize one recipient: adapter defaults + webhook preset resolution."""
    return _bay_alert.bay_normalize_recipient(recipient)


def bay_alert_ids_for(recipient, disabled=None, enabled=None):
    """The alert IDs this recipient receives — the render-time routing table.

    `disabled` is alerts_disabled (force off), `enabled` is alerts_enabled
    (force on, and the only way back for an alert the registry ships as
    enabled_by_default: false).
    """
    return bay_recipient_alert_ids(_ALERT_REGISTRY, recipient, disabled, enabled)


def bay_alert_routing(recipients, disabled=None, enabled=None, with_headers=True):
    """The non-secret routing table for the Python emitters, one entry each.

    Same list, same order and the same 1-based `index` as alert.env.j2 and
    _notify.sh.j2 use, so BAY_RC_<index>_* lines up across all three. Each
    entry carries the IDs this recipient receives (bay_alert_ids_for) and its
    non-secret config; a literal bot_token or url is NEVER included, because
    bay_send_to_recipient() in bay_alert.py reads those from the environment.

    `with_headers=False` drops the declarative webhook headers. A header may
    carry a bearer token, and the webhook receiver's routing table is meant to
    hold no secret, so the receiver gets its headers as BAY_RC_<n>_HEADERS,
    next to the other recipient credentials.
    """
    out = []
    for index, recipient in enumerate(recipients or (), start=1):
        normalized = bay_alert_recipient(recipient)
        config = normalized.get("config") or {}
        entry = {
            "index": index,
            "name": str(normalized.get("name") or "unnamed"),
            "adapter": str(normalized.get("adapter")),
            "ids": bay_alert_ids_for(recipient, disabled or [], enabled or []),
            "token_env": bay_env_name(config["token_env"]) if "token_env" in config else "",
            "chat_id": str(config.get("chat_id", "")),
            "chat_id_env": bay_env_name(config["chat_id_env"]) if "chat_id_env" in config else "",
            "url_env": bay_env_name(config["url_env"]) if "url_env" in config else "",
            "transform": str(config.get("transform", "html")),
            "content_type": str(config.get("content_type", "text/plain")),
            "method": str(config.get("method", "POST")),
        }
        if with_headers:
            entry["headers"] = config.get("headers") or {}
        out.append(entry)
    return out


_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def bay_env_name(name):
    """Validate a shell environment-variable NAME before it is rendered.

    `_notify.sh.j2` looks recipient credentials up by name at run time. The
    name comes from consumer config (`token_env`, `chat_id_env`, `url_env`),
    and the emitters that include the snippet run from root cron and root
    systemd units, so a name is as good as code if it reaches a parameter
    expansion unchecked. Fail the render, not the host.
    """
    text = str(name)
    if not _ENV_NAME_RE.match(text):
        raise ValueError(
            f"invalid environment variable name {text!r}: must match "
            "^[A-Za-z_][A-Za-z0-9_]*$ (alert recipient token_env / chat_id_env "
            "/ url_env)"
        )
    return text


def bay_alert_env_value(value):
    """Validate a value bound for /etc/bay/alert.env, refusing what it cannot hold.

    That file is written as KEY='VALUE' and read two ways: systemd's
    EnvironmentFile parser and a `.` (source) from root cron scripts. Single
    quoting is what keeps a token inert in the sourced case, and there is no
    escape for a literal `'` inside a single-quoted shell word — the value
    would end the quoting and the rest would be code, under `set -e`, as root.
    A newline or a carriage return is just as bad: both readers are
    line-based, so the tail of the value becomes a second assignment.

    None of the three can be escaped, so they are refused at render time.
    Rotate the credential instead.
    """
    text = "" if value is None else str(value)
    for char, label in (("'", "a single quote"), ("\n", "a newline"),
                        ("\r", "a carriage return")):
        if char in text:
            raise ValueError(
                f"alert credential contains {label}: /etc/bay/alert.env is a "
                "single-quoted KEY='VALUE' file, read by systemd and sourced "
                "by root cron scripts, and none of `'`, CR or LF can be "
                "escaped in it. Rotate the credential to one without it."
            )
    return text


def bay_env_value(value):
    """Escape a value for a docker `env_file` line, refusing what cannot be.

    env.j2 doubles `$` so Docker Compose does not interpolate it. A NEWLINE
    has no escape in the env-file format at all: the parser reads one
    KEY=VALUE per line, so a secret containing a newline used to inject a
    second, attacker-chosen environment assignment into the container.
    There is nothing to escape it to, so it is refused at render time.
    """
    text = str(value)
    if "\n" in text or "\r" in text:
        raise ValueError(
            "environment value contains a newline: docker env files are one "
            "KEY=VALUE per line, so this would inject a second assignment. "
            "Re-encode the value (base64) or drop the newline."
        )
    return text.replace("$", "$$")


def _cron_field(text, low, high):
    """The values of one cron field (``*``, ``*/n``, ``a-b``, ``a-b/n``, lists)."""
    out = set()
    for part in text.split(","):
        step = 1
        if "/" in part:
            part, step_text = part.split("/", 1)
            step = int(step_text)
            if step < 1:
                raise ValueError(text)
        if part == "*":
            start, end = low, high
        elif "-" in part:
            start, end = (int(x) for x in part.split("-", 1))
        else:
            start = int(part)
            end = high if step > 1 else start
        if start < low or end > high or start > end:
            raise ValueError(text)
        out.update(range(start, end + 1, step))
    return out


def bay_cron_interval_hours(schedule):
    """The longest gap between two runs of a 5-field cron schedule, in hours.

    Walks one year of minutes from 2026-01-01 (enough for every month length
    and weekday). Returns 24 for anything that is not a plain 5-field cron
    line, the gap of a daily schedule.
    """
    import datetime

    fields = str(schedule).split()
    try:
        if len(fields) != 5:
            raise ValueError(schedule)
        minutes = _cron_field(fields[0], 0, 59)
        hours = _cron_field(fields[1], 0, 23)
        doms = _cron_field(fields[2], 1, 31)
        months = _cron_field(fields[3], 1, 12)
        dows = {d % 7 for d in _cron_field(fields[4], 0, 7)}
    except ValueError:
        return 24
    dom_any, dow_any = fields[2] == "*", fields[4] == "*"
    runs = []
    day = datetime.date(2026, 1, 1)
    for _ in range(366 + 31):
        dow = (day.weekday() + 1) % 7  # cron: 0 = Sunday
        if dom_any and dow_any:
            match = True
        elif dom_any:
            match = dow in dows
        elif dow_any:
            match = day.day in doms
        else:  # both restricted: cron runs when either matches
            match = day.day in doms or dow in dows
        if match and day.month in months:
            base = datetime.datetime(day.year, day.month, day.day)
            runs.extend(base + datetime.timedelta(hours=h, minutes=m)
                        for h in sorted(hours) for m in sorted(minutes))
        day += datetime.timedelta(days=1)
    if len(runs) < 2:
        return 24
    gap = max((b - a).total_seconds() for a, b in zip(runs, runs[1:]))
    return int(-(-gap // 3600))


def bay_backup_max_age(schedule, floor=30):
    """The default freshness limit of a backup target, in hours.

    1.25 times the longest gap of its schedule, rounded up, and never below
    ``floor`` (backup_max_age_hours). A weekly backup is then not reported
    stale every day.
    """
    gap = bay_cron_interval_hours(schedule)
    return max(int(floor), int(-(-gap * 5 // 4)))


def bay_shlex_split(value):
    """A command as docker would run it: a list as is, a string split like a shell."""
    import shlex

    if isinstance(value, (list, tuple)):
        return [str(v) for v in value]
    return shlex.split(str(value))


def _restic_epoch(value):
    """A restic time ("2026-01-02T03:04:05.123456789+01:00") as epoch seconds, or None."""
    import datetime
    import re

    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:\d{2})$", str(value or ""))
    if not m:
        return None
    frac = (m.group(2) or ".0")[:7]
    zone = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return datetime.datetime.fromisoformat(m.group(1) + frac + zone).timestamp()
    except ValueError:
        return None


_PITR_SEG_RE = r"^([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})$"
_PITR_CUR_RE = r"^cur:([0-9A-F]{24})@([0-9]{9,11})$"
_PITR_SEG_DEFAULT = 16777216


def _pitr_tag(tags, prefix):
    """The value of the first tag `<prefix>:<value>`, else None."""
    for tag in tags:
        if tag.startswith(prefix + ":"):
            return tag[len(prefix) + 1:]
    return None


def bay_pitr_pick(snapshots, to_epoch, before_s=300, margin_s=10):
    """What a point-in-time restore to `to_epoch` reads from a PITR repo.

    `snapshots`: `restic snapshots --json` of the repo.

    The base is the newest snapshot tagged `base` that ENDED at or before the
    target (restic 0.17+ `summary.backup_end`, else its start): a base is
    consistent only at the end of the backup. Its tags may name the image
    (`image:<ref>`), the Postgres major version (`pg:<n>`) and the WAL
    segment size in bytes (`walseg:<n>`, default 16 MiB).

    The proof: each shipping run reads the WAL position of Postgres at its
    start and tags its snapshot `cur:<WAL file>@<epoch>` (the time is read
    first and rounded down, the position after it). A run with nothing to
    ship stores a small proof snapshot (tag `walproof`) at most once an hour,
    so an idle database can prove a time too. The first proof whose time is at
    least `margin_s` seconds after the target names the segment S: every WAL
    record up to the target is in a segment up to S. The margin covers the
    fraction of a second that the epoch of --to drops and a commit that is
    written to the WAL a moment after its timestamp (asynchronous commit).

    The WAL: every snapshot tagged `wal` from `before_s` before the base
    started, oldest first, with no upper time limit (a backlog after an outage
    ships late). The restore reads them in order until it has S.

    Returns {base, base_start, base_end, image, pg_major, seg_size, wal: [ids],
    stop: S, proof: id, proof_at, latest_proof_at, wal_until_proof: count,
    wal_bytes_until_proof, oldest_base, reason, error}; reason is `no_base`,
    `no_proof` or None. wal_bytes_until_proof sums the WAL snapshots up to an
    hour after the proof: restic's summary.total_bytes_processed, else
    data_added, else the segment size times the files of the snapshot (one
    when restic recorded no count).
    """
    import datetime as _dt
    import re

    def utc(epoch):
        return _dt.datetime.fromtimestamp(int(epoch), _dt.timezone.utc).strftime("%Y-%m-%d %H:%M:%S")

    to = float(to_epoch)
    bases = []
    wal = []
    proofs = []
    latest = None
    for snap in snapshots or []:
        if not isinstance(snap, dict):
            continue
        tags = [str(t) for t in snap.get("tags") or []]
        start = _restic_epoch(snap.get("time"))
        if start is None:
            continue
        summary = snap.get("summary") if isinstance(snap.get("summary"), dict) else {}
        end = _restic_epoch(summary.get("backup_end")) or start
        sid = str(snap.get("id") or snap.get("short_id") or "")
        if not sid:
            continue
        if "base" in tags:
            if end <= to:
                bases.append((end, start, sid, tags))
            continue
        if "wal" in tags:
            wal.append((start, sid, summary))
        if "wal" in tags or "walproof" in tags:
            for tag in tags:
                m = re.match(_PITR_CUR_RE, tag)
                if not m:
                    continue
                at = int(m.group(2))
                latest = at if latest is None else max(latest, at)
                if at >= to + margin_s:
                    proofs.append((at, m.group(1), start, sid))
    empty = {"base": None, "base_start": None, "base_end": None, "image": None, "pg_major": None,
             "seg_size": _PITR_SEG_DEFAULT, "wal": [], "stop": None, "proof": None,
             "proof_at": None, "latest_proof_at": latest, "wal_until_proof": 0,
             "oldest_base": None}
    if not bases:
        older = sorted(_restic_epoch(s.get("time")) or 0 for s in snapshots or []
                       if isinstance(s, dict) and "base" in (s.get("tags") or []))
        ends = sorted(
            _restic_epoch((s.get("summary") or {}).get("backup_end")) or _restic_epoch(s.get("time")) or 0
            for s in snapshots or []
            if isinstance(s, dict) and "base" in (s.get("tags") or []))
        first_end = "" if not ends else " (the oldest base ended at %s UTC)" % utc(ends[0])
        return {**empty, "oldest_base": int(older[0]) if older else None, "reason": "no_base",
                "error": "no base backup ended before the target time" + first_end}
    end, start, sid, tags = max(bases, key=lambda b: (b[0], b[1], b[2]))
    seg = _pitr_tag(tags, "walseg")
    pg = _pitr_tag(tags, "pg")
    picked = sorted(((t, i, s) for t, i, s in wal if t >= start - before_s), key=lambda w: (w[0], w[1]))
    out = {**empty, "base": sid, "base_start": start, "base_end": end,
           "image": _pitr_tag(tags, "image"),
           "pg_major": int(pg) if pg and pg.isdigit() else None,
           "seg_size": int(seg) if seg and seg.isdigit() and int(seg) > 0 else _PITR_SEG_DEFAULT,
           "wal": [i for _, i, _ in picked]}
    if not proofs:
        known = ("; the latest time the archive can prove is %s UTC" % utc(latest - margin_s)
                 if latest is not None and latest - margin_s > end else "")
        return {**out, "reason": "no_proof",
                "error": "no WAL shipping run since the target time has recorded the WAL "
                         "position yet, so nothing proves that the archive holds the target" + known}
    at, stop, proof_time, proof = min(proofs)
    needed = [s for t, _, s in picked if t <= proof_time + 3600]

    def _bytes(summary):
        for key in ("total_bytes_processed", "data_added"):
            value = summary.get(key)
            if isinstance(value, int) and not isinstance(value, bool) and value > 0:
                return value
        files = summary.get("total_files_processed")
        files = files if isinstance(files, int) and not isinstance(files, bool) and files > 0 else 1
        return files * out["seg_size"]

    return {**out, "stop": stop, "proof": proof, "proof_at": at, "wal_until_proof": len(needed),
            "wal_bytes_until_proof": sum(_bytes(s) for s in needed),
            "reason": None, "error": None}


def bay_pitr_reached(lsn, start_file, stop_file, seg_size=_PITR_SEG_DEFAULT, whole=False):
    """Check where the replay of a point-in-time restore ended.

    `lsn`: pg_last_wal_replay_lsn() of the scratch server ("X/Y"), the end of
    the last replayed record. Its WAL file is the one of the byte before it, so
    an end at a segment boundary (after a WAL switch) counts for the file the
    switch closed. `start_file`: the first WAL file of the base. `stop_file`:
    S, the file that bay_pitr_pick proved to hold the target. `whole`: the
    second pass ran (no commit after the target in the WAL), so the replay read
    all the WAL up to S and must end in S; else (the target time was reached)
    it must end in a file from the first one of the base through S.

    Returns {ok, error, segment}: `segment` is the WAL file name of the end,
    on the timeline of S.
    """
    import re

    seg_re = re.compile(_PITR_SEG_RE)
    out = {"ok": False, "error": None, "segment": None}
    try:
        seg_size = int(seg_size)
    except (TypeError, ValueError):
        seg_size = 0
    if seg_size <= 0 or seg_size & (seg_size - 1) or 0x100000000 % seg_size:
        return {**out, "error": "the WAL segment size %r is not a power of two up to 4 GiB" % seg_size}
    per_log = 0x100000000 // seg_size
    start = seg_re.match(str(start_file or ""))
    stop = seg_re.match(str(stop_file or ""))
    if not start or not stop:
        return {**out, "error": "the restore names no first WAL file or no proven WAL file"}
    m = re.match(r"^([0-9A-Fa-f]{1,8})/([0-9A-Fa-f]{1,8})$", str(lsn or "").strip())
    pos = (int(m.group(1), 16) << 32 | int(m.group(2), 16)) if m else 0
    if pos <= 0:
        return {**out, "error": "could not read where the replay of the scratch Postgres ended "
                                "(replay LSN %r), so nothing shows that it read the WAL up to %s"
                                % (str(lsn or ""), stop_file)}

    def index(match):
        return int(match.group(2), 16) * per_log + int(match.group(3), 16)

    at = (pos - 1) // seg_size
    name = "%s%08X%08X" % (stop.group(1), at // per_log, at % per_log)
    first, last = index(start), index(stop)
    out["segment"] = name
    if whole and at != last:
        return {**out, "error": "the replay of all the WAL ended at LSN %s in %s, not in the proven "
                                "WAL file %s: WAL is missing or was not read" % (lsn, name, stop_file)}
    if not whole and not first <= at <= last:
        return {**out, "error": "the replay to the target time ended at LSN %s in %s, outside the "
                                "WAL from %s through the proven file %s" % (lsn, name, start_file, stop_file)}
    return {**out, "ok": True}


def bay_pitr_wal_check(lines, start_file, stop_file, seg_size=_PITR_SEG_DEFAULT):
    """Check the WAL restored for a point-in-time restore, and split it.

    `lines`: one restored file name per line (anything after the name is
    ignored). `start_file`: the first segment the base needs (backup_label).
    `stop_file`: S, the segment that bay_pitr_pick proved to hold the target.
    `seg_size`: the WAL segment size in bytes (16 MiB by default).

    The chain must run without a gap from the start segment through S, on ONE
    timeline: the one of the base. A chain that changes timeline (a promote
    between the base and the target) fails with a clear message; this release
    does not follow timeline switches. Each segment number is read as a (log,
    seg) pair: seg runs from 0 to 2^32 / seg_size - 1 (255 for 16 MiB), and
    only the last seg of a log is followed by seg 0 of the next log.

    Returns {ok, error, count, last, timeline, keep, drop}: `keep` is every
    file of that timeline up to S (segments, .backup, and the .history files up
    to the timeline); `drop` is everything else, which the restore removes, so
    a replay can never go past S or leave the timeline.
    """
    import re

    seg_re = re.compile(_PITR_SEG_RE)
    hist_re = re.compile(r"^([0-9A-F]{8})\.history$")
    bkp_re = re.compile(r"^([0-9A-F]{8})([0-9A-F]{8})([0-9A-F]{8})\.[0-9A-F]{8}\.backup$")
    bad = {"ok": False, "count": 0, "last": None, "timeline": None, "keep": [], "drop": []}
    try:
        seg_size = int(seg_size)
    except (TypeError, ValueError):
        seg_size = 0
    if seg_size <= 0 or seg_size & (seg_size - 1) or 0x100000000 % seg_size:
        return {**bad, "error": "the WAL segment size %r is not a power of two up to 4 GiB" % seg_size}
    per_log = 0x100000000 // seg_size
    start = seg_re.match(str(start_file or ""))
    stop = seg_re.match(str(stop_file or ""))
    if not start:
        return {**bad, "error": "the base names no start WAL file (backup_label)"}
    if not stop:
        return {**bad, "error": "no WAL file proves that the archive holds the target"}

    def key(m):
        return (int(m.group(2), 16), int(m.group(3), 16))

    first, last_key = key(start), key(stop)
    tli, stop_tli = int(start.group(1), 16), int(stop.group(1), 16)
    if stop_tli != tli:
        return {**bad, "timeline": tli,
                "error": "the WAL changes timeline between the base (timeline %d) and the target "
                         "(timeline %d, a promote in between); this release restores only within "
                         "one timeline" % (tli, stop_tli)}
    if last_key < first:
        return {**bad, "timeline": tli, "error": "the proof file %s is older than the base" % stop_file}
    names = []
    for line in lines or []:
        parts = str(line).split()
        if parts:
            names.append(parts[0])
    segs, keep, drop = set(), [], []
    for name in names:
        m, h, k = seg_re.match(name), hist_re.match(name), bkp_re.match(name)
        if m and int(m.group(1), 16) == tli and int(m.group(3), 16) < per_log and key(m) <= last_key:
            keep.append(name)
            if key(m) >= first:
                segs.add(key(m))
        elif h and int(h.group(1), 16) <= tli:
            keep.append(name)
        elif k and int(k.group(1), 16) == tli and key(k) <= last_key:
            keep.append(name)
        else:
            drop.append(name)
    result = {"count": 0, "last": None, "timeline": tli, "keep": sorted(keep), "drop": sorted(drop)}
    if str(start_file) not in names:
        return {**result, "ok": False,
                "error": "the first WAL file of the base (%s) was not restored" % start_file}
    if str(stop_file) not in names:
        return {**result, "ok": False,
                "error": "the WAL file %s that holds the target is not archived yet" % stop_file}

    def name_of(k):
        return "%08X%08X%08X" % (tli, k[0], k[1])

    cur, count = first, 1
    while cur < last_key:
        nxt = (cur[0], cur[1] + 1) if cur[1] + 1 < per_log else (cur[0] + 1, 0)
        if nxt not in segs:
            return {**result, "ok": False, "count": count, "last": name_of(cur),
                    "error": "WAL gap after %s: %s is missing" % (name_of(cur), name_of(nxt))}
        cur, count = nxt, count + 1
    return {**result, "ok": True, "error": None, "count": count, "last": str(stop_file)}


def _restore_lines(lines):
    """Tab separated lines of a psql read as (kind, fields); junk is dropped."""
    for line in lines or []:
        parts = str(line).rstrip("\r\n").split("\t")
        kind = parts[0]
        if kind == "L" and len(parts) == 2 and parts[1]:
            yield kind, parts[1:]
        elif kind in ("T", "E") and len(parts) == 3 and parts[1]:
            try:
                yield kind, [parts[1], int(parts[2])]
            except ValueError:
                continue
        elif kind == "P" and len(parts) == 3 and parts[1] and parts[2]:
            yield kind, parts[1:]


def bay_restore_report(restored, live, max_loss_pct=1.0, max_loss_rows=1000,
                       live_started=None, live_finished=None):
    """The verdict of a restore test: exact counts of the restore against the live database.

    ``restored`` and ``live`` are the tab separated lines that the two psql
    reads print: ``T table count`` (exact count of a leaf table), ``P parent
    leaf`` (a partition of a partitioned parent), and on the live side also
    ``L table`` (every leaf table) and ``E table estimate`` (the planner
    estimate, used only for a table whose exact count timed out).

    Per leaf table of the live database:
    - fail when the table is missing from the restore, or restored is 0 and live is not;
    - fail when restored is less than live by more than BOTH ``max_loss_pct``
      percent AND ``max_loss_rows`` rows (rows written after the snapshot explain
      small gaps);
    - info when restored is more than live (rows deleted since the snapshot);
    - ok otherwise.
    A table whose live count is an estimate fails only when it is missing or
    empty in the restore: an estimate is too coarse for a partial loss.
    Partitioned parents are the sum of their partitions, carry no verdict and
    stay out of the totals. Without any live table the comparison did not
    happen: verdict ``unverified``, never a failure by itself.
    """
    got = {}
    parent_leaves = {}
    for kind, f in _restore_lines(restored):
        if kind == "T":
            got[f[0]] = f[1]
        elif kind == "P":
            parent_leaves.setdefault(f[0], set()).add(f[1])
    live_leaves, live_exact, live_est = [], {}, {}
    for kind, f in _restore_lines(live):
        if kind == "L":
            if f[0] not in live_leaves:
                live_leaves.append(f[0])
        elif kind == "T":
            live_exact[f[0]] = f[1]
        elif kind == "E":
            live_est[f[0]] = f[1]
        elif kind == "P":
            parent_leaves.setdefault(f[0], set()).add(f[1])

    max_loss_pct = float(max_loss_pct)
    max_loss_rows = int(max_loss_rows)
    compared = bool(live_leaves)
    rows, failures, estimated = [], [], []
    live_value = {}

    def add(table, restored_n, live_n, method, verdict, reason):
        delta = None
        if restored_n is not None and live_n is not None:
            delta = restored_n - live_n
        elif restored_n is None and live_n is not None:
            delta = -live_n
        if verdict == "fail":
            failures.append(table)
        if verdict != "ok" or method == "estimate":
            rows.append({"table": table, "restored": restored_n, "live": live_n,
                         "delta": delta, "method": method, "verdict": verdict,
                         "reason": reason})

    for table in live_leaves:
        exact = table in live_exact
        method = "exact" if exact else "estimate"
        live_n = live_exact[table] if exact else live_est.get(table, 0)
        live_value[table] = live_n
        if not exact:
            estimated.append(table)
        restored_n = got.get(table)
        if restored_n is None:
            add(table, None, live_n, method, "fail", "missing from the restore")
        elif restored_n == 0 and live_n > 0:
            add(table, restored_n, live_n, method, "fail", "empty in the restore, live has rows")
        elif restored_n < live_n:
            loss = live_n - restored_n
            big = loss * 100.0 > max_loss_pct * live_n and loss > max_loss_rows
            if big and exact:
                add(table, restored_n, live_n, method, "fail",
                    f"lost {loss} rows ({loss * 100.0 / live_n:.2f}%), more than "
                    f"{max_loss_pct:g}% and {max_loss_rows} rows")
            else:
                add(table, restored_n, live_n, method, "ok", "")
        elif restored_n > live_n:
            add(table, restored_n, live_n, method, "info",
                "more rows than live now (rows deleted since the snapshot)")
        else:
            add(table, restored_n, live_n, method, "ok", "")
    if compared:
        for table in sorted(set(got) - set(live_leaves)):
            add(table, got[table], None, "exact", "info", "not in the live database now")

    parents = {}
    for parent in sorted(parent_leaves):
        leaves = sorted(parent_leaves[parent])
        parents[parent] = {
            "restored": sum(got.get(leaf, 0) for leaf in leaves),
            "live": sum(live_value.get(leaf, 0) for leaf in leaves),
            "partitions": leaves,
        }

    verdict = "fail" if failures else ("ok" if compared else "unverified")
    seconds = None
    counted_at = None
    if live_started is not None:
        import datetime

        counted_at = datetime.datetime.fromtimestamp(
            int(live_started), datetime.timezone.utc
        ).strftime("%Y-%m-%dT%H:%M:%SZ")
        if live_finished is not None:
            seconds = int(live_finished) - int(live_started)
    return {
        "verdict": verdict,
        "ok": not failures and bool(got),
        "compared": compared,
        "failures": failures,
        "non_ok": rows,
        "estimated": estimated,
        "counts": dict(sorted(got.items())),
        "live_counts": {t: live_value[t] for t in sorted(live_value)},
        "parents": parents,
        "tables": len(got),
        "rows": sum(got.values()),
        "live_rows": sum(live_value.values()),
        "thresholds": {"max_loss_pct": max_loss_pct, "max_loss_rows": max_loss_rows},
        "live_counted_at": counted_at,
        "live_count_seconds": seconds,
    }


class FilterModule:
    """Bay filter plugins."""

    def filters(self):
        return {
            "bay_restore_report": bay_restore_report,
            "bay_cron_interval_hours": bay_cron_interval_hours,
            "bay_backup_max_age": bay_backup_max_age,
            "bay_shlex_split": bay_shlex_split,
            "bay_pitr_pick": bay_pitr_pick,
            "bay_pitr_wal_check": bay_pitr_wal_check,
            "bay_pitr_reached": bay_pitr_reached,
            "parse_env_file": parse_env_file,
            "to_docker_networks": to_docker_networks,
            "bay_log_rotation_spec": bay_log_rotation_spec,
            "bay_traefik_labels": bay_traefik_labels,
            "bay_split_dns_domains": bay_split_dns_domains,
            "bay_host_tailnet_services": bay_host_tailnet_services,
            "bay_tailnet_port_clashes": bay_tailnet_port_clashes,
            "bay_tailnet_guard_live": bay_tailnet_guard_live,
            "bay_traefik_global_labels": bay_traefik_global_labels,
            "bay_watchtower_labels": bay_watchtower_labels,
            "bay_healthcheck": bay_healthcheck,
            "bay_prefix_volumes": bay_prefix_volumes,
            "bay_repo_slug": bay_repo_slug,
            "bay_repo_groups": bay_repo_groups,
            "bay_shared_toml_paths": bay_shared_toml_paths,
            "bay_push_siblings": bay_push_siblings,
            "bay_build_context": bay_build_context,
            "bay_build_dedup_map": bay_build_dedup_map,
            "bay_first_image_plan": bay_first_image_plan,
            "bay_token_url": bay_token_url,
            "bay_hexkey": bay_hexkey,
            "bay_image_consumers": bay_image_consumers,
            "bay_image_region_map": bay_image_region_map,
            "bay_spec_hash": bay_spec_hash,
            "bay_tree_hash": bay_tree_hash,
            "bay_tree_files": bay_tree_files,
            "bay_framework_path": bay_framework_path,
            "bay_port_binding_tuple": bay_port_binding_tuple,
            "bay_port_spec_tuple": bay_port_spec_tuple,
            "bay_alert_body": bay_alert_body,
            "bay_alert_content_type": bay_alert_content_type,
            "bay_alert_recipients": bay_alert_recipients,
            "bay_alert_ids_for": bay_alert_ids_for,
            "bay_alert_routing": bay_alert_routing,
            "bay_alert_recipient": bay_alert_recipient,
            "bay_alert_registry": bay_alert_registry,
            "bay_recipient_target": bay_recipient_target,
            "bay_transform_body": bay_transform_body,
            "bay_gateway_bind_ip": bay_gateway_bind_ip,
            "bay_gateway_interface": bay_gateway_interface,
            "bay_env_name": bay_env_name,
            "bay_env_value": bay_env_value,
            "bay_alert_env_value": bay_alert_env_value,
            "bay_config_dirs": bay_config_dirs,
            "bay_scram_verifier": bay_scram_verifier,
            "bay_md5_verifier": bay_md5_verifier,
            "bay_db_password_verifier": bay_db_password_verifier,
            "bay_db_new_bindings": bay_db_new_bindings,
            "bay_egress_network": bay_egress_network,
            "bay_egress_bridge": bay_egress_bridge,
            "bay_egress_sidecars": bay_egress_sidecars,
            "bay_egress_client_networks": bay_egress_client_networks,
            "bay_egress_blocked_v4": bay_egress_blocked_v4,
            "bay_egress_fleet_v4": bay_egress_fleet_v4,
        }


# ── Egress containers (bay.toml `egress`) ─────────────────────────────


def bay_egress_network(container):
    """``services-egress-<container>``: the Docker network of one egress container."""
    return _egressnet().network_name(str(container))


def bay_egress_bridge(container):
    """``bayeg<8 hex>``: the Linux bridge of that network, which the nftables rules match."""
    return _egressnet().bridge_name(str(container))


def bay_egress_sidecars(accessories):
    """Sorted names of the accessories with ``egress`` (the compiled form of bay.toml egress)."""
    return sorted(
        name for name, cfg in (accessories or {}).items()
        if isinstance(cfg, dict) and cfg.get("egress")
    )


def bay_egress_client_networks(name, accessories):
    """The egress networks container ``name`` joins as a client, in sidecar-name order.

    ``[]`` for every container that is no client, so a spec without egress
    keeps its one network and its config hash.
    """
    out = []
    for sidecar in bay_egress_sidecars(accessories):
        clients = (accessories[sidecar].get("egress") or {}).get("clients") or []
        if name in clients:
            out.append(bay_egress_network(sidecar))
    return out


def bay_egress_blocked_v4(extra=None):
    """The IPv4 ranges egress containers may not reach, plus ``extra``, merged, as CIDR strings."""
    return _egressnet().blocked_v4(extra or [])


def bay_egress_fleet_v4(candidates, blocked_extra=None):
    """The box addresses ``egress_fleet = "web"`` may open: single public IPv4, never blocked."""
    return _egressnet().fleet_v4(candidates or [], blocked_extra or [])


def bay_config_dirs(paths):
    """Every directory a process must traverse to reach the given config files.

    Paths are relative to {{ stack_dir }}/config/, and so is the result. The
    empty string stands for config/ itself and comes first whenever there is
    at least one path. Parents come before children, each directory once.

    ["legal/en/terms.md", "legal/de/terms.md", "top.conf"]
        -> ["", "legal", "legal/en", "legal/de"]
    []  -> []

    deploy_stack uses it for `config_files_mode: public`: a 0644 file behind a
    0750 parent is still unreadable to a uid outside the docker group.
    """
    dirs = []
    for path in paths or []:
        # posixpath.dirname is what Ansible's `dirname` filter calls, so each
        # entry here is spelled exactly like the loop item it must match.
        chain = []
        current = posixpath.dirname(str(path))
        while current and current not in chain:
            chain.append(current)
            current = posixpath.dirname(current)
        for d in [""] + chain[::-1]:
            if d not in dirs:
                dirs.append(d)
    return dirs


# ── Port-drift detection helpers ──────────────────────────────────────────
#
# Normalize both sides of the "is the running container bound where we want
# it?" comparison in container_lifecycle/tasks/deploy_accessory.yml. Both
# return strings "<host_ip>:<host_port>".
#
# bay_port_binding_tuple accepts a single entry from
#   _acc_info.container.HostConfig.PortBindings (a dict with HostIp/HostPort
#   keys). An empty HostIp defaults to "0.0.0.0" — Docker's implicit
#   all-interfaces bind.
# bay_port_spec_tuple accepts a compose-style port string ("5432:5432",
#   "127.0.0.1:5432:5432", or "100.64.0.1:5432:5432"). A spec with no
#   host-IP prefix defaults to "0.0.0.0" so it compares correctly against
#   a running container Docker bound to 0.0.0.0.
#
# Previously, this comparison was inlined in deploy_accessory.yml with a
# jinja filter chain that stripped the port and normalized missing IPs to
# "0.0.0.0" via regex. That silently false-equalled "5432:5432" (no prefix)
# with a running 0.0.0.0 binding — so a 127.0.0.1→100.64.0.1 migration
# via `expose: tailnet` never triggered container recreation.


def bay_port_binding_tuple(entry):
    """Convert a PortBindings entry dict to '<ip>:<port>'.

    {"HostIp": "100.64.0.1", "HostPort": "5432"} → "100.64.0.1:5432"
    {"HostIp": "",            "HostPort": "5432"} → "0.0.0.0:5432"
    """
    if not isinstance(entry, dict):
        return ""
    host_ip = (entry.get("HostIp") or "").strip() or "0.0.0.0"
    host_port = str(entry.get("HostPort") or "").strip()
    return f"{host_ip}:{host_port}"


def bay_port_spec_tuple(spec):
    """Convert a compose-style port spec string to '<ip>:<host_port>'.

    "5432:5432"               → "0.0.0.0:5432"
    "127.0.0.1:5432:5432"     → "127.0.0.1:5432"
    "100.64.0.1:5432:5432"    → "100.64.0.1:5432"
    5432                      → "0.0.0.0:5432"  (int coerced)
    ""                        → ""
    None                      → ""
    """
    if spec is None:
        return ""
    s = str(spec).strip()
    if not s:
        return ""
    parts = s.split(":")
    if len(parts) == 1:
        return f"0.0.0.0:{parts[0]}"
    if len(parts) == 2:
        return f"0.0.0.0:{parts[0]}"
    return f"{parts[0]}:{parts[1]}"


# ── Existing filters ────────────────────────────────────────────────────


def parse_env_file(content):
    """Parse KEY=VALUE env file content into a dict.

    Handles comments (#), blank lines, and values containing '='.
    """
    env = {}
    for line in content.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            # Unescape $$ -> $ (env.j2 double-escapes for Docker Compose
            # variable interpolation; Docker API expects literal values)
            env[key.strip()] = value.replace("$$", "$")
    return env


def bay_prefix_volumes(volumes, stack_name):
    """Prefix named volumes with stack_name to match Docker Compose behavior.

    Compose creates volumes as {project}_{volume_name}. Direct container
    management must use the same names to preserve existing data.

    Named volumes (no leading / or .) get prefixed.
    Bind mounts (starting with / or .) are left unchanged.
    """
    result = []
    for vol in volumes or []:
        parts = vol.split(":")
        name = parts[0]
        if name and not name.startswith("/") and not name.startswith("."):
            parts[0] = f"{stack_name}_{name}"
        result.append(":".join(parts))
    return result


def to_docker_networks(names):
    """Convert network name list to community.docker.docker_container format.

    ['services'] -> [{'name': 'services'}]
    """
    return [{"name": n} for n in (names or [])]


def bay_log_rotation_spec(override, defaults):
    """Resolve per-container log rotation into docker_container kwargs.

    Mirrors the `logging_block` Jinja macro so the lifecycle role passes the
    same config to the docker_container module that the compose template
    renders. Returns a dict with keys {log_driver, log_options} — or an empty
    dict when the container opts out (in which case the container inherits
    the daemon's log-driver defaults).

    Args:
        override: Per-container `log_rotation` value. May be a dict, False
            (explicit opt-out), or None/missing (fall back to defaults).
        defaults: Global `log_rotation_defaults` — a dict, or False to opt
            out globally.

    Returns:
        dict with docker_container-ready keys, or {} to skip logging config.
    """
    if override is False:
        return {}

    if override is None:
        if not isinstance(defaults, dict):
            return {}
        merged = dict(defaults)
    elif isinstance(override, dict):
        merged = {}
        if isinstance(defaults, dict):
            merged.update(defaults)
        merged.update(override)
    else:
        return {}

    driver = merged.get("driver")
    max_size = merged.get("max_size")
    max_file = merged.get("max_file")
    if driver is None or max_size is None or max_file is None:
        return {}

    return {
        "log_driver": str(driver),
        "log_options": {
            "max-size": str(max_size),
            "max-file": str(max_file),
        },
    }


# ── Traefik label generation ────────────────────────────────────────────


def bay_traefik_labels(svc, name, config):
    """Generate Traefik labels for a service container.

    Args:
        svc: Service config dict from services.yml (piped value)
        name: Service name
        config: Dict of traefik config variables (defaults, feature flags)

    Returns:
        Dict of label key-value pairs (all string values)
    """
    labels = {
        "traefik.enable": "true",
        "traefik.docker.network": config.get("traefik_docker_network", "services"),
    }

    mw = svc.get("middleware", {})
    public_mw, vpn_mw = _compute_middleware_chains(labels, name, mw, config)
    _add_middleware_labels(labels, name, mw, config)
    _add_router_labels(labels, name, svc, public_mw, vpn_mw, config)
    _add_tailnet_router_labels(labels, svc, name, vpn_mw, config)

    return labels


def _compute_middleware_chains(labels, name, mw, config):
    """Compute public and VPN middleware chain lists.

    If the service overrides security_headers or compress, a custom
    per-service chain is created. Otherwise uses the global chains.

    Returns (public_mw, vpn_mw) lists.
    """
    svc_headers = mw.get("security_headers", True)
    svc_compress = mw.get("compress", True)
    needs_custom_chain = (not svc_headers) or (not svc_compress)

    # Per-service middleware names
    _MW_KEYS = [
        ("rate_limit", "ratelimit"),
        ("in_flight_req", "inflightreq"),
        ("basic_auth", "basicauth"),
        ("circuit_breaker", "circuitbreaker"),
        ("retry", "retry"),
    ]
    per_svc_mw = [f"{name}-{suffix}" for key, suffix in _MW_KEYS if key in mw]

    if needs_custom_chain:
        # Build custom chain members
        members = []
        if svc_headers and _bool(
            config.get("traefik_security_headers_enabled", True)
        ):
            members.append("secure-headers")
        if svc_compress and _bool(config.get("traefik_compress_enabled", True)):
            members.append("compress")
        if _bool(config.get("traefik_error_pages_enabled", False)):
            members.append("errors")
        labels[
            f"traefik.http.middlewares.{name}-chain.chain.middlewares"
        ] = ",".join(members)
        return [f"{name}-chain"] + per_svc_mw, [f"{name}-chain", "vpn-only"] + per_svc_mw

    return ["public-chain"] + per_svc_mw, ["vpn-chain"] + per_svc_mw


def _add_middleware_labels(labels, name, mw, config):
    """Add per-service middleware definition labels (rate_limit, basic_auth, etc.)."""
    if "rate_limit" in mw:
        rl = mw["rate_limit"]
        pfx = f"traefik.http.middlewares.{name}-ratelimit.ratelimit"
        labels[f"{pfx}.average"] = str(
            rl.get("average", config.get("traefik_rate_limit_average", 100))
        )
        labels[f"{pfx}.burst"] = str(
            rl.get("burst", config.get("traefik_rate_limit_burst", 50))
        )
        labels[f"{pfx}.period"] = str(
            rl.get("period", config.get("traefik_rate_limit_period", "1s"))
        )
        # No sourceCriterion: Traefik's rateLimit default is the client's
        # remote address. ipStrategy.depth=1 read X-Forwarded-For, which
        # Traefik drops from untrusted clients, so all clients shared one
        # bucket.

    if "in_flight_req" in mw:
        ifr = mw["in_flight_req"]
        pfx = f"traefik.http.middlewares.{name}-inflightreq.inflightreq"
        labels[f"{pfx}.amount"] = str(
            ifr.get("amount", config.get("traefik_in_flight_req_amount", 100))
        )
        # inFlightReq is not like rateLimit: without a sourceCriterion it
        # groups by request HOST, one count for all clients. An ipStrategy
        # with depth 0 is the remote address (checked on Traefik v3.6).
        labels[f"{pfx}.sourceCriterion.ipStrategy.depth"] = "0"

    if "basic_auth" in mw:
        ba = mw["basic_auth"]
        pfx = f"traefik.http.middlewares.{name}-basicauth.basicauth"
        if "credentials" in ba:
            entries = []
            for cred in ba["credentials"]:
                hashed = bay_basic_auth_hash(
                    config.get("stack_name", "bay"),
                    name,
                    cred["username"],
                    cred["password"],
                )
                entries.append(f"{cred['username']}:{hashed}")
            users_str = ",".join(entries)
            labels[f"{pfx}.users"] = users_str
        elif "users" in ba:
            users_str = ",".join(ba["users"])
            labels[f"{pfx}.users"] = users_str
        if "realm" in ba:
            labels[f"{pfx}.realm"] = ba["realm"]
        labels[f"{pfx}.removeheader"] = str(
            ba.get("removeheader", True)
        ).lower()

    if "circuit_breaker" in mw:
        cb = mw["circuit_breaker"]
        labels[
            f"traefik.http.middlewares.{name}-circuitbreaker.circuitbreaker.expression"
        ] = cb.get(
            "expression",
            config.get("traefik_circuit_breaker_expression", "NetworkErrorRatio() > 0.5"),
        )

    if "retry" in mw:
        rt = mw["retry"]
        labels[
            f"traefik.http.middlewares.{name}-retry.retry.attempts"
        ] = str(rt.get("attempts", config.get("traefik_retry_attempts", 4)))


def _add_router_labels(labels, name, svc, public_mw, vpn_mw, config=None):
    """Add router and service labels based on access mode."""
    access = svc.get("access", "public")
    port = str(svc.get("ports", {}).get("internal", 80))
    domains = svc.get("domains", [])
    # A service routed by path on the main domain (bay.toml `path`).
    path = svc.get("path") or None

    # Entrypoints per router class. Mirror _service.j2: VPN routers bind
    # `vpn_entrypoints`, public routers bind `public_entrypoints` — both
    # default to "websecure" so non-split hosts render byte-identically.
    # On a `traefik_split_entrypoints` host these carry "websecure_tailnet"
    # so a VPN router stays reachable on the tailnet listener.
    config = config or {}
    vpn_ep = config.get("vpn_entrypoints", "websecure")
    public_ep = config.get("public_entrypoints", "websecure")
    # On a split host, split DNS may send this service's domains to the box's
    # tailnet address (bay_split_dns_domains). Tailnet clients then arrive on
    # websecure_tailnet, so every router of those domains binds it too, or
    # they get Traefik's 404. Off a split host nothing changes.
    if _tailnet_entrypoint_on(config) and _main_domains_split(svc):
        vpn_ep = _with_entrypoint(vpn_ep, TAILNET_ENTRYPOINT)
        public_ep = _with_entrypoint(public_ep, TAILNET_ENTRYPOINT)

    if access == "public":
        vpn_routes = svc.get("vpn_routes", [])
        if vpn_routes:
            _add_dual_router_labels(
                labels, name, domains, port,
                primary_routes=None,
                secondary_routes=vpn_routes,
                primary_mw=public_mw,
                secondary_mw=vpn_mw,
                primary_suffix="",
                secondary_suffix="-vpn",
                primary_priority="10",
                secondary_priority="20",
                primary_entrypoints=public_ep,
                secondary_entrypoints=vpn_ep,
                secondary_path_matcher=_vpn_route_matcher,
                path=path,
            )
        else:
            _add_single_router_labels(
                labels, name, domains, port, public_mw, suffix="",
                entrypoints=public_ep,
                path=path,
            )
    elif access == "vpn":
        public_routes = svc.get("public_routes", [])
        if public_routes:
            _add_dual_router_labels(
                labels, name, domains, port,
                primary_routes=None,
                secondary_routes=public_routes,
                primary_mw=vpn_mw,
                secondary_mw=public_mw,
                primary_suffix="-vpn",
                secondary_suffix="-public",
                primary_priority="10",
                secondary_priority="20",
                primary_entrypoints=vpn_ep,
                secondary_entrypoints=public_ep,
                secondary_path_matcher=_public_route_matcher,
                path=path,
            )
        else:
            _add_single_router_labels(
                labels, name, domains, port, vpn_mw, suffix="-vpn",
                entrypoints=vpn_ep,
                path=path,
            )

    # ── Health-probe carve-out ───────────────────────────────────────
    # Traefik's basicauth answers BEFORE the request reaches the backend, so
    # an unauthenticated probe of a password-protected service returns 401
    # whether the app is alive or dead. That defeats `healthcheck_path`, which
    # docs/services.md makes mandatory for supervisor-pattern services — the
    # exact shape most likely to die silently behind a live nginx.
    #
    # So the declared health path gets its own router with basicauth removed
    # from its chain, and nothing else changed. The probe then reaches the real
    # backend: healthy answers 200, dead answers 502/503 and reads FAIL. A 401
    # here afterwards means these labels did not apply, which is also a real
    # failure — the CLI keeps treating it as one.
    #
    # Only the ONE exact path is carved out (Path, not PathPrefix), and only
    # when the service declares both basic_auth and healthcheck_path. A service
    # with basic_auth and no healthcheck_path is reported `gated` by the CLI
    # instead; there is nothing to open up and no way to verify it.
    _add_health_router_labels(
        labels, svc, name, domains,
        access=access,
        public_mw=public_mw,
        vpn_mw=vpn_mw,
        public_entrypoints=public_ep,
        vpn_entrypoints=vpn_ep,
    )


# ── Tailnet-only hosts and split DNS ─────────────────────────────────────
#
# One predicate decides which names split DNS sends to a box's tailnet
# address. The Headscale templates (extra-records.json.j2, config.yaml.j2)
# render their records from it, and bay_traefik_labels binds websecure_tailnet
# from it, so the two can never disagree. This function is defined, word for
# word, in filter_plugins/bay_filters.py too (tests pin the copies together).

TAILNET_ENTRYPOINT = "websecure_tailnet"


def bay_split_dns_domains(svc):
    """The names split DNS sends to the tailnet address of the service's box.

    The service's own `domains` when part of it is tailnet-only (`access:
    vpn`, or `vpn_routes` = bay.toml `locked`), then every `tailnet_domains`
    entry (bay.toml `tailnet_hosts`). Order kept, duplicates dropped.
    """
    svc = svc or {}
    names = []
    if svc.get("access", "public") == "vpn" or svc.get("vpn_routes"):
        names.extend(svc.get("domains") or [])
    names.extend(svc.get("tailnet_domains") or [])
    out = []
    for name in names:
        name = str(name)
        if name not in out:
            out.append(name)
    return out


def bay_host_tailnet_services(services, group_names):
    """Names of the services of this host that have `tailnet_domains`.

    A service is on this host when it has no `regions`, or one of its regions
    is one of the host's groups (the rule deploy.yml uses for active_services).
    The nftables role reads it: it must never drop the guard of such a host.
    """
    groups = set(group_names or [])
    out = []
    for name, svc in (services or {}).items():
        svc = svc or {}
        if not svc.get("tailnet_domains"):
            continue
        regions = svc.get("regions") or []
        if not regions or groups.intersection(regions):
            out.append(str(name))
    return sorted(out)


# Host ports Traefik binds on the tailnet address in split mode: web_tailnet
# (80) and websecure_tailnet (443).
_TAILNET_LISTENER_PORTS = (80, 443)


def _host_port(value):
    """The host half of a port binding (`8080`, `8080:80`, `1.2.3.4:8080:80`)."""
    parts = str(value).split(":")
    host = parts[-2] if len(parts) >= 2 else parts[0]
    try:
        return int(host)
    except ValueError:
        return None


def bay_tailnet_port_clashes(services, accessories=None):
    """`<name>:<port>` for every container that publishes port 80 or 443 on
    the tailnet address (`expose: gateway` or its synonym `tailnet`).

    In split mode Traefik binds those two ports of the tailnet address
    (web_tailnet and websecure_tailnet), so such a container and Traefik
    cannot both start. The deploy refuses it (deploy_stack/tasks/validate.yml).
    """
    out = []
    for name, svc in (services or {}).items():
        ports = (svc or {}).get("ports") or {}
        if ports.get("expose") in ("gateway", "tailnet"):
            port = _host_port(ports.get("internal", ""))
            if port in _TAILNET_LISTENER_PORTS:
                out.append(f"{name}:{port}")
    for name, acc in (accessories or {}).items():
        acc = acc or {}
        if acc.get("expose") in ("gateway", "tailnet") and acc.get("port"):
            port = _host_port(acc["port"])
            if port in _TAILNET_LISTENER_PORTS:
                out.append(f"{name}:{port}")
    return sorted(out)


def bay_tailnet_guard_live(nft_table, address):
    """True when the text of `nft list table inet bay_prerouting` holds the
    tailnet address guard for exactly `address`.

    Two things must be there: in chain prerouting the rule
    `ip daddr <address> jump tailnet_dst`, and a chain tailnet_dst that ends
    in a drop. A guard for another address does not count. rebuild.sh makes
    the same check in bash (_tailnet_guard_ok).
    """
    text = str(nft_table or "")
    address = str(address or "").strip()
    if not address:
        return False
    prerouting = re.search(r"chain prerouting \{(.*?)\n\s*\}", text, re.DOTALL)
    guard = re.search(r"chain tailnet_dst \{(.*?)\n\s*\}", text, re.DOTALL)
    if not prerouting or not guard:
        return False
    jump = re.compile(r"^\s*ip daddr " + re.escape(address) + r" jump tailnet_dst\s*$", re.MULTILINE)
    if not jump.search(prerouting.group(1)):
        return False
    return re.search(r"\bdrop\s*$", guard.group(1).rstrip(), re.MULTILINE) is not None


def _main_domains_split(svc):
    split = set(bay_split_dns_domains(svc))
    return any(str(d) in split for d in (svc.get("domains") or []))


def _tailnet_entrypoint_on(config):
    """True when this host's Traefik has a websecure_tailnet listener."""
    return _bool(config.get("traefik_split_entrypoints", False)) and _bool(
        config.get("tailnet_entrypoint_enabled", False)
    )


def _with_entrypoint(entrypoints, extra):
    """`entrypoints` (comma list) plus `extra`, order kept, no duplicate."""
    names = [e for e in str(entrypoints).split(",") if e]
    if extra not in names:
        names.append(extra)
    return ",".join(names)


def _add_tailnet_router_labels(labels, svc, name, vpn_mw, config):
    """The router for `tailnet_domains`: websecure_tailnet ONLY.

    It never falls back to `websecure`: on a host without the tailnet
    listener, or without the tailnet address guard, it refuses to build.
    That fallback is the only way a tailnet-only host could go public.
    """
    hosts = svc.get("tailnet_domains") or []
    if not hosts:
        return
    if not _tailnet_entrypoint_on(config):
        raise ValueError(
            f"service {name} has tailnet_domains {list(hosts)}, but this host has no "
            "websecure_tailnet listener (traefik_split_entrypoints with a tailnet "
            "address). Refusing to build a router that could only bind the public "
            "listener."
        )
    if not _bool(config.get("nftables_tailnet_ip_guard", False)):
        raise ValueError(
            f"service {name} has tailnet_domains {list(hosts)}, but "
            "nftables_tailnet_ip_guard is off on this host. Turn it on (and run "
            "`bay deploy <env> --tags nftables`) before serving a tailnet-only host."
        )
    access = svc.get("access", "public")
    if access == "vpn" and not svc.get("public_routes"):
        service_ref = f"{name}-vpn"
    else:
        service_ref = name
    router = f"{name}-tailnet"
    labels[f"traefik.http.routers.{router}.rule"] = _host_rule(list(hosts))
    labels[f"traefik.http.routers.{router}.service"] = service_ref
    labels[f"traefik.http.routers.{router}.entrypoints"] = TAILNET_ENTRYPOINT
    labels[f"traefik.http.routers.{router}.tls.certresolver"] = "letsencrypt"
    labels[f"traefik.http.routers.{router}.middlewares"] = ",".join(vpn_mw)


# Characters the services schema lets into a route that mean something in a
# regular expression. Each becomes a one-character class instead of a
# backslash escape, so the rule reads the same in Go, in Python and inside the
# double-quoted YAML of the compose file. Anything else with regex meaning is
# refused: the schema already keeps it out, and refusing fails closed.
_ROUTE_REGEX_CLASSES = {".": "[.]", "+": "[+]", "*": "[*]"}
_ROUTE_REGEX_REFUSED = frozenset("?()|[]{}^$\\")


def _vpn_route_matcher(route):
    """Render one `vpn_routes` entry as a case-insensitive prefix match.

    PathPrefix compares case-sensitively, and many backends (Express, React
    Router) route case-insensitively. So /Admin missed the VPN router, fell
    through to the public catch-all and reached the backend from the internet
    (GH#3). Otherwise this keeps PathPrefix semantics on purpose: anchored at
    the start, with no boundary, so /admin still covers /administrator.
    Over-matching a VPN route fails closed; narrowing it now would open paths
    that consumers have relied on being covered.

    `public_routes` is the opposite case (`_public_route_matcher`): it stops
    at a `/` boundary and compares case-sensitively, because there a path that
    does not match falls through to the VPN catch-all, which fails closed.
    """
    text = _rule_literal(route)
    out = []
    for ch in text:
        if ch in _ROUTE_REGEX_REFUSED:
            raise ValueError(
                f"cannot build a Traefik router rule: {ch!r} in vpn route "
                f"{text!r} has regular-expression meaning"
            )
        out.append(_ROUTE_REGEX_CLASSES.get(ch, ch))
    return f"PathRegexp(`(?i)^{''.join(out)}`)"


def _vpn_route_covers(path, routes):
    """True iff the VPN router's rule (see `_vpn_route_matcher`) matches `path`.

    Deliberately not `_path_under`: that one stops at a `/` boundary and
    compares case-sensitively, and Traefik does neither here. The health
    router must agree with the router that would otherwise take the path, or
    it serves a VPN-only path publicly."""
    lowered = str(path).lower()
    return any(lowered.startswith(str(r).lower()) for r in routes or [])


def _path_under(path, routes):
    """True iff `path` falls under any PathPrefix in `routes`.

    Same prefix semantics Traefik uses, and the same boundary rule as the
    CLI's `_path_covered_by_public_routes`: /foo covers /foo and /foo/bar,
    but not /food."""
    for route in routes or []:
        route = route.rstrip("/") or "/"
        if path == route:
            return True
        prefix = route if route.endswith("/") else route + "/"
        if path.startswith(prefix):
            return True
    return False


_HEALTH_ROUTER_PRIORITY = 1000000


def _add_health_router_labels(
    labels, svc, name, domains, *,
    access, public_mw, vpn_mw, public_entrypoints, vpn_entrypoints,
):
    """Add an unauthenticated router for `healthcheck_path`, if warranted.

    No-op unless the service declares BOTH a basic_auth middleware and a
    healthcheck_path. The new router copies the middleware chain of whichever
    router the path would otherwise have hit, minus this service's basicauth
    entry, so every other protection (rate limit, headers, compress, the VPN
    allow-list on a VPN route) still applies to it."""
    mw = svc.get("middleware", {})
    if "basic_auth" not in mw:
        return
    path = svc.get("healthcheck_path")
    if not path:
        return

    # Which router would this path hit, and therefore which chain and
    # entrypoints does it inherit?
    if access == "public":
        vpn_routes = svc.get("vpn_routes", [])
        if vpn_routes and _vpn_route_covers(path, vpn_routes):
            base_mw, entrypoints = vpn_mw, vpn_entrypoints
        else:
            base_mw, entrypoints = public_mw, public_entrypoints
        # Single-router public services name their backend after the service.
        service_ref = name
    else:
        public_routes = svc.get("public_routes", [])
        if public_routes and _path_under(path, public_routes):
            base_mw, entrypoints = public_mw, public_entrypoints
        else:
            base_mw, entrypoints = vpn_mw, vpn_entrypoints
        # A VPN service with no public_routes renders one router suffixed
        # `-vpn`, and _add_single_router_labels names the backend to match.
        service_ref = name if svc.get("public_routes") else f"{name}-vpn"

    health_mw = [m for m in base_mw if m != f"{name}-basicauth"]

    router = f"{name}-health"
    # A path-routed service only owns the paths under its own: a health path
    # outside it is the main container's, and a carve-out there would take
    # that path away from the main container.
    route_path = svc.get("path")
    if route_path and not _path_under(path, [route_path]):
        return
    host_expr = _host_rule(domains, route_path)
    sec_host = f"({host_expr})" if len(domains) > 1 and not route_path else host_expr
    # Exact Path, never PathPrefix: /healthcheck must not open /healthcheck-admin.
    labels[f"traefik.http.routers.{router}.rule"] = f"{sec_host} && Path(`{_rule_literal(path)}`)"
    labels[f"traefik.http.routers.{router}.service"] = service_ref
    # This MUST outrank the service's ordinary router, and "30" did not.
    #
    # A router with no explicit priority does not get zero — Traefik gives it
    # the CHARACTER LENGTH of its rule. A plain two-domain public service
    # renders one router with no priority label at all, so its effective
    # priority was 66, the length of `Host(`a`) || Host(`b`)`. It beat 30 and
    # kept answering the probe with the password challenge. Verified live on
    # a real deploy of v0.5.0: the labels below were correct on the
    # container and the health path still returned 401.
    #
    # Only the routers built by _add_two_router_labels carry an explicit
    # priority (10 and 20), so comparing against those was never enough. This
    # constant is far above any rule length a label value can hold, which is
    # the only ceiling the length rule can produce.
    labels[f"traefik.http.routers.{router}.priority"] = str(_HEALTH_ROUTER_PRIORITY)
    labels[f"traefik.http.routers.{router}.entrypoints"] = entrypoints
    labels[f"traefik.http.routers.{router}.tls.certresolver"] = "letsencrypt"
    labels[f"traefik.http.routers.{router}.middlewares"] = ",".join(health_mw)


def _rule_literal(value):
    """Validate a value that is about to sit inside a Traefik backquoted string.

    Traefik's rule syntax has no escape sequence for a backtick inside a
    backquoted string: a domain or route containing one closes the matcher
    early and everything after it is parsed as further rule syntax. So the
    only correct treatment is to refuse the value rather than to "escape" it
    into something Traefik would still mis-parse. Newlines are refused for the
    same reason (a label value is single-line).

    Schema validation (services.schema.json) rejects these at the door; this
    is the second layer, for roles run straight from ansible-playbook.
    """
    text = str(value)
    for bad, label in (("`", "a backtick"), ("\n", "a newline"), ("\r", "a carriage return")):
        if bad in text:
            raise ValueError(
                f"cannot build a Traefik router rule: {label} in {text!r}. "
                "Traefik backquoted strings have no escape sequence, so such a "
                "value would break out of the matcher."
            )
    return text


def _host_rule(domains, path=None):
    """Build the Host() match expression for a router.

    Multi-domain: Host(`d1`) || Host(`d2`). Single domain: Host(`d1`).

    With `path` (a service routed by path on the main domain, bay.toml
    `[services.<s>] path`): the Host() group AND the path on a segment
    boundary, `Host(`d1`) && (Path(`/api`) || PathPrefix(`/api/`))`, so
    `/api` matches `/api` and `/api/x`, never `/apiary`. The OR group of
    several domains is parenthesised, because `&&` binds tighter than `||`.
    """
    if not domains:
        raise ValueError(
            "cannot build a Traefik router rule: service has no domains"
        )
    expr = " || ".join(f"Host(`{_rule_literal(d)}`)" for d in domains)
    if not path:
        return expr
    if len(domains) > 1:
        expr = f"({expr})"
    return f"{expr} && {_path_matcher(path)}"


def _path_matcher(path):
    """The path of a path-routed service: the exact path or a prefix on a `/` boundary."""
    prefix = _rule_literal(path).rstrip("/")
    if not prefix:
        return "PathPrefix(`/`)"
    return f"(Path(`{prefix}`) || PathPrefix(`{prefix}/`))"


def _public_route_matcher(route: str) -> str:
    """Render one `public_routes` entry: the exact path, or a prefix on a `/` boundary.

    A plain PathPrefix(`/api`) also matches /api-admin and /apikeys, and served
    them without the VPN. An entry that ends in `/` stays a plain prefix, which
    already has the boundary: `/api/` never opened `/api` itself.
    """
    text = _rule_literal(route)
    if text.endswith("/"):
        return f"PathPrefix(`{text}`)"
    return _path_matcher(text)


def _path_priorities(rule):
    """Explicit priorities for the routers of a path-routed service.

    A router without a priority ranks by the length of its rule. The main
    container's routers have no priority (rank = length of its Host() rule,
    the same domains as here, so always shorter than a rule that adds the
    path) or the explicit 10 and 20 of a split router (below any rule that
    holds a Host() and a path). So a path router whose priority is the length
    of its own rule outranks every router of the main container, whatever
    shape that one has, and a longer path outranks a shorter one. The
    path-matched router of a split pair gets one more, so it beats its
    catch-all. Only the health carve-outs (1000000) rank higher.
    """
    return str(len(rule)), str(len(rule) + 1)


def _add_single_router_labels(
    labels, name, domains, port, mw_list, suffix="", entrypoints="websecure", path=None
):
    """Add router + service labels for a single-router service."""
    router = f"{name}{suffix}"

    rule = _host_rule(domains, path)
    labels[f"traefik.http.routers.{router}.rule"] = rule
    if path:
        labels[f"traefik.http.routers.{router}.priority"] = _path_priorities(rule)[0]
    labels[f"traefik.http.routers.{router}.entrypoints"] = entrypoints
    labels[f"traefik.http.routers.{router}.tls.certresolver"] = "letsencrypt"
    labels[f"traefik.http.routers.{router}.middlewares"] = ",".join(mw_list)
    labels[f"traefik.http.services.{router}.loadbalancer.server.port"] = port


def _add_dual_router_labels(
    labels, name, domains, port,
    primary_routes, secondary_routes,
    primary_mw, secondary_mw,
    primary_suffix, secondary_suffix,
    primary_priority, secondary_priority,
    primary_entrypoints="websecure", secondary_entrypoints="websecure",
    *, secondary_path_matcher, path=None,
):
    """Add labels for a dual-router service (public + vpn split).

    Both routers match every entry in `domains` — pre-GH#31 only domains[0]
    was routed and the rest silently 404'd with no cert.
    """
    # Shared service backend
    labels[f"traefik.http.services.{name}.loadbalancer.server.port"] = port

    host_expr = _host_rule(domains, path)
    if path:
        # A path-routed service: rank above the main container (see
        # _path_priorities); its own Host() group is already parenthesised.
        primary_priority, secondary_priority = _path_priorities(host_expr)
    # `&&` binds tighter than `||` in Traefik rules, so the OR-group must be
    # parenthesised — otherwise Host(a) || Host(b) && PathPrefix(p) parses as
    # Host(a) || (Host(b) && PathPrefix(p)) and the secondary router matches
    # the whole of domain a instead of just its paths. For a vpn service with
    # public_routes that serves the entire first domain publicly. Single
    # domain stays unwrapped so existing labels are byte-identical and don't
    # trigger a spurious config-hash recreation.
    sec_host = f"({host_expr})" if len(domains) > 1 and not path else host_expr

    # Secondary router (higher priority, path-matched)
    sec = f"{name}{secondary_suffix}"
    path_rules = " || ".join(secondary_path_matcher(r) for r in secondary_routes)
    labels[f"traefik.http.routers.{sec}.rule"] = (
        f"{sec_host} && ({path_rules})"
    )
    labels[f"traefik.http.routers.{sec}.service"] = name
    labels[f"traefik.http.routers.{sec}.priority"] = secondary_priority
    labels[f"traefik.http.routers.{sec}.entrypoints"] = secondary_entrypoints
    labels[f"traefik.http.routers.{sec}.tls.certresolver"] = "letsencrypt"
    labels[f"traefik.http.routers.{sec}.middlewares"] = ",".join(secondary_mw)

    # Primary router (lower priority, catch-all)
    pri = f"{name}{primary_suffix}"
    labels[f"traefik.http.routers.{pri}.rule"] = host_expr
    labels[f"traefik.http.routers.{pri}.service"] = name
    labels[f"traefik.http.routers.{pri}.priority"] = primary_priority
    labels[f"traefik.http.routers.{pri}.entrypoints"] = primary_entrypoints
    labels[f"traefik.http.routers.{pri}.tls.certresolver"] = "letsencrypt"
    labels[f"traefik.http.routers.{pri}.middlewares"] = ",".join(primary_mw)


def _bool(value):
    """Coerce Ansible-style booleans to Python bool."""
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.lower() in ("true", "yes", "1")
    return bool(value)


# ── Traefik global middleware labels ──────────────────────────────────────


def bay_traefik_global_labels(config):
    """Generate global middleware labels for the Traefik container.

    These define vpn-only, secure-headers, compress, error-pages,
    public-chain, and vpn-chain middlewares used by all services.

    Args:
        config: Dict of traefik/security config variables (piped value)

    Returns:
        Dict of label key-value pairs
    """
    labels = {
        "traefik.enable": "true",
        "traefik.http.services.traefik-noop.loadbalancer.server.port": "0",
        "com.centurylinklabs.watchtower.enable": "false",
    }

    # VPN IP allowlist
    vpn_ips = config.get("vpn_allowed_ips", ["127.0.0.1"])
    if isinstance(vpn_ips, str):
        vpn_ips = [vpn_ips]
    labels["traefik.http.middlewares.vpn-only.ipallowlist.sourcerange"] = ",".join(
        str(ip) for ip in vpn_ips
    )

    # Security headers
    headers_enabled = _bool(config.get("traefik_security_headers_enabled", True))
    sh = config.get("traefik_security_headers", {})
    if headers_enabled:
        pfx = "traefik.http.middlewares.secure-headers.headers"
        labels[f"{pfx}.stsSeconds"] = str(sh.get("sts_seconds", 63072000))
        labels[f"{pfx}.stsIncludeSubdomains"] = str(sh.get("sts_include_subdomains", True)).lower()
        labels[f"{pfx}.stsPreload"] = str(sh.get("sts_preload", True)).lower()
        labels[f"{pfx}.contentTypeNosniff"] = str(sh.get("content_type_nosniff", True)).lower()
        labels[f"{pfx}.frameDeny"] = str(sh.get("frame_deny", True)).lower()
        labels[f"{pfx}.referrerPolicy"] = sh.get("referrer_policy", "strict-origin-when-cross-origin")
        labels[f"{pfx}.permissionsPolicy"] = sh.get("permissions_policy", "camera=(), microphone=(), geolocation=(), payment=()")
        labels[f"{pfx}.browserXssFilter"] = str(sh.get("browser_xss_filter", True)).lower()
        for k, v in sh.get("custom_response_headers", {}).items():
            labels[f"{pfx}.customResponseHeaders.{k}"] = str(v)

    # Compression
    compress_enabled = _bool(config.get("traefik_compress_enabled", True))
    if compress_enabled:
        labels["traefik.http.middlewares.compress.compress"] = "true"

    # Error pages
    errors_enabled = _bool(config.get("traefik_error_pages_enabled", False))
    if errors_enabled:
        labels["traefik.http.middlewares.errors.errors.service"] = "error-pages@docker"
        labels["traefik.http.middlewares.errors.errors.status"] = config.get("traefik_error_pages_status", "400-599")
        labels["traefik.http.middlewares.errors.errors.query"] = config.get("traefik_error_pages_query", "/{status}.html")

    # Middleware chains
    pub = []
    vpn = []
    if headers_enabled:
        pub.append("secure-headers")
        vpn.append("secure-headers")
    if compress_enabled:
        pub.append("compress")
        vpn.append("compress")
    vpn.append("vpn-only")
    if errors_enabled:
        pub.append("errors")
        vpn.append("errors")
    labels["traefik.http.middlewares.public-chain.chain.middlewares"] = ",".join(pub)
    labels["traefik.http.middlewares.vpn-chain.chain.middlewares"] = ",".join(vpn)

    return labels


# ── Watchtower labels ───────────────────────────────────────────────────


def bay_watchtower_labels(update_mode, enabled=True):
    """Generate Watchtower labels for a container.

    Args:
        update_mode: 'auto', 'monitor', or false (piped value)
        enabled: Whether watchtower is globally enabled

    Returns:
        Dict of watchtower label key-value pairs
    """
    if not _bool(enabled):
        return {}

    if update_mode == "auto":
        return {
            "com.centurylinklabs.watchtower.enable": "true",
            "com.centurylinklabs.watchtower.monitor-only": "false",
        }
    elif update_mode is False or str(update_mode).lower() in ("false", "no", "0"):
        return {
            "com.centurylinklabs.watchtower.enable": "false",
        }
    else:  # 'monitor' or default
        return {
            "com.centurylinklabs.watchtower.enable": "true",
            "com.centurylinklabs.watchtower.monitor-only": "true",
        }


# ── Healthcheck conversion ──────────────────────────────────────────────


def bay_healthcheck(hc, port=80):
    """Convert services.yml healthcheck to docker_container format.

    Args:
        hc: Healthcheck config dict from services.yml (piped value)
        port: Container port for default wget test

    Returns:
        Dict with test, interval, timeout, retries, start_period
    """
    if not hc:
        return None

    result = {}

    if "test" in hc:
        result["test"] = hc["test"]
    elif "path" in hc:
        result["test"] = [
            "CMD", "wget", "--spider", "-q",
            f"http://localhost:{port}{hc['path']}",
        ]

    result["interval"] = hc.get("interval", "30s")
    result["timeout"] = hc.get("timeout", "10s")
    result["retries"] = hc.get("retries", 3)

    if "start_period" in hc:
        result["start_period"] = hc["start_period"]

    return result


# ── Repo deduplication ─────────────────────────────────────────────────


# ── Basic-auth hashing ───────────────────────────────────────────────────
#
# bcrypt, with a salt derived from the credentials themselves.
#
# It used to shell out to `openssl passwd -apr1 -salt <salt> <password>`, which
# put the password on the argument list of a child process — visible in `ps` on
# the control machine — and produced an MD5-crypt hash.
#
# The salt stays DETERMINISTIC, and that is load-bearing rather than lazy: the
# hash ends up in a Traefik container label, so a random salt would change the
# label on every render and the reconciler would recreate every basic-auth
# protected container on every deploy. Seeding it from sha256 of
# (stack, service, username, password) means the same credentials always
# produce the same hash, and two services sharing a username still get
# different salts. Unlike the old seed, the password is part of it, so a
# password change also changes the salt.
_BCRYPT_B64 = b"./ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
_STD_B64 = b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/"
_BCRYPT_COST = 10


def bay_basic_auth_hash(stack_name, service_name, username, password):
    """Return a deterministic bcrypt hash for one basic-auth credential."""
    import base64

    import bcrypt

    seed = f"{stack_name}|{service_name}|{username}|{password}".encode("utf-8")
    raw = hashlib.sha256(seed).digest()[:16]
    salt_chars = base64.b64encode(raw)[:22].translate(
        bytes.maketrans(_STD_B64, _BCRYPT_B64)
    )
    salt = b"$2b$%02d$" % _BCRYPT_COST + salt_chars
    secret = password.encode("utf-8")
    if len(secret) > 72:
        raise ValueError(
            f"basic-auth password for {username!r} is longer than bcrypt's "
            f"72-byte limit ({len(secret)} bytes); shorten it"
        )
    return bcrypt.hashpw(secret, salt).decode("ascii")


def _repo_slug(repo, branch="main"):
    """Compute a deterministic, filesystem-safe slug for a (repo, branch) tuple.

    Uses a human-readable prefix from the repo name plus a short hash suffix
    to prevent collisions from different hosts with the same repo path.

    Only a `/` in the branch is replaced (`release/v1`): it would make the
    slug a nested path whose parent does not exist. Any other character stays,
    so the slug of every other branch, and its clone on the box, is unchanged.
    The hash is over the raw branch, so `a/b` and `a-b` still differ.
    """
    key = f"{repo}|{branch}"
    h = hashlib.sha1(key.encode()).hexdigest()[:8]
    name = repo.rstrip("/").rsplit("/", 1)[-1].replace(".git", "")
    name = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return f"{name}-{str(branch).replace('/', '-')}-{h}"


def _compute_clone_url(repo, token=None):
    """Convert a repo URL to the plain HTTPS URL git should be pointed at.

    The token is deliberately NOT embedded. It used to be
    `https://x-access-token:<PAT>@host/path`, which put the PAT in
    /proc/<pid>/cmdline for the life of every clone and fetch, and wrote it
    permanently into .git/config the first time `git remote set-url` ran.
    Authentication now goes through a GIT_ASKPASS helper
    (roles/git_deploy/templates/git-askpass.sh.j2) instead.

    `token` is kept in the signature because it still selects the transport:
    a repo with a token is cloned over HTTPS, one without over SSH with a
    deploy key. Mirrors the URL transformation in remote_build.yml and
    rebuild.sh.j2.
    """
    if not token:
        return repo
    if repo.startswith("git@"):
        parts = repo.split(":")
        host = parts[0].replace("git@", "")
        path = parts[1]
        return f"https://{host}/{path}"
    elif "://" in repo:
        rest = repo.split("://")[1]
        return f"https://{rest}"
    return repo


def bay_hexkey(value):
    """Jinja2 filter: hex-encode a secret for `openssl dgst -macopt hexkey:`.

    openssl's only way to take a MAC key off the command line without putting
    it on the argument list is `-macopt hexkey:<hex>` read from a file. The
    hex is of the secret's UTF-8 bytes, which is what the webhook receiver
    signs with (hmac.new(secret.encode(), ...) in files/webhook/app.py).
    """
    if isinstance(value, bytes):
        return value.hex()
    return str(value).encode("utf-8").hex()


def bay_token_url(repo, token):
    """Jinja2 filter: the HTTPS clone URL for a token-authenticated repo.

    Historic name. It no longer produces a token-bearing URL — see
    _compute_clone_url.
    """
    return _compute_clone_url(repo, token)


def bay_repo_slug(repo, branch="main"):
    """Jinja2 filter: compute a filesystem-safe repo slug from (repo, branch)."""
    return _repo_slug(repo, branch)


def bay_shared_toml_paths(services, svc_name):
    """The bay.toml paths of the OTHER projects that build from svc_name's repo and branch.

    Two projects in one app repo (two bay.toml files) share every commit: a
    push that changes only one project's bay.toml carries no code for the
    other either, and `bay up` pins both at the repo head. So for svc_name
    such a push is config only too (rebuild.sh `_config_only`), and the
    webhook receiver passes it whatever `watch` says (app.py
    `config_files_changed`). Only a project whose own bay.toml is in the app
    repo (`bay_toml_path` and `bay_build_hash` compiled) has the config-only
    rule, so any other service gets an empty list. Mounted files of the other
    projects do not count: such a file may be a build input of svc_name.
    Sorted, without duplicates and without svc_name's own path.
    """
    own = (services.get(svc_name) or {}).get("build") or {}
    own_path = own.get("bay_toml_path") or ""
    if not own_path or not own.get("bay_build_hash") or not own.get("repo"):
        return []
    slug = _repo_slug(own["repo"], own.get("branch", "main"))
    paths = set()
    for name, svc in services.items():
        build = (svc or {}).get("build") or {}
        path = build.get("bay_toml_path") or ""
        if name == svc_name or not path or path == own_path or not build.get("repo"):
            continue
        if _repo_slug(build["repo"], build.get("branch", "main")) == slug:
            paths.add(path)
    return sorted(paths)


def bay_push_siblings(services, svc_name, default_strategy="local"):
    """The OTHER services that one push to svc_name's repo must also build.

    The extra services of one bay.toml (``[services.<name>]`` with their own
    ``build``) compile to separate services, ``<project>-<name>``, from the
    same repo, branch and bay.toml. GitHub posts a push to one hook URL,
    ``/webhook/<service>``. The receiver writes a trigger for that service and
    for each name this returns (app.py ``do_POST``), so every service of the
    project builds from the push.

    A sibling has a ``build`` with the same repo and branch (default ``main``,
    compared the way ``bay_shared_toml_paths`` compares them) and is of the
    same project: the same non-empty ``bay_toml_path`` (bay.toml in the app
    repo), or the same non-empty ``bay_project`` (bay.toml in the fleet; the
    compiler writes it only for a project with two or more own builds). A
    service with neither key has no siblings. Another project in the same
    repo is not a sibling. A service with ``shared_from`` is never one: it shares the main
    container's build, and rebuild.sh's alias fan-out (local) or the image
    pull fan-out (remote, registry) already reaches it. Only services with a
    ``build`` key count, the same selection as webhook-config.json.j2. Sorted.

    A local-strategy alias is never one either. ``bay_build_dedup_map`` over
    the local builds makes it a non-primary member of a build group, and the
    alias fan-out at the end of its primary's rebuild.sh run triggers it.
    A direct trigger as well would restart it once more (rebuild.sh always
    recreates the container) and, when it runs first, build the same image
    twice. This holds only when the primary is in the same project (the push
    triggers it too) and has the same ``regions`` (the fan-out runs on the
    primary's box). The dedup map does not apply to remote builds: there
    each sibling builds on its own. ``default_strategy`` is
    ``git_deploy_build_strategy``, for a build without ``strategy``.
    """
    own = (services.get(svc_name) or {}).get("build")
    if not isinstance(own, dict):
        return []
    own_key = _push_project(own)
    if own_key is None or not own.get("repo"):
        return []
    slug = _repo_slug(own["repo"], own.get("branch", "main"))
    names = []
    for name, svc in services.items():
        if name == svc_name or not isinstance(svc, dict) or "build" not in svc:
            continue
        build = svc.get("build")
        if not isinstance(build, dict) or build.get("shared_from"):
            continue
        if _push_project(build) != own_key or not build.get("repo"):
            continue
        if _repo_slug(build["repo"], build.get("branch", "main")) == slug:
            names.append(name)
    aliases = _local_aliases(services, default_strategy)
    group = set(names) | {svc_name}
    return sorted(
        n for n in names
        if not (
            n in aliases
            and aliases[n] in group
            and (services[n].get("regions") or [])
            == (services[aliases[n]].get("regions") or [])
        )
    )


def _push_project(build):
    """What makes builds one project for a push, or None.

    ``("toml", <bay_toml_path>)`` for a bay.toml in the app repo,
    ``("project", <bay_project>)`` for one in the fleet. The two kinds never
    match each other.
    """
    path = build.get("bay_toml_path") or ""
    if path:
        return ("toml", path)
    project = build.get("bay_project") or ""
    if project:
        return ("project", project)
    return None


def _build_strategy(build, default_strategy="local"):
    """A build's strategy as rebuild.sh.j2 reads it: `push` is `remote`."""
    raw = build.get("strategy") or default_strategy or "local"
    return "remote" if raw == "push" else raw


def _local_aliases(services, default_strategy="local"):
    """{alias: primary} of the local builds, from ``bay_build_dedup_map``.

    rebuild.sh.j2 runs the alias fan-out for local builds only, in the order
    of the services (git_deploy_services), so the map is built over the
    local-strategy builds in that order.
    """
    local = [
        name for name, svc in services.items()
        if isinstance(svc, dict) and isinstance(svc.get("build"), dict)
        and _build_strategy(svc["build"], default_strategy) == "local"
    ]
    dedup = bay_build_dedup_map(services, local)
    return {n: d["primary_svc"] for n, d in dedup.items() if not d["primary"]}


def bay_build_context(build):
    """The build context as a no-input-change push reads it, or "" when it does not narrow.

    A project without ``watch`` (``paths.include``) whose ``[build]`` context is
    a subdirectory of the repo counts only the files under that directory, its
    Dockerfile and ``<Dockerfile>.dockerignore`` as build inputs (webhook
    receiver ``input_filter``, ``bay_reconcile.pushinputs``). Returns that
    directory, repo-relative, without ``./`` and slashes at the ends. Returns
    "" when ``watch`` decides instead, or when the context is the repo root:
    then every file counts, as before.
    """
    build = build or {}
    if (build.get("paths") or {}).get("include"):
        return ""
    ctx = str(build.get("context") or "").strip()
    while ctx.startswith("./"):
        ctx = ctx[2:]
    ctx = ctx.strip("/")
    return "" if ctx == "." else ctx


def bay_repo_groups(services, service_names):
    """Group services by (build.repo, build.branch) for clone deduplication.

    Returns a list of dicts, each with:
      slug, repo, branch, services, has_token, token, clone_url, auth_svc
    """
    groups = {}
    for svc_name in service_names:
        svc = services[svc_name]
        build = svc.get("build", {})
        repo = build.get("repo", "")
        branch = build.get("branch", "main")
        slug = _repo_slug(repo, branch)
        if slug not in groups:
            has_token = "token" in build
            token = build.get("token", "")
            clone_url = _compute_clone_url(repo, token if has_token else None)
            groups[slug] = {
                "slug": slug,
                "repo": repo,
                "branch": branch,
                "services": [svc_name],
                "has_token": has_token,
                # Consumed only by the GIT_ASKPASS helper task, which renders
                # with no_log. It is deliberately NOT part of clone_url.
                "token": token,
                "clone_url": clone_url,
                "auth_svc": svc_name,
            }
        else:
            groups[slug]["services"].append(svc_name)
    return list(groups.values())


def _build_identity(build):
    """Compute a deterministic identity for a build config.

    Services with the same identity produce identical Docker images
    (same repo, branch, dockerfile, context, and build args).
    """
    import json

    key = json.dumps(
        {
            "repo": build.get("repo", ""),
            "branch": build.get("branch", "main"),
            "dockerfile": build.get("dockerfile", "Dockerfile"),
            "context": build.get("context", "."),
            "args": dict(sorted(build.get("args", {}).items())),
        },
        sort_keys=True,
    )
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def bay_build_dedup_map(services, service_names):
    """Map each service to its build dedup role (primary or alias).

    Groups services by build identity — (repo, branch, dockerfile, context, args).
    The primary of a group is its first member whose build has no
    ``shared_from`` (else its first member); the others are "aliases" that
    can re-tag from the primary's image instead of rebuilding.

    ``shared_from`` marks a service that shares the build of its project's
    main container (bay.toml: a service with neither ``image`` nor ``build``).
    So the main container builds, whatever order the names come in, and the
    sharing service re-tags its image through the alias fan-out.

    Returns a dict: {svc_name: {primary: bool, primary_svc: str, group_size: int}}
    """
    identity_groups = {}
    for svc_name in service_names:
        build = services[svc_name].get("build", {})
        identity = _build_identity(build)
        if identity not in identity_groups:
            identity_groups[identity] = [svc_name]
        else:
            identity_groups[identity].append(svc_name)

    result = {}
    for group in identity_groups.values():
        owners = [
            n for n in group if not (services[n].get("build") or {}).get("shared_from")
        ]
        primary = (owners or group)[0]
        for svc_name in group:
            result[svc_name] = {
                "primary": svc_name == primary,
                "primary_svc": primary,
                "group_size": len(group),
            }
    return result


def bay_first_image_plan(
    services, targets, default_strategy="local", active=None, moving_exists=None
):
    """What the first image build of ``bay up`` does on one host (2.27.0).

    ``targets`` is ``bay_first_image``: ``{container: full commit or None}``.
    ``default_strategy`` is ``git_deploy_build_strategy``; ``active`` the
    names of this host's active services (None: every service).
    ``moving_exists`` is ``{image ref: bool}`` (or the loop results of the
    registry check, ``[{"item", "rc"}]``, rc 0 = there): whether the registry already
    holds the moving tag (the service's ``image``, usually ``:latest``). None:
    not asked yet (first call), which reads as "no moving tag". Only the
    services named in ``targets`` ever appear in the result:

    * ``strategy``: ``{name: "local" | "remote" | "registry" | ...}``, with
      ``push`` read as ``remote`` (resolve_strategy.yml).
    * ``moving``: the moving tags to ask the registry about, once each.
    * ``remote``: the remote builds, run once on the build server. A service
      whose build is ``shared_from`` a named service pushes no image of its own
      (its image is the main's), so it is left out. A service with no pinned
      commit whose moving tag exists is left out too (``remote_skipped``):
      it is not a first image, and Bay must not move the tag.
    * ``keep_moving``: the remote builds whose moving tag exists. They push
      ``<repo>:<commit12>`` only, never the moving tag.
    * ``pull``: the image refs this host pulls after the remote builds. With
      no moving tag yet (a true first image): the service's ``image``, and
      ``<repo>:<commit12>`` when a commit is given. With a moving tag:
      ``<repo>:<commit12>`` only, and nothing without a commit. The repo is
      the image up to its first ``:``, as remote_build.yml cuts it.
    * ``local``: the local builds of this host, main containers before the
      services that share their build (those re-tag the main's image).
    """
    targets = dict(targets or {})
    if isinstance(moving_exists, list):
        # The results of the registry check: rc 0 means the tag is there.
        exists = {
            str(r.get("item")): r.get("rc") == 0
            for r in moving_exists
            if isinstance(r, dict) and not r.get("skipped")
        }
    else:
        exists = dict(moving_exists or {})
    strategy = {}
    remote, skipped, keep, pull, moving, mains, shared = [], [], [], [], [], [], []

    def add(items, value):
        if value not in items:
            items.append(value)

    for name in sorted(targets):
        entry = services.get(name) if isinstance(services, dict) else None
        build = entry.get("build") if isinstance(entry, dict) else None
        if not isinstance(build, dict):
            continue
        raw = build.get("strategy") or default_strategy or "local"
        value = "remote" if raw == "push" else str(raw)
        strategy[name] = value
        here = active is None or name in active
        is_shared = bool(build.get("shared_from")) and build.get("shared_from") in targets
        if value == "remote":
            image = entry.get("image")
            commit = targets.get(name)
            has_moving = bool(image) and bool(exists.get(str(image)))
            if image:
                add(moving, str(image))
            if not is_shared:
                if has_moving and not commit:
                    skipped.append(name)
                else:
                    remote.append(name)
                    if has_moving:
                        keep.append(name)
            if here and image:
                if not has_moving:
                    add(pull, str(image))
                if commit:
                    add(pull, f"{str(image).split(':', 1)[0]}:{str(commit)[:12]}")
        elif value == "local" and here:
            (shared if is_shared else mains).append(name)
    return {
        "strategy": strategy,
        "moving": moving,
        "remote": remote,
        "remote_skipped": skipped,
        "keep_moving": keep,
        "pull": pull,
        "local": mains + shared,
    }


# ── Image consumer mapping ────────────────────────────────────────────


def bay_image_consumers(services, service_names):
    """Map Docker image refs to services that use them.

    Given the full services dict and a list of active service names,
    returns a dict mapping each image ref to the sorted list of service
    names (from service_names) that reference it.

    Only includes images that are used by at least one service in
    service_names. Services without an ``image`` field are skipped.

    Args:
        services: Full services dict from services.yml (piped value)
        service_names: List of service names to consider (active for host)

    Returns:
        Dict mapping image ref to list of service names, e.g.:
        {"registry.../storefront:latest": ["storefront-de", "storefront-es", ...]}
    """
    image_map = {}
    for svc_name in service_names:
        svc = services.get(svc_name, {})
        image = svc.get("image")
        if not image:
            continue
        if image not in image_map:
            image_map[image] = []
        image_map[image].append(svc_name)
    # Sort service names within each group for deterministic output
    for image in image_map:
        image_map[image].sort()
    return image_map


def bay_image_region_map(services, build_service_names, default_strategy: str = "local"):
    """Map built image refs to the set of regions that need pull signals.

    For each service in build_service_names that has both a build block
    (with strategy remote/push) and an image field, find ALL services in
    the full services dict that reference the same image. Collect the union
    of regions from all consumers of that image.

    This is used on the build server to know which regions to send
    image-level pull signals to after a successful build+push.

    Args:
        services: Full services dict from services.yml (piped value)
        build_service_names: List of build service names (remote strategy)
        default_strategy: `git_deploy_build_strategy`, for a build without
            its own `strategy`

    Returns:
        Dict mapping image ref to sorted list of region names, e.g.:
        {"registry.../storefront:latest": ["eu", "na"]}
    """
    # First, collect image refs produced by build services
    built_images = set()
    for svc_name in build_service_names:
        svc = services.get(svc_name, {})
        build = svc.get("build")
        if not build:
            continue
        if _build_strategy(build, default_strategy) == "remote":
            image = svc.get("image")
            if image:
                built_images.add(image)

    if not built_images:
        return {}

    # For each built image, find all services using it and collect regions
    result = {}
    for image in sorted(built_images):
        regions = set()
        for svc_name, svc in services.items():
            if svc.get("image") == image:
                for r in svc.get("regions", []):
                    regions.add(r)
        if regions:
            result[image] = sorted(regions)
    return result


# ── Infra container spec hash ─────────────────────────────────────────


def bay_spec_hash(spec, env_digest=None):
    """Compute a stable SHA-256 hash of a container spec.

    Covers the fields that docker_container acts on: image, volumes, env,
    labels (excluding the config-hash label itself), networks, network_mode,
    ports, command, restart_policy, mem_limit, memswap_limit, dns, network_ips,
    cap_drop, cap_add, security_opt, read_only, tmpfs (each only when set).  Fields that change between
    deploys but are not part of the running container config are excluded
    (e.g. ``build``, ``type``).

    Stable across Python versions because json.dumps(sort_keys=True) is
    used rather than repr() or dict ordering.

    Args:
        spec: Container spec dict (piped value)
        env_digest: Optional non-reversible digest of the rendered env file
            (for service/accessory specs whose env lives outside the spec in
            an external env_file). When falsy, the hash is identical to
            omitting it — so the rig/infra path and its tests are unaffected.

    Returns:
        Lowercase hex SHA-256 string (64 chars)
    """
    import json

    HASH_LABEL = "com.bay.config-hash"
    # The pre-1.0 spelling is excluded too, so a spec that still carries it
    # hashes identically to one that does not.
    LEGACY_HASH_LABEL = "com.argo.config-hash"  # kept-argo: dual-read, remove in a future major release

    # Exclude transient / meta fields that should not drive recreation
    # ``release`` runs once before a create; it is not container config, so
    # a changed command alone recreates nothing.
    _EXCLUDED = {"type", "build", "zero_downtime", "health_check_timeout", "env_file", "release"}

    # Labels: exclude the hash label itself to avoid a circular dependency
    labels = {
        k: v
        for k, v in (spec.get("labels") or {}).items()
        if k not in (HASH_LABEL, LEGACY_HASH_LABEL)
    }

    stable = {
        k: v
        for k, v in spec.items()
        if k not in _EXCLUDED and k != "labels"
    }
    stable["labels"] = labels

    # Fold in a non-reversible env/secrets digest for service and
    # accessory specs whose environment lives in an external env_file (and is
    # therefore absent from spec["env"]). The digest is a one-way sha256 of the
    # rendered env content, so secret rotation busts the hash without the label
    # ever being derived from plaintext. Falsy => identical to omitting it
    # (keeps the rig/infra hash and its existing tests unchanged).
    if env_digest:
        stable["__env_digest__"] = env_digest

    serialised = json.dumps(stable, sort_keys=True, default=str)
    return hashlib.sha256(serialised.encode()).hexdigest()


# ── Build context hash (the webhook receiver) ─────────────────────────


#: Never part of a build context: Python bytecode that a test run or an import
#: on the control node leaves beside the sources, and the files an editor
#: leaves (dotfiles such as `.app.py.swp` or emacs's `.#app.py`, `*~` backups,
#: `*.swp`). The receiver's Dockerfile copies named files only (requirements.txt,
#: bay_alert.py, app.py), so none of these reaches the image. `.dockerignore`
#: is the one dotfile that is a build input: it decides what a COPY can see.
_TREE_HASH_SKIP_DIRS = frozenset({"__pycache__"})
_TREE_HASH_SKIP_SUFFIXES = (".pyc", ".pyo", "~", ".swp")
_TREE_HASH_KEEP_DOTFILES = frozenset({".dockerignore"})
_FRAMEWORK_ROOT = Path(__file__).resolve().parent.parent


def _tree_root(path):
    """The directory ``path`` names, a relative one read from the framework checkout."""
    root = Path(str(path))
    if not root.is_absolute():
        root = _FRAMEWORK_ROOT / root
    if not root.is_dir():
        raise ValueError(f"bay_tree_hash: {root} is not a directory")
    return root


def _tree_files(root):
    """``(relative POSIX path, file)`` for every build input under ``root``, sorted.

    The one walk behind ``bay_tree_hash`` (what is hashed) and
    ``bay_tree_files`` (what a deploy ships), so the two cannot differ.
    """
    files = []
    for item in root.rglob("*"):
        rel = item.relative_to(root)
        if _TREE_HASH_SKIP_DIRS & set(rel.parts) or item.name.endswith(_TREE_HASH_SKIP_SUFFIXES):
            continue
        if any(
            part.startswith(".") and part not in _TREE_HASH_KEEP_DOTFILES for part in rel.parts
        ):
            continue
        if item.is_symlink() and not item.exists():
            raise ValueError(f"bay_tree_hash: {item} is a symlink to a missing target")
        if item.is_file():
            files.append((rel.as_posix(), item))
    return sorted(files, key=lambda pair: pair[0])


def bay_tree_files(path):
    """Sorted relative POSIX paths of the files ``bay_tree_hash`` covers under ``path``.

    A deploy ships exactly this list (git_deploy render_webhook.yml, `Copy
    webhook receiver files`), so the files on the box are the files that the
    receiver label hashes: bytecode or editor litter in the role folder on the
    control node never reaches the box and never changes the copy. ``path`` is
    resolved and checked as in ``bay_tree_hash``.
    """
    return [rel for rel, _ in _tree_files(_tree_root(path))]


def bay_tree_hash(path):
    """``sha256:<hex>`` over the contents of every file under ``path``.

    The receiver label ``com.bay.receiver-hash`` (git_deploy render_webhook.yml
    and the ``bay-webhook`` spec in container_lifecycle build_specs.yml). Runs
    on the control node, where the role's files are, so a check-mode run can
    compare it with the running container without building the image.

    Deterministic: the files are taken in sorted order of their relative POSIX
    path, and each one adds its path and the sha256 of its bytes. Modes,
    owners and mtimes are not read. A symlinked file counts as its target's
    bytes (``copy`` ships the target too); a symlink whose target is missing
    raises ``ValueError``, since a hash that skipped it would not change when
    the build breaks. ``__pycache__``, ``*.pyc``, dotfiles (but not
    ``.dockerignore``), ``*~`` and ``*.swp`` are left out: editor and bytecode
    litter, never a build input. A missing directory is an error, never an
    empty hash. The files are those of ``bay_tree_files``.

    A relative ``path`` is read from the framework checkout that holds this
    file (the directory above ``filter_plugins/``), so the same expression
    works inside a role, in a task file included by path (``bay import
    --check`` and the tests run build_specs.yml that way, with no
    ``role_path``) and on any machine.
    """
    digest = hashlib.sha256()
    for rel, item in _tree_files(_tree_root(path)):
        digest.update(rel.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(item.read_bytes()).hexdigest().encode("ascii"))
        digest.update(b"\n")
    return "sha256:" + digest.hexdigest()


def bay_framework_path(path):
    """Absolute path of a file in the framework checkout that holds this filter.

    Resolved the way ``bay_tree_hash`` resolves a relative path, so a task can
    pass a role template to ``lookup('ansible.builtin.template', ...)`` from any
    role, with no ``role_path`` and on any machine (``com.bay.receiver-config-hash``
    in container_lifecycle build_specs.yml). A missing file is an error, never a
    silent empty render.
    """
    target = Path(str(path))
    if not target.is_absolute():
        target = _FRAMEWORK_ROOT / target
    if not target.is_file():
        raise ValueError(f"bay_framework_path: {target} is not a file")
    return str(target)


# ── Access-gateway adapter: cross-host bind-IP resolver ──────────────────
#
# The gateway contract vars live in roles/access_gateway/defaults/main.yml.
# That covers every SAME-host read, but not cross-host reads, and this was
# verified rather than assumed: Ansible role defaults — and play `vars:` —
# are absent from `hostvars[<other_host>]` entirely. Only inventory vars,
# group_vars, host_vars, gathered facts and set_facts land there.
#
# Two call sites need ANOTHER host's overlay IP:
#   - roles/crowdsec_allowlist, which walks every inventory host to build the
#     self-ban exemption list.
#   - deploy.yml's multi-region `links:` resolution, which needs the link
#     TARGET host's overlay IP.
#
# Reading `hostvars[h].gateway_bind_ip` at those sites yields nothing, which
# would drop the overlay self-exemption and re-open the 2026-07-01 infra
# self-ban incident. Reading the backend's own var name there instead would
# re-couple neutral roles to headscale. So the resolution is encapsulated
# HERE, in one backend-aware function the ratchet test explicitly allowlists.
#
# Precedence:
#   1. `gateway_bind_ip` if a consumer set it in group_vars/host_vars — the
#      forward-looking, backend-neutral input name.
#   2. `headscale_server_tailnet_ip` — the incumbent name, honoured
#      indefinitely so this migration is zero-config-change. Cross-host that
#      only ever resolved to an explicitly configured group_vars value, which
#      is exactly the behaviour that shipped before this adapter was added.
#   3. "" — no overlay. Callers must treat "" as "nothing to exempt / nothing
#      to bind", never as a usable address.
def bay_gateway_bind_ip(hostvars_entry):
    """Resolve one host's access-gateway overlay IP from its hostvars.

    Takes a hostvars mapping for a single host, returns a string. Returns ""
    when that host has no overlay address — the correct answer for
    `access_gateway: none` and for any host that never configured one.
    """
    hv = hostvars_entry or {}
    for key in ("gateway_bind_ip", "headscale_server_tailnet_ip"):
        value = hv.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""



def bay_gateway_interface(hostvars_entry):
    """Resolve one host's overlay interface name from its hostvars.

    The adapter value `gateway_interface` wins when it is set. Otherwise:
    `tailscale0` for the headscale backend, and "" for every other backend.
    Bay does not manage the WireGuard interface, so it does not know its name;
    the nftables tailnet guard refuses an empty name. Like
    `bay_gateway_bind_ip`, this exists because role defaults of another role
    are not in hostvars.
    """
    hv = hostvars_entry or {}
    value = hv.get("gateway_interface")
    if isinstance(value, str) and value.strip():
        return value.strip()
    backend = str(hv.get("access_gateway") or "wireguard").strip()
    return "tailscale0" if backend == "headscale" else ""

# ── Database role passwords (deploy_stack/database_provision.yml) ─────────
#
# Postgres stores a role password as a verifier, never as the password. A
# SCRAM verifier is `SCRAM-SHA-256$<iter>:<salt>$<StoredKey>:<ServerKey>`
# and its salt is random, so the same password set twice stores two different
# strings. To skip `ALTER ROLE ... PASSWORD` when nothing changed, the deploy
# reads only `<iter>:<salt>` from the box, computes the verifier the password
# in the encrypted secrets file WOULD have with that salt, and lets the server
# compare. StoredKey and ServerKey never leave the box.

_SCRAM_PREFIX = "SCRAM-SHA-256"


def bay_scram_verifier(password, iterations, salt_b64):
    """The Postgres SCRAM-SHA-256 verifier for `password` with a given salt.

    Mirrors `scram_build_secret` in Postgres (src/common/scram-common.c), per
    RFC 5802 and RFC 7677: SaltedPassword = PBKDF2-HMAC-SHA-256(password,
    salt, iterations); ClientKey = HMAC(SaltedPassword, "Client Key");
    StoredKey = SHA-256(ClientKey); ServerKey = HMAC(SaltedPassword, "Server
    Key"). All three byte strings are standard base64 with padding.

    Postgres runs the password through SASLprep first. For a pure ASCII
    password SASLprep returns it unchanged, so this function refuses anything
    else rather than return a verifier that silently disagrees with the
    server. `bay_db_password_verifier` checks that before calling here.
    """
    import base64
    import binascii
    import hmac

    if not isinstance(password, str) or not password.isascii():
        raise ValueError("bay_scram_verifier: the password must be an ASCII string")
    iterations = int(iterations)
    if iterations < 1:
        raise ValueError("bay_scram_verifier: iterations must be positive")
    try:
        salt_b64 = str(salt_b64)
        salt = base64.b64decode(salt_b64, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ValueError("bay_scram_verifier: the salt is not valid base64") from exc
    if not salt:
        raise ValueError("bay_scram_verifier: the salt is empty")

    salted = hashlib.pbkdf2_hmac("sha256", password.encode("ascii"), salt, iterations)
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    stored_key = hashlib.sha256(client_key).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()

    def b64(raw):
        return base64.b64encode(raw).decode("ascii")

    # The salt goes back out exactly as it came in, so the result can equal
    # the stored string byte for byte.
    return (
        f"{_SCRAM_PREFIX}${iterations}:{salt_b64}"
        f"${b64(stored_key)}:{b64(server_key)}"
    )


def bay_md5_verifier(password, rolname):
    """The Postgres md5 verifier: `'md5' || md5(password || rolname)`."""
    raw = (str(password) + str(rolname)).encode("utf-8")
    return "md5" + hashlib.md5(raw, usedforsecurity=False).hexdigest()


def bay_db_password_verifier(password, rolname, observed):
    """The verifier the server would hold for `rolname` if `password` were set.

    `observed` is the read step's stdout (one JSON document) or the parsed
    dict: `{"password_encryption", "scram_iterations", "roles": {rolname:
    {"kind", "params"}}}`, where `params` is `<iter>:<salt>` and nothing more.

    Returns "" when no safe comparison exists. The caller then sets the
    password exactly as before this function existed (and reports CHANGED).
    That is the answer for: no or unreadable read result, a role that does
    not exist yet, a password that is empty or not pure ASCII, a stored
    verifier of another kind than the server's `password_encryption` (a new
    `ALTER ROLE` would convert it), a SCRAM iteration count other than the
    server's `scram_iterations` (a new `ALTER ROLE` would re-hash it), and
    any form this function does not know.

    A non-empty result means: `ALTER ROLE ... PASSWORD` would store a
    verifier equivalent to this one, so if the stored value equals it, the
    password is already the one in the encrypted secrets file.
    """
    import json

    if isinstance(observed, str):
        if not observed.strip():
            return ""
        try:
            observed = json.loads(observed)
        except ValueError:
            return ""
    if not isinstance(observed, dict):
        return ""
    if not isinstance(password, str) or not password or not password.isascii():
        return ""
    roles = observed.get("roles")
    if not isinstance(roles, dict):
        return ""
    entry = roles.get(str(rolname))
    if not isinstance(entry, dict):
        return ""
    encryption = observed.get("password_encryption")
    kind = entry.get("kind")

    if kind == "md5":
        if encryption != "md5":
            return ""
        return bay_md5_verifier(password, rolname)

    if kind != "scram" or encryption != "scram-sha-256":
        return ""
    params = entry.get("params")
    if not isinstance(params, str) or params.count(":") != 1:
        return ""
    iter_text, salt = params.split(":")
    if not iter_text.isdigit():
        return ""
    iterations = int(iter_text)
    server_iterations = observed.get("scram_iterations")
    # Postgres 16 added `scram_iterations`; before it the count was a fixed
    # 4096 and the setting reads back as null.
    if server_iterations is not None and str(server_iterations) != str(iterations):
        return ""
    try:
        return bay_scram_verifier(password, iterations, salt)
    except ValueError:
        return ""


def _db_role_absent(observed, rolname):
    """True only when the read step proves that `rolname` does not exist yet.

    `observed` is the read step's stdout (one JSON document) or the parsed
    dict, see `bay_db_password_verifier`. Anything that is not a proof is
    False: no read result, unreadable JSON, no `roles` map.
    """
    import json

    if isinstance(observed, str):
        if not observed.strip():
            return False
        try:
            observed = json.loads(observed)
        except ValueError:
            return False
    if not isinstance(observed, dict):
        return False
    roles = observed.get("roles")
    if not isinstance(roles, dict):
        return False
    return str(rolname) not in roles


def bay_db_new_bindings(bindings, read_results):
    """The `database:` bindings whose role is proven absent from its accessory.

    `bindings` is the `dict2items` list of services with a `database` block
    (`key`, `value.database.accessory`, optional `value.database.user`).
    `read_results` is `_db_read.results`: the loop results of the read step,
    each with `item` (the accessory), `rc`, `stdout` and, when a task was
    skipped, `skipped`. database_provision.yml, "before" pass: it makes
    only these, so a role that exists keeps today's timing (a changed
    password is set after the container pass). A binding with no usable
    read result is not returned: the "after" pass handles it as before.
    """
    stdout_by_accessory = {}
    for result in read_results or []:
        if not isinstance(result, dict) or result.get("skipped"):
            continue
        if result.get("rc") != 0:
            continue
        stdout_by_accessory[result.get("item")] = result.get("stdout") or ""
    kept = []
    for binding in bindings or []:
        database = (binding.get("value") or {}).get("database") or {}
        observed = stdout_by_accessory.get(database.get("accessory"))
        if observed is None:
            continue
        user = database.get("user") or binding.get("key")
        if _db_role_absent(observed, user):
            kept.append(binding)
    return kept
