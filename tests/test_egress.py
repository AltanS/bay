"""`egress = "public"` in bay.toml: a service that may reach the public internet only.

Why it exists: a headless browser (Steel) renders third-party pages. It must
never reach the tailnet, private ranges, the box, the other containers or the
fleet's own boxes. Bay runs it alone on its own Docker network
(`services-egress-<container>`, bridge `bayeg<8 hex>`), behind an nftables
table that only matches those bridges, and attaches the project's main
container to that network so the app can still call it.

The key travels: bay.toml validator -> compile -> services.yml (accessory
`egress`) -> container_lifecycle egress.yml (networks, firewall) ->
build_specs.yml -> the reconcile bundle -> the SDK create/connect/start, and
the rebuild.sh push path. The rule that matters most: a container WITHOUT
egress is untouched. Its compiled entry, its spec, its config hash, its SDK
call and its plan are the same as before, so the release recreates nothing.
"""

from __future__ import annotations

import copy
import ipaddress
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml
from jinja2 import Environment
from jsonschema import Draft202012Validator

from bay_cli import bay_toml, compiler
from bay_cli.commands.validate import _load_schema
from bay_cli.fleet import load_inputs
from bay_reconcile import ContainerState, plan
from bay_reconcile import egressnet as en
from bay_reconcile.bundle import spec_from_dict
from bay_reconcile.models import ContainerSpec, Recreate
from bay_reconcile.observe import parse_state
from bay_reconcile.planner import REASON_CODES, describe
from bay_reconcile.sdk_client import SdkDockerClient

_REPO_ROOT = Path(__file__).resolve().parent.parent
_ROLE = _REPO_ROOT / "roles" / "container_lifecycle"
_BUILD_SPECS = _ROLE / "tasks" / "build_specs.yml"
_RECONCILE = _ROLE / "tasks" / "reconcile.yml"
_MAIN = _ROLE / "tasks" / "main.yml"
_EGRESS = _ROLE / "tasks" / "egress.yml"
_PRUNE = _ROLE / "tasks" / "egress_prune.yml"
_TEMPLATE_DIR = _ROLE / "templates"
_FIXTURE = _REPO_ROOT / "tests" / "fixtures" / "fleet_min"
_SHOP = Path("checkouts") / "shop" / "bay.toml"

_filter_dir = str(_REPO_ROOT / "filter_plugins")
if _filter_dir not in sys.path:
    sys.path.insert(0, _filter_dir)
_tests_dir = str(_REPO_ROOT / "tests")
if _tests_dir not in sys.path:
    sys.path.insert(0, _tests_dir)

from bay_filters import (  # noqa: E402
    bay_egress_blocked_v4,
    bay_egress_bridge,
    bay_egress_client_networks,
    bay_host_tailnet_services,
    bay_egress_fleet_v4,
    bay_egress_network,
    bay_egress_sidecars,
    bay_prefix_volumes,
    bay_spec_hash,
)

STEEL: dict[str, Any] = {
    "inherit": False,
    "image": "ghcr.io/steel-dev/steel-browser:latest",
    "port": 3000,
    "dns": ["1.1.1.1", "9.9.9.9"],
    "egress": "public",
}

# ── bay.toml validation ──────────────────────────────────────────────────

BASE: dict[str, Any] = {
    "name": "myapp",
    "fleet": "myfleet",
    "port": 3000,
    "access": {"mode": "public"},
    "deploy": {"production": {"domain": "app.example.com"}},
}


def _doc(steel: dict[str, Any] | None = None, **patch: Any) -> dict[str, Any]:
    doc = copy.deepcopy(BASE)
    doc["services"] = {"steel": {**STEEL, **(steel or {})}}
    doc.update(patch)
    return doc


def _without(key: str) -> dict[str, Any]:
    doc = _doc()
    del doc["services"]["steel"][key]
    return doc


def _paths(doc: dict[str, Any]) -> dict[str, str]:
    return {v.path: v.message for v in bay_toml.validate(doc)}


def test_the_steel_example_is_valid():
    assert bay_toml.validate(_doc()) == []


def test_steel_with_a_worker_client_and_loopback_expose_is_valid():
    doc = _doc({"egress_clients": ["worker"], "expose": "loopback", "update": "off"})
    doc["services"]["worker"] = {"image": "x:1", "command": "work"}
    assert bay_toml.validate(doc) == []


@pytest.mark.parametrize(
    ("doc", "path", "words"),
    [
        (_without("port"), "services.steel.port", "required"),
        (_doc({"domain": "steel.example.com"}), "services.steel.domain", "no route"),
        (_doc({"path": "/steel"}), "services.steel.path", "no route"),
        (_doc({"expose": "tailnet"}), "services.steel.expose", "loopback"),
        (_doc({"needs": ["postgres"]}), "services.steel.needs", "private address"),
        (_doc({"needs": {"redis": {}}}), "services.steel.needs", "private address"),
        (_without("inherit"), "services.steel.inherit", "must be false"),
        (_doc({"inherit": True}), "services.steel.inherit", "must be false"),
        (_without("dns"), "services.steel.dns", "100.100.100.100"),
        (_doc({"dns": ["100.100.100.100"]}), "services.steel.dns[0]", "tailnet"),
        (_doc({"dns": ["1.1.1.1", "10.0.0.2"]}), "services.steel.dns[1]", "private"),
        (_doc({"dns": ["192.168.1.1"]}), "services.steel.dns[0]", "private"),
        (_doc({"dns": ["2606:4700:4700::1111"]}), "services.steel.dns[0]", "IPv6"),
        (_doc({"update": "auto"}), "services.steel.update", "Watchtower"),
        (_doc({"egress": "private"}), "services.steel.egress", '"public"'),
        (_doc({"egress_clients": ["steel"]}), "services.steel.egress_clients[0]", "own client"),
        (_doc({"egress_clients": ["ghost"]}), "services.steel.egress_clients[0]", "no service"),
        (_doc({"egress_clients": []}), "services.steel.egress_clients", "at least one"),
    ],
)
def test_an_unusable_egress_service_is_refused_with_a_clear_message(doc, path, words):
    found = _paths(doc)
    assert path in found, found
    assert words in found[path], found[path]


def test_an_inherited_auto_update_is_refused_and_names_where_it_comes_from():
    found = _paths(_doc(update="auto"))
    assert "inherited from the top level" in found["services.steel.update"]
    doc = _doc()
    doc["deploy"]["production"]["update"] = "auto"
    assert "deploy.production" in _paths(doc)["services.steel.update"]
    # An own notify or off overrides the inherited auto.
    assert bay_toml.validate(_doc({"update": "notify"}, update="auto")) == []


def test_egress_clients_on_a_service_without_egress_is_refused():
    doc = _doc()
    doc["services"]["worker"] = {"image": "x:1", "egress_clients": ["steel"]}
    assert "services.worker.egress_clients" in _paths(doc)


def test_another_egress_service_cannot_be_a_client():
    doc = _doc({"egress_clients": ["scraper"]})
    doc["services"]["scraper"] = {**STEEL, "port": 3001}
    assert "egress service itself" in _paths(doc)["services.steel.egress_clients[0]"]


def test_egress_is_not_a_key_of_the_main_container_or_a_deploy_env():
    assert "egress" in _paths(_doc(egress="public"))
    doc = _doc()
    doc["deploy"]["production"]["egress"] = "public"
    assert "deploy.production.egress" in _paths(doc)


def test_egress_fleet_web_on_an_egress_service_is_valid():
    assert bay_toml.validate(_doc({"egress_fleet": "web"})) == []


def _fleet_refusals() -> list[tuple[dict[str, Any], str, str]]:
    no_egress = _doc()
    no_egress["services"]["worker"] = {"image": "x:1", "egress_fleet": "web"}
    in_env = _doc()
    in_env["deploy"]["production"]["egress_fleet"] = "web"
    env_override = _doc()
    env_override["deploy"]["production"]["services"] = {"steel": {"egress_fleet": "web"}}
    in_job = _doc(jobs=[{"name": "nightly", "schedule": "0 2 * * *", "command": "x",
                         "egress_fleet": "web"}])
    return [
        (no_egress, "services.worker.egress_fleet", 'only a service with egress = "public"'),
        (_doc({"egress_fleet": "all"}), "services.steel.egress_fleet", 'must be "web"'),
        (_doc({"egress_fleet": True}), "services.steel.egress_fleet", ""),
        (_doc(egress_fleet="web"), "egress_fleet", "unknown key"),
        (in_env, "deploy.production.egress_fleet", "unknown key"),
        (env_override, "deploy.production.services.steel.egress_fleet", "only domain"),
        (in_job, "jobs[0].egress_fleet", ""),
    ]


@pytest.mark.parametrize(("doc", "path", "words"), _fleet_refusals())
def test_egress_fleet_is_refused_anywhere_but_an_egress_service(doc, path, words):
    found = _paths(doc)
    assert path in found, found
    assert words in found[path], found[path]


def test_egress_ports_on_an_egress_service_is_valid():
    assert bay_toml.validate(_doc({"egress_ports": [80, 443, 8080, 8443]})) == []
    # Port 53 is allowed. It is not redundant: it opens tcp 53 to every public
    # address. DNS needs no entry, because the resolvers always get port 53.
    assert bay_toml.validate(_doc({"egress_ports": [53]})) == []


def _ports_refusals() -> list[tuple[dict[str, Any], str, str]]:
    no_egress = _doc()
    no_egress["services"]["worker"] = {"image": "x:1", "egress_ports": [443]}
    in_env = _doc()
    in_env["deploy"]["production"]["egress_ports"] = [443]
    env_override = _doc()
    env_override["deploy"]["production"]["services"] = {"steel": {"egress_ports": [443]}}
    in_job = _doc(jobs=[{"name": "nightly", "schedule": "0 2 * * *", "command": "x",
                         "egress_ports": [443]}])
    return [
        (no_egress, "services.worker.egress_ports", 'only a service with egress = "public"'),
        (_doc({"egress_ports": []}), "services.steel.egress_ports", "at least one port"),
        (_doc({"egress_ports": [443, 443]}), "services.steel.egress_ports", "same port twice"),
        (_doc({"egress_ports": [0]}), "services.steel.egress_ports[0]", ""),
        (_doc({"egress_ports": [65536]}), "services.steel.egress_ports[0]", ""),
        (_doc({"egress_ports": ["443"]}), "services.steel.egress_ports[0]", ""),
        (_doc({"egress_ports": [True]}), "services.steel.egress_ports[0]", ""),
        (_doc({"egress_ports": [80.0, 443]}), "services.steel.egress_ports[0]", "decimal"),
        (_doc({"egress_ports": [443, 8080.0]}), "services.steel.egress_ports[1]", "decimal"),
        (_doc({"egress_ports": 443}), "services.steel.egress_ports", ""),
        (_doc(egress_ports=[443]), "egress_ports", "unknown key"),
        (in_env, "deploy.production.egress_ports", "unknown key"),
        (env_override, "deploy.production.services.steel.egress_ports", "only domain"),
        (in_job, "jobs[0].egress_ports", ""),
    ]


@pytest.mark.parametrize(("doc", "path", "words"), _ports_refusals())
def test_egress_ports_is_refused_anywhere_but_an_egress_service(doc, path, words):
    found = _paths(doc)
    assert path in found, found
    assert words in found[path], found[path]


def test_the_validator_and_the_firewall_block_the_same_ranges():
    for resolver in ("1.1.1.1", "9.9.9.9", "8.8.8.8"):
        assert not en.is_blocked_v4(resolver)
    for blocked in ("100.100.100.100", "10.1.2.3", "172.18.0.5", "127.0.0.1", "169.254.169.254"):
        assert en.is_blocked_v4(blocked)
        assert any(ipaddress.ip_address(blocked) in ipaddress.ip_network(n)
                   for n in bay_egress_blocked_v4())


# ── compile ──────────────────────────────────────────────────────────────

_STEEL_TOML = """
[services.steel]
inherit = false
image = "ghcr.io/steel-dev/steel-browser:latest"
port = 3000
dns = ["1.1.1.1", "9.9.9.9"]
update = "notify"
"""


@pytest.fixture
def fleet(tmp_path: Path) -> Path:
    dest = tmp_path / "fleet"
    shutil.copytree(_FIXTURE, dest)
    return dest


def _compile(root: Path) -> compiler.CompileResult:
    checkouts = {"shop": root / "checkouts" / "shop"}
    return compiler.compile_fleet(load_inputs(root, checkouts=checkouts))


def _append(root: Path, text: str) -> None:
    path = root / _SHOP
    path.write_text(path.read_text() + text)


def test_compile_without_egress_has_no_egress_key_anywhere(fleet):
    assert "egress" not in _compile(fleet).body()


def test_compile_steel_is_an_accessory_with_its_clients(fleet):
    _append(fleet, _STEEL_TOML + 'egress = "public"\n')
    out = yaml.safe_load(_compile(fleet).body())
    assert out["accessories"]["shop-steel"]["egress"] == {
        "mode": "public", "port": 3000, "clients": ["shop"],
    }
    assert out["accessories"]["shop-staging-steel"]["egress"]["clients"] == ["shop-staging"]
    assert out["accessories"]["shop-steel"]["dns"] == ["1.1.1.1", "9.9.9.9"]
    assert "egress" not in out["services"]["shop"]


def test_compile_egress_clients_adds_the_sibling_containers(fleet):
    _append(fleet, _STEEL_TOML + 'egress = "public"\negress_clients = ["api"]\n')
    out = yaml.safe_load(_compile(fleet).body())
    assert out["accessories"]["shop-steel"]["egress"]["clients"] == ["shop", "shop-api"]
    staging = out["accessories"]["shop-staging-steel"]["egress"]["clients"]
    assert staging == ["shop-staging", "shop-staging-api"]


def test_compile_egress_only_adds_the_egress_block(fleet):
    """Control: the same service with and without egress differs by the egress lines only."""
    _append(fleet, _STEEL_TOML)
    before = _compile(fleet).body().splitlines()
    _append(fleet, 'egress = "public"\n')
    after = _compile(fleet).body().splitlines()
    # The bay.toml hash lines move with any edit of the file; skip them.
    added = [ln.strip() for ln in after if ln not in before and "sha256" not in ln]
    removed = [ln for ln in before if ln not in after and "sha256" not in ln]
    assert removed == []
    assert sorted(set(added)) == sorted(
        {"egress:", "clients:", "- shop", "- shop-staging", "mode: public", "port: 3000"}
    )


def test_compile_egress_fleet_adds_fleet_web(fleet):
    _append(fleet, _STEEL_TOML + 'egress = "public"\negress_fleet = "web"\n')
    out = yaml.safe_load(_compile(fleet).body())
    assert out["accessories"]["shop-steel"]["egress"] == {
        "mode": "public", "port": 3000, "clients": ["shop"], "fleet": "web",
    }
    assert out["accessories"]["shop-staging-steel"]["egress"]["fleet"] == "web"


def test_compile_egress_fleet_only_adds_the_fleet_line(fleet):
    """Control: the same egress service with and without the key differs by one line per env."""
    _append(fleet, _STEEL_TOML + 'egress = "public"\n')
    before = _compile(fleet).body().splitlines()
    _append(fleet, 'egress_fleet = "web"\n')
    after = _compile(fleet).body().splitlines()
    added = [ln.strip() for ln in after if ln not in before and "sha256" not in ln]
    removed = [ln for ln in before if ln not in after and "sha256" not in ln]
    assert removed == []
    assert added == ["fleet: web", "fleet: web"]


# The sha256 of the compiled body of fleet_min plus the steel service with
# `egress` and no `egress_fleet`, taken from Bay 2.21.0 (before the key
# existed). The key is absent when unset, so the body stays byte for byte.
# Re-taken after the log archive cap (the next release after 2.28.0): `logs` now
# always compiles `max_total_size: 1g`, and the shop of fleet_min has `logs`.
# The digest differs from the 2.21.0 one by those lines only.
_GOLDEN_EGRESS_BODY = "f01ee25da354aec7ef30aad2"  # the first 24 hex digits


def test_compile_without_egress_fleet_is_byte_identical_to_before(fleet):
    _append(fleet, _STEEL_TOML + 'egress = "public"\n')
    assert compiler.body_digest(_compile(fleet).body()).startswith(_GOLDEN_EGRESS_BODY)


def test_compile_egress_ports_adds_sorted_ports(fleet):
    _append(fleet, _STEEL_TOML + 'egress = "public"\negress_ports = [8443, 80, 443]\n')
    out = yaml.safe_load(_compile(fleet).body())
    assert out["accessories"]["shop-steel"]["egress"] == {
        "mode": "public", "port": 3000, "clients": ["shop"], "ports": [80, 443, 8443],
    }
    assert out["accessories"]["shop-staging-steel"]["egress"]["ports"] == [80, 443, 8443]
    assert out["accessories"]["shop-steel"]["dns"] == ["1.1.1.1", "9.9.9.9"]


def test_compile_egress_ports_only_adds_the_ports_lines(fleet):
    """Control: the same egress service with and without the key differs by the list only."""
    _append(fleet, _STEEL_TOML + 'egress = "public"\n')
    before = _compile(fleet).body().splitlines()
    _append(fleet, "egress_ports = [80, 443]\n")
    after = _compile(fleet).body().splitlines()
    added = [ln.strip() for ln in after if ln not in before and "sha256" not in ln]
    removed = [ln for ln in before if ln not in after and "sha256" not in ln]
    assert removed == []
    assert sorted(added) == sorted(["ports:", "- 80", "- 443"] * 2)


def test_compile_a_reordered_egress_ports_list_compiles_the_same(fleet):
    _append(fleet, _STEEL_TOML + 'egress = "public"\negress_ports = [80, 443]\n')
    first = _compile(fleet).body()
    path = fleet / _SHOP
    path.write_text(path.read_text().replace("[80, 443]", "[443, 80]"))
    second = _compile(fleet).body()
    assert [ln for ln in first.splitlines() if "sha256" not in ln] == [
        ln for ln in second.splitlines() if "sha256" not in ln]


# ── bay plan ─────────────────────────────────────────────────────────────

_ACC = {"image": "s:1", "dns": ["1.1.1.1"],
        "egress": {"mode": "public", "port": 3000, "clients": ["shop"]}}
_ACC_FLEET = {**_ACC, "egress": {**_ACC["egress"], "fleet": "web"}}


def _plan_steps(old: dict | None, new: dict | None) -> list[dict[str, Any]]:
    from bay_cli import plan as planmod

    def services(acc: dict | None) -> dict:
        return {"accessories": {"shop-steel": acc} if acc is not None else {}}

    return planmod.diff_steps(services(old), services(new), project="shop",
                              mine={"shop-steel"}, resources=set(), running={"shop-steel"})


def _fleet_steps(steps: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [(s["action"], s["risk"], s["reason"]) for s in steps if "egress_fleet" in s["reason"]]


def test_plan_names_an_added_egress_fleet_as_a_shared_step():
    steps = _plan_steps(_ACC, _ACC_FLEET)
    assert [(s["kind"], s["risk"]) for s in steps] == [("container", "safe"),
                                                         ("container", "shared")]
    [(action, risk, reason)] = _fleet_steps(steps)
    assert (action, risk) == ("update", "shared")
    assert reason.startswith('egress_fleet = "web" added: shop-steel may open tcp 80 and 443')
    assert "without a recreate" in reason
    assert steps[1]["container"] == "shop-steel" and steps[1]["project"] == "shop"


def test_plan_names_a_removed_egress_fleet_as_a_safe_step():
    [(action, risk, reason)] = _fleet_steps(_plan_steps(_ACC_FLEET, _ACC))
    assert (action, risk) == ("update", "safe")
    assert reason.startswith("egress_fleet removed: shop-steel may no longer open")


def test_plan_has_no_fleet_step_when_the_key_does_not_change():
    assert _plan_steps(_ACC_FLEET, _ACC_FLEET) == []
    other_change = {**_ACC_FLEET, "dns": ["9.9.9.9"]}
    steps = _plan_steps(_ACC_FLEET, other_change)
    assert _fleet_steps(steps) == [] and len(steps) == 1


def test_plan_names_egress_fleet_on_a_new_container_too():
    steps = _plan_steps(None, _ACC_FLEET)
    assert [(s["action"], s["risk"]) for s in steps] == [("create", "safe"),
                                                          ("update", "shared")]
    assert _plan_steps(None, _ACC)[0]["reason"] == "new container"
    assert len(_plan_steps(None, _ACC)) == 1


def test_plan_fleet_steps_match_the_plan_schema():
    import json

    schema = json.loads((_REPO_ROOT / "src" / "bay_cli" / "schemas" /
                         "plan.schema.json").read_text())
    step_schema = {**schema["$defs"]["step"], "$defs": schema["$defs"]}
    for steps in (_plan_steps(_ACC, _ACC_FLEET), _plan_steps(_ACC_FLEET, _ACC)):
        for step in steps:
            assert list(Draft202012Validator(step_schema).iter_errors(step)) == []


_ACC_PORTS = {**_ACC, "egress": {**_ACC["egress"], "ports": [80, 443]}}


def _ports_steps(steps: list[dict[str, Any]]) -> list[tuple[str, str, str]]:
    return [(s["action"], s["risk"], s["reason"]) for s in steps if "egress_ports" in s["reason"]]


def test_plan_names_added_egress_ports_as_a_shared_step():
    steps = _plan_steps(_ACC, _ACC_PORTS)
    assert [(s["kind"], s["risk"]) for s in steps] == [("container", "safe"),
                                                         ("container", "shared")]
    [(action, risk, reason)] = _ports_steps(steps)
    assert (action, risk) == ("update", "shared")
    assert reason.startswith("egress_ports added: shop-steel may open new connections")
    assert "only on tcp 80, 443" in reason and "QUIC" in reason
    assert "without a recreate" in reason
    assert steps[1]["container"] == "shop-steel" and steps[1]["project"] == "shop"


def test_plan_names_changed_and_removed_egress_ports_as_shared_steps():
    wider = {**_ACC, "egress": {**_ACC["egress"], "ports": [80, 443, 8080]}}
    [(action, risk, reason)] = _ports_steps(_plan_steps(_ACC_PORTS, wider))
    assert (action, risk) == ("update", "shared")
    assert reason.startswith("egress_ports changed: shop-steel")
    assert "tcp 80, 443, 8080" in reason
    [(action, risk, reason)] = _ports_steps(_plan_steps(_ACC_PORTS, _ACC))
    assert (action, risk) == ("update", "shared")
    assert reason.startswith("egress_ports removed: shop-steel may open new connections to every")


def test_plan_says_so_when_egress_and_egress_ports_go_together():
    plain = {"image": "s:1", "dns": ["1.1.1.1"]}
    [(action, risk, reason)] = _ports_steps(_plan_steps(_ACC_PORTS, plain))
    assert (action, risk) == ("update", "shared")
    assert reason.startswith("egress_ports removed together with egress: shop-steel leaves")
    assert "every public port" not in reason


def test_plan_names_egress_ports_on_a_container_that_no_project_owns():
    from bay_cli import plan as planmod

    def services(acc: dict | None) -> dict:
        return {"accessories": {"loose-steel": acc} if acc is not None else {}}

    def steps(old: dict | None, new: dict | None) -> list[dict[str, Any]]:
        return planmod.diff_steps(services(old), services(new), project="shop",
                                  mine=set(), resources=set(), running={"loose-steel"})

    added = steps(_ACC, _ACC_PORTS)
    assert [(s["action"], s["risk"]) for s in added] == [("update", "shared"),
                                                         ("update", "shared")]
    assert "container that no project owns changes" in added[0]["reason"]
    [(_, _, reason)] = _ports_steps(added)
    assert reason.startswith("egress_ports added: loose-steel")
    assert added[1]["container"] == "loose-steel" and added[1]["project"] is None
    created = steps(None, _ACC_PORTS)
    assert [s["action"] for s in created] == ["create", "update"]
    assert len(_ports_steps(created)) == 1
    assert _ports_steps(steps(_ACC_PORTS, _ACC_PORTS)) == []


def test_plan_has_no_ports_step_when_the_list_does_not_change():
    assert _plan_steps(_ACC_PORTS, _ACC_PORTS) == []
    reordered = {**_ACC, "egress": {**_ACC["egress"], "ports": [443, 80]}}
    # The compile sorts the list, so a reorder never reaches the plan; the step
    # itself compares sorted lists anyway.
    assert _ports_steps(_plan_steps(_ACC_PORTS, reordered)) == []
    other_change = {**_ACC_PORTS, "dns": ["9.9.9.9"]}
    steps = _plan_steps(_ACC_PORTS, other_change)
    assert _ports_steps(steps) == [] and len(steps) == 1


def test_plan_names_egress_ports_on_a_new_container_and_beside_the_fleet_step():
    steps = _plan_steps(None, _ACC_PORTS)
    assert [(s["action"], s["risk"]) for s in steps] == [("create", "safe"),
                                                          ("update", "shared")]
    both = {**_ACC_PORTS, "egress": {**_ACC_PORTS["egress"], "fleet": "web"}}
    steps = _plan_steps(_ACC, both)
    assert len(_fleet_steps(steps)) == 1 and len(_ports_steps(steps)) == 1


def test_plan_ports_steps_match_the_plan_schema():
    import json

    schema = json.loads((_REPO_ROOT / "src" / "bay_cli" / "schemas" /
                         "plan.schema.json").read_text())
    step_schema = {**schema["$defs"]["step"], "$defs": schema["$defs"]}
    for steps in (_plan_steps(_ACC, _ACC_PORTS), _plan_steps(_ACC_PORTS, _ACC)):
        for step in steps:
            assert list(Draft202012Validator(step_schema).iter_errors(step)) == []


# ── services.yml schema ──────────────────────────────────────────────────


def _schema_errors(acc_extra: dict) -> list:
    data = {
        "services": {},
        "accessories": {"steel": {"image": "x:1", **acc_extra}},
    }
    return list(Draft202012Validator(_load_schema()).iter_errors(data))


def test_services_schema_accepts_egress_on_an_accessory():
    egress = {"mode": "public", "port": 3000, "clients": ["shop"]}
    assert _schema_errors({"egress": egress}) == []
    assert _schema_errors({"egress": {**egress, "fleet": "web"}}) == []
    assert _schema_errors({"egress": {**egress, "ports": [80, 443]}}) == []


@pytest.mark.parametrize(
    "bad",
    [
        {"mode": "private", "port": 3000, "clients": ["a"]},
        {"mode": "public", "clients": ["a"]},
        {"mode": "public", "port": 3000, "clients": []},
        {"mode": "public", "port": 3000, "clients": ["a"], "extra": 1},
        {"mode": "public", "port": 3000, "clients": ["a"], "fleet": "all"},
        {"mode": "public", "port": 3000, "clients": ["a"], "fleet": True},
        {"mode": "public", "port": 3000, "clients": ["a"], "ports": []},
        {"mode": "public", "port": 3000, "clients": ["a"], "ports": [443, 443]},
        {"mode": "public", "port": 3000, "clients": ["a"], "ports": [0]},
        {"mode": "public", "port": 3000, "clients": ["a"], "ports": ["443"]},
        "public",
    ],
)
def test_services_schema_refuses_a_bad_egress(bad):
    assert _schema_errors({"egress": bad}) != []


# ── filters ──────────────────────────────────────────────────────────────

_ACCESSORIES = {
    "shop-steel": {"image": "s:1", "egress": {"mode": "public", "port": 3000,
                                              "clients": ["shop", "shop-api"]}},
    "shop-redis": {"image": "redis:7"},
}


def test_filter_names_are_the_box_module_names():
    assert bay_egress_network("shop-steel") == en.network_name("shop-steel")
    assert bay_egress_network("shop-steel") == "services-egress-shop-steel"
    assert bay_egress_network("shop-steel") > "services"
    bridge = bay_egress_bridge("shop-steel")
    assert bridge == en.bridge_name("shop-steel")
    assert bridge.startswith("bayeg") and len(bridge) == 13  # IFNAMSIZ is 16 with the NUL


def test_filter_sidecars_and_clients():
    assert bay_egress_sidecars(_ACCESSORIES) == ["shop-steel"]
    assert bay_egress_sidecars({}) == []
    assert bay_egress_client_networks("shop", _ACCESSORIES) == ["services-egress-shop-steel"]
    assert bay_egress_client_networks("shop-api", _ACCESSORIES) == ["services-egress-shop-steel"]
    assert bay_egress_client_networks("shop-redis", _ACCESSORIES) == []
    assert bay_egress_client_networks("shop", None) == []


def test_blocked_set_merges_box_addresses_and_skips_names_and_ipv6():
    out = bay_egress_blocked_v4(["203.0.113.11", "box.example.com", "10.1.2.3", "2001:db8::1", ""])
    assert "203.0.113.11/32" in out
    assert "10.0.0.0/8" in out and "10.1.2.3/32" not in out
    assert not any(":" in n for n in out)
    nets = [ipaddress.ip_network(n) for n in out]
    assert not any(a.overlaps(b) for i, a in enumerate(nets) for b in nets[i + 1:])


def test_a_box_named_by_its_tailnet_address_adds_nothing_to_the_blocked_set():
    """The blocked set already covers 100.64/10, so a tailnet entry merges away."""
    out = bay_egress_blocked_v4(["100.64.0.7", "10.1.2.3"])
    assert out == bay_egress_blocked_v4()
    assert "100.64.0.7/32" not in out


def test_fleet_addresses_are_single_public_ipv4_only():
    out = bay_egress_fleet_v4([
        "203.0.113.12", "203.0.113.11", "203.0.113.12",  # sorted, each once
        "box.example.com", "2001:db8::1", "", "203.0.113.0/24",  # no name, IPv6, network
        "100.64.0.7", "100.100.100.100", "10.1.2.3", "172.31.240.2", "192.168.1.5",
        "127.0.0.1", "169.254.169.254",  # tailnet, private, reserved: never opened
    ])
    assert out == ["203.0.113.11", "203.0.113.12"]


def test_a_blocked_extra_address_is_never_opened():
    boxes = ["203.0.113.11", "203.0.113.12", "198.51.100.7"]
    assert bay_egress_fleet_v4(boxes, ["203.0.113.12"]) == ["198.51.100.7", "203.0.113.11"]
    assert bay_egress_fleet_v4(boxes, ["203.0.113.0/24"]) == ["198.51.100.7"]
    assert bay_egress_fleet_v4(boxes, ["box.example.com", "2001:db8::/32"]) == sorted(boxes)


def _egress_task_vars() -> dict[str, str]:
    tasks = yaml.safe_load(_EGRESS.read_text())
    return next(t for t in tasks if t["name"] == "Install the egress firewall")["vars"]


def _render_fleet_lists(hostvars: dict, me: str, extra: list | None = None) -> tuple[list, list]:
    task_vars = _egress_task_vars()
    env = Environment()
    env.filters["bay_egress_fleet_v4"] = bay_egress_fleet_v4
    ctx: dict[str, Any] = {"hostvars": hostvars, "groups": {"all": list(hostvars)},
                           "inventory_hostname": me}
    if extra is not None:
        ctx["bay_egress_blocked_extra"] = extra
    own = eval(env.from_string(task_vars["_egress_fleet_self"]).render(**ctx))  # noqa: S307
    ctx["_egress_fleet_self"] = own
    other = eval(env.from_string(task_vars["_egress_fleet_other"]).render(**ctx))  # noqa: S307
    return own, other


_INVENTORY = {
    "na": {"ansible_host": "203.0.113.11"},
    "eu": {"ansible_host": "100.64.0.7", "netplan_address": "203.0.113.12"},  # tailnet name
    "203.0.113.13": {},  # the inventory name is the address
    "infra": {"ansible_host": "infra.example.com"},  # a name: skipped
    "lab": {"netplan_address": "10.0.0.5"},  # private: never opened
    "old": {"ansible_host": "198.51.100.7"},  # in bay_egress_blocked_extra below
}


def test_the_task_splits_this_box_from_the_other_boxes():
    own, other = _render_fleet_lists(_INVENTORY, "na", extra=["198.51.100.7"])
    assert own == ["203.0.113.11"]
    assert other == ["203.0.113.12", "203.0.113.13"]
    own, other = _render_fleet_lists(_INVENTORY, "eu")
    assert own == ["203.0.113.12"]
    assert other == ["198.51.100.7", "203.0.113.11", "203.0.113.13"]


def test_an_address_listed_for_two_hosts_counts_as_this_box_only():
    inv = {"a": {"ansible_host": "203.0.113.11"}, "alias": {"netplan_address": "203.0.113.11"}}
    assert _render_fleet_lists(inv, "a") == (["203.0.113.11"], [])


def test_the_task_marks_only_flagged_containers():
    text = _egress_task_vars()["_egress_rules"]
    assert "'fleet_web': (active_accessories[s].egress.fleet | default('')) == 'web'" in text


# ── build_specs.yml and reconcile.yml ────────────────────────────────────


def _combine(base, *others, recursive=False, list_merge="replace"):
    result = dict(base or {})
    for other in others:
        if other:
            result.update(other)
    return result


def _render_optional(task_name: str, **context) -> dict:
    tasks = yaml.safe_load(_BUILD_SPECS.read_text())
    task_vars = next(t for t in tasks if t.get("name") == task_name)["vars"]
    env = Environment(trim_blocks=True, lstrip_blocks=False)
    env.filters["combine"] = _combine
    env.filters["bay_prefix_volumes"] = bay_prefix_volumes
    env.filters["bay_healthcheck"] = lambda hc, port: dict(hc)
    env.filters["bay_log_rotation_spec"] = lambda v, d: {}
    env.filters["bay_egress_client_networks"] = bay_egress_client_networks
    env.filters["bay_host_tailnet_services"] = bay_host_tailnet_services
    env.filters["bay_egress_network"] = bay_egress_network
    ctx = dict(context)
    for key in ("_egress_client_nets", "_egress_net", "_egress_addr"):
        if key in task_vars:
            text = env.from_string(task_vars[key]).render(**ctx)
            ctx[key] = eval(text) if key == "_egress_client_nets" else text  # noqa: S307
    rendered = env.from_string(task_vars["_optional"]).render(**ctx)
    return eval(rendered, {"__builtins__": {}}, {})  # noqa: S307 - test-local literal


def _service_ctx(name: str, svc: dict, accessories: dict) -> dict:
    return {
        "_svc": svc, "_name": name, "stack_dir": "/opt/test", "stack_name": "test",
        "_svc_expose": "", "_svc_port_rendered": "", "_log_rotation": {},
        "active_accessories": accessories, "traefik_docker_network": "services",
    }


def _accessory_ctx(name: str, acc: dict, accessories: dict, nets: dict | None = None) -> dict:
    ctx = {
        "_acc": acc, "_name": name, "stack_dir": "/opt/test", "stack_name": "test",
        "traefik_docker_network": "services", "_acc_port_rendered": "", "_log_rotation": {},
        "active_accessories": accessories,
    }
    if nets is not None:
        ctx["_egress_nets"] = nets
    return ctx


_NETS = {"shop-steel": {"address": "172.31.244.18"}}


def test_a_client_service_joins_the_egress_network_after_services():
    spec = _render_optional("Build service container specs",
                            **_service_ctx("shop", {"image": "x:1"}, _ACCESSORIES))
    assert spec["networks"] == ["services", "services-egress-shop-steel"]


def test_a_service_that_is_no_client_has_no_networks_override():
    """Control: the base spec's one network stays, so its config hash stays."""
    svc = {"image": "x:1", "mem_limit": "512m"}
    with_egress = _render_optional("Build service container specs",
                                   **_service_ctx("other", svc, _ACCESSORIES))
    without = _render_optional("Build service container specs",
                               **_service_ctx("other", svc, {}))
    assert "networks" not in with_egress
    assert with_egress == without


def test_the_egress_accessory_is_alone_pinned_and_hardened():
    acc = _ACCESSORIES["shop-steel"]
    spec = _render_optional("Build accessory container specs",
                            **_accessory_ctx("shop-steel", acc, _ACCESSORIES, _NETS))
    assert spec["networks"] == ["services-egress-shop-steel"]
    assert spec["network_ips"] == {"services-egress-shop-steel": "172.31.244.18"}
    assert spec["cap_drop"] == ["NET_RAW"]
    assert spec["security_opt"] == ["no-new-privileges:true"]


def test_egress_fleet_does_not_change_the_container_spec():
    """The key reaches the firewall only, so the config hash stays: no recreate."""
    acc = _ACCESSORIES["shop-steel"]
    flagged = {**acc, "egress": {**acc["egress"], "fleet": "web"}}
    accs = {**_ACCESSORIES, "shop-steel": flagged}
    with_key = _render_optional("Build accessory container specs",
                                **_accessory_ctx("shop-steel", flagged, accs, _NETS))
    without = _render_optional("Build accessory container specs",
                               **_accessory_ctx("shop-steel", acc, _ACCESSORIES, _NETS))
    assert with_key == without


def test_egress_ports_does_not_change_the_container_spec_or_its_hash():
    """The key reaches the firewall only, so the config hash stays: no recreate."""
    acc = _ACCESSORIES["shop-steel"]
    limited = {**acc, "dns": ["1.1.1.1"], "egress": {**acc["egress"], "ports": [80, 443]}}
    plain = {**acc, "dns": ["1.1.1.1"]}
    with_key = _render_optional(
        "Build accessory container specs",
        **_accessory_ctx("shop-steel", limited, {**_ACCESSORIES, "shop-steel": limited}, _NETS))
    without = _render_optional(
        "Build accessory container specs",
        **_accessory_ctx("shop-steel", plain, {**_ACCESSORIES, "shop-steel": plain}, _NETS))
    assert with_key == without
    assert "ports" not in with_key and "egress" not in with_key
    assert (bay_spec_hash(with_key, env_digest="abc")
            == bay_spec_hash(without, env_digest="abc"))


def test_a_partial_pass_without_addresses_builds_no_network_ips():
    acc = _ACCESSORIES["shop-steel"]
    spec = _render_optional("Build accessory container specs",
                            **_accessory_ctx("shop-steel", acc, _ACCESSORIES))
    assert spec["networks"] == ["services-egress-shop-steel"]
    assert "network_ips" not in spec


def test_an_accessory_client_joins_and_a_plain_accessory_is_untouched():
    accs = {**_ACCESSORIES, "shop": {"image": "x:1"}}
    client = _render_optional("Build accessory container specs",
                              **_accessory_ctx("shop", accs["shop"], accs, _NETS))
    assert client["networks"] == ["services", "services-egress-shop-steel"]
    plain_with = _render_optional("Build accessory container specs",
                                  **_accessory_ctx("shop-redis", accs["shop-redis"], accs, _NETS))
    plain_without = _render_optional("Build accessory container specs",
                                     **_accessory_ctx("shop-redis", accs["shop-redis"], {}))
    assert plain_with == plain_without
    assert not {"network_ips", "cap_drop", "security_opt"} & set(plain_with)


def test_reconcile_bundle_dict_carries_the_new_keys():
    text = _RECONCILE.read_text()
    for key in ("network_ips", "cap_drop", "security_opt"):
        assert f"'{key}': _spec.{key} | default(None)" in text


# ── config hash ──────────────────────────────────────────────────────────

# The spec and golden prefix of test_dns.py (the 2.13.0 hash, before dns and
# egress existed): a spec without the new keys hashes as it always did.
_SPEC_PLAIN = {
    "name": "steel",
    "type": "service",
    "image": "ghcr.io/steel-dev/steel-browser:latest",
    "restart_policy": "unless-stopped",
    "networks": ["services"],
    "labels": {"a": "b"},
    "mem_limit": "512m",
    "memswap_limit": "512m",
    "env_file": "/opt/x/env/steel.env",
}
_GOLDEN_PLAIN = "62aad7dfe5cf0c086841392e"


def test_hash_of_a_spec_without_egress_keys_is_unchanged():
    assert bay_spec_hash(_SPEC_PLAIN, env_digest="abc").startswith(_GOLDEN_PLAIN)


def test_hash_changes_with_each_egress_key():
    plain = bay_spec_hash(_SPEC_PLAIN, env_digest="abc")
    variants = [
        {**_SPEC_PLAIN, "networks": ["services", "services-egress-x"]},
        {**_SPEC_PLAIN, "network_ips": {"services": "172.31.240.2"}},
        {**_SPEC_PLAIN, "cap_drop": ["NET_RAW"]},
        {**_SPEC_PLAIN, "security_opt": ["no-new-privileges:true"]},
    ]
    hashes = {bay_spec_hash(v, env_digest="abc") for v in variants}
    assert plain not in hashes and len(hashes) == len(variants)


# ── bundle ───────────────────────────────────────────────────────────────


def _entry(**over: Any) -> dict[str, Any]:
    return {"name": "steel", "image": "x:1", "type": "accessory", "config_hash": "abc", **over}


def test_bundle_parses_the_egress_keys():
    spec = spec_from_dict(_entry(
        networks=["services-egress-steel"],
        network_ips={"services-egress-steel": "172.31.240.2"},
        cap_drop=["NET_RAW"],
        security_opt=["no-new-privileges:true"],
    ))
    assert spec.network_ips == {"services-egress-steel": "172.31.240.2"}
    assert spec.cap_drop == ("NET_RAW",)
    assert spec.security_opt == ("no-new-privileges:true",)
    assert spec.wires_networks


def test_bundle_without_the_keys_is_empty_and_not_wired():
    spec = spec_from_dict(_entry(networks=["services"], network_ips=None, cap_drop=None))
    assert spec.network_ips == {} and spec.cap_drop == () and spec.security_opt == ()
    assert not spec.wires_networks


@pytest.mark.parametrize(
    "bad",
    [
        {"network_ips": {"other-net": "172.31.240.2"}},
        {"network_ips": ["172.31.240.2"]},
        {"cap_drop": "NET_RAW"},
        {"security_opt": [""]},
    ],
)
def test_bundle_refuses_malformed_egress_keys(bad):
    with pytest.raises(ValueError):
        spec_from_dict(_entry(networks=["services-egress-steel"], **bad))


# ── SDK create ───────────────────────────────────────────────────────────


class _Ctr:
    def __init__(self, log: list) -> None:
        self.log = log

    def start(self) -> None:
        self.log.append(("start",))

    def remove(self, force: bool = False) -> None:
        self.log.append(("remove", force))


class _Net:
    def __init__(self, name: str, log: list, fail: bool = False) -> None:
        self.name, self.log, self.fail = name, log, fail

    def connect(self, ctr: Any, **kw: Any) -> None:
        if self.fail:
            raise RuntimeError(f"cannot connect {self.name}")
        self.log.append(("connect", self.name, kw.get("ipv4_address")))

    def disconnect(self, ctr: Any) -> None:
        self.log.append(("disconnect", self.name))


class _Fake:
    def __init__(self, fail_net: str | None = None) -> None:
        self.log: list = []
        self.kwargs: dict[str, Any] = {}
        fake = self

        class _Containers:
            def run(self, **kw: Any) -> None:
                fake.kwargs = kw
                fake.log.append(("run",))

            def create(self, **kw: Any) -> _Ctr:
                fake.kwargs = kw
                fake.log.append(("create", kw.get("network")))
                return _Ctr(fake.log)

        class _Networks:
            def get(self, name: str) -> _Net:
                return _Net(name, fake.log, fail=name == fail_net)

        self.containers = _Containers()
        self.networks = _Networks()


def _client(fail_net: str | None = None) -> tuple[SdkDockerClient, _Fake]:
    client = SdkDockerClient.__new__(SdkDockerClient)
    fake = _Fake(fail_net)
    client._c = fake
    client._managed_label = "bay.managed"
    client._stack_label = "bay.stack"
    client._stack = "test"
    return client, fake


def _spec(**over: Any) -> ContainerSpec:
    base: dict[str, Any] = {"name": "steel", "image": "x:1", "type": "accessory",
                            "config_hash": "h2"}
    base.update(over)
    return ContainerSpec(**base)


def test_a_single_network_spec_is_still_one_run_call():
    """Control: every existing container is created exactly as before."""
    client, fake = _client()
    client.create(_spec(networks=("services",)))
    assert fake.log == [("run",)]
    assert fake.kwargs["network"] == "services"
    assert not {"cap_drop", "security_opt"} & set(fake.kwargs)


def test_the_egress_container_is_created_pinned_then_started():
    client, fake = _client()
    net = "services-egress-steel"
    client.create(_spec(networks=(net,), network_ips={net: "172.31.240.2"},
                        cap_drop=("NET_RAW",), security_opt=("no-new-privileges:true",)))
    assert fake.log == [
        ("create", net),
        ("disconnect", net),
        ("connect", net, "172.31.240.2"),
        ("start",),
    ]
    assert "detach" not in fake.kwargs
    assert fake.kwargs["cap_drop"] == ["NET_RAW"]
    assert fake.kwargs["security_opt"] == ["no-new-privileges:true"]


def test_a_client_gets_every_network_before_it_starts():
    client, fake = _client()
    client.create(_spec(type="service", networks=("services", "services-egress-steel")),
                  name_override="shop-new")
    assert fake.log == [
        ("create", "services"),
        ("connect", "services-egress-steel", None),
        ("start",),
    ]
    assert fake.kwargs["name"] == "shop-new"


def test_a_failed_connect_removes_the_half_made_container():
    client, fake = _client(fail_net="services-egress-steel")
    with pytest.raises(RuntimeError, match="cannot connect"):
        client.create(_spec(type="service", networks=("services", "services-egress-steel")))
    assert ("start",) not in fake.log
    assert fake.log[-1] == ("remove", True)


# ── observe + planner ────────────────────────────────────────────────────


def _attrs(networks: Any = "absent") -> dict[str, Any]:
    attrs: dict[str, Any] = {
        "Name": "/shop",
        "Config": {"Image": "x:1", "Labels": {"bay.managed": "true"}},
        "State": {"Status": "running"},
        "HostConfig": {},
        "NetworkSettings": {},
    }
    if networks != "absent":
        attrs["NetworkSettings"]["Networks"] = networks
    return attrs


def test_observe_reads_networks_and_fixed_addresses():
    nets = {
        "services": {"IPAMConfig": None, "IPAddress": "172.18.0.4"},
        "services-egress-steel": {"IPAMConfig": {"IPv4Address": "172.31.240.2"}},
    }
    state = parse_state(_attrs(nets), managed_label="bay.managed")
    assert state.networks == {"services": "", "services-egress-steel": "172.31.240.2"}


def test_observe_unreported_networks_is_unknown():
    assert parse_state(_attrs(), managed_label="bay.managed").networks is None
    assert parse_state(_attrs(None), managed_label="bay.managed").networks == {}


def _state(**kw: Any) -> ContainerState:
    base: dict[str, Any] = {"name": "shop", "exists": True, "image": "x:1",
                            "config_hash": "h1", "status": "running", "managed": True,
                            "env": {}, "labels": {}, "volumes": ()}
    base.update(kw)
    return ContainerState(**base)


def _one(spec: ContainerSpec, state: ContainerState) -> dict[str, object]:
    observed = {state.name: state}
    out = describe(plan([spec], observed), [spec], observed)
    assert len(out) == 1
    return out[0]


_CLIENT_NETS = ("services", "services-egress-steel")


def test_networks_is_a_reason_code():
    assert "networks" in REASON_CODES


def test_a_plain_spec_ignores_its_networks_when_the_hash_matches():
    """Control: no existing container recreates over a network it was attached to by hand."""
    spec = _spec(name="shop", type="service", config_hash="h1", networks=("services",))
    state = _state(networks={"services": "", "debug-net": ""})
    assert _one(spec, state)["action"] == "noop"


def test_a_client_that_lost_the_egress_network_is_recreated():
    spec = _spec(name="shop", type="service", config_hash="h1", networks=_CLIENT_NETS)
    entry = _one(spec, _state(networks={"services": ""}))
    assert entry["action"] == "recreate"
    assert "networks: not attached to services-egress-steel" in entry["reasons"]


def test_a_client_with_both_networks_is_a_noop():
    spec = _spec(name="shop", type="service", config_hash="h1", networks=_CLIENT_NETS)
    entry = _one(spec, _state(networks={"services": "", "services-egress-steel": ""}))
    assert entry == {"name": "shop", "action": "noop", "reasons": []}


def test_a_zero_downtime_client_takes_the_canary_path_on_network_drift():
    spec = _spec(name="shop", type="service", config_hash="h1", networks=_CLIENT_NETS,
                 zero_downtime=True)
    the_plan = plan([spec], {"shop": _state(networks={"services": ""})})
    assert type(the_plan.actions[0]).__name__ == "CanarySwap"


def test_the_egress_container_recreates_when_its_address_moved():
    net = "services-egress-steel"
    spec = _spec(name="steel", config_hash="h1", networks=(net,),
                 network_ips={net: "172.31.240.2"})
    state = _state(name="steel", networks={net: "172.31.240.9"})
    the_plan = plan([spec], {"steel": state})
    assert isinstance(the_plan.actions[0], Recreate)
    reasons = _one(spec, state)["reasons"]
    assert f"networks: address on {net} 172.31.240.9 -> 172.31.240.2" in reasons


def test_a_hash_change_names_the_network_difference_for_any_spec():
    spec = _spec(name="shop", type="service", config_hash="h2", networks=("services",))
    entry = _one(spec, _state(networks={"services": "", "services-egress-steel": ""}))
    assert entry["action"] == "recreate"
    assert "networks: also attached to services-egress-steel" in entry["reasons"]


def test_network_mode_specs_are_never_compared():
    spec = _spec(name="traefik", type="infra", config_hash="h1", network_mode="host")
    assert _one(spec, _state(name="traefik", networks={"host": ""}))["action"] == "noop"


# ── egressnet: subnet choice, readback, prune ────────────────────────────

POOL = ipaddress.IPv4Network("172.31.240.0/20")


def test_allocate_is_deterministic_and_inside_the_pool():
    a = en.allocate("services-egress-shop-steel", POOL, [])
    assert a == en.allocate("services-egress-shop-steel", POOL, [])
    assert a.subnet_of(POOL) and a.prefixlen == 28
    others = {en.allocate(f"services-egress-n{i}", POOL, []) for i in range(20)}
    assert len(others) > 1, "the start slot depends on the name"


def test_allocate_skips_used_subnets_and_wraps():
    name = "services-egress-shop-steel"
    first = en.allocate(name, POOL, [])
    second = en.allocate(name, POOL, [first])
    assert second != first and not second.overlaps(first)
    # A route that covers the whole pool but one /28 leaves exactly that one.
    slots = en.candidates(POOL)
    free = slots[0]
    assert en.allocate(name, POOL, slots[1:]) == free


def test_allocate_fails_when_the_pool_is_full():
    with pytest.raises(en.EgressNetError, match="no free"):
        en.allocate("x", POOL, [POOL])


def test_layout_pins_the_container_outside_the_dynamic_range():
    lay = en.layout(ipaddress.IPv4Network("172.31.240.16/28"))
    assert lay == {"subnet": "172.31.240.16/28", "gateway": "172.31.240.17",
                   "address": "172.31.240.18", "ip_range": "172.31.240.24/29"}
    assert ipaddress.ip_address(lay["address"]) not in ipaddress.ip_network(lay["ip_range"])


def test_host_routes_parses_proc_net_route():
    text = (
        "Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT\n"
        "eth0\t00000000\t0101A8C0\t0003\t0\t0\t0\t00000000\t0\t0\t0\n"
        "br-1\t000012AC\t00000000\t0001\t0\t0\t0\t0000FFFF\t0\t0\t0\n"
        "wg0\t00F01FAC\t00000000\t0001\t0\t0\t0\t00FFFFFF\t0\t0\t0\n"
    )
    routes = en.host_routes(text)
    assert routes == [ipaddress.IPv4Network("172.18.0.0/16"),
                      ipaddress.IPv4Network("172.31.240.0/24")]


def _net_attrs(name: str, subnet: str, *, container: str | None = None,
               stack: str = "test", bridge: str | None = None) -> dict[str, Any]:
    labels = {en.LABEL: container, en.STACK_LABEL: stack} if container else {}
    options = {en.BRIDGE_OPTION: bridge or (en.bridge_name(container) if container else "br-x")}
    return {"Name": name, "Labels": labels, "Options": options, "EnableIPv6": False,
            "IPAM": {"Config": [{"Subnet": subnet}]}}


def test_plan_reads_an_existing_network_back_and_never_moves_it():
    existing = [_net_attrs("services-egress-steel", "172.31.250.32/28", container="steel")]
    out = en.plan_networks(["steel"], existing, [], POOL, "test")
    assert out["steel"]["subnet"] == "172.31.250.32/28"
    assert out["steel"]["address"] == "172.31.250.34"
    assert out["steel"]["create"] is False
    assert out["steel"]["bridge"] == en.bridge_name("steel")


def test_plan_skips_subnets_of_other_networks_and_routes():
    name = en.network_name("steel")
    first = en.allocate(name, POOL, [])
    existing = [_net_attrs("other", str(first))]
    out = en.plan_networks(["steel"], existing, [], POOL, "test")
    assert out["steel"]["create"] is True
    assert not ipaddress.IPv4Network(out["steel"]["subnet"]).overlaps(first)
    routed = en.plan_networks(["steel"], [], [first], POOL, "test")
    assert routed["steel"]["subnet"] == out["steel"]["subnet"]


def test_two_new_networks_in_one_run_never_collide():
    out = en.plan_networks([f"c{i}" for i in range(40)], [], [], POOL, "test")
    subnets = [ipaddress.IPv4Network(e["subnet"]) for e in out.values()]
    assert len(set(subnets)) == 40


@pytest.mark.parametrize(
    "attrs",
    [
        _net_attrs("services-egress-steel", "172.31.240.0/28"),  # no labels
        _net_attrs("services-egress-steel", "172.31.240.0/28", container="other"),
        _net_attrs("services-egress-steel", "172.31.240.0/28", container="steel", stack="b"),
        _net_attrs("services-egress-steel", "172.31.240.0/28", container="steel",
                   bridge="br-123"),
        _net_attrs("services-egress-steel", "172.31.240.0/24", container="steel"),
        {**_net_attrs("services-egress-steel", "172.31.240.0/28", container="steel"),
         "EnableIPv6": True},
    ],
)
def test_a_network_bay_cannot_trust_stops_the_deploy(attrs):
    with pytest.raises(en.EgressNetError):
        en.plan_networks(["steel"], [attrs], [], POOL, "test")


def test_prunable_names_only_this_stacks_unwanted_networks():
    existing = [
        _net_attrs("services-egress-a", "172.31.240.0/28", container="a"),
        _net_attrs("services-egress-b", "172.31.240.16/28", container="b"),
        _net_attrs("services-egress-c", "172.31.240.32/28", container="c", stack="other"),
        _net_attrs("services", "172.18.0.0/16"),
    ]
    assert en.prunable(existing, ["a"], "test") == ["services-egress-b"]


class _NetObj:
    def __init__(self, attrs: dict[str, Any], store: _NetStore) -> None:
        self.attrs, self.store = attrs, store

    def remove(self) -> None:
        self.store.removed.append(self.attrs["Name"])


class _NetStore:
    def __init__(self, attrs: list[dict[str, Any]]) -> None:
        self.items = {a["Name"]: a for a in attrs}
        self.created: list[dict[str, Any]] = []
        self.removed: list[str] = []

    def list(self) -> list[_NetObj]:
        return [_NetObj(a, self) for a in self.items.values()]

    def get(self, name: str) -> _NetObj:
        return _NetObj(self.items[name], self)

    def create(self, name: str, **kw: Any) -> None:
        self.created.append({"name": name, **kw})
        self.items[name] = {"Name": name, "Labels": kw["labels"], "Options": kw["options"],
                            "EnableIPv6": kw["enable_ipv6"], "IPAM": dict(kw["ipam"])}


class _NetClient:
    def __init__(self, attrs: list[dict[str, Any]] | None = None) -> None:
        self.networks = _NetStore(attrs or [])


def test_ensure_creates_the_network_with_bridge_name_labels_and_range():
    client = _NetClient()
    out = en.ensure(client, ["shop-steel"], POOL, "test", [])
    entry = out["shop-steel"]
    assert entry["created"] is True
    made = client.networks.created[0]
    assert made["name"] == "services-egress-shop-steel"
    assert made["options"] == {en.BRIDGE_OPTION: en.bridge_name("shop-steel")}
    assert made["labels"] == {en.LABEL: "shop-steel", en.STACK_LABEL: "test"}
    assert made["enable_ipv6"] is False
    pool_cfg = dict(made["ipam"])["Config"][0]
    assert pool_cfg["Subnet"] == entry["subnet"]
    assert pool_cfg["Gateway"] == entry["gateway"]
    assert pool_cfg["IPRange"] == entry["ip_range"]
    # A second run reads it back and creates nothing.
    again = en.ensure(client, ["shop-steel"], POOL, "test", [])
    assert again["shop-steel"]["created"] is False
    assert again["shop-steel"]["subnet"] == entry["subnet"]
    assert len(client.networks.created) == 1


def test_ensure_dry_run_creates_nothing_and_says_would():
    client = _NetClient()
    out = en.ensure(client, ["shop-steel"], POOL, "test", [], dry_run=True)
    assert out["shop-steel"]["created"] == "would"
    assert client.networks.created == []


def test_prune_removes_unused_and_keeps_networks_in_use():
    a = _net_attrs("services-egress-a", "172.31.240.0/28", container="a")
    b = {**_net_attrs("services-egress-b", "172.31.240.16/28", container="b"),
         "Containers": {"id": {"Name": "b"}}}
    client = _NetClient([a, b])
    assert en.prune(client, [], "test") == {"removed": ["services-egress-a"],
                                             "kept": ["services-egress-b"]}


# ── the nftables file ────────────────────────────────────────────────────

_RULES = [
    {"container": "anchorgenius-steel", "bridge": en.bridge_name("anchorgenius-steel"),
     "address": "172.31.244.18", "port": 3000},
    {"container": "other-steel", "bridge": en.bridge_name("other-steel"),
     "address": "172.31.250.2", "port": 9222},
]


def _render_nft(rules: list[dict[str, Any]] = _RULES, **fleet: Any) -> str:
    from helpers import make_ansible_env

    env = make_ansible_env(_TEMPLATE_DIR)
    return env.get_template("bay-egress.conf.j2").render(
        ansible_managed="test",
        _egress_rules=rules,
        _egress_blocked=fleet.pop(
            "blocked", bay_egress_blocked_v4(["203.0.113.11", "203.0.113.12"])
        ),
        **fleet,
    )


def test_nft_file_replaces_only_its_own_tables():
    text = _render_nft()
    assert "flush ruleset" not in text
    for family in ("inet", "bridge"):
        assert f"table {family} bay_egress {{}}\ndelete table {family} bay_egress" in text
    tables = [ln for ln in text.splitlines() if ln.startswith("table ")]
    assert {t.split()[1] + " " + t.split()[2] for t in tables} == {
        "inet bay_egress", "bridge bay_egress"}


def test_nft_file_rules():
    text = _render_nft()
    for rule in _RULES:
        bridge, addr, port = rule["bridge"], rule["address"], rule["port"]
        assert (f'iifname "{bridge}" oifname "{bridge}" ip daddr {addr} tcp dport {port} '
                "ct state new accept") in text
        assert f'meta ibrname "{bridge}" ip daddr {addr} tcp dport {port} accept' in text
        assert (f'meta ibrname "{bridge}" ip saddr {addr} tcp sport {port} '
                "tcp flags & (syn | ack) != syn accept") in text
    assert "type filter hook forward priority -5; policy accept;" in text
    assert "type filter hook input priority -5; policy accept;" in text
    assert 'iifname "bayeg*" jump from_egress' in text
    assert "203.0.113.11/32" in text and "100.64.0.0/10" in text
    assert text.count("meta nfproto ipv6 counter drop") == 2
    assert "ether type ip6 counter drop" in text


def test_nft_base_chains_jump_only_from_egress_bridges():
    """Every base chain has policy accept and only jumps on a bayeg* match, so no other packet changes."""
    text = _render_nft()
    lines = [ln.strip() for ln in text.splitlines()]
    for i, line in enumerate(lines):
        if line.startswith("type filter hook"):
            assert "policy accept" in line
            body = []
            for nxt in lines[i + 1:]:
                if nxt == "}":
                    break
                body.append(nxt)
            assert body and all("bayeg*" in b and " jump " in f" {b}" for b in body), body


# ── egress_fleet = "web" in the nftables file ────────────────────────────

# sha256 of _render_nft() with the template of Bay 2.21.0, before egress_fleet.
_GOLDEN_NFT = "8e7682d8a2bf60cdac663724"  # the first 24 hex digits

_OTHER = ["198.51.100.7", "203.0.113.12"]
_SELF = ["203.0.113.11"]
_FLAGGED = [{**_RULES[0], "fleet_web": True}, {**_RULES[1], "fleet_web": False}]


def _sha(text: str) -> str:
    import hashlib

    return hashlib.sha256(text.encode()).hexdigest()


def test_nft_file_without_egress_fleet_is_byte_identical_to_before():
    assert _sha(_render_nft()).startswith(_GOLDEN_NFT)
    # The lists alone change nothing: only a flagged container opens them.
    unflagged = [{**r, "fleet_web": False} for r in _RULES]
    assert _sha(_render_nft(unflagged, _egress_fleet_other=_OTHER,
                            _egress_fleet_self=_SELF)).startswith(_GOLDEN_NFT)


def _chain(text: str, name: str) -> str:
    start = text.index(f"    chain {name} {{")
    return text[start:text.index("\n    }", start)]


def test_nft_fleet_rules_are_on_the_flagged_container_only_and_before_the_drops():
    text = _render_nft(_FLAGGED, _egress_fleet_other=_OTHER, _egress_fleet_self=_SELF)
    flagged, plain = _RULES[0], _RULES[1]
    fwd = (f'iifname "{flagged['bridge']}" oifname != "bayeg*" oifname != "tailscale*" '
           f"ip saddr {flagged['address']} "
           "ip daddr { 198.51.100.7, 203.0.113.12 } tcp dport { 80, 443 } ct state new "
           "counter accept")
    inp = (f'iifname "{flagged['bridge']}" ip saddr {flagged['address']} '
           "ip daddr { 203.0.113.11 } tcp dport { 80, 443 } ct state new counter accept")
    assert text.count(fwd) == 1 and text.count(inp) == 1
    # Nothing for the unflagged container on the same box.
    assert text.count("dport { 80, 443 }") == 2
    from_egress = _chain(text, "from_egress")
    assert plain["bridge"] not in from_egress.split(f'ip daddr {plain["address"]}')[1]
    order = ["ct state established,related accept", "meta nfproto ipv6 counter drop", fwd,
             'oifname "bayeg*" counter drop', "ip daddr @blocked_v4 limit rate",
             "ip daddr @blocked_v4 counter drop"]
    assert [from_egress.index(s) for s in order] == sorted(from_egress.index(s) for s in order)
    to_host = _chain(text, "egress_to_host")
    assert plain["bridge"] not in to_host and plain["address"] not in to_host
    order = ["ct state established,related accept", inp, "limit rate 10/minute", "counter drop"]
    assert [to_host.index(s) for s in order] == sorted(to_host.index(s) for s in order)
    assert inp not in from_egress and fwd not in to_host
    # Nothing in the bridge table, and the header names the exception.
    assert "80, 443" not in text[text.index("table bridge bay_egress {\n"):]
    assert 'egress_fleet = "web"' in text.split("table inet bay_egress {}")[0]


def test_nft_fleet_rules_need_a_non_empty_list():
    no_other = _render_nft(_FLAGGED, _egress_fleet_other=[], _egress_fleet_self=_SELF)
    assert "dport { 80, 443 }" not in _chain(no_other, "from_egress")
    assert "dport { 80, 443 }" in _chain(no_other, "egress_to_host")
    no_self = _render_nft(_FLAGGED, _egress_fleet_other=_OTHER, _egress_fleet_self=[])
    assert "dport { 80, 443 }" in _chain(no_self, "from_egress")
    assert "dport { 80, 443 }" not in _chain(no_self, "egress_to_host")
    neither = _render_nft(_FLAGGED)
    assert "dport { 80, 443 }" not in neither


# ── egress_ports in the nftables file ────────────────────────────────────

_DNS = ["1.1.1.1", "9.9.9.9"]
_PORTS = [80, 443, 8080, 8443]
_LIMITED = [{**_RULES[0], "ports": _PORTS, "dns": _DNS},
            {**_RULES[1], "ports": [], "dns": ["8.8.8.8"]}]


def _ports_rules(rule: dict[str, Any]) -> list[str]:
    bridge, addr = rule["bridge"], rule["address"]
    return [
        f'iifname "{bridge}" ip saddr {addr} ip daddr {{ {", ".join(rule["dns"])} }} '
        "meta l4proto { tcp, udp } th dport 53 ct state new accept",
        f'iifname "{bridge}" ip saddr {addr} tcp dport {{ {", ".join(map(str, rule["ports"]))} }} '
        "ct state new accept",
        f'iifname "{bridge}" ip saddr {addr} limit rate 10/minute burst 20 packets '
        'log prefix "bay-egress-port: " level info',
        f'iifname "{bridge}" ip saddr {addr} meta l4proto tcp ct state new reject with tcp reset',
        f'iifname "{bridge}" ip saddr {addr} counter drop',
    ]


def test_nft_file_without_egress_ports_is_byte_identical_to_before():
    assert _sha(_render_nft()).startswith(_GOLDEN_NFT)
    # An empty list, and dns lists beside it, change nothing: only a list opens the rules.
    empty = [{**r, "ports": [], "dns": ["1.1.1.1"]} for r in _RULES]
    assert _sha(_render_nft(empty)).startswith(_GOLDEN_NFT)
    unflagged = [{**r, "fleet_web": False, "ports": []} for r in _RULES]
    assert _sha(_render_nft(unflagged, _egress_fleet_other=_OTHER,
                            _egress_fleet_self=_SELF)).startswith(_GOLDEN_NFT)
    assert "egress_ports" not in _render_nft()


def test_nft_ports_rules_are_on_the_listed_container_only_and_after_the_blocked_drops():
    text = _render_nft(_LIMITED)
    from_egress = _chain(text, "from_egress")
    lines = _ports_rules(_LIMITED[0])
    for line in lines:
        assert from_egress.count(line) == 1, line
    # Nothing for the container without a list, and nothing in any other chain.
    assert text.count('log prefix "bay-egress-port: "') == 1
    assert text.count("th dport 53") == 1 and text.count("meta l4proto { tcp, udp }") == 1
    assert text.count("ct state new reject with tcp reset") == 1
    other = _RULES[1]
    assert not [ln for ln in from_egress.splitlines()
                if f'iifname "{other["bridge"]}" ip saddr' in ln]
    for chain in ("to_egress", "egress_to_host"):
        assert "egress_ports" not in _chain(text, chain)
    assert "bay-egress-port" not in text[text.index("table bridge bay_egress {\n"):]
    # Order: the blocked drops, then dns, then the ports, then the log, the reset, the drop.
    order = ["ct state established,related accept", "meta nfproto ipv6 counter drop",
             'oifname "bayeg*" counter drop', "ip daddr @blocked_v4 limit rate",
             "ip daddr @blocked_v4 counter drop", *lines]
    positions = [from_egress.index(s) for s in order]
    assert positions == sorted(positions)
    assert from_egress.rstrip().splitlines()[-1].strip() == lines[-1]


def test_nft_ports_dns_rule_lists_exactly_the_resolvers_of_that_service():
    both = [{**_RULES[0], "ports": [443], "dns": ["1.1.1.1", "9.9.9.9"]},
            {**_RULES[1], "ports": [22, 443], "dns": ["8.8.8.8"]}]
    text = _render_nft(both)
    dns_lines = [ln.strip() for ln in text.splitlines() if "th dport 53" in ln]
    assert len(dns_lines) == 2
    assert "ip daddr { 1.1.1.1, 9.9.9.9 } meta l4proto { tcp, udp } th dport 53" in dns_lines[0]
    assert "ip daddr { 8.8.8.8 } meta l4proto { tcp, udp } th dport 53" in dns_lines[1]
    assert both[0]["bridge"] in dns_lines[0] and both[1]["bridge"] in dns_lines[1]
    assert "tcp dport { 22, 443 }" in text and "tcp dport { 443 }" in text


def test_nft_ports_rules_come_after_the_egress_fleet_accepts():
    rules = [{**_LIMITED[0], "fleet_web": True}, _LIMITED[1]]
    text = _render_nft(rules, _egress_fleet_other=_OTHER, _egress_fleet_self=_SELF)
    from_egress = _chain(text, "from_egress")
    fleet = "ip daddr { 198.51.100.7, 203.0.113.12 } tcp dport { 80, 443 } ct state new counter accept"
    order = [fleet, "ip daddr @blocked_v4 counter drop", _ports_rules(rules[0])[0]]
    positions = [from_egress.index(s) for s in order]
    assert positions == sorted(positions)
    # The fleet accept for box addresses still rides on the chain before the ports rules.
    assert "dport { 80, 443 }" in _chain(text, "egress_to_host")


def test_nft_ports_header_renders_only_when_a_container_uses_the_key():
    head = _render_nft(_LIMITED).split("table inet bay_egress {}")[0]
    assert "egress_ports" in head and "bay-egress-port: " in head
    assert "egress_ports" not in _render_nft().split("table inet bay_egress {}")[0]


def test_egress_tasks_pass_the_ports_and_dns_to_the_firewall():
    tasks = yaml.safe_load(_EGRESS.read_text())
    fw = next(t for t in tasks if t["name"] == "Install the egress firewall")
    rules = fw["vars"]["_egress_rules"]
    assert "'ports': active_accessories[s].egress.ports | default([])" in rules
    assert "'dns': active_accessories[s].dns | default([])" in rules
    check = next(t for t in tasks if t["name"] == "Check the egress containers")
    assert any("egress.ports" in c and "dns" in c for c in check["ansible.builtin.assert"]["that"])


def _userns_nft() -> bool:
    if not shutil.which("nft") or not shutil.which("unshare"):
        return False
    probe = subprocess.run(["unshare", "-rn", "nft", "list", "ruleset"],
                           capture_output=True, text=True, check=False)
    return probe.returncode == 0


needs_nft = pytest.mark.skipif(not _userns_nft(),
                               reason="needs nft and an unprivileged user+net namespace")


@needs_nft
def test_nft_file_passes_nft_check_and_loads_twice(tmp_path):
    path = tmp_path / "bay-egress.conf"
    path.write_text(_render_nft())
    check = subprocess.run(["unshare", "-rn", "nft", "-c", "-f", str(path)],
                           capture_output=True, text=True, check=False)
    assert check.returncode == 0, check.stderr
    # In a throwaway netns: load, load again (the replace idiom), then remove
    # with the same stdin the prune task sends, twice (it must be idempotent).
    removal = next(t for t in yaml.safe_load(_PRUNE.read_text())
                   if t.get("block"))["block"][2]["ansible.builtin.command"]["stdin"]
    script = (
        f"nft -f {path} && nft -f {path} && nft list table inet bay_egress >/dev/null "
        f"&& printf '%s' \"$REMOVAL\" | nft -f - && printf '%s' \"$REMOVAL\" | nft -f - "
        "&& ! nft list table inet bay_egress 2>/dev/null"
    )
    run = subprocess.run(["unshare", "-rn", "sh", "-c", script], capture_output=True,
                         text=True, check=False, env={"REMOVAL": removal, "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"})
    assert run.returncode == 0, run.stderr


@needs_nft
def test_nft_file_with_egress_ports_passes_nft_check_and_loads(tmp_path):
    path = tmp_path / "bay-egress.conf"
    rules = [{**_LIMITED[0], "fleet_web": True}, _LIMITED[1]]
    path.write_text(_render_nft(rules, _egress_fleet_other=_OTHER, _egress_fleet_self=_SELF))
    check = subprocess.run(["unshare", "-rn", "nft", "-c", "-f", str(path)],
                           capture_output=True, text=True, check=False)
    assert check.returncode == 0, check.stderr
    run = subprocess.run(
        ["unshare", "-rn", "sh", "-c",
         f"nft -f {path} && nft -f {path} && nft list chain inet bay_egress from_egress"],
        capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, run.stderr
    assert "tcp dport { 80, 443, 8080, 8443 } ct state new accept" in run.stdout
    assert 'log prefix "bay-egress-port: " level info' in run.stdout


@needs_nft
def test_nft_file_with_egress_fleet_passes_nft_check_and_loads(tmp_path):
    path = tmp_path / "bay-egress.conf"
    path.write_text(_render_nft(_FLAGGED, _egress_fleet_other=_OTHER, _egress_fleet_self=_SELF))
    check = subprocess.run(["unshare", "-rn", "nft", "-c", "-f", str(path)],
                           capture_output=True, text=True, check=False)
    assert check.returncode == 0, check.stderr
    run = subprocess.run(
        ["unshare", "-rn", "sh", "-c",
         f"nft -f {path} && nft -f {path} && nft list chain inet bay_egress egress_to_host"],
        capture_output=True, text=True, check=False,
    )
    assert run.returncode == 0, run.stderr
    assert "tcp dport { 80, 443 }" in run.stdout


# ── tasks wiring ─────────────────────────────────────────────────────────


def _names(path: Path) -> list[str]:
    return [t["name"] for t in yaml.safe_load(path.read_text())]


def test_main_runs_egress_before_specs_and_reconcile_and_prune_after():
    tasks = yaml.safe_load(_MAIN.read_text())
    includes = [t.get("ansible.builtin.include_tasks") for t in tasks]
    egress = [i for i in includes if i != "volume_owners.yml"]
    assert egress == ["egress.yml", "build_specs.yml", "reconcile.yml", "egress_prune.yml"]
    full_pass = "container_lifecycle_only | default([]) | length == 0"
    assert tasks[0]["when"] == full_pass
    prune_when = tasks[includes.index("egress_prune.yml")]["when"]
    assert full_pass in prune_when and "not ansible_check_mode" in prune_when


def test_egress_tasks_create_networks_then_load_and_check_the_firewall():
    tasks = yaml.safe_load(_EGRESS.read_text())
    names = [t["name"] for t in tasks]
    assert names.index("Ensure the egress networks") < names.index("Install the egress firewall")
    fw = next(t for t in tasks if t["name"] == "Install the egress firewall")
    assert fw["become"] is True and fw["become_user"] == "root"
    inner = [t["name"] for t in fw["block"]]
    order = ["Render the egress firewall", "Load the egress firewall",
             "Check that the egress firewall is live for every egress container"]
    assert [inner.index(n) for n in order] == sorted(inner.index(n) for n in order)
    render = next(t for t in fw["block"] if t["name"] == "Render the egress firewall")
    assert render["ansible.builtin.template"]["validate"] == "nft -c -f %s"
    assert render["ansible.builtin.template"]["dest"] == "{{ _egress_conf }}"
    assert fw["vars"]["_egress_conf"] == "/etc/nftables.d/bay-egress.conf"
    ensure = next(t for t in tasks if t["name"] == "Ensure the egress networks")
    assert ensure["check_mode"] is False
    assert "{{ _egress_dry_flag }}" in ensure["ansible.builtin.script"]["cmd"]
    assert "--dry-run" in ensure["vars"]["_egress_dry_flag"]
    assert "ansible_check_mode" in ensure["vars"]["_egress_dry_flag"]


def _walk_tasks(tasks):
    for task in tasks or []:
        yield task
        for key in ("block", "rescue", "always"):
            yield from _walk_tasks(task.get(key))


def test_no_script_or_command_line_breaks_outside_jinja():
    """A folded scalar keeps a newline after a more-indented line. In a shell
    command that newline starts a second command: a live test box ran
    `--dry-run` as its own command, so `bay plan --remote` created egress
    networks."""
    role_tasks = Path(_EGRESS).parent
    for path in sorted(role_tasks.glob("*.yml")):
        for task in _walk_tasks(yaml.safe_load(path.read_text())):
            # `script` hands its line to a shell, so a newline splits it.
            # (`shell` tasks may hold a multi-line script on purpose.)
            body = task.get("ansible.builtin.script")
            cmd = body.get("cmd") if isinstance(body, dict) else body
            if not isinstance(cmd, str):
                continue
            outside = re.sub(r"\{\{.*?\}\}", "", cmd.rstrip("\n"), flags=re.S)
            assert "\n" not in outside, f"{path.name}: {task.get('name')}"


def test_every_root_task_of_the_prune_names_root():
    tasks = yaml.safe_load(_PRUNE.read_text())
    stat = tasks[0]
    assert stat["become_user"] == "root"
    block = tasks[1]["block"]
    for task in block:
        if "ansible.builtin.script" in task or "ansible.builtin.debug" in task:
            continue
        assert task.get("become_user") == "root", task["name"]


# ── rebuild.sh push path ─────────────────────────────────────────────────


def _rebuild(accessories: dict) -> str:
    from test_rebuild_config import _mixed_services, _render_rebuild_sh

    return _render_rebuild_sh(
        _mixed_services(), ["animals", "localapp"], git_deploy_services=["localapp"],
        accessories=accessories,
    )


def test_rebuild_attaches_the_egress_network_before_start_at_both_run_sites():
    accs = {"steel": {"image": "s:1", "egress": {"mode": "public", "port": 3000,
                                                 "clients": ["animals", "localapp"]}}}
    text = _rebuild(accs)
    for svc in ("animals", "localapp"):
        connect = f'docker network connect "services-egress-steel" "{svc}"'
        start = f'docker start "{svc}" >/dev/null'
        assert text.count(connect) == 1 and text.count(start) == 1
        assert text.index(connect) < text.index(start)
    assert text.count("    docker create \\") == 2
    assert text.count(" || return 1\n") >= 2
    subprocess.run(["bash", "-n"], input=text, text=True, check=True)


def test_rebuild_without_egress_is_byte_identical_to_no_accessories():
    """Control: a push of a container that is no client renders exactly as before."""
    accs = {"redis": {"image": "redis:7"}}
    assert _rebuild(accs) == _rebuild({})
    text = _rebuild({})
    assert "docker network connect" not in text
    assert "docker create" not in text


# ── the rules on real packets (throwaway network namespaces) ─────────────

_NETNS_BASE = r"""
set -e
mount -t tmpfs none /run
mkdir -p /run/netns
ip link set lo up
sysctl -qw net.ipv4.ip_forward=1
for n in steel app priv pub; do ip netns add $n; done
ip link add "$BR" type bridge
ip addr add 172.31.240.1/28 dev "$BR"
ip link set "$BR" up
for n in steel app; do
  ip link add v$n type veth peer name eth0 netns $n
  ip link set v$n master "$BR" up
  ip -n $n link set eth0 up
  ip -n $n link set lo up
done
ip -n steel addr add 172.31.240.2/28 dev eth0
ip -n steel route add default via 172.31.240.1
ip -n app addr add 172.31.240.8/28 dev eth0
for n in priv:10.9.0 pub:198.51.100; do
  name=${n%%:*}; net=${n#*:}
  ip link add v$name type veth peer name eth0 netns $name
  ip addr add $net.1/24 dev v$name
  ip link set v$name up
  ip -n $name addr add $net.2/24 dev eth0
  ip -n $name link set eth0 up
  ip -n $name route add default via $net.1
done
for n in priv pub app; do
  ip netns exec $n python3 -m http.server 8080 --bind 0.0.0.0 >/dev/null 2>&1 &
done
for port in 3000 8080; do
  ip netns exec steel python3 -m http.server $port --bind 0.0.0.0 >/dev/null 2>&1 &
done
python3 -m http.server 9999 --bind 0.0.0.0 >/dev/null 2>&1 &
"""

_NETNS_PROBE = r"""
sleep 1.5
probe() {
  if ip netns exec $1 timeout 1 bash -c "cat < /dev/null > /dev/tcp/$2/$3" 2>/dev/null
  then echo "open $1 $2:$3"; else echo "blocked $1 $2:$3"; fi
}
"""

_NETNS_SCRIPT = _NETNS_BASE + _NETNS_PROBE + r"""
# Control: before the rules everything is open, so each "blocked" below is the rules' doing.
for target in "steel 10.9.0.2 8080" "steel 172.31.240.1 9999" "steel 172.31.240.8 8080" \
              "app 172.31.240.2 8080"; do
  probe $target | sed 's/^/before /'
done
nft -f "$FW"
probe steel 198.51.100.2 8080
probe steel 10.9.0.2 8080
probe steel 172.31.240.1 9999
probe steel 172.31.240.8 8080
probe app 172.31.240.2 3000
probe app 172.31.240.2 8080
kill $(jobs -p) 2>/dev/null || true
"""


def _netns_ok() -> bool:
    if not all(shutil.which(t) for t in ("nft", "unshare", "ip", "timeout", "bash")):
        return False
    probe = subprocess.run(
        ["unshare", "-rnm", "--fork", "sh", "-c",
         "mount -t tmpfs none /run && mkdir -p /run/netns && ip netns add t && nft list ruleset"],
        capture_output=True, text=True, check=False,
    )
    return probe.returncode == 0


@pytest.mark.skipif(not _netns_ok(), reason="needs unprivileged user, net and mount namespaces")
def test_the_rules_hold_on_real_packets_without_br_netfilter(tmp_path):
    """A bridge, an egress container, a client, a private and a public host.

    br_netfilter is not loaded in a fresh namespace, so this also proves the
    bridge table alone keeps the egress container away from its client.
    """
    bridge = "bayegtest0"
    rule = {"container": "steel", "bridge": bridge, "address": "172.31.240.2", "port": 3000}
    fw = tmp_path / "fw.nft"
    fw.write_text(_render_nft([rule]))
    run = subprocess.run(
        ["unshare", "-rnm", "--fork", "bash", "-c", _NETNS_SCRIPT],
        capture_output=True, text=True, check=False, timeout=90,
        env={"BR": bridge, "FW": str(fw), "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
    )
    assert run.returncode == 0, run.stderr
    seen = set(run.stdout.split("\n"))
    assert {
        "open steel 198.51.100.2:8080",  # public internet
        "blocked steel 10.9.0.2:8080",  # private range
        "blocked steel 172.31.240.1:9999",  # the box, through the gateway
        "blocked steel 172.31.240.8:8080",  # its own client
        "open app 172.31.240.2:3000",  # the client calls it on its port
        "blocked app 172.31.240.2:8080",  # and on no other port
        "before open steel 10.9.0.2:8080",
        "before open steel 172.31.240.1:9999",
        "before open steel 172.31.240.8:8080",
        "before open app 172.31.240.2:8080",
    } <= seen, run.stdout


# ── egress_fleet = "web" on real packets ─────────────────────────────────
#
# The same box as above, plus:
#   fleet   another fleet box: 203.0.113.2 (in the fleet list) and 203.0.113.3
#           (a box that is also in bay_egress_blocked_extra), and 100.64.0.5,
#           a tailnet address. Listens on tcp 22, 80, 443, 8080 and udp 443.
#   lo      this box's own public address 203.0.113.100; the box listens on
#           tcp 22, 80 and 443 (Traefik on the host network).
#   plain   a second egress container without the key, on its own bridge
#           $BR2 (172.31.240.16/28) at .18.
#   app     the client of the flagged container gets a route through the
#           egress network, so its packets meet the rules on that bridge.
#   tsbox   a fleet box at 203.0.113.130 that this box routes through an
#           interface named tailscale0 (an exit node or accepted subnet
#           routes): the opening must not leave that way.
# A udp probe sends a tag; the listener touches /run/udp-<tag>.

_LISTEN = r"""
import socket, sys, threading
def tcp(port):
    s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("0.0.0.0", port)); s.listen(16)
    while True:
        c, _ = s.accept(); c.close()
def udp(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM); s.bind(("0.0.0.0", port))
    while True:
        data, _ = s.recvfrom(64); open("/run/udp-" + data.decode().strip(), "w").close()
for arg in sys.argv[1:]:
    target, port = (udp, int(arg[1:])) if arg.startswith("u") else (tcp, int(arg))
    threading.Thread(target=target, args=(port,), daemon=True).start()
threading.Event().wait()
"""

_NETNS_FLEET = r"""
ip netns add fleet
ip link add vfleet type veth peer name eth0 netns fleet
ip addr add 203.0.113.1/25 dev vfleet
ip link set vfleet up
ip route add 100.64.0.5/32 dev vfleet
ip -n fleet addr add 203.0.113.2/25 dev eth0
ip -n fleet addr add 203.0.113.3/25 dev eth0
ip -n fleet addr add 100.64.0.5/32 dev eth0
ip -n fleet link set eth0 up
ip -n fleet link set lo up
ip -n fleet route add default via 203.0.113.1
ip addr add 203.0.113.100/32 dev lo
ip netns add plain
ip link add "$BR2" type bridge
ip addr add 172.31.240.17/28 dev "$BR2"
ip link set "$BR2" up
ip link add vplain type veth peer name eth0 netns plain
ip link set vplain master "$BR2" up
ip -n plain link set eth0 up
ip -n plain addr add 172.31.240.18/28 dev eth0
ip -n plain route add default via 172.31.240.17
ip -n app route add default via 172.31.240.1
ip netns add tsbox
ip link add tailscale0 type veth peer name eth0 netns tsbox
ip addr add 100.64.1.1/24 dev tailscale0
ip link set tailscale0 up
ip route add 203.0.113.130/32 dev tailscale0
ip -n tsbox addr add 100.64.1.2/24 dev eth0
ip -n tsbox addr add 203.0.113.130/32 dev eth0
ip -n tsbox link set eth0 up
ip -n tsbox route add default via 100.64.1.1
ip netns exec tsbox python3 -c "$LISTEN" 443 >/dev/null 2>&1 &
ip netns exec fleet python3 -c "$LISTEN" 22 80 443 8080 u443 >/dev/null 2>&1 &
ip netns exec priv python3 -c "$LISTEN" 443 >/dev/null 2>&1 &
python3 -c "$LISTEN" 22 80 443 >/dev/null 2>&1 &
"""

_NETNS_FLEET_PROBES = r"""
uprobe() {
  ip netns exec $1 bash -c "echo $4 > /dev/udp/$2/$3" 2>/dev/null || true
  sleep 0.3
  if [ -e /run/udp-$4 ]; then echo "udp-open $1 $2:$3"; else echo "udp-blocked $1 $2:$3"; fi
}
# Control: before the rules every target answers.
for target in "steel 203.0.113.2 22" "steel 203.0.113.2 8080" "steel 203.0.113.3 443" \
              "steel 203.0.113.100 22" "steel 100.64.0.5 443" "steel 10.9.0.2 443" \
              "steel 172.31.240.1 443" "plain 203.0.113.2 443" "plain 203.0.113.100 443" \
              "app 203.0.113.2 443" "app 203.0.113.100 443" "steel 203.0.113.130 443"; do
  probe $target | sed 's/^/before /'
done
uprobe steel 203.0.113.2 443 before | sed 's/^/before /'
nft -f "$FW"
for target in "steel 203.0.113.2 443" "steel 203.0.113.2 80" "steel 203.0.113.2 22" \
              "steel 203.0.113.2 8080" "steel 203.0.113.100 443" "steel 203.0.113.100 80" \
              "steel 203.0.113.100 22" "steel 100.64.0.5 443" "steel 10.9.0.2 443" \
              "steel 172.31.240.1 443" "steel 203.0.113.3 443" "steel 198.51.100.2 8080" \
              "plain 203.0.113.2 443" "plain 203.0.113.100 443" "plain 198.51.100.2 8080" \
              "app 203.0.113.2 443" "app 203.0.113.100 443" "app 172.31.240.2 3000" \
              "steel 203.0.113.130 443"; do
  probe $target
done
uprobe steel 203.0.113.2 443 after
kill $(jobs -p) 2>/dev/null || true
"""

#: What the rules must do, probe by probe. ACCEPT is "open", DROP is "blocked".
_FLEET_EXPECT = {
    "open steel 203.0.113.2:443",  # another fleet box, https
    "open steel 203.0.113.2:80",  # and http
    "blocked steel 203.0.113.2:22",  # no ssh
    "blocked steel 203.0.113.2:8080",  # no other port
    "udp-blocked steel 203.0.113.2:443",  # no udp (QUIC) either
    "open steel 203.0.113.100:443",  # its own box, https (input hook)
    "open steel 203.0.113.100:80",  # and http
    "blocked steel 203.0.113.100:22",  # but not ssh
    "blocked steel 100.64.0.5:443",  # a tailnet address
    "blocked steel 10.9.0.2:443",  # a private address
    "blocked steel 172.31.240.1:443",  # the bridge gateway
    "blocked steel 203.0.113.3:443",  # a box in bay_egress_blocked_extra: the block wins
    "open steel 198.51.100.2:8080",  # the public internet, as before
    "blocked plain 203.0.113.2:443",  # an egress container without the key
    "blocked plain 203.0.113.100:443",
    "open plain 198.51.100.2:8080",
    "blocked app 203.0.113.2:443",  # a client on the flagged network gains nothing
    "blocked app 203.0.113.100:443",
    "open app 172.31.240.2:3000",  # and still calls the egress container
    "blocked steel 203.0.113.130:443",  # a fleet box routed through tailscale0
}
_FLEET_BEFORE = {
    "before open steel 203.0.113.2:22", "before open steel 203.0.113.2:8080",
    "before open steel 203.0.113.3:443", "before open steel 203.0.113.100:22",
    "before open steel 100.64.0.5:443", "before open steel 10.9.0.2:443",
    "before open steel 172.31.240.1:443", "before open plain 203.0.113.2:443",
    "before open plain 203.0.113.100:443", "before open app 203.0.113.2:443",
    "before open app 203.0.113.100:443", "before udp-open steel 203.0.113.2:443",
    "before open steel 203.0.113.130:443",
}


def _fleet_firewall() -> str:
    """The flagged steel and the unflagged plain, with lists from the real filters."""
    boxes = ["203.0.113.2", "203.0.113.3", "203.0.113.130", "100.64.0.5", "10.9.0.2"]
    extra = ["203.0.113.3"]
    rules = [
        {"container": "steel", "bridge": "bayegtest0", "address": "172.31.240.2",
         "port": 3000, "fleet_web": True},
        {"container": "plain", "bridge": "bayegtest1", "address": "172.31.240.18",
         "port": 3000, "fleet_web": False},
    ]
    return _render_nft(
        rules,
        blocked=bay_egress_blocked_v4(boxes + ["203.0.113.100"] + extra),
        _egress_fleet_other=bay_egress_fleet_v4(boxes, extra),
        _egress_fleet_self=bay_egress_fleet_v4(["203.0.113.100"], extra),
    )


@pytest.mark.skipif(not _netns_ok(), reason="needs unprivileged user, net and mount namespaces")
def test_egress_fleet_opens_only_the_web_ports_of_the_fleet_on_real_packets(tmp_path):
    """Forward hook (another box) and input hook (this box), br_netfilter off."""
    fw = tmp_path / "fw.nft"
    fw.write_text(_fleet_firewall())
    script = _NETNS_BASE + _NETNS_FLEET + _NETNS_PROBE + _NETNS_FLEET_PROBES
    run = subprocess.run(
        ["unshare", "-rnm", "--fork", "bash", "-c", script],
        capture_output=True, text=True, check=False, timeout=120,
        env={"BR": "bayegtest0", "BR2": "bayegtest1", "FW": str(fw), "LISTEN": _LISTEN,
             "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
    )
    assert run.returncode == 0, run.stderr
    seen = set(run.stdout.split("\n"))
    assert _FLEET_BEFORE <= seen, sorted(_FLEET_BEFORE - seen)
    assert _FLEET_EXPECT <= seen, sorted(_FLEET_EXPECT - seen)


# ── egress_ports on real packets ─────────────────────────────────────────
#
# The box above, plus on the pub namespace a second address 198.51.100.3 (the
# resolver) and listeners on tcp 22, 53, 443, 8443 and udp 53, 443; on the priv
# namespace a tailnet address, a link-local metadata address and an address in
# 172.16/12, each with a listener on tcp 80. The steel container may open tcp
# 80, 443, 8080 and 8443 and dns to 198.51.100.3 only.

_NETNS_PORTS = r"""
ip -n pub addr add 198.51.100.3/24 dev eth0
for a in 100.64.0.5 169.254.169.254 172.20.0.5; do
  ip -n priv addr add $a/32 dev eth0
  ip route add $a/32 dev vpriv
done
ip netns exec pub python3 -c "$LISTEN" 22 53 443 8443 u53 u443 >/dev/null 2>&1 &
ip netns exec priv python3 -c "$LISTEN" 80 >/dev/null 2>&1 &
"""

_NETNS_PORTS_PROBES = r"""
uprobe() {
  ip netns exec $1 bash -c "echo $4 > /dev/udp/$2/$3" 2>/dev/null || true
  sleep 0.3
  if [ -e /run/udp-$4 ]; then echo "udp-open $1 $2:$3"; else echo "udp-blocked $1 $2:$3"; fi
}
icmp() {
  command -v ping >/dev/null || return 0
  if ip netns exec steel ping -c1 -W1 198.51.100.2 >/dev/null 2>&1
  then echo "$1 icmp-open steel"; else echo "$1 icmp-blocked steel"; fi
}
TARGETS="198.51.100.2:22 198.51.100.2:53 198.51.100.2:8080 198.51.100.2:443 198.51.100.2:8443 \
         198.51.100.3:53 198.51.100.3:443 10.9.0.2:8080 100.64.0.5:80 169.254.169.254:80 \
         172.20.0.5:80 172.31.240.1:9999"
sweep() {
  for t in $TARGETS; do
    probe steel $(echo $t | cut -d: -f1) $(echo $t | cut -d: -f2) | sed "s/^/$1/"
  done
}
sweep "before "
uprobe steel 198.51.100.2 443 b443 | sed 's/^/before /'
uprobe steel 198.51.100.3 53 b53 | sed 's/^/before /'
icmp before
nft -f "$FW"
fast() {
  s=$(date +%s%N)
  rc=0
  ip netns exec steel timeout 3 bash -c "cat < /dev/null > /dev/tcp/$1/$2" 2>/dev/null || rc=$?
  echo "fast steel $1:$2 rc=$rc fast=$(( ($(date +%s%N) - s) / 1000000 < 1000 ))"
}
fast 198.51.100.2 22
fast 198.51.100.2 53
sweep ""
uprobe steel 198.51.100.3 53 a53
uprobe steel 198.51.100.2 53 x53
uprobe steel 198.51.100.2 443 q443
icmp after
echo "CHAIN-BEGIN"
nft list chain inet bay_egress from_egress
kill $(jobs -p) 2>/dev/null || true
"""


@pytest.mark.skipif(not _netns_ok(), reason="needs unprivileged user, net and mount namespaces")
def test_egress_ports_opens_only_the_listed_ports_and_dns_on_real_packets(tmp_path):
    """Forward hook, br_netfilter off: tcp to the list and dns to the resolvers only."""
    rules = [{"container": "steel", "bridge": "bayegtest0", "address": "172.31.240.2",
              "port": 3000, "fleet_web": False, "ports": _PORTS, "dns": ["198.51.100.3"]}]
    fw = tmp_path / "fw.nft"
    fw.write_text(_render_nft(rules, blocked=bay_egress_blocked_v4([])))
    script = _NETNS_BASE + _NETNS_PORTS + _NETNS_PROBE + _NETNS_PORTS_PROBES
    run = subprocess.run(
        ["unshare", "-rnm", "--fork", "bash", "-c", script],
        capture_output=True, text=True, check=False, timeout=120,
        env={"BR": "bayegtest0", "FW": str(fw), "LISTEN": _LISTEN,
             "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"},
    )
    assert run.returncode == 0, run.stderr
    out, _, chain = run.stdout.partition("CHAIN-BEGIN")
    seen = set(out.split("\n"))
    before = {f"before open steel {t}" for t in (
        "198.51.100.2:22", "198.51.100.2:53", "198.51.100.2:8080", "198.51.100.2:443",
        "198.51.100.2:8443", "198.51.100.3:53", "198.51.100.3:443", "10.9.0.2:8080",
        "100.64.0.5:80", "169.254.169.254:80", "172.20.0.5:80", "172.31.240.1:9999")}
    before |= {"before udp-open steel 198.51.100.2:443", "before udp-open steel 198.51.100.3:53"}
    assert before <= seen, sorted(before - seen)
    expect = {
        "open steel 198.51.100.2:8080", "open steel 198.51.100.2:443",
        "open steel 198.51.100.2:8443", "open steel 198.51.100.3:443",
        "blocked steel 198.51.100.2:22",  # any other tcp port
        "blocked steel 198.51.100.2:53",  # tcp dns to a host that is no resolver
        "open steel 198.51.100.3:53",  # tcp dns to its resolver
        "udp-open steel 198.51.100.3:53",  # udp dns to its resolver
        "udp-blocked steel 198.51.100.2:53",  # udp dns to anyone else
        "udp-blocked steel 198.51.100.2:443",  # QUIC
        "blocked steel 10.9.0.2:8080",  # a private address
        "blocked steel 100.64.0.5:80",  # a tailnet address
        "blocked steel 169.254.169.254:80",  # the metadata address
        "blocked steel 172.20.0.5:80",  # 172.16/12
        "blocked steel 172.31.240.1:9999",  # the bridge gateway
    }
    assert expect <= seen, sorted(expect - seen)
    # An unlisted tcp port gets a reset at once (rc 1, refused), not a timeout (rc 124).
    assert {"fast steel 198.51.100.2:22 rc=1 fast=1",
            "fast steel 198.51.100.2:53 rc=1 fast=1"} <= seen, sorted(
        s for s in seen if s.startswith("fast"))
    if "before icmp-open steel" in seen:
        assert "after icmp-blocked steel" in seen
    # The last rule counts what it drops.
    assert re.search(r"ip saddr 172\.31\.240\.2 counter packets [1-9]\d* bytes \d+ drop", chain), chain
    assert "reject with tcp reset" in chain
