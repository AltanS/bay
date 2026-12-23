"""Declarative Headscale HuJSON ACL policy compiler and bidirectional auditor.

Generates clean, least-privilege Headscale ACL policies from declarative
``boxes``, ``projects``, ``operators``, and ``tailnet_routes`` definitions,
and provides :func:`audit_acl_bidirectional` to detect BOTH inbound and
outbound half-listing bugs before a policy is applied.
"""
from __future__ import annotations

import ipaddress
import re
from collections.abc import Mapping, Sequence
from typing import Any


def _is_ip_or_cidr(token: str) -> bool:
    try:
        ipaddress.ip_network(token, strict=False)
        return True
    except ValueError:
        return False


#: ``*``, or ports and port ranges with commas: ``22``, ``80,443``, ``8000-8010``.
_PORTS = re.compile(r"\*|\d+(?:-\d+)?(?:\s*,\s*\d+(?:-\d+)?)*")

#: Principals whose own name has a colon.
_PREFIXES = ("tag:", "group:", "autogroup:")


def _compact(ports: str) -> str:
    """Ports without white space: Headscale refuses ``22, 443``."""
    return "".join(ports.split())


def _parse_principal(token: str) -> tuple[str, str | None]:
    """Split ``<principal>[:<ports>]`` into ``(principal, ports)``; ports is None without any.

    "db1" -> ("db1", None)                 "db1:5432" -> ("db1", "5432")
    "tag:agent" -> ("tag:agent", None)     "tag:agent:22" -> ("tag:agent", "22")
    "[fd7a::1]:443" -> ("fd7a::1", "443")  "fd7a::1" -> ("fd7a::1", None)

    The split is at the last colon, and only when a port, a range or ``*``
    follows it. An IPv6 address without brackets never has ports: its last
    group cannot be told from a port.
    """
    text = token.strip()
    if text.startswith("["):
        address, bracket, rest = text[1:].partition("]")
        prefix, colon, ports = rest.partition(":")  # "[fd7a::]/48:443" has a prefix length
        if bracket and _is_ip_or_cidr(address + prefix):
            if not colon:
                return address + prefix, None
            if _PORTS.fullmatch(ports.strip()):
                return address + prefix, _compact(ports)
        return text, None
    if _is_ip_or_cidr(text):
        return text, None
    kind = next((p for p in _PREFIXES if text.startswith(p)), "")
    name, colon, ports = text[len(kind) :].rpartition(":")
    if colon and name and _PORTS.fullmatch(ports.strip()):
        return kind + name, _compact(ports)
    return text, None


def _format_dst(principal: str, ports: str) -> str:
    """``<principal>:<ports>``, the form of a Headscale destination.

    An IPv6 address gets brackets, so that its end and the port stay apart.
    """
    if ":" in principal and "/" not in principal and _is_ip_or_cidr(principal):
        return f"[{principal}]:{ports}"
    return f"{principal}:{ports}"


def _with_ports(token: str, default_ports: str) -> str:
    """``token`` as a destination: with its own ports, or with ``default_ports``."""
    principal, ports = _parse_principal(token)
    return _format_dst(principal, ports or default_ports)


def _principal(token: str) -> str:
    """``token`` as a source, which has no ports."""
    return _parse_principal(token)[0]


def _split_dst(dst: str) -> tuple[str, str]:
    """Split a Headscale ``host:port`` destination into ``(principal, ports)``."""
    principal, ports = _parse_principal(dst)
    return principal, ports or "*"


def _str_list(raw: object) -> list[str]:
    """One string, or a list of them, as a list of non-empty strings."""
    items = [raw] if isinstance(raw, str) else list(raw) if isinstance(raw, list | tuple) else []
    return [text for item in items if (text := str(item).strip())]


def _first_set(source: Mapping[str, Any], *keys: str) -> Any:
    """The first value of ``keys`` that is set. Empty is set; only an absent key or None is not."""
    return next((source[key] for key in keys if source.get(key) is not None), None)


def _ports_to_spec(ports: Sequence[int | str] | int | str | None, default: str = "*") -> str:
    """Ports as Headscale writes them (``22,443``). ``default`` when ``ports`` is None.

    Raises ValueError for an empty value. It says "no port", and Headscale has
    no rule for that; it used to become ``*``, which is every port.
    """
    if ports is None:
        return default
    items = [ports] if isinstance(ports, int | str) else ports
    normalized = [text for p in items if (text := _compact(str(p)))]
    if not normalized:
        raise ValueError(
            f"ports is empty ({ports!r}): list the ports, write '*' for all of them, "
            "or remove the rule"
        )
    return ",".join(normalized)


def _add_rule(
    rules: list[dict[str, Any]],
    seen: set[tuple[tuple[str, ...], tuple[str, ...]]],
    src: Sequence[str],
    dst: Sequence[str],
) -> None:
    src_t = tuple(sorted({str(s).strip() for s in src if str(s).strip()}))
    dst_t = tuple(sorted({str(d).strip() for d in dst if str(d).strip()}))
    if not src_t or not dst_t:
        return
    key = (src_t, dst_t)
    if key in seen:
        return
    seen.add(key)
    rules.append({"action": "accept", "src": list(src_t), "dst": list(dst_t)})


def compile_headscale_acl(
    boxes: Mapping[str, Any],
    projects: Sequence[Mapping[str, Any]],
    operators: Sequence[Mapping[str, Any]],
    tailnet_routes: Sequence[Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Compile declarative fleet/project definitions into a Headscale HuJSON policy."""
    hosts: dict[str, str] = {}
    groups: dict[str, list[str]] = {}
    tag_owners: dict[str, list[str]] = {
        "tag:box": ["group:admins"],
        "tag:bayd": ["group:admins"],
    }
    acls: list[dict[str, Any]] = []
    seen_rules: set[tuple[tuple[str, ...], tuple[str, ...]]] = set()

    # 1. Boxes -> hosts + tagOwners
    for box_name, raw_box in sorted(boxes.items()):
        box_cfg = raw_box if isinstance(raw_box, Mapping) else {}
        ip = str(box_cfg.get("tailnet_ip") or box_cfg.get("ip") or "").strip()
        if ip:
            hosts[str(box_name)] = ip
        for tag in box_cfg.get("tags") or ():
            tag_str = str(tag).strip()
            if tag_str:
                if not tag_str.startswith("tag:"):
                    tag_str = f"tag:{tag_str}"
                tag_owners.setdefault(tag_str, ["group:admins"])

    # 2. Operators -> groups + operator access rules
    admins: list[str] = []
    regular_ops: list[str] = []
    for op in operators:
        user = str(op.get("user") or op.get("email") or op.get("name") or "").strip()
        if not user:
            continue
        role = str(op.get("role") or "operator").lower()
        if role in ("admin", "owner"):
            admins.append(user)
        else:
            regular_ops.append(user)
        for grp in op.get("groups") or ():
            grp_name = str(grp).strip()
            if grp_name:
                if not grp_name.startswith("group:"):
                    grp_name = f"group:{grp_name}"
                groups.setdefault(grp_name, []).append(user)
        # Explicit operator box/access scoping
        op_boxes = [str(b).strip() for b in (op.get("boxes") or ()) if str(b).strip()]
        op_ports = _ports_to_spec(op.get("ports"), "22,443,9443")
        if op_boxes:
            _add_rule(acls, seen_rules, [user], [_with_ports(b, op_ports) for b in op_boxes])
        for entry in _str_list(op.get("access")):
            _add_rule(acls, seen_rules, [user], [_with_ports(entry, "*")])

    if admins:
        groups["group:admins"] = sorted(set(admins))
        _add_rule(acls, seen_rules, ["group:admins"], ["*:*"])
    if regular_ops:
        groups["group:operators"] = sorted(set(regular_ops))
        if hosts:
            _add_rule(
                acls,
                seen_rules,
                ["group:operators"],
                [f"{b}:443,9443" for b in sorted(hosts)],
            )

    for grp_name in list(groups):
        groups[grp_name] = sorted(set(groups[grp_name]))

    # 3. Projects -> multi-box bidirectional mesh + declarative allow rules
    for project in projects:
        proj_boxes = [str(b).strip() for b in (project.get("boxes") or ()) if str(b).strip()]
        if not proj_boxes and project.get("box"):
            proj_boxes = [str(project["box"]).strip()]
        proj_ports = _ports_to_spec(_first_set(project, "ports", "backend_ports"), "443")

        # Multi-box HA mesh: every peer in the project can reach every other peer
        # bidirectionally so cross-box Traefik HA and state replication never half-list.
        if len(proj_boxes) >= 2:
            for src_box in proj_boxes:
                peers = [f"{dst_box}:{proj_ports}" for dst_box in proj_boxes if dst_box != src_box]
                _add_rule(acls, seen_rules, [src_box], peers)

        # Declarative `allow` list (outbound from project boxes, or structured rules)
        for allow_item in project.get("allow") or ():
            if isinstance(allow_item, str):
                target, port_spec = _split_dst(allow_item.strip())
                if target and proj_boxes:
                    _add_rule(acls, seen_rules, proj_boxes, [_format_dst(target, port_spec)])
                    if target in hosts:
                        # Ensure peer box also has a symmetric return path when both are boxes
                        _add_rule(
                            acls,
                            seen_rules,
                            [target],
                            [f"{b}:{proj_ports}" for b in proj_boxes],
                        )
            elif isinstance(allow_item, Mapping):
                raw_src = _first_set(allow_item, "src", "from")
                src_list = proj_boxes if raw_src is None else _str_list(raw_src)
                target = str(allow_item.get("target") or allow_item.get("to") or "").strip()
                port_spec = _ports_to_spec(_first_set(allow_item, "ports", "port"))
                bidirectional = bool(allow_item.get("bidirectional", False))
                if src_list and target:
                    _add_link(
                        acls,
                        seen_rules,
                        src_list,
                        [target],
                        port_spec,
                        _ports_to_spec(allow_item.get("reverse_ports"), port_spec)
                        if bidirectional
                        else None,
                    )

        # Project-level tailnet routes
        for route in project.get("tailnet") or ():
            if isinstance(route, Mapping):
                _compile_tailnet_route(route, acls, seen_rules)

    # 4. Explicit tailnet_routes
    for route in tailnet_routes:
        _compile_tailnet_route(route, acls, seen_rules)

    return {
        "hosts": hosts,
        "groups": groups,
        "tagOwners": tag_owners,
        "acls": acls,
    }


def _add_link(
    acls: list[dict[str, Any]],
    seen_rules: set[tuple[tuple[str, ...], tuple[str, ...]]],
    src: Sequence[str],
    dst: Sequence[str],
    ports: str,
    reverse_ports: str | None,
) -> None:
    """The rule ``src`` -> ``dst``, and the one back when ``reverse_ports`` is set.

    An entry with its own ports keeps them where it is the destination.
    """
    sources = [_principal(s) for s in src]
    _add_rule(acls, seen_rules, sources, [_with_ports(d, ports) for d in dst])
    if reverse_ports is not None:
        targets = [_principal(d) for d in dst]
        _add_rule(acls, seen_rules, targets, [_with_ports(s, reverse_ports) for s in src])


def _compile_tailnet_route(
    route: Mapping[str, Any],
    acls: list[dict[str, Any]],
    seen_rules: set[tuple[tuple[str, ...], tuple[str, ...]]],
) -> None:
    src = _str_list(route.get("from") if "from" in route else route.get("src"))
    dst = _str_list(route.get("to") if "to" in route else route.get("dst"))
    if not src or not dst:
        return
    ports = _ports_to_spec(_first_set(route, "ports", "port"))
    bidirectional = bool(route.get("bidirectional", True))
    reverse_ports = _ports_to_spec(route.get("reverse_ports"), ports) if bidirectional else None
    _add_link(acls, seen_rules, src, dst, ports, reverse_ports)


def audit_acl_bidirectional(
    policy: Mapping[str, Any],
    expected_peers: Sequence[tuple[str, str]] = (),
    boxes: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Audit a Headscale ACL policy for inbound AND outbound half-listing bugs.

    Catches four classes of misconfiguration:
    1. ``undefined_principal``: an ACL rule references a host, group, or tag
       not declared in ``hosts``/``groups``/``tagOwners``.
    2. ``missing_reverse_rule``: node A can reach node B, or ``(A, B)`` is in
       ``expected_peers``, without the corresponding reverse path B -> A.
    3. ``inbound_only``: a declared box appears as a destination (inbound)
       without any outbound rule (missing from ``src``).
    4. ``outbound_only``: a declared box appears as a source (outbound)
       without any inbound rule (missing from ``dst``).

    Returns a list of finding dicts (empty list means clean).
    """
    raw_hosts = policy.get("hosts")
    hosts: Mapping[str, Any] = raw_hosts if isinstance(raw_hosts, Mapping) else {}
    raw_groups = policy.get("groups")
    groups: Mapping[str, Any] = raw_groups if isinstance(raw_groups, Mapping) else {}
    raw_tag_owners = policy.get("tagOwners")
    tag_owners: Mapping[str, Any] = (
        raw_tag_owners if isinstance(raw_tag_owners, Mapping) else {}
    )
    raw_acls_val = policy.get("acls")
    raw_acls: Sequence[Any] = raw_acls_val if isinstance(raw_acls_val, Sequence) else ()

    known_hosts = {str(k) for k in hosts}
    if boxes:
        known_hosts |= {str(k) for k in boxes}
    known_groups = {str(k) for k in groups}
    known_tags = {str(k) for k in tag_owners}
    known_users = {
        str(member)
        for members in groups.values()
        if isinstance(members, Sequence) and not isinstance(members, str)
        for member in members
    }

    findings: list[dict[str, Any]] = []
    directed_edges: set[tuple[str, str]] = set()
    outbound_hosts: set[str] = set()
    inbound_hosts: set[str] = set()
    wildcard_src = False
    wildcard_dst = False

    def _is_known(principal: str) -> bool:
        if principal == "*" or _is_ip_or_cidr(principal):
            return True
        if principal.startswith("group:"):
            return principal in known_groups
        if principal.startswith("tag:"):
            return principal in known_tags
        if "@" in principal:
            return True  # email / user principal
        return principal in known_hosts or principal in known_users

    for rule in raw_acls:
        if not isinstance(rule, Mapping) or rule.get("action") != "accept":
            continue
        srcs = [str(s).strip() for s in (rule.get("src") or ()) if str(s).strip()]
        dsts = [_split_dst(str(d).strip())[0] for d in (rule.get("dst") or ()) if str(d).strip()]

        for s in srcs:
            if not _is_known(s):
                findings.append(
                    {
                        "kind": "undefined_principal",
                        "direction": "outbound",
                        "src": s,
                        "dst": "",
                        "detail": (
                            f"ACL src principal {s!r} is not defined in hosts/groups/tagOwners"
                        ),
                    }
                )
            if s == "*":
                wildcard_src = True
            elif s in known_hosts:
                outbound_hosts.add(s)

        for d in dsts:
            if not _is_known(d):
                findings.append(
                    {
                        "kind": "undefined_principal",
                        "direction": "inbound",
                        "src": "",
                        "dst": d,
                        "detail": (
                            f"ACL dst principal {d!r} is not defined in hosts/groups/tagOwners"
                        ),
                    }
                )
            if d == "*":
                wildcard_dst = True
            elif d in known_hosts:
                inbound_hosts.add(d)

        for s in srcs:
            for d in dsts:
                if s != d:
                    directed_edges.add((s, d))

    def _can_reach(a: str, b: str) -> bool:
        return (
            (a, b) in directed_edges
            or ("*", b) in directed_edges
            or (a, "*") in directed_edges
            or ("*", "*") in directed_edges
        )

    # Check host-to-host peer edges for symmetry (half-listed box peers)
    checked_pairs: set[tuple[str, str]] = set()
    for s, d in sorted(directed_edges):
        if s in known_hosts and d in known_hosts:
            pair = (min(s, d), max(s, d))
            if pair in checked_pairs:
                continue
            checked_pairs.add(pair)
            if not _can_reach(d, s):
                findings.append(
                    {
                        "kind": "missing_reverse_rule",
                        "direction": "inbound",
                        "src": d,
                        "dst": s,
                        "detail": (
                            f"half-listed peer link: {s!r} -> {d!r} is allowed "
                            f"but reverse {d!r} -> {s!r} is missing"
                        ),
                    }
                )

    # Check explicitly expected bidirectional peers
    for a, b in expected_peers:
        if not _can_reach(a, b):
            findings.append(
                {
                    "kind": "missing_reverse_rule",
                    "direction": "outbound",
                    "src": a,
                    "dst": b,
                    "detail": f"expected peer rule {a!r} -> {b!r} is missing",
                }
            )
        if not _can_reach(b, a):
            findings.append(
                {
                    "kind": "missing_reverse_rule",
                    "direction": "inbound",
                    "src": b,
                    "dst": a,
                    "detail": f"expected peer rule {b!r} -> {a!r} is missing",
                }
            )

    # Check per-box inbound-only vs outbound-only half-listing
    for host in sorted(known_hosts):
        has_out = host in outbound_hosts or wildcard_src
        has_in = host in inbound_hosts or wildcard_dst
        if has_in and not has_out:
            findings.append(
                {
                    "kind": "inbound_only",
                    "direction": "outbound",
                    "src": host,
                    "dst": "",
                    "detail": (
                        f"box {host!r} has inbound ACL rules but no outbound rules "
                        "(half-listed inbound only)"
                    ),
                }
            )
        elif has_out and not has_in:
            findings.append(
                {
                    "kind": "outbound_only",
                    "direction": "inbound",
                    "src": "",
                    "dst": host,
                    "detail": (
                        f"box {host!r} has outbound ACL rules but no inbound rules "
                        "(half-listed outbound only)"
                    ),
                }
            )

    return findings
