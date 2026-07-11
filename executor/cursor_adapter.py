from __future__ import annotations

from pathlib import Path
from typing import Any

from executor.dispatcher import cursor_status


class CursorACPAdapter:
    """Fail-closed Cursor binding until the desktop CLI exposes the required ACP contract."""

    def __init__(self, binary: str = "cursor", minimum_version: str = "3.9.8") -> None:
        self.binary = binary
        self.minimum_version = minimum_version

    def status(self) -> dict[str, Any]:
        return cursor_status(self.binary, self.minimum_version)

    def prepare(self, *, project_root: Path, run_root: Path) -> dict[str, Any]:
        status = self.status()
        if not status.get("ready"):
            raise ValueError(f"Cursor ACP is unavailable: {status.get('reason', 'unknown')}")
        if not project_root.is_absolute() or not run_root.is_absolute():
            raise ValueError("Cursor ACP roots must be absolute")
        return {
            "provider": "cursor",
            "adapter": "acp",
            "project_root": str(project_root),
            "run_root": str(run_root),
            "approval_mode": "human",
            "state_ssot": "goal/node/artifact/gate",
        }
