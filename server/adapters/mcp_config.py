from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from server.contracts import SourceResult


DEFAULT_CLAUDE_JSON_PATH = Path.home() / ".claude.json"
MCP_SECTIONS = ("mcpServers", "globalMcpServers")


def _url_host(url: str) -> str | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    hostname = parts.hostname
    if not hostname:
        return None
    if parts.port is not None:
        return f"{hostname}:{parts.port}"
    return hostname


def _project_server(section: str, name: str, config: Any) -> dict[str, Any] | None:
    if not isinstance(config, dict):
        return None
    item: dict[str, Any] = {
        "name": name,
        "state": "declared",
        "section": section,
    }
    if isinstance(config.get("type"), str):
        item["type"] = config["type"]
    if isinstance(config.get("url"), str):
        host = _url_host(config["url"])
        if host:
            item["url_host"] = host
    if isinstance(config.get("command"), str):
        item["command_basename"] = Path(config["command"]).name
    return item


class McpConfigAdapter:
    id = "mcp-config"
    interval = 300

    def __init__(self, path: str | Path = DEFAULT_CLAUDE_JSON_PATH) -> None:
        self.path = Path(path).expanduser()

    def collect(self) -> SourceResult:
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return SourceResult(
                status="error",
                error_code="permission_denied",
                reason=f".claude.json not found: {self.path}",
                data={"items": [], "count": 0},
            )
        except PermissionError as exc:
            return SourceResult(status="error", error_code="permission_denied", reason=str(exc), data={"items": [], "count": 0})
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return SourceResult(
                status="error",
                error_code="parse_error",
                reason=f"cannot parse .claude.json: {exc.__class__.__name__}",
                data={"items": [], "count": 0},
            )

        if not isinstance(loaded, dict):
            return SourceResult(status="error", error_code="parse_error", reason=".claude.json must be an object", data={"items": [], "count": 0})

        present_sections = [section for section in MCP_SECTIONS if section in loaded]
        if not present_sections:
            return SourceResult.empty(".claude.json has no mcpServers/globalMcpServers keys", data={"items": [], "count": 0})

        items: list[dict[str, Any]] = []
        for section in MCP_SECTIONS:
            servers = loaded.get(section, {})
            if servers is None:
                continue
            if not isinstance(servers, dict):
                return SourceResult(
                    status="error",
                    error_code="parse_error",
                    reason=f"{section} must be an object",
                    data={"items": [], "count": 0},
                )
            for name, config in servers.items():
                item = _project_server(section, str(name), config)
                if item is not None:
                    items.append(item)

        data = {"items": items, "count": len(items)}
        if not items:
            return SourceResult.empty("no MCP servers declared", data=data)
        return SourceResult(status="ok", reason="MCP declarations collected", data=data)

