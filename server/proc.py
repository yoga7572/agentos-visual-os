from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from server.contracts import SourceResult

TRELLIS_BIN = Path.home() / ".nvm/versions/node/v24.15.0/bin/trellis"
TMUX_TIMEOUT_SECONDS = 3.0
TRELLIS_TIMEOUT_SECONDS = 10.0
_SOCKET_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")

TemplateName = Literal[
    "tmux_default_list_sessions",
    "tmux_socket_list_sessions",
    "tmux_default_list_panes",
    "tmux_socket_list_panes",
    "trellis_mem_projects",
    "trellis_mem_search",
]


@dataclass(frozen=True)
class ProcCompleted:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str


class ProcError(RuntimeError):
    def __init__(self, error_code: str, reason: str) -> None:
        super().__init__(reason)
        self.error_code = error_code
        self.reason = reason

    def to_source_result(self, data: dict | None = None) -> SourceResult:
        return SourceResult(
            status="error",
            error_code=self.error_code,
            reason=self.reason,
            partial=False,
            data={"items": [], "count": 0} if data is None else data,
        )


def _tmux_bin() -> str:
    path = shutil.which("tmux")
    if not path:
        raise ProcError("cmd_not_found", "tmux command not found")
    return path


def _trellis_bin() -> str:
    if not TRELLIS_BIN.exists() or not os.access(TRELLIS_BIN, os.X_OK):
        raise ProcError("cmd_not_found", f"trellis command not found: {TRELLIS_BIN}")
    return str(TRELLIS_BIN)


def _validate_socket_name(socket_name: str | None) -> str:
    if not socket_name or not _SOCKET_RE.fullmatch(socket_name):
        raise ProcError("parse_error", "invalid tmux socket name")
    return socket_name


def _argv_for_template(template: TemplateName, *, socket_name: str | None, cwd: str | None, query: str | None) -> tuple[list[str], float]:
    if template == "tmux_default_list_sessions":
        return [_tmux_bin(), "list-sessions"], TMUX_TIMEOUT_SECONDS
    if template == "tmux_socket_list_sessions":
        return [_tmux_bin(), "-L", _validate_socket_name(socket_name), "list-sessions"], TMUX_TIMEOUT_SECONDS
    if template == "tmux_default_list_panes":
        return [_tmux_bin(), "list-panes", "-a", "-F", "#{session_name}|#{window_index}|#{pane_index}|#{pane_current_path}|#{pane_pid}|#{pane_current_command}"], TMUX_TIMEOUT_SECONDS
    if template == "tmux_socket_list_panes":
        return [
            _tmux_bin(),
            "-L",
            _validate_socket_name(socket_name),
            "list-panes",
            "-a",
            "-F",
            "#{session_name}|#{window_index}|#{pane_index}|#{pane_current_path}|#{pane_pid}|#{pane_current_command}",
        ], TMUX_TIMEOUT_SECONDS
    if template == "trellis_mem_projects":
        return [_trellis_bin(), "mem", "projects", "--platform", "claude"], TRELLIS_TIMEOUT_SECONDS
    if template == "trellis_mem_search":
        if cwd is None or query is None:
            raise ProcError("parse_error", "trellis search requires server-selected cwd and query")
        return [_trellis_bin(), "mem", "search", "--platform", "claude", query, "--cwd", cwd, "--json", "--limit", "20"], TRELLIS_TIMEOUT_SECONDS
    raise ProcError("parse_error", "unknown command template")


def run_template(
    template: TemplateName,
    *,
    socket_name: str | None = None,
    cwd: str | None = None,
    query: str | None = None,
    check: bool = True,
) -> ProcCompleted:
    argv, timeout = _argv_for_template(template, socket_name=socket_name, cwd=cwd, query=query)
    try:
        completed = subprocess.run(argv, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError as exc:
        raise ProcError("cmd_not_found", f"command not found: {Path(argv[0]).name}") from exc
    except PermissionError as exc:
        raise ProcError("permission_denied", f"command permission denied: {Path(argv[0]).name}") from exc
    except subprocess.TimeoutExpired as exc:
        raise ProcError("timeout", f"command timed out after {timeout:.0f}s: {Path(argv[0]).name}") from exc

    result = ProcCompleted(tuple(argv), completed.returncode, completed.stdout, completed.stderr)
    if check and result.returncode != 0:
        stderr = result.stderr.strip().splitlines()[0] if result.stderr.strip() else "command returned non-zero"
        raise ProcError("parse_error", f"{Path(argv[0]).name} exited {result.returncode}: {stderr[:240]}")
    return result
