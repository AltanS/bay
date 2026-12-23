"""Routing and compose regressions (P3-10, 11, 12, 17b, 20, 36, 40, 41, 42, 43).

The role expressions run in one real ansible-playbook (`outcome`): the tasks
are lifted from the task files, each scenario is an inventory host, and a host
that gets past them writes a result file. No Docker daemon is used. Names are
neutral: shop, blog, example.com.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

import pytest
import test_compile as compile_helpers
import yaml
from helpers import make_ansible_env

ROOT = Path(__file__).resolve().parent.parent
ROLES = ROOT / "roles"
STACK_TEMPLATES = ROLES / "deploy_stack" / "templates"
BUILD_SPECS = ROLES / "container_lifecycle" / "tasks" / "build_specs.yml"
sys.path.insert(0, str(ROOT / "filter_plugins"))

import bay_filters as bf  # noqa: E402

from bay_cli.healthcheck import _path_covered_by_public_routes  # noqa: E402

SVC = {"access": "vpn", "domains": ["a.example.com"], "ports": {"internal": 80}}
LIMITS = {
    "rate_limit": {"average": 100, "burst": 50, "period": "1s"},
    "in_flight_req": {"amount": 7},
}


def _tasks(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every task of a task file, blocks flattened."""
    flat: list[dict[str, Any]] = []
    for task in items:
        flat.append(task)
        for key in ("block", "rescue", "always"):
            flat += _tasks(task.get(key, []))
    return flat


def _lift(role: str, file: str, *names: str) -> list[dict[str, Any]]:
    tasks = _tasks(yaml.safe_load((ROLES / role / "tasks" / file).read_text()))
    return [next(t for t in tasks if t.get("name") == name) for name in names]


def _render_service(svc: dict[str, Any]) -> list[str]:
    """The labels of _service.j2 (the compose file, documentation only)."""
    env = make_ansible_env(STACK_TEMPLATES)
    env.filters["regex_replace"] = lambda v, p, r: re.sub(p, r, v)
    env.filters["bay_prefix_volumes"] = bf.bay_prefix_volumes
    env.filters["hash"] = lambda v, _: v
    env.globals["lookup"] = lambda *_: ""
    text = env.from_string(
        "{% import '_macros.j2' as macros with context %}services:\n{% include '_service.j2' %}"
    ).render(
        name="app", svc=svc, stack_name="bay", stack_dir="/opt/bay", link_targets=[],
        traefik_docker_network="services", log_rotation_defaults=False,
        traefik_security_headers_enabled=True, traefik_compress_enabled=True,
        traefik_error_pages_enabled=False,
    )
    return yaml.safe_load(text)["services"]["app"]["labels"]


# ── P3-10: `open` stops at a segment boundary ────────────────────────────


def _matches(rule: str, host: str, path: str) -> bool:
    """Evaluate the Host/Path/PathPrefix subset of Traefik's rule grammar."""
    expr = re.sub(r"Host\(`([^`]*)`\)", lambda m: str(m[1] == host), rule)
    expr = re.sub(r"PathPrefix\(`([^`]*)`\)", lambda m: str(path.startswith(m[1])), expr)
    expr = re.sub(r"Path\(`([^`]*)`\)", lambda m: str(path == m[1]), expr)
    expr = expr.replace("||", " or ").replace("&&", " and ")
    assert re.fullmatch(r"(?:True|False|and|or|[() ])+", expr), expr
    return bool(eval(expr))  # noqa: S307 - only True/False/and/or/parentheses, checked above


@pytest.mark.parametrize("domains", [["a.example.com"], ["a.example.com", "b.example.com"]])
def test_open_path_does_not_open_its_neighbours(domains: list[str]) -> None:
    svc = {**SVC, "domains": domains, "public_routes": ["/api", "/hook"]}
    rule = bf.bay_traefik_labels(svc, "app", {})["traefik.http.routers.app-public.rule"]
    want = {
        "/api": True, "/api/": True, "/api/x": True, "/hook": True, "/hook/1": True,
        "/api-admin": False, "/apikeys": False, "/hooks": False, "/API": False, "/": False,
    }
    for path, is_open in want.items():
        for host in domains:
            assert _matches(rule, host, path) is is_open, (host, path)
        assert not _matches(rule, "other.example.com", path)
        assert bf._path_under(path, svc["public_routes"]) is is_open
        assert _path_covered_by_public_routes(path, svc["public_routes"]) is is_open


def test_open_path_with_a_trailing_slash_or_a_parent_path() -> None:
    def rule(**extra: Any) -> str:
        labels = bf.bay_traefik_labels({**SVC, **extra}, "app", {})
        return labels["traefik.http.routers.app-public.rule"]

    slash = rule(public_routes=["/api/"])
    assert slash == "Host(`a.example.com`) && (PathPrefix(`/api/`))"
    assert not _matches(slash, "a.example.com", "/api")
    assert rule(public_routes=["/"]) == "Host(`a.example.com`) && (PathPrefix(`/`))"
    # A path-routed service opens a path below its own, on the same boundary.
    nested = rule(path="/v1", public_routes=["/v1/hook"])
    assert _matches(nested, "a.example.com", "/v1/hook/x")
    assert not _matches(nested, "a.example.com", "/v1/hook-admin")


def test_locked_stays_a_wide_prefix() -> None:
    labels = bf.bay_traefik_labels({**SVC, "access": "public", "vpn_routes": ["/admin"]}, "app", {})
    assert labels["traefik.http.routers.app-vpn.rule"].endswith("(PathRegexp(`(?i)^/admin`))")


def test_compose_template_has_the_same_rule() -> None:
    svc = {**SVC, "public_routes": ["/api", "/x/", "/"]}
    key = "traefik.http.routers.app-public.rule"
    assert f"{key}={bf.bay_traefik_labels(svc, 'app', {})[key]}" in _render_service(svc)


# ── P3-11: limits count per client address ───────────────────────────────


def test_limits_are_per_client_address() -> None:
    """Checked on a live Traefik v3.6 with two clients.

    rateLimit without a sourceCriterion groups by remote address, and depth=1
    puts all clients in one bucket. inFlightReq without one groups by request
    host, again one count for all, so it must say depth=0 (remote address).
    """
    mw = "traefik.http.middlewares.app-"
    want = {
        f"{mw}ratelimit.ratelimit.average": "100",
        f"{mw}ratelimit.ratelimit.burst": "50",
        f"{mw}ratelimit.ratelimit.period": "1s",
        f"{mw}inflightreq.inflightreq.amount": "7",
        f"{mw}inflightreq.inflightreq.sourceCriterion.ipStrategy.depth": "0",
    }
    svc = {**SVC, "middleware": LIMITS}
    labels = bf.bay_traefik_labels(svc, "app", {})
    assert {k: v for k, v in labels.items() if k.startswith(mw)} == want
    rendered = [x for x in _render_service(svc) if x.startswith(mw)]
    assert sorted(rendered) == sorted(f"{k}={v}" for k, v in want.items())


def test_webhook_rate_limit_has_no_source_criterion() -> None:
    for path in (BUILD_SPECS, STACK_TEMPLATES / "_webhook_receiver.j2"):
        text = path.read_text()
        assert "sourceCriterion" not in text
        for key in ("average", "burst", "period"):
            assert f"middlewares.bay-webhook-ratelimit.ratelimit.{key}" in text


# ── P3-17b: a job reads the same env values as its main container ────────


def _env() -> Any:
    env = make_ansible_env(STACK_TEMPLATES)
    env.filters["bay_prefix_volumes"] = bf.bay_prefix_volumes
    env.filters["bay_env_value"] = bf.bay_env_value
    return env


def _job_script(tmp_path: Path) -> Path:
    text = _env().get_template("bay-job.sh.j2").render(
        ansible_managed="managed", job_name="shop-job-x", job={"of": "shop", "command": "run"},
        job_main={"env": {"clear": {}}}, job_memory="", stack_dir=str(tmp_path), stack_name="bay",
    )
    path = tmp_path / "job.sh"
    path.write_text(text)
    return path


def _run_job(tmp_path: Path) -> subprocess.CompletedProcess[str]:
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(
        '#!/usr/bin/env bash\n[ "$1" = inspect ] && { echo img:1; exit; }\n'
        'while [ $# -gt 0 ]; do [ "$1" = --env-file ] && cat "$2"; shift; done\n'
    )
    fake.chmod(0o755)
    bash = shutil.which("bash")
    assert bash
    return subprocess.run(
        [bash, str(_job_script(tmp_path))], capture_output=True, text=True, timeout=30,
        env={**os.environ, "PATH": f"{fake.parent}:{os.environ['PATH']}"},
    )


def test_job_env_file_has_single_dollars(tmp_path: Path) -> None:
    values = {"A": "x$y", "B": "a$$b", "C": "$", "D": "plain", "E": "it's $(id) `x`"}
    (tmp_path / "env").mkdir()
    (tmp_path / "env" / "shop.env").write_text(
        _env().get_template("env.j2").render(
            ansible_managed="managed", env_service_name="shop", env_clear=values)
    )
    proc = _run_job(tmp_path)
    assert proc.returncode == 0, proc.stderr
    got = dict(x.split("=", 1) for x in proc.stdout.splitlines() if x and x[0] != "#")
    assert got == values


def test_job_without_its_env_file_fails(tmp_path: Path) -> None:
    """docker cannot see that `sed` found no file; it would run with no env."""
    proc = _run_job(tmp_path)
    assert proc.returncode == 1
    assert "cannot read" in proc.stderr


# ── P3-36: the slug is one path segment ──────────────────────────────────


def test_slug_replaces_only_the_slash() -> None:
    repo = "https://github.com/acme/shop.git"
    assert re.fullmatch(r"shop-release-v1-[0-9a-f]{8}", bf.bay_repo_slug(repo, "release/v1"))
    assert bf.bay_repo_slug(repo, "a/b") != bf.bay_repo_slug(repo, "a-b")
    # Fixed values: another slug would make every box clone again.
    assert bf.bay_repo_slug(repo, "main") == "shop-main-d4ed990e"
    assert bf.bay_repo_slug(repo, "v1.2_X") == "shop-v1.2_X-f4d5a7e5"


# ── P3-41: DATABASE_URL survives any password ────────────────────────────


@pytest.mark.parametrize("password", ["pa/ss", "a+b=c", "p@ss:w", "100%/x?#$1", "simple123"])
def test_database_url_round_trip(password: str) -> None:
    text = _env().get_template("env.j2").render(
        ansible_managed="managed", env_service_name="shop",
        env_database={"accessory": "postgres", "user": "us/er"},
        secrets={"US/ER_POSTGRES_PASSWORD": password},
    )
    url = next(x for x in text.splitlines() if x.startswith("DATABASE_URL="))[13:]
    parts = urlsplit(url)
    assert (parts.hostname, parts.port, parts.path) == ("postgres", 5432, "/shop")
    assert (unquote(parts.username or ""), unquote(parts.password or "")) == ("us/er", password)


def test_simple_database_url_is_unchanged() -> None:
    text = _env().get_template("env.j2").render(
        ansible_managed="managed", env_service_name="shop",
        env_database={"accessory": "postgres"}, secrets={"SHOP_POSTGRES_PASSWORD": "simple123"},
    )
    assert "DATABASE_URL=postgres://shop:simple123@postgres:5432/shop\n" in text


# ── P3-59 (with P3-42): the region map knows the fleet default ───────────


def test_image_region_map_uses_the_default_strategy() -> None:
    services = {
        "shop": {"image": "r/shop:1", "build": {"repo": "x"}, "regions": ["eu"]},
        "blog": {"image": "r/blog:1", "build": {"strategy": "local"}, "regions": ["eu"]},
        "docs": {"image": "r/docs:1", "build": {"strategy": "push"}, "regions": ["na"]},
    }
    names = list(services)
    assert bf.bay_image_region_map(services, names) == {"r/docs:1": ["na"]}
    assert bf.bay_image_region_map(services, names, "remote") == {
        "r/docs:1": ["na"], "r/shop:1": ["eu"],
    }


# ── The role tasks, in one real ansible-playbook run ─────────────────────

ROUTES = {
    "notes": {"domains": ["n.example.com"], "upstream": "http://nas:1", "identity_inject": True},
    "nas": {"domains": ["s.example.com"], "upstream": "http://nas:2"},
}
PLAIN = {"nas": ROUTES["nas"], "off": {**ROUTES["notes"], "identity_inject": False}}
IDENTITY = {
    # name: (routes, sidecar on, DNS challenge on, passes)
    "id-both": (ROUTES, True, True, True),
    "id-mismatch": (ROUTES, False, True, False),
    "id-sidecar-only": (PLAIN, True, True, True),
    "id-neither": (PLAIN, False, True, True),
    "id-renders-no-route": (ROUTES, False, False, True),
}

BOTH_KEYS = {"image": "r/x:1", "build": {"repo": "x"}}
STRATEGY = {
    # name: (own strategy, fleet default, passes with build and image)
    "st-default-remote": (None, "remote", True),
    "st-default-push": (None, "push", True),
    "st-default-local": (None, "local", False),
    "st-no-default": (None, None, False),
    "st-local-wins": ("local", "remote", False),
    "st-registry": ("registry", None, True),
}

PULL_SERVICES = {
    "own-remote": {"image": "r/own-remote", "build": {"strategy": "remote"}},
    "own-push": {"image": "r/own-push", "build": {"strategy": "push"}},
    "own-local": {"image": "r/own-local", "build": {"strategy": "local"}},
    "registry": {"image": "r/registry", "build": {"strategy": "registry"}},
    "unset": {"image": "r/unset", "build": {"repo": "x"}},
    "shares-unset": {"image": "r/unset"},
    "no-image": {"build": {"repo": "x"}},
    "plain": {"image": "r/plain"},
}
ALWAYS_PULLED = {"r/own-local", "r/registry", "r/plain", "r/db"}

HC = {"test": ["CMD", "true"]}
HEALTH = {
    "none": HC,
    "timeout": {**HC, "timeout": "5s"},
    "start": {**HC, "start_period": "2m"},
    "both": {**HC, "timeout": "5s", "start_period": "2m", "interval": "3s", "retries": 9},
}


def _compiled_services(root: Path, strategy: str) -> dict[str, Any]:
    """Real `bay compile` output of the fixture fleet with one build strategy."""
    shutil.copytree(compile_helpers.FIXTURE, root)
    compile_helpers.edit(
        root, compile_helpers.SHOP,
        'strategy = "remote"\nmemory', f'strategy = "{strategy}"\nmemory',
    )
    return yaml.safe_load(compile_helpers.compiled(root).body())["services"]


def _hosts(tmp: Path) -> dict[str, dict[str, dict[str, Any]]]:
    base = {"bay_reconciler_plan_only": True}
    build = {
        name: {"active_services": {"x": {**BOTH_KEYS, "build": {
            "repo": "x", **({"strategy": own} if own else {})}}},
            **({"git_deploy_build_strategy": default} if default else {})}
        for name, (own, default, _) in STRATEGY.items()
    }
    for strategy in ("local", "remote", "registry"):
        build[f"st-compiled-{strategy}"] = {
            "active_services": _compiled_services(tmp / f"fleet-{strategy}", strategy)}
    owners = {
        "active_services": {
            "shop": {"config_files": ["shared.yml", "shop.yml"]},
            "blog": {"config_files": ["shared.yml", "blog.yml"]},
            "plain": {},
        },
        "active_accessories": {"db": {"config_files": ["shared.yml", "shop.yml"]}},
    }
    pull = {
        "active_services": PULL_SERVICES, "services": PULL_SERVICES,
        "active_accessories": {"db": {"image": "r/db"}},
    }
    groups = {
        "identity": {
            name: {"tailnet_proxies": routes, "tailnet_identity_enabled": sidecar,
                   "traefik_dns_challenge_enabled": dns}
            for name, (routes, sidecar, dns, _) in IDENTITY.items()
        },
        "strategy": build,
        "owners": {
            f"own-{name}": {**owners, "docker_compose_config_result": {
                "changed": bool(changed),
                "results": [{"item": f, "changed": f in changed}
                            for f in ("shared.yml", "shop.yml", "blog.yml", "shared.yml")]}}
            for name, changed in {
                "shared": ["shared.yml"], "all": ["shared.yml", "shop.yml", "blog.yml"],
                "blog": ["blog.yml"], "none": [],
            }.items()
        },
        "pull": {
            "pull-remote": {**pull, "git_deploy_build_strategy": "remote"},
            "pull-local": {**pull, "git_deploy_build_strategy": "local"},
            "pull-unset": pull,
        },
        "health": {
            f"hc-{name}": {"_accessory_specs": [], "active_accessories": {
                "db": {"image": "r/db", "healthcheck": hc}}, "stack_dir": "/opt/bay"}
            for name, hc in HEALTH.items()
        },
    }
    return {g: {h: {**base, **v} for h, v in hosts.items()} for g, hosts in groups.items()}


@pytest.fixture(scope="module")
def outcome(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    """{host: the value it wrote}. A host that a task stopped is not in it."""
    tmp = tmp_path_factory.mktemp("p3g")
    out = tmp / "out"
    out.mkdir()
    hosts = _hosts(tmp)

    def write(expr: str) -> dict[str, Any]:
        return {"name": "Write the result", "ansible.builtin.copy": {
            "content": "{{ " + expr + " | to_json }}",
            "dest": f"{out}/{{{{ inventory_hostname }}}}", "mode": "0600"}}

    # Restart: the lifted loop and `when`, with a recorder for the module.
    owner_map, restart = _lift(
        "deploy_stack", "main.yml",
        "Build config file to container mapping", "Restart containers with changed config files")
    del restart["community.docker.docker_container"]
    restart["ansible.builtin.debug"] = {"msg": "restart"}
    restart["register"] = "_restarts"
    collect, pull = _lift(
        "build_image", "main.yml", "Collect images produced by remote builds", "Pull images")
    plays = {
        "identity": [*_lift("traefik", "main.yml",
                            "Refuse identity_inject without the tailnet-identity sidecar"),
                     write("true")],
        "strategy": [*_lift("deploy_stack", "validate.yml",
                            "Validate build/image mutual exclusivity"), write("true")],
        "owners": [owner_map, restart,
                   write("_restarts.results | default([]) | rejectattr('skipped', 'defined')"
                         " | map(attribute='item') | list")],
        "pull": [collect, {**write("_pull_images"), "vars": pull["vars"]}],
        "health": [*_lift("container_lifecycle", "build_specs.yml",
                          "Build accessory container specs"), write("_accessory_specs[0]")],
    }
    (tmp / "inventory.yml").write_text(yaml.safe_dump(
        {"all": {"vars": {"ansible_connection": "local",
                          "ansible_python_interpreter": sys.executable},
                 "children": {g: {"hosts": h} for g, h in hosts.items()}}}))
    (tmp / "play.yml").write_text(yaml.safe_dump(
        [{"hosts": g, "gather_facts": False, "tasks": tasks} for g, tasks in plays.items()]))
    (tmp / "ansible.cfg").write_text("[defaults]\nforks = 8\n")
    proc = subprocess.run(
        [sys.executable, "-m", "ansible.cli.playbook", "-i", str(tmp / "inventory.yml"),
         str(tmp / "play.yml")],
        cwd=tmp, capture_output=True, text=True, timeout=180,
        env={**os.environ, "ANSIBLE_CONFIG": str(tmp / "ansible.cfg"), "ANSIBLE_NOCOLOR": "1",
             "ANSIBLE_FILTER_PLUGINS": str(ROOT / "filter_plugins")},
    )
    results = {p.name: json.loads(p.read_text()) for p in out.iterdir()}
    # A template error must not read as "refused": each host that stopped did
    # so on one of the two guards under test.
    want_stop = {n for n, v in IDENTITY.items() if not v[-1]}
    want_stop |= {n for n, v in STRATEGY.items() if not v[-1]}
    every = {h for group in hosts.values() for h in group}
    assert every - set(results) == want_stop, proc.stdout[-6000:] + proc.stderr[-2000:]
    results["stdout"] = proc.stdout
    return results


def test_identity_inject_needs_the_sidecar(outcome: dict[str, Any]) -> None:
    passed = {name for name in IDENTITY if name in outcome}
    assert passed == {name for name, (*_, ok) in IDENTITY.items() if ok}
    message = " ".join(outcome["stdout"].split())
    assert "Tailnet route(s) notes set identity_inject" in message
    assert "Set tailnet_identity_enabled: true" in message


def test_identity_guard_runs_before_the_render_with_its_conditions() -> None:
    tasks = yaml.safe_load((ROLES / "traefik" / "tasks" / "main.yml").read_text())
    names = [t["name"] for t in tasks]
    guard = names.index("Refuse identity_inject without the tailnet-identity sidecar")
    render = names.index("Render tailnet-proxy dynamic routes (remote tailnet upstreams)")
    assert guard < render
    assert tasks[guard]["when"] == tasks[render]["when"]


def test_build_with_image_follows_the_resolved_strategy(outcome: dict[str, Any]) -> None:
    passed = {name for name in outcome if name.startswith("st-")}
    assert passed == {name for name, (*_, ok) in STRATEGY.items() if ok} | {
        "st-compiled-local", "st-compiled-remote", "st-compiled-registry",
    }


def test_compiled_registry_build_has_both_keys(tmp_path: Path) -> None:
    """Control: this is the output the role refused."""
    shop = _compiled_services(tmp_path / "fleet", "registry")["shop"]
    assert shop["build"]["strategy"] == "registry" and shop["image"]


def test_every_owner_of_a_changed_config_file_restarts(outcome: dict[str, Any]) -> None:
    assert sorted(outcome["own-shared"]) == ["blog", "db", "shop"]
    assert sorted(outcome["own-all"]) == ["blog", "db", "shop"], "once each"
    assert outcome["own-blog"] == ["blog"]
    assert outcome["own-none"] == []


def test_pull_skips_images_that_a_remote_build_makes(outcome: dict[str, Any]) -> None:
    assert set(outcome["pull-remote"]) == ALWAYS_PULLED
    assert set(outcome["pull-local"]) == ALWAYS_PULLED | {"r/unset"}
    assert set(outcome["pull-unset"]) == ALWAYS_PULLED | {"r/unset"}


def test_accessory_health_keys_reach_the_spec(outcome: dict[str, Any]) -> None:
    base = {"test": ["CMD", "true"], "interval": "10s", "retries": 3}
    # No new key without a setting: the config hash must not change.
    assert outcome["hc-none"]["healthcheck"] == base
    assert outcome["hc-timeout"]["healthcheck"] == {**base, "timeout": "5s"}
    assert outcome["hc-start"]["healthcheck"] == {**base, "start_period": "2m"}
    assert outcome["hc-both"]["healthcheck"] == HEALTH["both"]


@pytest.mark.parametrize("name", sorted(HEALTH))
def test_accessory_health_keys_in_the_compose_file(name: str) -> None:
    env = make_ansible_env(STACK_TEMPLATES)
    text = env.from_string(
        "{% import '_macros.j2' as macros with context %}services:\n{% include '_accessory.j2' %}"
    ).render(
        name="db", acc={"image": "r/db", "healthcheck": HEALTH[name]}, stack_name="bay",
        traefik_docker_network="services", link_targets=[], log_rotation_defaults=False,
    )
    got = yaml.safe_load(text)["services"]["db"]["healthcheck"]
    assert got == {"interval": "10s", "retries": 3, **HEALTH[name]}
