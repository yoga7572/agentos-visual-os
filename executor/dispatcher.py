from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import yaml

from executor.io import utc_now
from server.redact import redact_json


PROFILES_PATH = Path(__file__).with_name("runtime-profiles.yaml")
PROVIDERS = {"claude", "codex", "cursor"}
ADAPTERS = {"reclaude-cli", "app-server", "acp"}
SENSITIVE_KEYS = {"authorization", "x-api-key", "api_key", "token", "cookie", "password", "secret"}


def _safe_payload(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: "[REDACTED]" if key.lower() in SENSITIVE_KEYS else _safe_payload(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_safe_payload(item) for item in value]
    return value


class BindingRegistry:
    def __init__(self, path: Path = PROFILES_PATH) -> None:
        self.path = path
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict) or value.get("schema_version") != "agentos.runtime-profiles.v1":
            raise ValueError("runtime profile registry is invalid")
        profiles = value.get("profiles")
        bindings = value.get("bindings")
        if not isinstance(profiles, dict) or not isinstance(bindings, dict):
            raise ValueError("runtime profile registry is incomplete")
        for name, profile in profiles.items():
            if not isinstance(profile, dict) or profile.get("provider") not in PROVIDERS or profile.get("adapter") not in ADAPTERS:
                raise ValueError(f"runtime profile is invalid: {name}")
        if any(profile_name not in profiles for profile_name in bindings.values()):
            raise ValueError("runtime binding references an unknown profile")
        self._profiles = profiles
        self._bindings = bindings

    def resolve(self, agent_type: str) -> dict[str, Any]:
        name = self._bindings.get(agent_type)
        if not isinstance(name, str):
            raise ValueError(f"no runtime binding for agent type: {agent_type}")
        return {"profile": name, **redact_json(self._profiles[name])}

    def public_status(self) -> dict[str, Any]:
        return {
            "schema_version": "agentos.runtime-bindings.v1",
            "bindings": {key: self.resolve(key) for key in sorted(self._bindings)},
        }


def event_envelope(
    *,
    goal_id: str,
    node_id: str,
    provider: str,
    event_type: str,
    session_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if provider not in PROVIDERS:
        raise ValueError("dispatcher provider is invalid")
    return redact_json(
        {
            "schema_version": "agentos.provider-event.v1",
            "ts": utc_now(),
            "goal_id": goal_id,
            "node_id": node_id,
            "provider": provider,
            "session_id": session_id,
            "event_type": str(event_type)[:120],
            "payload": _safe_payload(payload or {}),
        }
    )


def cursor_status(binary: str = "cursor", minimum_version: str = "3.9.8") -> dict[str, Any]:
    path = shutil.which(binary)
    base = {"provider": "cursor", "adapter": "acp", "binary_available": path is not None, "minimum_version": minimum_version}
    if path is None:
        return {**base, "ready": False, "reason": "cursor_binary_missing"}
    try:
        completed = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=4, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return {**base, "ready": False, "reason": "cursor_version_unavailable"}
    match = re.search(r"\b(\d+)\.(\d+)\.(\d+)\b", completed.stdout)
    if completed.returncode != 0 or match is None:
        return {**base, "ready": False, "reason": "cursor_version_unparseable"}
    version = ".".join(match.groups())
    current = tuple(map(int, match.groups()))
    required = tuple(map(int, minimum_version.split(".")))
    ready = current >= required
    return {**base, "version": version, "ready": ready, "reason": "ready" if ready else "cursor_upgrade_required"}
