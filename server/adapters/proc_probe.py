from __future__ import annotations

from pathlib import Path
from typing import Callable

from server.contracts import SourceResult
from server.proc import ProcCompleted, ProcError, run_template

Runner = Callable[..., ProcCompleted]

PGREP_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("proc_probe_pgrep_cc", "cc"),
    ("proc_probe_pgrep_codex", "codex_app"),
    ("proc_probe_pgrep_cursor", "cursor"),
)


def _parse_pid(line: str) -> int | None:
    first = line.strip().split(maxsplit=1)[0] if line.strip() else ""
    if not first.isdigit():
        return None
    return int(first)


class ProcProbeAdapter:
    id = "proc-probe"
    interval = 15

    def __init__(self, runner: Runner = run_template) -> None:
        self.runner = runner

    def collect(self) -> SourceResult:
        items: list[dict[str, str | int]] = []
        seen: set[int] = set()
        errors: list[dict[str, str]] = []

        for template, host_kind in PGREP_TEMPLATES:
            try:
                result = self.runner(template, check=False)
            except ProcError as exc:
                return exc.to_source_result({"items": [], "count": 0})
            if result.returncode not in {0, 1}:
                errors.append({"probe": host_kind, "reason": f"{Path(result.argv[0]).name} exited {result.returncode}"})
                continue
            for line in result.stdout.splitlines():
                pid = _parse_pid(line)
                if pid is None or pid in seen:
                    continue
                seen.add(pid)
                etime = self._etime(pid, errors)
                items.append({"pid": pid, "host_kind": host_kind, "etime": etime})

        data = {"items": items, "count": len(items)}
        if errors:
            data["errors"] = errors
            return SourceResult(status="degraded", error_code="parse_error", reason="process probe collected with skipped rows", partial=True, data=data)
        if not items:
            return SourceResult.empty("no Claude Code/Codex/Cursor host processes discovered", data=data)
        return SourceResult(status="ok", reason="process probe collected", data=data)

    def _etime(self, pid: int, errors: list[dict[str, str]]) -> str:
        try:
            result = self.runner("proc_probe_ps_etime", pid=str(pid), check=False)
        except ProcError as exc:
            errors.append({"pid": str(pid), "reason": exc.reason})
            return ""
        if result.returncode != 0:
            errors.append({"pid": str(pid), "reason": f"{Path(result.argv[0]).name} exited {result.returncode}"})
            return ""
        return result.stdout.strip().splitlines()[0].strip()[:40] if result.stdout.strip() else ""
