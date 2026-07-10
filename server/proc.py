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
PROC_PROBE_TIMEOUT_SECONDS = 2.0
PROC_PROBE_PATTERNS = {
    "cc": "(^|/)claude(\\s|$)",
    "codex_app": "(^|/)Codex\\.app/Contents/MacOS/Codex$",
    "cursor": "(^|/)Cursor\\.app/Contents/MacOS/Cursor$",
}
_SOCKET_RE = re.compile(r"^[A-Za-z0-9_.-]{1,120}$")
_PID_RE = re.compile(r"^[0-9]{1,10}$")

TemplateName = Literal[
    "tmux_default_list_sessions",
    "tmux_socket_list_sessions",
    "tmux_default_list_panes",
    "tmux_socket_list_panes",
    "trellis_mem_projects",
    "trellis_mem_search",
    "proc_probe_pgrep_cc",
    "proc_probe_pgrep_codex",
    "proc_probe_pgrep_cursor",
    "proc_probe_ps_etime",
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


def _pgrep_bin() -> str:
    path = shutil.which("pgrep")
    if not path:
        raise ProcError("cmd_not_found", "pgrep command not found")
    return path


def _ps_bin() -> str:
    path = shutil.which("ps")
    if not path:
        raise ProcError("cmd_not_found", "ps command not found")
    return path


def _validate_socket_name(socket_name: str | None) -> str:
    if not socket_name or not _SOCKET_RE.fullmatch(socket_name):
        raise ProcError("parse_error", "invalid tmux socket name")
    return socket_name


def _validate_pid(pid: str | None) -> str:
    if not pid or not _PID_RE.fullmatch(pid):
        raise ProcError("parse_error", "invalid pid")
    return pid


def _argv_for_template(template: TemplateName, *, socket_name: str | None, cwd: str | None, query: str | None, pid: str | None) -> tuple[list[str], float]:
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
    # Process probe templates intentionally execute only pgrep/ps. The
    # claude/codex/Cursor strings below are fixed match patterns, not spawn
    # targets, so static checks must key off argv[0] rather than every arg.
    if template == "proc_probe_pgrep_cc":
        return [_pgrep_bin(), "-fl", PROC_PROBE_PATTERNS["cc"]], PROC_PROBE_TIMEOUT_SECONDS
    if template == "proc_probe_pgrep_codex":
        return [_pgrep_bin(), "-fl", PROC_PROBE_PATTERNS["codex_app"]], PROC_PROBE_TIMEOUT_SECONDS
    if template == "proc_probe_pgrep_cursor":
        return [_pgrep_bin(), "-fl", PROC_PROBE_PATTERNS["cursor"]], PROC_PROBE_TIMEOUT_SECONDS
    if template == "proc_probe_ps_etime":
        return [_ps_bin(), "-o", "etime=", "-p", _validate_pid(pid)], PROC_PROBE_TIMEOUT_SECONDS
    raise ProcError("parse_error", "unknown command template")


def run_template(
    template: TemplateName,
    *,
    socket_name: str | None = None,
    cwd: str | None = None,
    query: str | None = None,
    pid: str | None = None,
    check: bool = True,
) -> ProcCompleted:
    argv, timeout = _argv_for_template(template, socket_name=socket_name, cwd=cwd, query=query, pid=pid)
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
