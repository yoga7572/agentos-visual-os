from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Callable

from server.contracts import SourceResult
from server.proc import ProcCompleted, ProcError, run_template

TMUX_SOCKET_TMPDIR = Path(f"/private/tmp/tmux-{os.getuid()}")
NO_SERVER_MARKERS = ("no server running", "failed to connect", "No such file", "error connecting")
Runner = Callable[..., ProcCompleted]


def _socket_dir() -> Path:
    return Path(os.environ.get("TMUX_TMPDIR") or TMUX_SOCKET_TMPDIR).expanduser()


def enumerate_sockets(socket_dir: Path | None = None) -> list[str]:
    base = socket_dir or _socket_dir()
    names = ["default"]
    try:
        for child in sorted(base.iterdir(), key=lambda path: path.name):
            if child.name not in names and not child.name.startswith("."):
                names.append(child.name)
    except OSError:
        pass
    return names


def _is_no_server(result: ProcCompleted) -> bool:
    combined = f"{result.stderr}\n{result.stdout}"
    return result.returncode != 0 and any(marker in combined for marker in NO_SERVER_MARKERS)


def _to_int(value: str) -> int | None:
    try:
        return int(value)
    except ValueError:
        return None


def _parse_pane_line(socket_name: str, line: str) -> dict[str, Any] | None:
    parts = line.split("|", 5)
    if len(parts) != 6:
        return None
    return {
        "socket": socket_name,
        "session_name": parts[0],
        "window_index": _to_int(parts[1]),
        "pane_index": _to_int(parts[2]),
        "pane_current_path": parts[3],
        "pane_pid": _to_int(parts[4]),
        "pane_current_command": parts[5],
    }


class TmuxAdapter:
    id = "tmux"
    interval = 5

    def __init__(self, runner: Runner = run_template, socket_dir: Path | None = None) -> None:
        self.runner = runner
        self.socket_dir = socket_dir

    def _template(self, socket_name: str, action: str) -> str:
        if socket_name == "default":
            return f"tmux_default_{action}"
        return f"tmux_socket_{action}"

    def collect(self) -> SourceResult:
        sockets = enumerate_sockets(self.socket_dir)
        items: list[dict[str, Any]] = []
        connected: list[str] = []
        no_server: list[str] = []
        errors: list[dict[str, str]] = []

        for socket_name in sockets:
            try:
                sessions = self.runner(self._template(socket_name, "list_sessions"), socket_name=None if socket_name == "default" else socket_name, check=False)
            except ProcError as exc:
                return exc.to_source_result({"items": [], "count": 0, "sockets_checked": sockets})
            if _is_no_server(sessions):
                no_server.append(socket_name)
                continue
            if sessions.returncode != 0:
                errors.append({"socket": socket_name, "error_code": "parse_error", "reason": sessions.stderr.strip()[:240]})
                continue

            connected.append(socket_name)
            try:
                panes = self.runner(self._template(socket_name, "list_panes"), socket_name=None if socket_name == "default" else socket_name, check=False)
            except ProcError as exc:
                return exc.to_source_result({"items": [], "count": 0, "sockets_checked": sockets, "sockets_connected": connected})
            if panes.returncode != 0:
                errors.append({"socket": socket_name, "error_code": "parse_error", "reason": panes.stderr.strip()[:240]})
                continue
            for line in panes.stdout.splitlines():
                if not line.strip():
                    continue
                item = _parse_pane_line(socket_name, line)
                if item is None:
                    errors.append({"socket": socket_name, "error_code": "parse_error", "reason": "pane line parse failed"})
                else:
                    items.append(item)

        data: dict[str, Any] = {
            "items": items,
            "count": len(items),
            "sockets_checked": sockets,
            "sockets_connected": connected,
        }
        if errors:
            data["errors"] = errors
            return SourceResult(status="degraded", error_code="parse_error", reason="one or more tmux sockets failed to parse", partial=True, data=data)
        if not connected:
            data["sockets_no_server"] = no_server
            return SourceResult.empty("tmux 未运行", data=data)
        return SourceResult(status="ok", reason="tmux panes collected", data=data)
