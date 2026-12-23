"""bay.toml schema v3: load and validate one file.

Two layers. The JSON Schema in ``schemas/bay_toml.schema.json`` holds every
rule a single key or table can express: types, enums, patterns, unknown keys,
``image`` xor ``[build]``, ``volume`` xor ``from``. The checks in this module
hold the rules that span the file: one ``needs`` form per file, ``name`` vs
the environment names, duplicate domains, and what a ``[deploy.<env>]``
override changes.

The validator needs nothing but the file. It does not look for a fleet, a
framework checkout or a repo root, so it runs anywhere ``bay`` is installed.

Every violation carries a TOML path (``services.api.port``, ``mounts[0].from``,
array indexes count from 0) and a one-sentence message written for the person
editing the file.
"""

from __future__ import annotations

import difflib
import functools
import ipaddress
import json
import re
import tomllib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

SCHEMA_PATH = Path(__file__).parent / "schemas" / "bay_toml.schema.json"

#: Keys that are legal at the top of the file. A known top-level key reported
#: as unknown inside a table is almost always the scalar-after-table trap.
TOP_LEVEL_KEYS = (
    "name", "fleet", "publish", "image", "port", "command", "release", "health",
    "replicas", "memory", "shm_size", "cpus", "dns", "update", "zero_downtime", "logs", "logs_max_size", "secrets",
)

#: Matches the start of a template expression or a template comment in any string value.
#: Ansible renders services.yml: it drops a ``{# comment #}``, and a ``{#`` with no end
#: breaks the file.
_TEMPLATE_RE = re.compile(r"\$\{|\{\{|\{%|\{#")

#: The variables env.j2 writes for a ``needs.postgres`` binding.
POSTGRES_VARS = ("DATABASE_URL", "DB_HOST", "DB_PORT", "DB_NAME", "DB_USER", "DB_PASSWORD")

_TYPE_WORDS = {
    "string": "a string",
    "integer": "an integer",
    "boolean": "true or false",
    "object": "a table",
    "array": "a list",
    "number": "a number",
}


@dataclass(frozen=True, order=True)
class Violation:
    """One broken rule: where it is and what to do about it."""

    path: str
    message: str
    validator: str | None = field(default=None, compare=False)
    allowed: tuple[Any, ...] | None = field(default=None, compare=False)
    expected: str | tuple[str, ...] | None = field(default=None, compare=False)

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"path": self.path, "message": self.message}
        if self.validator is not None:
            out["validator"] = self.validator
        if self.allowed is not None:
            out["allowed"] = list(self.allowed)
        if self.expected is not None:
            out["expected"] = (
                list(self.expected) if isinstance(self.expected, tuple) else self.expected
            )
        return out

    def __str__(self) -> str:
        return f"{self.path}: {self.message}"


@dataclass(frozen=True, order=True)
class UnsupportedFeature:
    """One schema-valid bay.toml feature that Bay cannot deploy yet."""

    path: str
    feature: str

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "feature": self.feature}

    def __str__(self) -> str:
        return f"{self.path}: {self.feature}"


class BayTomlError(Exception):
    """The file could not be read or parsed, so no rule could be checked."""

    def __init__(self, message: str, *, kind: str = "parse") -> None:
        super().__init__(message)
        self.kind = kind


def load(path: str | Path) -> dict[str, Any]:
    """Parse ``path`` as TOML. Raise BayTomlError with a plain message on failure."""
    p = Path(path)
    try:
        raw = p.read_bytes()
    except FileNotFoundError as exc:
        raise BayTomlError("file not found", kind="io") from exc
    except OSError as exc:
        raise BayTomlError(f"cannot read the file ({exc.strerror})", kind="io") from exc
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise BayTomlError("the file is not UTF-8 text", kind="parse") from exc
    except tomllib.TOMLDecodeError as exc:
        raise BayTomlError(f"the file is not valid TOML: {exc}", kind="parse") from exc


@functools.lru_cache(maxsize=16)
def load_schema_file(path: Path) -> dict[str, Any]:
    """Load and cache a JSON Schema file by path."""
    schema: dict[str, Any] = json.loads(path.read_text())
    return schema


_FINAL_DOLLAR_RE = re.compile(r"(?<!\\)\$\Z")


@functools.lru_cache(maxsize=1)
def _validator_class() -> Any:
    """``Draft202012Validator`` with the ``$`` of JSON Schema: the end of the string.

    Python's ``$`` also matches before a final line break, so ``"app.example.com\\n"``
    passed the domain pattern, and the deploy refused it later.
    """
    from jsonschema import Draft202012Validator, ValidationError
    from jsonschema.validators import extend

    def pattern(validator: Any, value: str, instance: Any, schema: Any) -> Iterator[Any]:
        strict = _FINAL_DOLLAR_RE.sub(r"\\Z", value)
        if validator.is_type(instance, "string") and not re.search(strict, instance):
            yield ValidationError(f"{instance!r} does not match {value!r}")

    return extend(Draft202012Validator, {"pattern": pattern})


@functools.lru_cache(maxsize=16)
def validator_for_schema(path: Path) -> Any:
    """Build and cache a ``Draft202012Validator`` (:func:`_validator_class`) for ``path``."""
    return _validator_class()(load_schema_file(path))


def load_schema() -> dict[str, Any]:
    """Return the bay.toml JSON Schema."""
    return load_schema_file(SCHEMA_PATH)


#: ``[deploy.<env>] track``: what a push to the branch does (docs/bay-toml.md).
#: ``branch``: a push builds and deploys, unless the push changes bay.toml (then
#: it is held until ``bay up``). ``pin``: a push only builds; ``bay up`` deploys.
DEFAULT_TRACK = "branch"


def build_tables(doc: dict[str, Any]) -> list[dict[str, Any]]:
    """Every ``build`` table of a bay.toml: the project one and the inline service ones."""
    found = [doc["build"]] if isinstance(doc.get("build"), dict) else []
    for svc in (doc.get("services") or {}).values():
        if isinstance(svc, dict) and isinstance(svc.get("build"), dict):
            found.append(svc["build"])
    return found


def build_repos(doc: dict[str, Any]) -> list[str]:
    """The distinct ``repo`` values of the build tables, sorted. One entry when the file is sane."""
    return sorted({str(t["repo"]) for t in build_tables(doc) if t.get("repo")})


def track(doc: dict[str, Any], env: str) -> str:
    """The ``track`` mode of one environment, with the default filled in.

    The default is ``branch``: the push-to-deploy flow a fleet with a webhook
    runs today. A fleet without a webhook never builds on a push, so the mode
    changes nothing there.
    """
    deploy = (doc.get("deploy") or {}).get(env) or {}
    value = deploy.get("track", DEFAULT_TRACK) if isinstance(deploy, dict) else DEFAULT_TRACK
    return str(value)


def validate(
    doc: dict[str, Any], *, fleet_defaults: dict[str, Any] | None = None
) -> list[Violation]:
    """Return every violation in ``doc``, sorted and without duplicates.

    An empty list means the file is valid. ``fleet_defaults`` is the
    ``[defaults]`` table of the fleet the project deploys into, for the rules
    that depend on it (``logs_max_size`` accepts a ``logs`` that only the fleet
    sets). ``None`` means the fleet is not known, as in ``bay toml validate``
    on a single file: such a rule then gives the file the benefit of the doubt.
    """
    found = set(_schema_violations(doc))
    for violation in _file_rules(doc, fleet_defaults):
        found.add(
            violation if violation.validator is not None else replace(violation, validator="rule")
        )
    return sorted(found)


def validate_file(path: str | Path) -> list[Violation]:
    """Load and validate one file. A parse failure is one violation at ``path``."""
    try:
        doc = load(path)
    except BayTomlError as exc:
        return [Violation(str(path), str(exc), validator=exc.kind)]
    return validate(doc)


def validate_file_report(
    path: str | Path,
) -> tuple[list[Violation], list[UnsupportedFeature]]:
    """Load and validate one file, also reporting single-file unsupported features."""
    try:
        doc = load(path)
    except BayTomlError as exc:
        return [Violation(str(path), str(exc), validator=exc.kind)], []
    return validate(doc), detect_unsupported(doc)


# ── Path formatting ──────────────────────────────────────────────────────────

def _fmt(parts: Any) -> str:
    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += f".{part}" if out else str(part)
    return out


def _join(base: str, key: str) -> str:
    return f"{base}.{key}" if base else key


# ── Layer 1: JSON Schema ────────────────────────────────────────────────────

def _schema_violations(doc: dict[str, Any]) -> Iterator[Violation]:
    yield from schema_violations_for(doc, SCHEMA_PATH)


def schema_violations_for(doc: Any, schema_path: Path) -> Iterator[Violation]:
    """Check ``doc`` against the cached validator for ``schema_path``."""
    validator = validator_for_schema(schema_path)
    for error in validator.iter_errors(doc):
        yield from _translate(error)


def schema_violations(doc: Any, schema: dict[str, Any]) -> Iterator[Violation]:
    """Check ``doc`` against any schema that uses the x-messages / x-at annotations."""
    validator = _validator_class()(schema)
    for error in validator.iter_errors(doc):
        yield from _translate(error)


def _schema_error_meta(
    error: Any,
) -> tuple[str | None, tuple[Any, ...] | None, str | tuple[str, ...] | None]:
    """Extract structured validator, allowed values, and expected form from a schema error."""
    v = str(error.validator) if error.validator is not None else None
    val = error.validator_value
    allowed: tuple[Any, ...] | None = None
    expected: str | tuple[str, ...] | None = None

    if v == "enum" and isinstance(val, list):
        allowed = tuple(val)
    elif v == "const":
        allowed = (val,)
    elif v == "type":
        expected = tuple(str(w) for w in val) if isinstance(val, list) else str(val)
    elif v == "pattern":
        expected = str(val)
    elif v == "minimum":
        expected = f">= {val}"
    elif v == "maximum":
        expected = f"<= {val}"
    elif v == "minLength":
        expected = f"length >= {val}"
    elif v == "minItems":
        expected = f"items >= {val}"
    elif v == "minProperties":
        expected = f"keys >= {val}"
    elif v == "oneOf" and isinstance(val, list):
        types = tuple(
            dict.fromkeys(
                str(opt["type"])
                for opt in val
                if isinstance(opt, dict) and isinstance(opt.get("type"), str)
            )
        )
        if types:
            expected = types

    return v, allowed, expected


def _translate(error: Any) -> Iterator[Violation]:
    schema = error.schema if isinstance(error.schema, dict) else {}
    messages: dict[str, str] = schema.get("x-messages", {})
    custom = messages.get(error.validator)
    parts = list(error.absolute_path)
    base = _fmt(parts)

    # A propertyNames failure is reported at the parent table, with the
    # offending key as the instance. Point at the key instead.
    if "propertyNames" in error.absolute_schema_path:
        _, allowed_meta, expected_meta = _schema_error_meta(error)
        yield Violation(
            _join(base, str(error.instance)),
            custom or _default_message(error),
            validator="propertyNames",
            allowed=allowed_meta,
            expected=expected_meta,
        )
        return

    if error.validator == "additionalProperties":
        allowed = sorted(schema.get("properties", {}))
        extras = sorted(k for k in error.instance if k not in allowed)
        allowed_tuple = tuple(allowed) if allowed else None
        for key in extras:
            yield Violation(
                _join(base, key),
                custom or _unknown_key_message(key, base, allowed),
                validator="additionalProperties",
                allowed=allowed_tuple,
            )
        return

    if error.validator == "required":
        missing = [k for k in error.validator_value if k not in error.instance]
        for key in missing:
            yield Violation(
                _join(base, key),
                custom or "is required",
                validator="required",
            )
        return

    if "x-at" in schema:
        base = _join(base, schema["x-at"])

    validator_name, allowed_meta, expected_meta = _schema_error_meta(error)
    yield Violation(
        base,
        custom or _default_message(error),
        validator=validator_name,
        allowed=allowed_meta,
        expected=expected_meta,
    )


def _unknown_key_message(key: str, base: str, allowed: list[str]) -> str:
    if base.endswith("needs.postgres") and key in ("database", "role"):
        return (
            "bay.toml never names an adopted database or user; they differ per "
            "environment and live in the fleet lockfile (see `bay show`)"
        )
    if base and key in TOP_LEVEL_KEYS:
        return (
            "unknown key here; a top-level key written below a [table] header "
            "belongs to that table, so move it above the first table"
        )
    close = difflib.get_close_matches(key, allowed, n=1)
    if close:
        return f"unknown key; did you mean {close[0]}?"
    return "unknown key"


def _default_message(error: Any) -> str:
    v = error.validator
    val = error.validator_value
    if v == "type":
        wanted = val if isinstance(val, list) else [val]
        words = " or ".join(_TYPE_WORDS.get(str(w), str(w)) for w in wanted)
        return f"must be {words}"
    if v == "enum":
        return "must be one of " + ", ".join(str(x) for x in val)
    if v == "const":
        return f"must be {val}"
    if v == "minimum":
        return f"must be at least {val}"
    if v == "maximum":
        return f"must be at most {val}"
    if v == "minLength":
        return "must not be empty"
    if v == "minItems":
        return f"needs at least {val} item" + ("" if val == 1 else "s")
    if v == "minProperties":
        return f"needs at least {val} key" + ("" if val == 1 else "s")
    if v == "uniqueItems":
        return "lists the same item twice"
    if v == "pattern":
        return f"does not match the expected form {val}"
    if v == "oneOf":
        return "matches none or more than one of the allowed forms"
    if v == "not":
        return "is not allowed in this combination"
    if v is None:
        return "is not allowed"
    return str(error.message).split("\n", 1)[0]


# ── Layer 2: rules that span the file ────────────────────────────────────────

def _file_rules(
    doc: dict[str, Any], fleet_defaults: dict[str, Any] | None = None
) -> Iterator[Violation]:
    # These rules read the shapes the schema already promised; a wrong type
    # is reported by layer 1 and skipped here, never raised.
    yield from _no_templating(doc, "")
    envs = _envs(doc)
    services = _dict(doc.get("services"))
    yield from _name_rules(doc, envs, services)
    yield from _needs_rules(doc, services)
    yield from _env_value_rules(doc, envs, services)
    yield from _var_collisions(doc, envs, services)
    yield from _mount_rules(doc, services)
    yield from _access_rules(doc, services)
    yield from _deploy_rules(doc, envs, services)
    yield from _release_update_rules(doc, envs)
    yield from _dns_rules(doc, envs, services)
    yield from _egress_rules(doc, envs, services)
    yield from _service_backup_rules(services)
    yield from _pitr_rules(doc, services)
    yield from _path_rules(services)
    yield from _domain_rules(doc, envs, services)
    yield from _repo_rules(doc, "")
    yield from _logs_max_size_rules(doc, envs, services, fleet_defaults)


def _logs_set(level: Any) -> bool:
    """True when ``level`` has a ``logs`` value other than ``off``."""
    return isinstance(level, dict) and level.get("logs", "off") != "off"


def _logs_max_size_rules(
    doc: dict[str, Any],
    envs: dict[str, dict[str, Any]],
    services: dict[str, Any],
    fleet_defaults: dict[str, Any] | None,
) -> Iterator[Violation]:
    """``logs_max_size`` caps an archive, so it needs a ``logs`` that makes one.

    ``logs`` may sit in the file (top level, an environment or a service) or in
    the fleet defaults, which the compiler also honours. With no fleet at hand
    the file is given the benefit of the doubt.
    """
    if "logs_max_size" not in doc or fleet_defaults is None:
        return
    levels = [doc, *envs.values(), *services.values(), fleet_defaults]
    if any(_logs_set(level) for level in levels):
        return
    yield Violation(
        "logs_max_size",
        'logs_max_size needs logs: set logs = "<duration>" (for example "14d"), '
        "or remove logs_max_size",
    )


# ── [build] repo: a usable git location ─────────────────────────────────────
#
# Lenient on purpose: it only catches a value that no git could use (a bare
# word, a relative path, a space in the middle). It does not ask the network
# and it does not judge the host. The URL forms are the ones Bay and rebuild.sh
# already read (reposource.normalize_url).

_SERVER_URL_RE = re.compile(
    r"^(?P<scheme>https?|ssh|git)://(?:(?P<userinfo>[^/@\s]+)@)?(?P<host>[^/@:\s]+)"
    r"(?::\d+)?/(?P<path>[^\s]+)$",
    re.IGNORECASE,
)
_FILE_URL_RE = re.compile(r"^file://(?:localhost)?/[^\s]+$", re.IGNORECASE)
_SCP_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9._-]+:(?!//)[^\s:][^\s]*$")
_ABSOLUTE_PATH_RE = re.compile(r"^/[^\s]+$")

_REPO_HINT = (
    "use for example git@github.com:org/repo.git or https://github.com/org/repo.git"
)


def repo_problem(value: str) -> str | None:
    """Why ``value`` is no usable ``[build] repo``, or None when it is one.

    Accepts an ``https://``, ``http://``, ``ssh://``, ``git://`` or ``file://``
    URL with a host and a path, an scp-like ``user@host:path`` and an absolute
    local path. A URL that carries a password or a token is refused, and the
    message shows it redacted.
    """
    # Imported here: the validator runs with nothing but the file, and the
    # redaction is the one rule the CLI and rebuild.sh share.
    from bay_cli.reposource import redact_url

    shown = redact_url(value)
    match = _SERVER_URL_RE.match(value)
    if match:
        userinfo = match.group("userinfo") or ""
        scheme = match.group("scheme").lower()
        if (scheme in ("http", "https") and userinfo) or ":" in userinfo:
            return (
                f'"{shown}" has a password or a token inside the URL; remove it and give '
                "the token in repo_tokens in bay.fleet.toml instead"
            )
        return None
    if _FILE_URL_RE.match(value) or _SCP_REPO_RE.match(value) or _ABSOLUTE_PATH_RE.match(value):
        return None
    return f'"{shown}" is not a git URL or an absolute path; {_REPO_HINT}'


def _repo_rules(node: Any, path: str) -> Iterator[Violation]:
    """Check ``repo`` of every ``build`` table: the project one, the services', the envs'."""
    if isinstance(node, dict):
        for key, value in node.items():
            here = _join(path, str(key))
            if key == "build" and isinstance(value, dict):
                repo = value.get("repo")
                if isinstance(repo, str) and not _TEMPLATE_RE.search(repo):
                    problem = repo_problem(repo)
                    if problem:
                        yield Violation(_join(here, "repo"), problem)
            yield from _repo_rules(value, here)


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _envs(doc: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {k: v for k, v in _dict(doc.get("deploy")).items() if isinstance(v, dict)}


def _no_templating(node: Any, path: str) -> Iterator[Violation]:
    if isinstance(node, str):
        if _TEMPLATE_RE.search(node):
            yield Violation(path, "templating is not allowed; write the literal value")
    elif isinstance(node, dict):
        for k, v in node.items():
            yield from _no_templating(v, _join(path, str(k)))
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from _no_templating(v, f"{path}[{i}]")


def _name_rules(
    doc: dict[str, Any], envs: dict[str, Any], services: dict[str, Any]
) -> Iterator[Violation]:
    name = doc.get("name")
    if isinstance(name, str):
        for env in envs:
            if name.endswith(f"-{env}"):
                yield Violation(
                    "name",
                    f"must not end in -{env}, because {env} is an environment in [deploy]",
                )
    for svc_name in services:
        for env in envs:
            if svc_name.startswith(f"{env}-"):
                yield Violation(
                    f"services.{svc_name}",
                    f"service names must not start with {env}-, because container "
                    f"names for the {env} environment would collide",
                )
        if svc_name.startswith("job-"):
            yield Violation(
                f"services.{svc_name}",
                "service names must not start with job-, because the container name "
                "would collide with a scheduled job",
            )
    yield from _volume_names(doc, envs, services)
    yield from _owner_ranges(doc, services)
    seen: set[str] = set()
    jobs = doc.get("jobs")
    for i, job in enumerate(jobs if isinstance(jobs, list) else []):
        if not isinstance(job, dict) or not isinstance(job.get("name"), str):
            continue
        jname = job["name"]
        if jname in seen:
            yield Violation(f"jobs[{i}].name", f"another job is already named {jname}")
        elif jname in services or jname == "web":
            yield Violation(f"jobs[{i}].name", f"{jname} is already the name of a service")
        seen.add(jname)


def _volume_names(
    doc: dict[str, Any], envs: dict[str, Any], services: dict[str, Any]
) -> Iterator[Violation]:
    levels = [("", doc)] + [
        (f"services.{n}", s) for n, s in services.items() if isinstance(s, dict)
    ]
    for base, level in levels:
        mounts = level.get("mounts")
        for i, m in enumerate(mounts if isinstance(mounts, list) else []):
            vol = m.get("volume") if isinstance(m, dict) else None
            if not isinstance(vol, str):
                continue
            for env in envs:
                if vol.startswith(f"{env}-"):
                    yield Violation(
                        _join(base, f"mounts[{i}].volume"),
                        f"volume names must not start with {env}-, because volume "
                        f"names for the {env} environment would collide",
                    )


#: The largest uid or gid a Linux box accepts: 2^32 - 1 is "no change" to chown.
MAX_OWNER_ID = 4294967294


def _owner_ranges(doc: dict[str, Any], services: dict[str, Any]) -> Iterator[Violation]:
    levels = [("", doc)] + [
        (f"services.{n}", s) for n, s in services.items() if isinstance(s, dict)
    ]
    for base, level in levels:
        mounts = level.get("mounts")
        for i, m in enumerate(mounts if isinstance(mounts, list) else []):
            owner = m.get("owner") if isinstance(m, dict) else None
            if not isinstance(owner, str) or not re.fullmatch(r"[0-9]+(:[0-9]+)?", owner):
                continue  # the schema pattern reports it
            if any(int(part) > MAX_OWNER_ID for part in owner.split(":")):
                yield Violation(
                    _join(base, f"mounts[{i}].owner"),
                    f"each number in owner must be at most {MAX_OWNER_ID}",
                )


def _needs_rules(doc: dict[str, Any], services: dict[str, Any]) -> Iterator[Violation]:
    sites: list[tuple[str, Any]] = [("needs", doc["needs"])] if "needs" in doc else []
    for svc_name, svc in services.items():
        if isinstance(svc, dict) and "needs" in svc:
            sites.append((f"services.{svc_name}.needs", svc["needs"]))

    forms = {p: ("list" if isinstance(v, list) else "table") for p, v in sites
             if isinstance(v, (list, dict))}
    if len(set(forms.values())) > 1:
        first_path, first_form = next(iter(forms.items()))
        for p, form in forms.items():
            if form != first_form:
                yield Violation(
                    p,
                    f"uses the {form} form but {first_path} uses the {first_form} form; "
                    "use one form in the whole file",
                )

    name = doc.get("name")
    for p, v in sites:
        names = v if isinstance(v, list) else list(_dict(v))
        if name in names:
            yield Violation(p, "a project cannot need itself")


def _env_value_rules(
    doc: dict[str, Any], envs: dict[str, dict[str, Any]], services: dict[str, Any]
) -> Iterator[Violation]:
    """No line break in an ``[env]`` value: the env file of a container has one line per variable.

    The deploy refuses it too (``bay_env_value`` in filter_plugins), but only after the pin.
    """
    levels = [("", doc)]
    levels += [(f"deploy.{env}", d) for env, d in envs.items()]
    levels += [(f"services.{n}", s) for n, s in services.items() if isinstance(s, dict)]
    for base, level in levels:
        for key, value in _dict(level.get("env")).items():
            if isinstance(value, str) and ("\n" in value or "\r" in value):
                yield Violation(
                    _join(base, f"env.{key}"),
                    "holds a line break, and an environment file has one line per variable; "
                    "write the value on one line (for example base64), or mount it as a file "
                    "with [[mounts]]",
                )


def sibling_var(service: str) -> str:
    """The variable a service with a port injects into its siblings: ``API_URL``."""
    return service.upper().replace("-", "_") + "_URL"


def need_vars(needs: Any) -> list[tuple[str, str]]:
    """``(variable, need)`` for each variable that one ``needs`` value injects.

    ``postgres`` injects :data:`POSTGRES_VARS`, ``redis`` injects ``REDIS_URL``;
    for them an ``env`` option adds one more name. Any other need injects
    ``<NAME>_URL``, or the ``env`` name instead of it. The order is the one of the
    compiler (needs by name). A name that two needs inject is in the list twice.
    """
    out: list[tuple[str, str]] = []
    for need, options in sorted(_needs_map(needs).items()):
        alias = options.get("env")
        extra = [alias] if isinstance(alias, str) else []
        if need == "postgres":
            names = [*POSTGRES_VARS, *extra]
        elif need == "redis":
            names = ["REDIS_URL", *extra]
        else:
            names = extra or [need.upper().replace("-", "_") + "_URL"]
        out += [(name, need) for name in names]
    return out


@dataclass(frozen=True)
class _VarSource:
    """Where one container gets one variable from."""

    #: ``env``, ``secrets``, ``fleet_secrets`` or ``needs.<name>``: the names of the compiler.
    kind: str
    #: The table it is written in: 0 the top of the file, 1 ``[deploy.<env>]``, 2 a service.
    level: int
    #: The TOML path of the value, and the path another message calls it by.
    path: str
    label: str

    @property
    def is_need(self) -> bool:
        return self.kind.startswith("needs.")


def _container_vars(
    levels: list[tuple[int, str, dict[str, Any]]],
) -> Iterator[tuple[str, _VarSource]]:
    """``(variable, source)`` of one container, in the order the compiler claims them.

    ``levels`` is ``[(level, table path, table)]``, the least specific one first. It
    mirrors ``compiler._Compiler._env``: a more specific level replaces a variable of the
    same kind, so one kind gives a variable at most once. Only two kinds can collide.
    """
    env: dict[str, _VarSource] = {}
    secrets: dict[str, _VarSource] = {}
    fleet: dict[str, _VarSource] = {}
    needs: dict[str, dict[str, Any]] = {}
    need_at: dict[str, _VarSource] = {}
    for level, base, table in levels:
        for var in _dict(table.get("env")):
            env[var] = _VarSource("env", level, _join(base, f"env.{var}"), _join(base, "env"))
        where = _join(base, "secrets")
        for var in _str_list(table.get("secrets")):
            # The lists are joined, so the first place counts: a repeat adds nothing.
            secrets.setdefault(var, _VarSource("secrets", level, where, where))
        where = _join(base, "fleet_secrets")
        for var in _dict(table.get("fleet_secrets")):
            fleet[var] = _VarSource("fleet_secrets", level, _join(where, var), where)
        raw = table.get("needs")
        for need, options in _needs_map(raw).items():
            path = f"needs[{raw.index(need)}]" if isinstance(raw, list) else f"needs.{need}"
            label = _join(base, f"needs.{need}")
            needs[need] = options
            need_at[need] = _VarSource(f"needs.{need}", level, _join(base, path), label)
    yield from env.items()
    yield from secrets.items()
    yield from fleet.items()
    for var, need in need_vars(needs):
        yield var, need_at[need]


def _collision(var: str, first: _VarSource, second: _VarSource) -> Violation:
    """One variable with two sources, reported at the more specific level (else the second)."""
    if first == second:  # a need whose `env` is a name that it injects already
        return Violation(
            f"{second.path}.env",
            f"the need injects {var} already; remove env, or choose another name",
        )
    here, other = (first, second) if first.level > second.level else (second, first)
    also = f"injected by {other.label}" if other.is_need else f"set in {other.label}"
    if here.is_need:
        return Violation(here.path, f"injects {var}, which is also {also}; rename one of them")
    return Violation(here.path, f"{var} is also {also}")


def _var_collisions(
    doc: dict[str, Any], envs: dict[str, dict[str, Any]], services: dict[str, Any]
) -> Iterator[Violation]:
    """A variable that two sources set in one container, as the compiler refuses it.

    The check runs per environment and per container on the merged levels: the top of the
    file, ``[deploy.<env>]`` (its ``secrets`` replace the list at the top) and the service.
    With ``inherit = false`` a service reads only its own table. The last source is the URL
    of each sibling with a port. A collision that several containers share is reported once.
    """
    seen: set[tuple[str, str]] = set()
    for env, deploy in (envs or {"": {}}).items():
        top = {k: v for k, v in doc.items() if k != "secrets" or "secrets" not in deploy}
        overrides = {k: deploy[k] for k in ("env", "secrets") if k in deploy}
        project = [(0, "", top), (1, f"deploy.{env}", overrides)]
        ports = {"web": deploy.get("port", doc.get("port"))}
        ports.update({n: s.get("port") for n, s in services.items() if isinstance(s, dict)})
        producers = [name for name, port in ports.items() if isinstance(port, int)]

        shared: set[tuple[str, str, str]] = set()
        for service in ["web", *(n for n in ports if n != "web")]:
            own = [] if service == "web" else [(2, f"services.{service}", services[service])]
            inherit = service == "web" or services[service].get("inherit") is not False
            sources: dict[str, _VarSource] = {}
            for var, source in _container_vars([*project, *own] if inherit else own):
                if var not in sources:
                    sources[var] = source
                    continue
                first = sources[var]
                pair = (var, first.kind, source.kind)
                if service == "web":
                    shared.add(pair)
                elif inherit and pair in shared:
                    continue
                yield _collision(var, first, source)
            if not inherit:
                continue
            for producer in producers:
                var = sibling_var(producer)
                if producer == service or var not in sources:
                    continue
                where = producer if producer != "web" else service
                if (where, var) in seen:
                    continue
                seen.add((where, var))
                yield Violation(
                    f"services.{where}",
                    f"Bay injects {var} for {_label(producer)}, so {_label(service)} must "
                    f"not also set it in {sources[var].label}; rename one of them",
                )


def _label(service: str) -> str:
    return "the main container" if service == "web" else f"services.{service}"


def _mount_rules(doc: dict[str, Any], services: dict[str, Any]) -> Iterator[Violation]:
    levels = [("", doc)] + [
        (f"services.{n}", s) for n, s in services.items() if isinstance(s, dict)
    ]
    for base, level in levels:
        mounts = level.get("mounts")
        if not isinstance(mounts, list):
            continue
        seen: dict[str, int] = {}
        for i, m in enumerate(mounts):
            if not isinstance(m, dict) or not isinstance(m.get("path"), str):
                continue
            path = m["path"].rstrip("/") or "/"
            if path in seen:
                yield Violation(
                    _join(base, f"mounts[{i}].path"),
                    f"mounts[{seen[path]}] already uses this path in the same container",
                )
            else:
                seen[path] = i


def _access_rules(doc: dict[str, Any], services: dict[str, Any]) -> Iterator[Violation]:
    levels: list[tuple[str, Any]] = [("access", doc.get("access"))]
    for env, d in _envs(doc).items():
        levels.append((f"deploy.{env}.access", d.get("access")))
    for n, s in services.items():
        if isinstance(s, dict):
            levels.append((f"services.{n}.access", s.get("access")))
    for base, access in levels:
        access = _dict(access)
        both = set(_str_list(access.get("open"))) & set(_str_list(access.get("locked")))
        for p in sorted(both):
            yield Violation(f"{base}.locked", f"{p} is listed in both open and locked")

    top_mode = _dict(doc.get("access")).get("mode")
    env_modes = {top_mode} | {
        _dict(d.get("access")).get("mode", top_mode) for d in _envs(doc).values()
    }
    yield from _internal_main_access(doc, top_mode)
    for n, s in services.items():
        if not isinstance(s, dict):
            continue
        routed = "path" in s or "domain" in s
        svc_access = _dict(s.get("access"))
        if routed and svc_access.get("mode") == "internal":
            yield Violation(
                f"services.{n}.access.mode",
                "internal means no route, so remove path or domain, or choose another mode",
            )
        if not routed and svc_access and set(svc_access) != {"mode"}:
            yield Violation(
                f"services.{n}.access",
                "has no effect on a service with no domain or path; it is internal",
            )
        if not routed and svc_access.get("mode") in ("public", "tailnet"):
            yield Violation(
                f"services.{n}.access.mode",
                "needs a domain or path to route to; without one the service is internal",
            )
        if "path" in s and "internal" in env_modes and svc_access.get("mode") is None:
            yield Violation(
                f"services.{n}.path",
                "routes on the main domain, but access.mode internal gives the main "
                "container no route in at least one environment",
            )


def _internal_main_access(doc: dict[str, Any], top_mode: Any) -> Iterator[Violation]:
    """``access`` keys other than ``mode`` on the main container where it is internal.

    ``access.mode = "internal"`` (at the top or in ``[deploy.<env>.access]``)
    gives the main container no route, so the compiler has nowhere to put
    ``password``, ``open``, ``limits`` and the rest: they would vanish. A key
    at the top is reported once, naming the first env that makes it internal.
    """
    top = _dict(doc.get("access"))
    seen: set[str] = set()
    for env, d in _envs(doc).items():
        env_access = _dict(d.get("access"))
        if env_access.get("mode", top_mode) != "internal":
            continue
        where = (
            "access.mode is internal"
            if "mode" not in env_access
            else f"deploy.{env}.access.mode is internal"
        )
        for base, keys in (("access", top), (f"deploy.{env}.access", env_access)):
            for key in sorted(k for k in keys if k != "mode"):
                path = f"{base}.{key}"
                if path in seen:
                    continue
                seen.add(path)
                yield Violation(
                    path,
                    f"has no effect in deploy.{env}: {where}, so the main container is "
                    "internal and has no route; remove the key or choose public or tailnet",
                )


def _str_list(value: Any) -> list[str]:
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _path_rules(services: dict[str, Any]) -> Iterator[Violation]:
    """``path`` routes a prefix of the main domain: never ``/``, never twice.

    A ``/`` prefix matches every request of the domain, so it would take the
    traffic of the main container. A trailing slash changes nothing (``/api``
    and ``/api/`` are one route), so two services with the same path once the
    slash is dropped would claim the same requests.
    """
    seen: dict[str, str] = {}
    for name, svc in services.items():
        path = svc.get("path") if isinstance(svc, dict) else None
        if not isinstance(path, str) or not path.startswith("/"):
            continue
        key = path.rstrip("/")
        if not key:
            yield Violation(
                f"services.{name}.path",
                "a path of / would take every request of the domain, including the main "
                "container's; write a prefix such as /api",
            )
        elif key in seen:
            yield Violation(
                f"services.{name}.path",
                f"{path} is the same route as services.{seen[key]}.path; "
                "a trailing slash does not make a route different",
            )
        else:
            seen[key] = name


def _release_update_rules(
    doc: dict[str, Any], envs: dict[str, dict[str, Any]]
) -> Iterator[Violation]:
    """``release`` with ``update = "auto"`` is an error in any environment.

    The release runs when Bay deploys. An automatic image update recreates the
    container on its own, without running the release, so a migration that
    belongs to the new image would not run. Only the main container has a
    release, so only the project-level and per-environment ``update`` count.
    """
    for env, table in envs.items() if envs else [("", {})]:
        has_release = "release" in table or "release" in doc
        update = table.get("update", doc.get("update"))
        if not has_release or update != "auto":
            continue
        where = f"deploy.{env}.update" if "update" in table else "update"
        env_words = f" in the {env} environment" if env else ""
        yield Violation(
            where,
            f"\"auto\" cannot be combined with release{env_words}: an automatic update "
            "recreates the container without running the release. Use \"notify\" or "
            "\"off\", or remove release",
        )


def _dns_rules(
    doc: dict[str, Any], envs: dict[str, dict[str, Any]], services: dict[str, Any]
) -> Iterator[Violation]:
    """Every ``dns`` entry must be an IPv4 or IPv6 address, not a domain name.

    The list shape (1 to 3 unique strings) is the schema's job. Docker hands
    the addresses to resolv.conf as they are, and a domain name there would need
    a resolver to look it up.
    """
    tables = [("", doc)]
    tables += [(f"deploy.{env}", d) for env, d in envs.items()]
    tables += [(f"services.{name}", s) for name, s in services.items() if isinstance(s, dict)]
    for base, table in tables:
        dns = table.get("dns")
        for i, entry in enumerate(dns if isinstance(dns, list) else []):
            if not isinstance(entry, str):
                continue
            try:
                # A zone id (fe80::1%eth0) parses, but docker cannot use it.
                if "%" in entry:
                    raise ValueError(entry)
                ipaddress.ip_address(entry)
            except ValueError:
                yield Violation(
                    f"{_join(base, 'dns')}[{i}]",
                    f"\"{entry}\" is not an IP address; write an IPv4 or IPv6 address "
                    "such as 1.1.1.1, not a domain name",
                )


#: Sent with every refusal of a missing or unusable resolver on an egress service.
_EGRESS_DNS_HINT = (
    'set public resolvers, for example dns = ["1.1.1.1", "9.9.9.9"]. Docker sends '
    "the container's lookups from inside it, so without dns they go to the box "
    "resolver, often the tailnet's 100.100.100.100, which egress blocks"
)


def _service_backup_rules(services: dict[str, Any]) -> Iterator[Violation]:
    """``[services.<name>.backup]``: a database backup of an internal service.

    The backup role backs up accessories, and only an internal service (no
    ``path``, no ``domain``) compiles to an accessory. A routed service would
    compile to ``services:`` and silently get no backup, so it is refused. An
    egress service runs alone behind its own firewall and holds no database.
    """
    for name, svc in services.items():
        if not isinstance(svc, dict) or "backup" not in svc:
            continue
        where = _join(f"services.{name}", "backup")
        for key in ("path", "domain"):
            if key in svc:
                yield Violation(
                    where,
                    f"a service with {key} is routed, and only an internal service (no path, "
                    "no domain) is backed up; remove the route or the backup",
                )
                break
        if "egress" in svc:
            yield Violation(
                where, "an egress service holds no database to back up; remove the key"
            )


#: ``[services.<name>.backup] pitr``: the volume key of the WAL spool (the
#: compiler names it like a mount volume, ``<project>-walspool``), where it is
#: mounted in the Postgres container, and its default owner (the postgres user
#: of the official Debian images; Alpine images use 70:70).
PITR_SPOOL_VOLUME = "walspool"
PITR_SPOOL_PATH = "/bay-wal"
PITR_DEFAULT_OWNER = "999:999"
PITR_DEFAULT_BASE_HOUR = 1
#: The server options that ``pitr`` appends to the Postgres command. Each
#: list item reaches Postgres as one argv element (the compiled command is a
#: list, so neither Docker nor a shell splits it). Postgres runs
#: archive_command through /bin/sh, so the ``&&`` works there. The file is
#: copied under a dot name and renamed, so the shipper never sees half a file.
#: Postgres may recycle a WAL file as soon as archive_command reports success,
#: so the copy is synced to disk first, and the folder after the rename
#: (``sync FILE``: GNU coreutils 8.24+ in the Debian images, busybox in the
#: Alpine ones).
PITR_SERVER_ARGS = (
    "-c", "archive_mode=on",
    "-c", "archive_timeout=300",
    "-c", (
        f"archive_command=cp %p {PITR_SPOOL_PATH}/.%f.tmp"
        f" && sync {PITR_SPOOL_PATH}/.%f.tmp"
        f" && mv -f {PITR_SPOOL_PATH}/.%f.tmp {PITR_SPOOL_PATH}/%f"
        f" && sync {PITR_SPOOL_PATH}"
    ),
)
#: ``pitr_user``: a plain Postgres user name (no quoting needed).
PITR_USER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")
#: Server settings that pitr owns: a command that sets one of them fights it.
_PITR_OWNED = ("archive_mode", "archive_command", "archive_timeout", "archive_library")


def _pg_settings(argv: list[str]) -> Iterator[tuple[str, str]]:
    """``(name, value)`` of every ``-c name=value`` and ``--name=value`` in a postgres argv."""
    it = iter(range(len(argv)))
    for i in it:
        arg = argv[i]
        if arg == "-c" and i + 1 < len(argv):
            arg = argv[i + 1]
            next(it, None)
        elif arg.startswith("-c") and len(arg) > 2:
            arg = arg[2:]
        elif arg.startswith("--") and "=" in arg:
            arg = arg[2:]
        else:
            continue
        name, _, value = arg.partition("=")
        yield name.strip().replace("-", "_").lower(), value.strip().strip("'\"").lower()


def _pitr_rules(doc: dict[str, Any], services: dict[str, Any]) -> Iterator[Violation]:
    """``pitr`` in ``[services.<name>.backup]``: continuous WAL archiving.

    The compiler appends the archive settings to the service ``command`` and
    mounts a spool volume, so the command must start like a postgres command
    and must not set those settings itself. One service per project: the
    spool volume is named after the project.
    """
    import shlex

    seen: str | None = None
    for name, svc in services.items():
        if not isinstance(svc, dict) or not isinstance(svc.get("backup"), dict):
            continue
        table = svc["backup"]
        where = _join(f"services.{name}", "backup")
        if "pitr" not in table:
            for key in ("pitr_base_hour", "pitr_owner", "pitr_user"):
                if key in table:
                    yield Violation(
                        _join(where, key), "applies only with pitr; set pitr or remove the key"
                    )
            continue
        if table.get("method") != "pg_dump":
            yield Violation(
                _join(where, "pitr"), 'needs method = "pg_dump": only a Postgres service archives WAL'
            )
        user = table.get("pitr_user")
        if user is not None and not (isinstance(user, str) and PITR_USER_RE.match(user)):
            yield Violation(
                _join(where, "pitr_user"),
                "must be a plain Postgres user name: a letter or _, then letters, digits or _ "
                "(at most 63)",
            )
        if seen is not None:
            yield Violation(
                _join(where, "pitr"),
                f"services.{seen} already sets pitr; one service per project may archive WAL "
                f"(the spool volume is named after the project)",
            )
        else:
            seen = name
        command = svc.get("command")
        if isinstance(command, str):
            try:
                argv = shlex.split(command)
            except ValueError as exc:
                yield Violation(
                    _join(f"services.{name}", "command"),
                    f"cannot be split into words: {str(exc).lower()}; close the quote",
                )
                argv = []
            if argv and argv[0] != "postgres" and not argv[0].startswith("-"):
                yield Violation(
                    _join(f"services.{name}", "command"),
                    "pitr appends -c options to the command, so it must start with postgres or "
                    f"with a - option, not {argv[0]!r}",
                )
            for setting, value in _pg_settings(argv):
                if setting in _PITR_OWNED:
                    yield Violation(
                        _join(f"services.{name}", "command"),
                        f"sets {setting}, which pitr sets itself; remove it from the command",
                    )
                elif setting == "wal_level" and value == "minimal":
                    yield Violation(
                        _join(f"services.{name}", "command"),
                        "sets wal_level=minimal, which cannot archive WAL; remove it (the "
                        "default, replica, is what pitr needs)",
                    )
        levels = [("", doc)] + [
            (f"services.{n}", s) for n, s in services.items() if isinstance(s, dict)
        ]
        for base, level in levels:
            mounts = level.get("mounts")
            for i, m in enumerate(mounts if isinstance(mounts, list) else []):
                if not isinstance(m, dict):
                    continue
                if m.get("volume") == PITR_SPOOL_VOLUME:
                    yield Violation(
                        _join(base, f"mounts[{i}].volume"),
                        f"{PITR_SPOOL_VOLUME} is the WAL spool that pitr of services.{name} "
                        "makes; give this volume another name",
                    )
                if base == f"services.{name}" and str(m.get("path", "")).rstrip("/") == PITR_SPOOL_PATH:
                    yield Violation(
                        _join(base, f"mounts[{i}].path"),
                        f"{PITR_SPOOL_PATH} is where pitr mounts the WAL spool; use another path",
                    )


def _egress_rules(
    doc: dict[str, Any], envs: dict[str, dict[str, Any]], services: dict[str, Any]
) -> Iterator[Violation]:
    """``egress = "public"``: a service that may reach the public internet only.

    Bay puts it alone on its own Docker network behind a box firewall, so
    everything that needs the shared ``services`` network or a private address
    is refused here, where the reason can still be read: a route (Traefik
    reaches containers over ``services``), a publish beyond loopback, a need (it
    resolves to a container or a tailnet address), the project's env and
    sibling URLs (``inherit = false`` is required), and ``update = "auto"``
    (Watchtower would recreate it outside Bay). ``dns`` is required and every
    resolver must be a public IPv4 address. ``egress_clients`` names the
    sibling services that may call it; the main container always may.
    ``egress_fleet = "web"`` (only with ``egress``, never inherited) also opens
    tcp 80 and 443 on the public address of every fleet box.
    ``egress_ports = [80, 443]`` (only with ``egress``, never inherited) limits new
    outbound connections to those tcp ports, plus dns to the service's resolvers.
    """
    from bay_reconcile.egressnet import is_blocked_v4

    egress = {n for n, s in services.items() if isinstance(s, dict) and "egress" in s}
    top_update = doc.get("update")
    env_updates = {e: d.get("update") for e, d in envs.items()}
    for name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        base = f"services.{name}"
        clients = svc.get("egress_clients")
        if name not in egress:
            if clients is not None:
                yield Violation(
                    _join(base, "egress_clients"),
                    'only a service with egress = "public" has clients; remove the key',
                )
            if "egress_fleet" in svc:
                yield Violation(
                    _join(base, "egress_fleet"),
                    'only a service with egress = "public" may reach the fleet\'s web '
                    "ports; a service without egress reaches them already. Remove the key",
                )
            if "egress_ports" in svc:
                yield Violation(
                    _join(base, "egress_ports"),
                    'only a service with egress = "public" may limit its outbound ports; '
                    "a service without egress has no egress firewall. Remove the key",
                )
            continue
        if "port" not in svc:
            yield Violation(
                _join(base, "port"),
                "is required for an egress service: its clients reach it at "
                "http://<container>:<port>",
            )
        for key in ("domain", "path"):
            if key in svc:
                yield Violation(
                    _join(base, key),
                    "an egress service has no route: Traefik reaches containers over "
                    "the services network, and an egress container is not on it",
                )
        if svc.get("expose") not in (None, "loopback"):
            yield Violation(
                _join(base, "expose"),
                'an egress service may only expose "loopback", or nothing',
            )
        if "needs" in svc:
            yield Violation(
                _join(base, "needs"),
                "an egress service cannot reach a database, a cache or another "
                "project: each resolves to a private address, which egress blocks",
            )
        if svc.get("inherit") is not False:
            yield Violation(
                _join(base, "inherit"),
                "must be false for an egress service, so it gets none of the "
                "project's env, secrets or sibling URLs",
            )
        own_update = svc.get("update")
        inherited = [("the top level", top_update)] + [
            (f"deploy.{e}", u) for e, u in env_updates.items()
        ]
        if own_update == "auto" or (
            own_update is None and any(u == "auto" for _, u in inherited)
        ):
            where = "" if own_update == "auto" else (
                " (inherited from "
                + ", ".join(w for w, u in inherited if u == "auto")
                + ")"
            )
            yield Violation(
                _join(base, "update"),
                f'"auto" is refused for an egress service{where}: Watchtower would '
                'recreate it outside Bay; set update = "notify" or "off" on the service',
            )
        ports = svc.get("egress_ports")
        for i, port in enumerate(ports if isinstance(ports, list) else []):
            if isinstance(port, float):
                yield Violation(
                    f"{_join(base, 'egress_ports')}[{i}]",
                    f"{port!r} is a decimal number; write a whole port number such as "
                    f"{int(port)}, because the firewall file refuses \"{port}\"",
                )
        dns = svc.get("dns")
        if dns is None:
            yield Violation(
                _join(base, "dns"), f"is required for an egress service; {_EGRESS_DNS_HINT}"
            )
        for i, entry in enumerate(dns if isinstance(dns, list) else []):
            if not isinstance(entry, str):
                continue
            try:
                ip = ipaddress.ip_address(entry)
            except ValueError:
                continue  # _dns_rules names it
            if ip.version == 6:
                yield Violation(
                    f"{_join(base, 'dns')}[{i}]",
                    "an egress container has no IPv6; use a public IPv4 resolver",
                )
            elif is_blocked_v4(entry):
                yield Violation(
                    f"{_join(base, 'dns')}[{i}]",
                    f"{entry} is in a private, tailnet or reserved range, which egress "
                    f"blocks; {_EGRESS_DNS_HINT}",
                )
        for i, client in enumerate(clients if isinstance(clients, list) else []):
            if not isinstance(client, str):
                continue
            where = f"{_join(base, 'egress_clients')}[{i}]"
            if client == name:
                yield Violation(where, "an egress service is not its own client")
            elif client not in services:
                yield Violation(where, f"no service named {client} in this file")
            elif client in egress:
                yield Violation(
                    where, f"{client} is an egress service itself and cannot be a client"
                )


def _deploy_rules(
    doc: dict[str, Any], envs: dict[str, dict[str, Any]], services: dict[str, Any]
) -> Iterator[Violation]:
    top_access = _dict(doc.get("access"))
    top_mode = top_access.get("mode")
    top_has_pw = "password" in top_access
    top_builds = "image" not in doc

    for env, d in envs.items():
        base = f"deploy.{env}"
        env_access = _dict(d.get("access"))

        for svc_name, override in _dict(d.get("services")).items():
            if svc_name not in services:
                yield Violation(
                    f"{base}.services.{svc_name}",
                    f"there is no [services.{svc_name}] to override",
                )
                continue
            svc = _dict(services[svc_name])
            if "domain" in _dict(override) and "path" in svc:
                yield Violation(
                    f"{base}.services.{svc_name}.domain",
                    f"services.{svc_name} routes by path on the main domain, so it cannot "
                    "take a domain",
                )

        if "build" in d and "image" not in d and not top_builds:
            yield Violation(
                f"{base}.build",
                "build.args has no effect, because this project pulls an image instead "
                "of building",
            )

        if "password" in env_access and not top_has_pw and "health" not in doc \
                and "health" not in d:
            yield Violation(
                f"{base}.health",
                "is required when this environment sets access.password; write a path "
                "or \"none\"",
            )

        mode = env_access.get("mode", top_mode)
        if "mode" in env_access and mode in ("public", "tailnet") \
                and "port" not in doc and "port" not in d:
            yield Violation(
                f"{base}.port",
                f"is required because this environment sets access.mode {mode}",
            )

        health = d.get("health", doc.get("health"))
        if isinstance(health, str) and health.startswith("/") \
                and "port" not in doc and "port" not in d:
            yield Violation(
                f"{base}.health" if "health" in d else "health",
                "a health path needs a port to probe; set port or write \"none\"",
            )

    for svc_name, svc in services.items():
        if not isinstance(svc, dict):
            continue
        health = svc.get("health")
        if isinstance(health, str) and health.startswith("/") and "port" not in svc:
            yield Violation(
                f"services.{svc_name}.health",
                "a health path needs a port to probe; set port or write \"none\"",
            )


def _domain_rules(
    doc: dict[str, Any], envs: dict[str, dict[str, Any]], services: dict[str, Any]
) -> Iterator[Violation]:
    top_mode = _dict(doc.get("access")).get("mode")
    seen: dict[str, tuple[str, str]] = {}
    missing_domain: list[str] = []

    def claim(domain: Any, path: str, env: str) -> Iterator[Violation]:
        if not isinstance(domain, str):
            return
        if domain not in seen:
            seen[domain] = (path, env)
            return
        first_path, first_env = seen[domain]
        if first_path == path:
            svc = path.split(".")[1]
            yield Violation(
                path,
                f"{domain} would serve both {first_env} and {env}; set "
                f"deploy.{env}.services.{svc}.domain to give {env} its own domain",
            )
        else:
            yield Violation(path, f"{domain} is already used at {first_path}")

    for env, d in envs.items():
        base = f"deploy.{env}"
        mode = _dict(d.get("access")).get("mode", top_mode)
        if "domain" in d:
            yield from claim(d["domain"], f"{base}.domain", env)
        elif mode in ("public", "tailnet"):
            missing_domain.append(env)
        aliases = d.get("aliases")
        for i, alias in enumerate(aliases if isinstance(aliases, list) else []):
            yield from claim(alias, f"{base}.aliases[{i}]", env)
        hosts = d.get("tailnet_hosts")
        for i, host in enumerate(hosts if isinstance(hosts, list) else []):
            yield from claim(host, f"{base}.tailnet_hosts[{i}]", env)
        if isinstance(hosts, list) and hosts and mode == "internal":
            yield Violation(
                f"{base}.tailnet_hosts",
                "access.mode internal gives the main container no route, so a tailnet "
                "host has nothing to serve; remove tailnet_hosts or choose another mode",
            )
        overrides = _dict(d.get("services"))
        for svc_name, svc in services.items():
            if not isinstance(svc, dict):
                continue
            override = _dict(overrides.get(svc_name))
            if "domain" in override:
                yield from claim(override["domain"], f"{base}.services.{svc_name}.domain", env)
            elif "domain" in svc:
                yield from claim(svc["domain"], f"services.{svc_name}.domain", env)

    if len(missing_domain) > 1:
        for env in missing_domain[1:]:
            yield Violation(
                f"deploy.{env}.domain",
                f"is required, because deploy.{missing_domain[0]} also has no domain and "
                "both would get the same default domain",
            )


# ── Single-file unsupported feature detection ───────────────────────────────


def _needs_map(raw: Any) -> dict[str, dict[str, Any]]:
    if isinstance(raw, list):
        return {str(name): {} for name in raw if isinstance(name, str)}
    if isinstance(raw, dict):
        return {str(k): _dict(v) for k, v in raw.items()}
    return {}


def _effective_runtime(doc: dict[str, Any], deploy: dict[str, Any]) -> dict[str, Any]:
    """Top-level runtime keys merged with one ``[deploy.<env>]`` table."""
    eff = dict(doc)
    for key in ("image", "port", "command", "release", "health", "replicas", "memory",
                "shm_size", "cpus", "dns", "update", "zero_downtime", "logs"):
        if key in deploy:
            eff[key] = deploy[key]
    if "image" in deploy:
        eff.pop("build", None)
    if "build" in deploy and isinstance(deploy["build"], dict):
        base_build = _dict(doc.get("build"))
        merged_build = {**base_build, **deploy["build"]}
        if "args" in base_build or "args" in deploy["build"]:
            merged_build["args"] = {
                **_dict(base_build.get("args")),
                **_dict(deploy["build"].get("args")),
            }
        eff["build"] = merged_build
        eff.pop("image", None)
    return eff


def detect_unsupported(
    doc: dict[str, Any],
    *,
    fleet_defaults: Mapping[str, Any] | None = None,
) -> list[UnsupportedFeature]:
    """Return single-file schema-valid features that Bay cannot deploy yet.

    Mirrors the single-file ``self._todo(...)`` checks in :mod:`bay_cli.compiler`
    so ``bay toml validate --json`` surfaces them before a fleet exists. Cross-box
    resource checks require the fleet and remain in ``bay plan`` / ``bay compile``.
    """
    if not isinstance(doc, dict):
        return []

    found: set[UnsupportedFeature] = set()
    defaults = fleet_defaults or {}
    envs = _envs(doc)
    env_items: list[tuple[str, dict[str, Any]]] = (
        list(envs.items()) if envs else [("", {})]
    )
    main_needs = _needs_map(doc.get("needs"))
    services = _dict(doc.get("services"))

    def add(path: str, feature: str) -> None:
        found.add(UnsupportedFeature(path, feature))

    for env_name, deploy in env_items:
        eff = _effective_runtime(doc, deploy)
        eff_access = {**_dict(doc.get("access")), **_dict(deploy.get("access"))}
        mode = eff_access.get("mode", "public")
        routed = mode in ("public", "tailnet")
        main_build = eff.get("build") if isinstance(eff.get("build"), dict) else None

        if main_build is not None and "memory" in main_build:
            if main_build["memory"] != defaults.get("build_memory"):
                add("build.memory", "a build memory cap per project")
        if "postgres" in main_needs and main_needs["postgres"].get("extensions"):
            add("needs.postgres.extensions", "postgres extensions")

        if not routed:
            if main_build is not None:
                add("access.mode", "an internal container that builds from source")
            else:
                if "postgres" in main_needs:
                    add("needs.postgres", "a database for an internal container")
                health = eff.get("health")
                if isinstance(health, str) and health.startswith("/") and health != "/":
                    add("health", "a health path on an internal container")
                if eff.get("zero_downtime") or eff.get("replicas", 1) != 1:
                    add("access.mode", "zero_downtime or replicas on an internal container")
        else:
            if env_name:
                aliases = deploy.get("aliases")
                if (
                    isinstance(aliases, list)
                    and aliases
                    and deploy.get("redirect", True) is not False
                ):
                    add(
                        f"deploy.{env_name}.aliases",
                        "alias redirect (HTTP 308); the aliases are served instead",
                    )
            if eff_access.get("open") and "password" in eff_access:
                add("access.open", "open paths that skip the password")
            if "identity" in eff_access:
                add("access.identity", "the tailnet identity header")

        for svc_name, raw_svc in services.items():
            if not isinstance(raw_svc, dict):
                continue
            base = f"services.{svc_name}"
            inherit = raw_svc.get("inherit", True) is not False
            svc_routed = "path" in raw_svc or "domain" in raw_svc
            own_build = raw_svc.get("build") if isinstance(raw_svc.get("build"), dict) else None
            own_image = raw_svc.get("image")
            shares_project_build = (
                own_build is None and own_image is None and inherit and main_build is not None
            )

            if own_build is not None and "memory" in own_build:
                if own_build["memory"] != defaults.get("build_memory"):
                    add(f"{base}.build.memory", "a build memory cap per project")

            svc_needs = (
                {**main_needs, **_needs_map(raw_svc.get("needs"))}
                if inherit
                else _needs_map(raw_svc.get("needs"))
            )
            if "postgres" in svc_needs and svc_needs["postgres"].get("extensions"):
                add(f"{base}.needs.postgres.extensions", "postgres extensions")

            if not svc_routed:
                if shares_project_build:
                    add(base, "an internal service that shares the project build")
                if own_build is not None:
                    add(base, "an internal container that builds from source")
                else:
                    if "postgres" in svc_needs:
                        add(f"{base}.needs.postgres", "a database for an internal container")
                    health = raw_svc.get("health")
                    if isinstance(health, str) and health.startswith("/") and health != "/":
                        add(f"{base}.health", "a health path on an internal container")
                    if raw_svc.get("zero_downtime") or raw_svc.get("replicas", 1) != 1:
                        add(base, "zero_downtime or replicas on an internal container")
            else:
                svc_access = _dict(raw_svc.get("access"))
                if svc_access.get("open") and "password" in svc_access:
                    add(f"{base}.access.open", "open paths that skip the password")
                if "identity" in svc_access:
                    add(f"{base}.access.identity", "the tailnet identity header")

    return sorted(found)
