"""Traefik v3 HTTP provider dynamic configuration compiler.

Compiles declarative :class:`bay_spec.models.TraefikRouteSpec` entries into
Traefik v3 HTTP provider JSON (``http.routers``, ``http.services``,
``http.middlewares``) with multi-box HA load-balancing, health checks,
Tailnet/VPN IPAllowList middlewares, passkey ForwardAuth, and security headers.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any

from .models import TraefikRouteSpec

DEFAULT_TAILNET_ALLOWLIST: tuple[str, ...] = (
    "100.64.0.0/10",
    "fd7a:115c:a1e0::/48",
    "127.0.0.1/32",
    "::1/128",
)

DEFAULT_PASSKEY_FORWARD_URL = "http://bay-auth:4180/verify"

SECURITY_HEADERS_MIDDLEWARE = "bay-security-headers"
TAILNET_ALLOWLIST_MIDDLEWARE = "bay-tailnet-allowlist"

_UNSAFE_NAME_RE = re.compile(r"[^A-Za-z0-9_-]+")


def _slug(value: str) -> str:
    cleaned = _UNSAFE_NAME_RE.sub("-", value.strip()).strip("-")
    return cleaned or "route"


def _security_headers_definition() -> dict[str, Any]:
    return {
        "headers": {
            "stsSeconds": 31536000,
            "stsIncludeSubdomains": True,
            "stsPreload": True,
            "contentTypeNosniff": True,
            "browserXssFilter": True,
            "frameDeny": True,
            "referrerPolicy": "strict-origin-when-cross-origin",
        }
    }


def _ip_allowlist_definition(cidrs: Sequence[str]) -> dict[str, Any]:
    return {
        "ipAllowList": {
            "sourceRange": list(cidrs),
        }
    }


def _passkey_forward_auth_definition(address: str) -> dict[str, Any]:
    return {
        "forwardAuth": {
            "address": address,
            "trustForwardHeader": True,
            "authResponseHeaders": [
                "X-Forwarded-User",
                "X-Auth-User",
                "X-Auth-Passkey-Verified",
            ],
        }
    }


def _build_rule(domain: str, path_prefix: str) -> str:
    """The router rule of a route: its host, and its path at a segment boundary.

    A bare ``PathPrefix(`/api`)`` also matches ``/api-admin``. The form is the
    one Bay renders for ``open`` paths: the path itself, or anything below it.
    A prefix that ends in ``/`` stays as it is, so ``/api/`` does not match ``/api``.
    """
    rule = f"Host(`{domain}`)"
    prefix = path_prefix.strip()
    if not prefix or prefix == "/":
        return rule
    if prefix.endswith("/"):
        return f"{rule} && PathPrefix(`{prefix}`)"
    return f"{rule} && (Path(`{prefix}`) || PathPrefix(`{prefix}/`))"


def _build_health_check(route: TraefikRouteSpec) -> dict[str, str] | None:
    path = route.health_path
    interval = "10s"
    timeout = "3s"
    for backend in route.backends:
        if not path and backend.health_path:
            path = backend.health_path
        if backend.health_interval:
            interval = backend.health_interval
        if backend.health_timeout:
            timeout = backend.health_timeout
        if path:
            break
    if not path and len(route.backends) > 1:
        # Multi-box / multi-replica HA routes default to active health checks so
        # Traefik automatically drains an unreachable box or replica.
        path = "/health"
    if not path:
        return None
    return {
        "path": path,
        "interval": interval,
        "timeout": timeout,
    }


def compile_traefik_dynamic_config(routes: Sequence[TraefikRouteSpec]) -> dict[str, Any]:
    """Compile ``routes`` into valid Traefik v3 HTTP provider JSON.

    A route with an explicit empty ``entrypoints`` is served nowhere and gets
    no router. Traefik reads an empty ``entryPoints`` list as "every default
    entry point", which would publish the route instead of closing it.
    """
    routes = [route for route in routes if route.entrypoints]
    routers: dict[str, dict[str, Any]] = {}
    services: dict[str, dict[str, Any]] = {}
    middlewares: dict[str, dict[str, Any]] = {}

    if routes:
        middlewares[SECURITY_HEADERS_MIDDLEWARE] = _security_headers_definition()

    seen_names: dict[str, int] = {}

    for route in routes:
        base_name = _slug(route.service_name or route.domain)
        idx = seen_names.get(base_name, 0)
        seen_names[base_name] = idx + 1
        key = base_name if idx == 0 else f"{base_name}-{idx + 1}"

        router_name = f"{key}-router"
        service_key = f"{key}-service"

        chain: list[str] = [SECURITY_HEADERS_MIDDLEWARE]

        if route.access in ("vpn", "tailnet"):
            if route.vpn_allowlist:
                mw_name = f"{key}-ipallow"
                middlewares[mw_name] = _ip_allowlist_definition(route.vpn_allowlist)
                chain.append(mw_name)
            else:
                middlewares.setdefault(
                    TAILNET_ALLOWLIST_MIDDLEWARE,
                    _ip_allowlist_definition(DEFAULT_TAILNET_ALLOWLIST),
                )
                chain.append(TAILNET_ALLOWLIST_MIDDLEWARE)

        if route.passkey_auth:
            mw_name = f"{key}-passkey"
            address = route.passkey_forward_url or DEFAULT_PASSKEY_FORWARD_URL
            middlewares[mw_name] = _passkey_forward_auth_definition(address)
            chain.append(mw_name)

        for custom_mw in route.middlewares:
            if custom_mw and custom_mw not in chain:
                chain.append(custom_mw)

        router_def: dict[str, Any] = {
            "rule": _build_rule(route.domain, route.path_prefix),
            "entryPoints": list(route.entrypoints),
            "service": service_key,
            "middlewares": chain,
        }
        if route.tls_certresolver:
            router_def["tls"] = {"certResolver": route.tls_certresolver}
        if route.priority is not None:
            router_def["priority"] = route.priority
        routers[router_name] = router_def

        hc = _build_health_check(route)
        weights = {b.weight for b in route.backends}
        if len(route.backends) > 1 and len(weights) > 1:
            # Distinct weights -> Traefik v3 weighted service referencing per-backend
            # loadBalancer sub-services so traffic splits accurately across boxes.
            weighted_entries: list[dict[str, Any]] = []
            for b_idx, backend in enumerate(route.backends, start=1):
                sub_name = f"{service_key}-b{b_idx}"
                sub_lb: dict[str, Any] = {
                    "passHostHeader": True,
                    "servers": [{"url": backend.url}],
                }
                sub_hc = (
                    {
                        "path": backend.health_path,
                        "interval": backend.health_interval or "10s",
                        "timeout": backend.health_timeout or "3s",
                    }
                    if backend.health_path
                    else hc
                )
                if sub_hc:
                    sub_lb["healthCheck"] = sub_hc
                services[sub_name] = {"loadBalancer": sub_lb}
                weighted_entries.append({"name": sub_name, "weight": max(1, backend.weight)})
            services[service_key] = {"weighted": {"services": weighted_entries}}
        else:
            lb: dict[str, Any] = {
                "passHostHeader": True,
                "servers": [{"url": b.url} for b in route.backends],
            }
            if hc:
                lb["healthCheck"] = hc
            services[service_key] = {"loadBalancer": lb}

    return {
        "http": {
            "routers": routers,
            "services": services,
            "middlewares": middlewares,
        }
    }
