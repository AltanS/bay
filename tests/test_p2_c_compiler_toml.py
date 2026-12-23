"""Audit slice C: the compiler and `bay.toml` (P2-20 to P2-25, P3-13).

Each test builds its fleet in memory: `fleet_of` takes the parsed documents, so one table
can run through `bay_toml.validate`, `compiler.compile_fleet` and the checks of
`bay validate`, and the three answers can be compared.
"""

from __future__ import annotations

import copy
import importlib.util
import itertools
from pathlib import Path
from typing import Any

import pytest
import yaml

from bay_cli import bay_toml, compiler
from bay_cli.fleet import FleetInputs, Lock, LockEnv, Project, validate_fleet

ROOT = Path(__file__).resolve().parent.parent

ONE_BOX = {"main": {"env": "production", "tailnet_ip": "100.64.0.1"}}
#: Two boxes in one env, each with a group: the usual shape of a fleet with more boxes.
TWO_BOXES = {
    "one": {"env": "production", "group": "one", "tailnet_ip": "100.64.0.1"},
    "two": {"env": "production", "group": "two", "tailnet_ip": "100.64.0.2"},
}
#: One box per env and no group (P2-20).
BOX_PER_ENV = {"prod": {"env": "production"}, "stage": {"env": "staging"}}

POSTGRES = {"kind": "postgres", "image": "postgres:16", "port": 5432}
REDIS = {"kind": "redis", "image": "redis:7"}


def app(name: str = "shop", **over: Any) -> dict[str, Any]:
    """A valid public project. A key set to None is left out."""
    doc: dict[str, Any] = {
        "name": name,
        "fleet": "acme",
        "image": "nginx:1",
        "port": 3000,
        "access": {"mode": "public"},
        "deploy": {"production": {}},
        **over,
    }
    return {k: v for k, v in doc.items() if v is not None}


def internal(name: str, **over: Any) -> dict[str, Any]:
    return app(name, access={"mode": "internal"}, **over)


def fleet_of(
    root: Path,
    *docs: dict[str, Any],
    boxes: dict[str, Any] | None = None,
    resources: dict[str, Any] | None = None,
    locks: dict[str, dict[str, LockEnv]] | None = None,
    valid: bool = True,
    **fleet_keys: Any,
) -> FleetInputs:
    boxes = boxes or ONE_BOX
    fleet = {
        "name": "acme",
        "format": 2,
        "default_box": next(iter(boxes)),
        "default_domain": "example.com",
        "boxes": boxes,
        "resources": resources or {},
        **fleet_keys,
    }
    assert validate_fleet(fleet) == []
    projects = {}
    for doc in docs:
        name = doc["name"]
        if valid:
            assert [str(v) for v in bay_toml.validate(doc)] == []
        folder = root / "projects" / name
        lock = None
        if locks and name in locks:
            lock = Lock(folder / "bay.lock", name, None, None, "bay.toml", locks[name])
        projects[name] = Project(name, copy.deepcopy(doc), folder / "bay.toml", folder, lock)
    return FleetInputs(root=root, fleet=fleet, projects=projects, hand_keys={})


def compiled(root: Path, *docs: dict[str, Any], **kw: Any) -> dict[str, Any]:
    result = compiler.compile_fleet(fleet_of(root, *docs, **kw))
    assert result.unsupported == []
    return yaml.safe_load(result.body())


def problems(root: Path, *docs: dict[str, Any], **kw: Any) -> list[str]:
    """The compile errors; an empty list when the fleet compiles."""
    try:
        compiler.compile_fleet(fleet_of(root, *docs, **kw))
    except compiler.CompileError as exc:
        return list(exc.lines)
    return []


# ── P2-20: a box without a group ─────────────────────────────────────────────


def _per_env(name: str = "shop") -> dict[str, Any]:
    return app(name, deploy={
        "production": {"box": "prod"},
        "staging": {"box": "stage", "domain": f"{name}-staging.example.com"},
    })


def test_a_box_without_group_is_placed_by_its_env(tmp_path: Path) -> None:
    services = compiled(tmp_path, _per_env(), boxes=BOX_PER_ENV)["services"]
    assert services["shop"]["regions"] == ["production"]
    assert services["shop-staging"]["regions"] == ["staging"]


def test_each_box_env_runs_only_its_own_containers(tmp_path: Path) -> None:
    """The `when` of deploy.yml: regions intersect the groups of the host."""
    data = compiled(tmp_path, _per_env(), internal("jobs", deploy={"staging": {"box": "stage"}}),
                    boxes=BOX_PER_ENV)
    entries = {**data["services"], **data["accessories"]}

    def on(env: str) -> set[str]:
        groups = {"all", env}
        return {n for n, e in entries.items() if not e.get("regions") or groups & set(e["regions"])}

    assert on("production") == {"shop"}
    assert on("staging") == {"shop-staging", "jobs-staging"}


def test_a_resource_on_boxes_with_and_without_group(tmp_path: Path) -> None:
    boxes = {"prod": {"env": "production", "group": "eu"}, "stage": {"env": "staging"}}
    data = compiled(tmp_path, boxes=boxes, resources={"cache": {**REDIS, "box": ["prod", "stage"]}})
    assert data["accessories"]["cache"]["regions"] == ["eu", "staging"]


def test_a_fleet_with_one_box_has_no_regions(tmp_path: Path) -> None:
    data = compiled(tmp_path, app(), resources={"redis": REDIS})
    assert "regions" not in data["services"]["shop"]
    assert "regions" not in data["accessories"]["redis"]


def test_two_boxes_of_one_env_still_need_a_group(tmp_path: Path) -> None:
    boxes = {"a": {"env": "production"}, "b": {"env": "production"}}
    assert problems(tmp_path, app(), boxes=boxes) == [
        "shop (production): box a has no group, but boxes a, b all belong to env production; "
        "set group for each of them"
    ]


# ── P2-21: a path service claims the main domains ────────────────────────────


def _path_only(name: str, **over: Any) -> dict[str, Any]:
    """An internal main container, and a public service on a path of the main domain."""
    return internal(
        name,
        services={"api": {"path": "/api", "port": 4000, "access": {"mode": "public"}}},
        **{"deploy": {"production": {"domain": "app.example.com"}}, **over},
    )


@pytest.mark.parametrize(("thief", "owner"), [("alpha", "beta"), ("beta", "alpha")])
def test_a_path_service_cannot_take_the_domain_of_another_project(
    tmp_path: Path, thief: str, owner: str
) -> None:
    """Projects compile in name order, so both orders are tested."""
    other = app(owner, deploy={"production": {"domain": "app.example.com"}})
    lines = problems(tmp_path, _path_only(thief), other)
    assert len(lines) == 1, lines
    assert "domain app.example.com is used by both" in lines[0]
    assert f"{thief} (production) path services" in lines[0]
    assert f"{owner} (production) main container" in lines[0]


def test_two_path_only_projects_cannot_share_a_domain(tmp_path: Path) -> None:
    (line,) = problems(tmp_path, _path_only("alpha"), _path_only("beta"))
    assert "alpha (production)" in line and "beta (production)" in line


def test_a_path_service_claims_the_aliases_too(tmp_path: Path) -> None:
    alpha = _path_only("alpha", deploy={"production": {
        "domain": "a.example.com", "aliases": ["b.example.com"], "redirect": False,
    }})
    beta = app("beta", deploy={"production": {"domain": "b.example.com"}})
    (line,) = problems(tmp_path, alpha, beta)
    assert "domain b.example.com is used by both" in line


def test_a_path_service_clashes_with_the_webhook_and_a_route(tmp_path: Path) -> None:
    hook = {"webhook": {"domain": "app.example.com", "secret": "HOOK"}}
    assert problems(tmp_path, _path_only("alpha"), **hook) == [
        "domain app.example.com is used by both alpha (production) path services and the webhook"
    ]
    tailnet = {"tailnet": {
        "ingress_box": "main", "cert_domain": "*.example.com",
        "routes": {"notes": {"domain": "app.example.com", "upstream": "http://laptop:8080"}},
    }}
    assert problems(tmp_path, _path_only("alpha"), **tailnet) == [
        "domain app.example.com is used by both alpha (production) path services and route notes"
    ]


@pytest.mark.parametrize("make", [app, internal])
def test_one_project_may_share_its_domain_with_its_path_services(tmp_path: Path, make: Any) -> None:
    route = {"port": 4000, "access": {"mode": "public"}}
    paths = {name: {"path": f"/{name}", **route} for name in ("api", "docs")}
    services = compiled(tmp_path, make("shop", services=paths))["services"]
    for name in ("shop-api", "shop-docs"):
        assert services[name]["domains"] == ["shop.example.com"]


def test_two_envs_of_one_project_cannot_share_a_domain(tmp_path: Path) -> None:
    """`bay toml validate` finds a domain that is written twice; the compiler must find it alone."""
    doc = _path_only("shop", deploy={
        "production": {"domain": "app.example.com"}, "staging": {"domain": "app.example.com"},
    })
    (line,) = problems(tmp_path, doc, valid=False)
    assert "shop (production)" in line and "shop (staging)" in line


# ── P2-22: needs on an internal project of another box ───────────────────────


def _consumer(box: str) -> dict[str, Any]:
    return app("web-app", needs=["api"], deploy={"production": {"box": box}})


def _producer(**over: Any) -> dict[str, Any]:
    return internal("api", **{"publish": True, "port": 8080,
                              "deploy": {"production": {"box": "two"}}, **over})


@pytest.mark.parametrize("expose", [None, "loopback"])
def test_a_need_on_an_internal_project_of_another_box_is_refused(
    tmp_path: Path, expose: str | None
) -> None:
    (line,) = problems(tmp_path, _consumer("one"), _producer(expose=expose), boxes=TWO_BOXES)
    assert line.startswith("web-app (production): needs.api: api runs on box two")
    assert "access.mode internal" in line
    assert 'mode = "tailnet"' in line and 'expose = "tailnet"' in line


def test_a_need_on_an_internal_project_of_the_same_box_is_right(tmp_path: Path) -> None:
    data = compiled(tmp_path, _consumer("two"), _producer(), boxes=TWO_BOXES)
    assert data["services"]["web-app"]["env"]["clear"]["API_URL"] == "http://api:8080"


def test_a_need_on_an_internal_project_that_exposes_its_port(tmp_path: Path) -> None:
    data = compiled(tmp_path, _consumer("one"), _producer(expose="tailnet"), boxes=TWO_BOXES)
    assert data["services"]["web-app"]["env"]["clear"]["API_URL"] == "http://100.64.0.2:8080"
    assert data["accessories"]["api"]["expose"] == "tailnet"
    assert data["accessories"]["api"]["port"] == "8080:8080"


def test_the_mode_of_the_target_env_counts(tmp_path: Path) -> None:
    """A public project that is internal in production only."""
    api = app("api", publish=True, port=8080, deploy={
        "production": {"box": "two", "access": {"mode": "internal"}},
    })
    (line,) = problems(tmp_path, _consumer("one"), api, boxes=TWO_BOXES)
    assert "access.mode internal in production" in line


# ── P2-23: variable collisions ───────────────────────────────────────────────

API = {"port": 4000, "path": "/api"}

#: (document, the paths `bay toml validate` reports; an empty set when the file is right).
COLLISIONS = [
    pytest.param(
        app(secrets=["FOO"], services={"api": {**API, "env": {"FOO": "x"}}}),
        {"services.api.env.FOO"}, id="secret-and-service-env",
    ),
    pytest.param(
        app(env={"API_URL": "x"}, services={"api": API}), {"services.api"}, id="env-and-sibling",
    ),
    pytest.param(
        app(env={"DATABASE_URL": "x"}, needs=["postgres"]), {"needs[0]"}, id="env-and-postgres",
    ),
    pytest.param(
        app(env={"DB_HOST": "x"}, needs={"postgres": {}}), {"needs.postgres"},
        id="env-and-postgres-host",
    ),
    pytest.param(
        app(secrets=["REDIS_URL"], needs={"redis": {}}), {"needs.redis"}, id="secret-and-redis",
    ),
    pytest.param(
        app(needs={"redis": {}, "postgres": {"env": "REDIS_URL"}}), {"needs.redis"},
        id="two-needs",
    ),
    pytest.param(
        app(needs={"postgres": {"env": "DATABASE_URL"}}), {"needs.postgres.env"},
        id="need-env-repeats-its-own-name",
    ),
    pytest.param(
        app(needs=["postgres"], services={"api": {**API, "secrets": ["DATABASE_URL"]}}),
        {"services.api.secrets"}, id="need-and-service-secret",
    ),
    pytest.param(
        app(env={"DATABASE_URL": "x"}, services={"api": {**API, "needs": ["postgres"]}}),
        {"services.api.needs[0]"}, id="env-and-service-need",
    ),
    pytest.param(
        app(secrets=["FOO"], deploy={"production": {"env": {"FOO": "x"}}}),
        {"deploy.production.env.FOO"}, id="secret-and-deploy-env",
    ),
    pytest.param(
        app(env={"FOO": "x"}, deploy={"production": {"secrets": ["FOO"]}}),
        {"deploy.production.secrets"}, id="env-and-deploy-secret",
    ),
    pytest.param(
        app(fleet_secrets={"FOO": "SHARED"}, services={"api": {**API, "secrets": ["FOO"]}}),
        {"services.api.secrets"}, id="fleet-secret-and-service-secret",
    ),
    pytest.param(
        app(env={"FOO": "x"}, secrets=["FOO"], services={"api": API, "worker": {"image": "x:1"}}),
        {"secrets"}, id="one-collision-in-each-container-is-reported-once",
    ),
    pytest.param(
        app(services={"api": {"inherit": False, "image": "x:1", "env": {"FOO": "x"},
                              "secrets": ["FOO"]}}),
        {"services.api.secrets"}, id="inside-a-service-that-does-not-inherit",
    ),
    # Right: a lower level overrides the same kind.
    pytest.param(
        app(env={"FOO": "x"}, services={"api": {**API, "env": {"FOO": "y"}}},
            deploy={"production": {"env": {"FOO": "z"}}}),
        set(), id="env-over-env",
    ),
    pytest.param(
        app(secrets=["FOO"], services={"api": {**API, "secrets": ["FOO"]}}),
        set(), id="secret-and-secret",
    ),
    pytest.param(
        app(fleet_secrets={"FOO": "A"}, services={"api": {**API, "fleet_secrets": {"FOO": "B"}}}),
        set(), id="fleet-secret-over-fleet-secret",
    ),
    pytest.param(
        app(secrets=["FOO"], deploy={"production": {"secrets": ["BAR"], "env": {"FOO": "x"}}}),
        set(), id="deploy-secrets-replace-the-list",
    ),
    pytest.param(
        app(secrets=["FOO"], needs=["postgres"],
            services={"side": {"inherit": False, "image": "x:1",
                               "env": {"FOO": "x", "DATABASE_URL": "y"}}}),
        set(), id="inherit-false-reads-only-its-own-level",
    ),
    pytest.param(
        app(needs={"postgres": {"env": "FOO"}},
            services={"api": {**API, "env": {"FOO": "x"}, "needs": {"postgres": {"env": "BAR"}}}}),
        set(), id="service-need-replaces-the-project-need",
    ),
    pytest.param(
        app(port=None, access={"mode": "internal"}, env={"WEB_URL": "x"},
            services={"worker": {"image": "x:1"}}),
        set(), id="no-port-no-sibling-url",
    ),
]


@pytest.mark.parametrize(("doc", "paths"), COLLISIONS)
def test_validate_and_compile_agree_on_variable_collisions(
    tmp_path: Path, doc: dict[str, Any], paths: set[str]
) -> None:
    violations = bay_toml.validate(doc)
    assert {v.path for v in violations} == paths, [str(v) for v in violations]
    assert len(violations) == len(paths), "a collision is reported one time"

    lines = problems(tmp_path, doc, resources={"postgres": POSTGRES, "redis": REDIS}, valid=False)
    assert all("is set by both" in line for line in lines), lines
    assert bool(lines) == bool(paths), lines


def test_a_collision_in_one_env_only() -> None:
    """`port` in one env makes the sibling URL there, so the clash is there too."""
    base = app(port=None, access={"mode": "internal"}, services={"worker": {"image": "x:1"}},
               deploy={"production": {"port": 80}, "staging": {"env": {"WEB_URL": "x"}}})
    assert bay_toml.validate(base) == []
    base["deploy"]["staging"]["port"] = 80
    (violation,) = bay_toml.validate(base)
    assert violation.path == "services.worker"
    assert "deploy.staging.env" in violation.message


def test_a_collision_message_names_both_places() -> None:
    (one,) = bay_toml.validate(app(secrets=["FOO"], services={"api": {**API, "env": {"FOO": "x"}}}))
    assert one.message == "FOO is also set in secrets"
    (two,) = bay_toml.validate(app(env={"DB_HOST": "x"}, needs={"postgres": {}}))
    assert "DB_HOST" in two.message and "set in env" in two.message
    (three,) = bay_toml.validate(
        app(needs={"postgres": {}}, deploy={"production": {"env": {"DB_HOST": "x"}}})
    )
    assert three.path == "deploy.production.env.DB_HOST"
    assert "needs.postgres" in three.message


# ── P2-24: host ports ────────────────────────────────────────────────────────


def test_two_projects_cannot_publish_one_port_on_one_box(tmp_path: Path) -> None:
    (line,) = problems(tmp_path, app("alpha", expose="loopback"), app("beta", expose="loopback"))
    assert line.startswith("box main: port 3000 on 127.0.0.1 is published by both ")
    assert "alpha (production) main container" in line
    assert "beta (production) main container" in line


def test_one_port_on_two_boxes_or_two_addresses_is_right(tmp_path: Path) -> None:
    alpha = app("alpha", expose="loopback", deploy={"production": {"box": "one"}})
    beta = app("beta", expose="loopback", deploy={"production": {"box": "two"}})
    assert problems(tmp_path, alpha, beta, boxes=TWO_BOXES) == []
    # 127.0.0.1 and the tailnet address are two addresses.
    assert problems(tmp_path, app("alpha", expose="loopback"), app("beta", expose="tailnet")) == []


def test_a_service_and_a_resource_cannot_publish_one_port(tmp_path: Path) -> None:
    doc = app(services={"db": {"image": "postgres:16", "port": 5432, "expose": "loopback"}})
    resources = {"postgres": {**POSTGRES, "expose": "loopback"}}
    (line,) = problems(tmp_path, doc, resources=resources)
    assert "resource postgres in bay.fleet.toml" in line and "shop (production) service db" in line


def test_boxes_that_share_a_group_share_their_containers(tmp_path: Path) -> None:
    """A container runs on every box of its group, whatever box the project names."""
    boxes = {n: {"env": "production", "group": "eu"} for n in ("one", "two")}
    docs = [app(n, expose="loopback", deploy={"production": {"box": b}})
            for n, b in (("alpha", "one"), ("beta", "two"))]
    assert len(problems(tmp_path, *docs, boxes=boxes)) == 2


def test_a_port_that_a_need_publishes_counts(tmp_path: Path) -> None:
    """The need of a project on another box publishes `api` on the tailnet address."""
    api = app("api", publish=True, port=8080, deploy={"production": {"box": "two"}})
    other = app("other", port=8080, expose="tailnet", deploy={"production": {"box": "two"}})
    (line,) = problems(tmp_path, _consumer("one"), api, other, boxes=TWO_BOXES)
    assert line.startswith("box two: port 8080 on the tailnet address is published by both ")
    assert "api (production) main container (a project on another box needs it)" in line
    # Without the need nothing publishes it.
    assert problems(tmp_path, api, other, boxes=TWO_BOXES) == []


def test_replicas_do_not_clash_with_themselves(tmp_path: Path) -> None:
    assert problems(tmp_path, app(expose="loopback", replicas=3)) == []


def test_two_envs_on_one_box_clash(tmp_path: Path) -> None:
    doc = app(expose="loopback", deploy={
        "production": {}, "staging": {"domain": "staging.example.com"},
    })
    (line,) = problems(tmp_path, doc)
    assert "shop (production) main container" in line and "shop (staging) main container" in line
    doc["deploy"]["staging"]["port"] = 3001
    assert problems(tmp_path, doc) == []


def test_a_wildcard_bind_clashes_with_each_address() -> None:
    """The compiler never writes 0.0.0.0 today; the rule must hold when it does."""
    for one, two in itertools.combinations(("127.0.0.1", "the tailnet address", "0.0.0.0"), 2):
        assert compiler._binds_clash(one, two) is ("0.0.0.0" in (one, two))
    assert compiler._published({"ports": {"internal": 80, "expose": "host"}}) == ("0.0.0.0", 80)


# ── P2-25: values that only the deploy refused ───────────────────────────────


@pytest.mark.parametrize("value", ["x {# hidden #} y", "{#abc", "{{ x }}", "{% if %}", "${X}"])
def test_a_template_start_is_refused(value: str) -> None:
    (violation,) = bay_toml.validate(app(env={"X": value}))
    assert violation.path == "env.X" and "templating" in violation.message


@pytest.mark.parametrize("value", ["a # b", "{ #x }", "#{x}", "{}", "50%"])
def test_text_that_only_looks_like_a_template_passes(value: str) -> None:
    assert bay_toml.validate(app(env={"X": value})) == []


PATHS = {
    "/api": True, "/api/v1.2/x_y~z": True, "/a%20b+c*": True, "/": True,
    "/a b": False, "/a`b": False, "/a$b": False, "/a\n": False, "/a\\b": False, "api": False,
    "/a?b": False, '/a"b': False,
}


@pytest.mark.parametrize(("path", "good"), PATHS.items())
def test_validate_and_bay_validate_agree_on_a_route(path: str, good: bool) -> None:
    from bay_cli.commands import validate as v

    # Its regex has `$`, which accepts a final line break: fullmatch is the strict form.
    assert bool(v._ROUTE_RE.fullmatch(path)) is good
    doc = app(access={"mode": "public", "locked": [path]})
    assert {x.path for x in bay_toml.validate(doc)} == (set() if good else {"access.locked[0]"})
    if path != "/":  # a service path of / has its own rule
        doc = app(services={"api": {"path": path, "port": 1}})
        paths = {x.path for x in bay_toml.validate(doc)}
        assert paths == (set() if good else {"services.api.path"})


@pytest.mark.parametrize(("health", "good"), [
    ("/healthz", True), ("/health?full=1", True), ("none", True), ("/", True),
    ("/a b", False), ("/a`b", False), ("/a\n", False), ("none\n", False),
])
def test_health_holds_no_space_backtick_or_line_break(health: str, good: bool) -> None:
    paths = {v.path for v in bay_toml.validate(app(health=health))}
    assert paths == (set() if good else {"health"})


@pytest.mark.parametrize("value", ["a\nb", "a\n", "a\rb", "-----BEGIN KEY-----\r\nabc\r\n"])
def test_a_line_break_in_env_is_refused_like_the_env_file_does(value: str) -> None:
    spec = importlib.util.spec_from_file_location(
        "_p2_c_filters", ROOT / "filter_plugins" / "bay_filters.py"
    )
    filters = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(filters)
    with pytest.raises(ValueError, match="newline"):
        filters.bay_env_value(value)
    doc = app(
        env={"A": value},
        services={"api": {**API, "env": {"B": value}}},
        deploy={"production": {"env": {"C": value}}},
    )
    violations = bay_toml.validate(doc)
    assert {v.path for v in violations} == {
        "env.A", "services.api.env.B", "deploy.production.env.C",
    }
    assert all("line break" in v.message for v in violations)


@pytest.mark.parametrize(("doc", "path"), [
    (app("shop\n"), "name"),
    (app(image="nginx:1\n"), "image"),
    (app(memory="1g\n"), "memory"),
    (app(deploy={"production": {"domain": "app.example.com\n"}}), "deploy.production.domain"),
])
def test_a_final_line_break_does_not_pass_a_pattern(doc: dict[str, Any], path: str) -> None:
    """Python's `$` also matches before a final line break."""
    assert path in {v.path for v in bay_toml.validate(doc)}


def test_the_fleet_file_has_the_same_strict_end() -> None:
    fleet = {"name": "acme", "default_box": "main", "boxes": ONE_BOX}
    assert validate_fleet({**fleet, "default_domain": "example.com"}) == []
    (violation,) = validate_fleet({**fleet, "default_domain": "example.com\n"})
    assert violation.path == "default_domain"


def _bay_validate(data: dict[str, Any]) -> list[str]:
    """What the name checks of `bay validate` say about a compiled file."""
    from bay_cli.commands import validate as v

    result = v.ValidationResult()
    v._validate_services_schema(ROOT, {"group_vars/all/services.yml": data}, result)
    v._validate_identifier_safety(data, result)
    v._validate_reserved_names(data, result)
    return list(result.failed)


LONG = "a" * 64
#: (document, does it compile, a part of the error).
NAMES = [
    pytest.param(app("open-vpn"), "must not end in -vpn", id="vpn"),
    pytest.param(app("gov-public"), "must not end in -public", id="public"),
    pytest.param(app("my-health"), "must not end in -health", id="health"),
    pytest.param(app("my-tailnet"), "must not end in -tailnet", id="tailnet"),
    pytest.param(app("press-release"), "must not end in -release", id="release"),
    pytest.param(app(services={"x-vpn": API}), "rename the service x-vpn", id="service-vpn"),
    pytest.param(
        app(deploy={"public": {}}), "rename the environment public", id="environment-public",
    ),
    pytest.param(app(LONG), "is longer than 63 characters", id="long"),
    pytest.param(app("3d-viewer", needs=["postgres"]), "3d_viewer is not a name", id="sql-digit"),
    pytest.param(app("3d-viewer"), None, id="digit-without-postgres"),
    pytest.param(app("new-shop"), None, id="new-is-only-an-ending"),
    pytest.param(internal("open-vpn"), None, id="an-internal-container-has-no-router"),
    pytest.param(app("vpn"), None, id="a-bare-word"),
]


@pytest.mark.parametrize(("doc", "error"), NAMES)
def test_compile_and_bay_validate_agree_on_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, doc: dict[str, Any], error: str | None
) -> None:
    resources = {"postgres": POSTGRES}
    lines = problems(tmp_path, doc, resources=resources)
    if error is None:
        assert lines == []
    else:
        assert len(lines) == 1 and error in lines[0], lines
    # The same file, compiled without the new checks, against `bay validate`.
    monkeypatch.setattr(compiler._Compiler, "_check_name", lambda *a, **k: None)
    monkeypatch.setattr(compiler._Compiler, "_check_routed_name", lambda *a, **k: None)
    monkeypatch.setattr(compiler._Compiler, "_check_db_name", lambda *a, **k: None)
    assert bool(_bay_validate(compiled(tmp_path, doc, resources=resources))) is (error is not None)


@pytest.mark.parametrize("name", ["traefik", "watchtower", "headscale", "zot", "bay-webhook"])
def test_a_container_of_bay_itself_is_not_a_project(tmp_path: Path, name: str) -> None:
    (line,) = problems(tmp_path, app(name))
    assert f"container name {name} " in line and "Bay itself" in line
    assert f"rename the project {name}" in line and "adopted.containers" in line


def test_an_adopted_name_is_kept(tmp_path: Path) -> None:
    adopted = LockEnv(containers={"web": "watchtower"}, database="3d", role="3d")
    data = compiled(tmp_path, app("3d-viewer", needs=["postgres"]),
                    resources={"postgres": POSTGRES}, locks={"3d-viewer": {"production": adopted}})
    assert data["services"]["watchtower"]["database"]["name"] == "3d"
    routed = LockEnv(containers={"web": "open-vpn"})
    assert problems(tmp_path, app(), locks={"shop": {"production": routed}}) == []


def test_a_bad_database_name_is_reported_once_with_the_fix(tmp_path: Path) -> None:
    doc = app("3d-viewer", needs=["postgres"], services={"api": API})
    (line,) = problems(tmp_path, doc, resources={"postgres": POSTGRES})
    assert line.startswith("3d-viewer (production): needs.postgres: 3d_viewer is not a name")
    assert "rename the project" in line and "adopted.database" in line


def test_an_unbalanced_quote_in_a_pitr_command_is_a_violation(tmp_path: Path) -> None:
    """D-02: it stopped the plan of each project with a traceback."""
    doc = app(services={"db": {
        "image": "postgres:16", "port": 5432, "inherit": False, "command": "postgres -c 'x=1",
        "backup": {"method": "pg_dump", "pitr": "7d"},
    }})
    (violation,) = bay_toml.validate(doc)
    assert violation.path == "services.db.command" and "quote" in violation.message


# ── P3-13: an open path that covers a locked one ─────────────────────────────


def _access(mode: str, open_: list[str], locked: list[str]) -> dict[str, Any]:
    return app(access={"mode": mode, "open": open_, "locked": locked})


@pytest.mark.parametrize(("open_", "locked"), [
    ("/api", "/api/admin"),
    ("/api/", "/api/admin"),
    ("/api", "/API/Admin"),  # locked ignores case
    ("/api", "/api/"),
    ("/api/v1", "/api/v1/x/y"),
])
def test_an_open_path_must_not_cover_a_locked_one(tmp_path: Path, open_: str, locked: str) -> None:
    (line,) = problems(tmp_path, _access("tailnet", [open_], [locked]))
    assert line.startswith("shop (production): access.locked: ")
    assert f"{locked} " in line and f"{open_} " in line and "narrower" in line


@pytest.mark.parametrize(("open_", "locked"), [
    ("/api", "/admin"),
    ("/api", "/api-admin"),  # a path matches on a / boundary
    ("/api/public", "/api"),  # the narrower open path is on purpose
])
def test_open_and_locked_paths_that_do_not_cover(tmp_path: Path, open_: str, locked: str) -> None:
    data = compiled(tmp_path, _access("tailnet", [open_], [locked]))
    assert data["services"]["shop"]["public_routes"] == [open_]


def test_a_public_project_may_lock_below_an_open_path(tmp_path: Path) -> None:
    data = compiled(tmp_path, _access("public", ["/api"], ["/api/admin"]))
    assert data["services"]["shop"]["vpn_routes"] == ["/api/admin"]


def test_an_env_that_overrides_the_mode_is_checked(tmp_path: Path) -> None:
    doc = _access("public", ["/api"], ["/api/admin"])
    doc["deploy"] = {"production": {}, "staging": {
        "domain": "staging.example.com", "access": {"mode": "tailnet"},
    }}
    (line,) = problems(tmp_path, doc)
    assert line.startswith("shop (staging): access.locked: ")


def test_a_service_is_checked_with_its_own_paths(tmp_path: Path) -> None:
    doc = app(services={"api": {**API, "access": {
        "mode": "tailnet", "open": ["/api"], "locked": ["/api/admin"],
    }}})
    (line,) = problems(tmp_path, doc)
    assert line.startswith("shop (production): services.api.access.locked: ")


def test_an_open_root_is_refused_where_bay_validate_refuses_it(tmp_path: Path) -> None:
    (line,) = problems(tmp_path, _access("tailnet", ["/"], ["/admin"]))
    assert line.startswith("shop (production): access.open: / ")
    assert 'mode = "public"' in line
    assert problems(tmp_path, _access("public", ["/"], ["/admin"])) == []
