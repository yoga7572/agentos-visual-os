from __future__ import annotations

import ipaddress
import json
import os
import shutil
import subprocess
import threading
import time
from typing import Any
from urllib.parse import urlsplit

from executor.io import utc_now


_TAILSCALE_CACHE_LOCK = threading.Lock()
_TAILSCALE_CACHE: dict[tuple[str, ...], tuple[float, dict[str, Any]]] = {}
TAILSCALE_PROBE_TTL_S = 10.0
TAILSCALE_RESPONSE_LIMIT = 1024 * 1024


def normalize_origin(value: str) -> str:
    raw = str(value or "").strip()
    parsed = urlsplit(raw)
    if not parsed.scheme or not parsed.hostname or parsed.username or parsed.password or "*" in parsed.netloc:
        raise ValueError("public origin must be an absolute URL without credentials")
    if parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
        raise ValueError("public origin cannot contain a path, query, or fragment")
    loopback = parsed.hostname in {"127.0.0.1", "::1", "localhost"}
    if parsed.scheme != "https" and not (loopback and parsed.scheme == "http"):
        raise ValueError("non-loopback public origins must use https")
    return f"{parsed.scheme}://{parsed.netloc}".rstrip("/")


def allowed_origins(config: Any, *, panel_port: str, executor_port: str) -> set[str]:
    origins = {
        "http://127.0.0.1:6890",
        "http://localhost:6890",
        "http://127.0.0.1:6891",
        "http://localhost:6891",
        f"http://127.0.0.1:{panel_port}",
        f"http://localhost:{panel_port}",
        f"http://127.0.0.1:{executor_port}",
        f"http://localhost:{executor_port}",
    }
    if len(config.public_origins) > 8:
        raise ValueError("at most eight public origins may be configured")
    origins.update(normalize_origin(value) for value in config.public_origins)
    return origins


def trusted_write_networks(config: Any) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    networks = []
    permitted = (
        ipaddress.ip_network("127.0.0.0/8"),
        ipaddress.ip_network("::1/128"),
        ipaddress.ip_network("100.64.0.0/10"),
        ipaddress.ip_network("fd7a:115c:a1e0::/48"),
    )
    for raw in config.trusted_write_networks:
        try:
            network = ipaddress.ip_network(raw, strict=True)
        except ValueError as exc:
            raise ValueError(f"invalid trusted write network: {raw}") from exc
        if not any(network.version == parent.version and network.subnet_of(parent) for parent in permitted):
            raise ValueError(f"trusted write network is outside loopback/Tailscale ranges: {raw}")
        networks.append(network)
    loopbacks = (ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("::1/128"))
    for network in loopbacks:
        if network not in networks:
            networks.append(network)
    return tuple(networks)


def client_is_trusted(host: str, networks: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]) -> bool:
    if host in {"localhost", "testclient"}:
        return True
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return False
    return any(address.version == network.version and address in network for network in networks)


def execution_capacity() -> dict[str, Any]:
    cpu_count = os.cpu_count() or 2
    workflow_limit = min(16, max(1, cpu_count - 2))
    return {
        "host_logical_cpus": cpu_count,
        "workflow_active_limit": workflow_limit,
        "excess_workflow_nodes": "queued",
        "agentos_global_goal_limit": None,
        "agentos_global_goal_limit_reason": "G6-b durable queue is not implemented; do not read pending nodes as active workers",
    }


def _tailscale_json(binary: str, argv: list[str]) -> dict[str, Any] | None:
    try:
        completed = subprocess.run(
            [binary, *argv],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode != 0 or len(completed.stdout.encode("utf-8")) > TAILSCALE_RESPONSE_LIMIT:
        return None
    try:
        value = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    return value if isinstance(value, dict) else None


def _project_strings(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [item for row in value for item in _project_strings(row)]
    if isinstance(value, dict):
        return [*map(str, value.keys()), *(item for row in value.values() for item in _project_strings(row))]
    return []


def remote_access_status(config: Any) -> dict[str, Any]:
    public_url = normalize_origin(config.public_url) if config.public_url else None
    configured_origins = {normalize_origin(value) for value in config.public_origins}
    settings_configured = bool(public_url and public_url in configured_origins)
    binary = shutil.which("tailscale")
    panel_port = str(os.environ.get("AVOS_PORT", "6890"))
    executor_port = str(getattr(config, "port", os.environ.get("AGENTOS_EXECUTOR_PORT", "6891")))
    base = {
        "provider": "tailscale-serve",
        "tailscale_installed": binary is not None,
        "settings_configured": settings_configured,
        "configured": settings_configured,
        "connected": False,
        "tailscale_connected": False,
        "serve_applied": False,
        "public_url": public_url,
        "executor_path": "/executor",
        "authentication": "tailnet identity",
        "bind": "loopback-only",
        "checked_at": utc_now(),
    }
    if not settings_configured:
        return {**base, "state": "unconfigured", "reason": "public_url_and_origin_required"}
    if binary is None:
        return {**base, "state": "unavailable", "reason": "tailscale_not_installed"}
    cache_key = (binary, public_url or "", panel_port, executor_port)
    with _TAILSCALE_CACHE_LOCK:
        cached = _TAILSCALE_CACHE.get(cache_key)
        if cached and time.monotonic() - cached[0] < TAILSCALE_PROBE_TTL_S:
            return dict(cached[1])
    connection = _tailscale_json(binary, ["status", "--json"])
    backend_state = str((connection or {}).get("BackendState") or "").lower()
    tailscale_connected = backend_state == "running"
    serve = _tailscale_json(binary, ["serve", "status", "--json"]) if tailscale_connected else None
    projected = "\n".join(_project_strings(serve)).lower() if serve else ""
    public_host = (urlsplit(public_url).hostname or "").lower() if public_url else ""
    panel_target = f"127.0.0.1:{panel_port}"
    executor_target = f"127.0.0.1:{executor_port}"
    serve_applied = bool(public_host and public_host in projected and panel_target in projected and executor_target in projected)
    connected = tailscale_connected and serve_applied
    if not tailscale_connected:
        state, reason = "configured-disconnected", "tailscale_not_connected"
    elif not serve_applied:
        state, reason = "configured-disconnected", "tailscale_serve_not_applied"
    else:
        state, reason = "connected", "tailscale_serve_verified"
    result = {
        **base,
        "state": state,
        "reason": reason,
        "connected": connected,
        "tailscale_connected": tailscale_connected,
        "serve_applied": serve_applied,
    }
    with _TAILSCALE_CACHE_LOCK:
        _TAILSCALE_CACHE[cache_key] = (time.monotonic(), result)
    return dict(result)
