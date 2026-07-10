from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_AGENTOS_ROOT = Path.home() / "agentos-engine"
DEFAULT_ALLOWED_PROJECT_ROOTS = (Path.home() / "projects", Path.home() / "workspace")


def _enabled(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "enabled"}


@dataclass(frozen=True)
class ExecutorConfig:
    data_root: Path = REPO_ROOT / "var" / "platform"
    agentos_root: Path = DEFAULT_AGENTOS_ROOT
    allowed_project_roots: tuple[Path, ...] = DEFAULT_ALLOWED_PROJECT_ROOTS
    auto_channel_enabled: bool = False
    claude_bin: str = "claude"
    codex_channel_enabled: bool = True
    codex_bin: str = "codex"
    codex_sandbox: str = "workspace-write"
    codex_model: str | None = None
    reaper_enabled: bool = True
    reaper_interval_s: float = 15.0
    reaper_pause_ttl_s: float = 180.0
    reaper_heartbeat_ttl_s: float = 180.0
    reaper_term_grace_s: float = 2.0
    memory_write_enabled: bool = True
    memory_root: Path | None = None
    launchd_observer_enabled: bool = True
    launchd_observer_interval_s: float = 60.0
    launchd_probe_timeout_s: float = 1.0
    launchd_probe_limit: int = 80
    launchd_probe_workers: int = 8
    bind_host: str = "127.0.0.1"
    port: int = 6891

    @classmethod
    def from_env(cls) -> "ExecutorConfig":
        roots_raw = os.environ.get("AGENTOS_ALLOWED_PROJECT_ROOTS")
        roots = (
            tuple(Path(part).expanduser() for part in roots_raw.split(os.pathsep) if part.strip())
            if roots_raw
            else DEFAULT_ALLOWED_PROJECT_ROOTS
        )
        return cls(
            data_root=Path(os.environ.get("AGENTOS_PLATFORM_ROOT", REPO_ROOT / "var" / "platform")).expanduser(),
            agentos_root=Path(os.environ.get("AGENTOS_ENGINE_ROOT", DEFAULT_AGENTOS_ROOT)).expanduser(),
            allowed_project_roots=roots,
            auto_channel_enabled=_enabled(os.environ.get("AGENTOS_AUTO_CHANNEL")),
            claude_bin=os.environ.get("AGENTOS_CLAUDE_BIN", "claude"),
            codex_channel_enabled=not os.environ.get("AGENTOS_CODEX_CHANNEL")
            or _enabled(os.environ.get("AGENTOS_CODEX_CHANNEL")),
            codex_bin=os.environ.get("AGENTOS_CODEX_BIN", "codex"),
            codex_sandbox=os.environ.get("AGENTOS_CODEX_SANDBOX", "workspace-write"),
            codex_model=os.environ.get("AGENTOS_CODEX_MODEL") or None,
            reaper_enabled=not os.environ.get("AGENTOS_REAPER") or _enabled(os.environ.get("AGENTOS_REAPER")),
            reaper_interval_s=float(os.environ.get("AGENTOS_REAPER_INTERVAL_S", "15")),
            reaper_pause_ttl_s=float(os.environ.get("AGENTOS_REAPER_PAUSE_TTL_S", "180")),
            reaper_heartbeat_ttl_s=float(os.environ.get("AGENTOS_REAPER_HEARTBEAT_TTL_S", "180")),
            reaper_term_grace_s=float(os.environ.get("AGENTOS_REAPER_TERM_GRACE_S", "2")),
            memory_write_enabled=not os.environ.get("AGENTOS_MEMORY_WRITE") or _enabled(os.environ.get("AGENTOS_MEMORY_WRITE")),
            memory_root=Path(os.environ["AGENTOS_MEMORY_ROOT"]).expanduser() if os.environ.get("AGENTOS_MEMORY_ROOT") else None,
            launchd_observer_enabled=not os.environ.get("AGENTOS_LAUNCHD_OBSERVER") or _enabled(os.environ.get("AGENTOS_LAUNCHD_OBSERVER")),
            launchd_observer_interval_s=float(os.environ.get("AGENTOS_LAUNCHD_OBSERVER_INTERVAL_S", "60")),
            launchd_probe_timeout_s=float(os.environ.get("AGENTOS_LAUNCHD_PROBE_TIMEOUT_S", "1")),
            launchd_probe_limit=int(os.environ.get("AGENTOS_LAUNCHD_PROBE_LIMIT", "80")),
            launchd_probe_workers=int(os.environ.get("AGENTOS_LAUNCHD_PROBE_WORKERS", "8")),
            port=int(os.environ.get("AGENTOS_EXECUTOR_PORT", "6891")),
        )

    @property
    def compiler_path(self) -> Path:
        return self.agentos_root / "plan-compile.js"

    @property
    def templates_dir(self) -> Path:
        return self.agentos_root / "mission-route" / "templates"

    @property
    def platform_templates_dir(self) -> Path:
        return REPO_ROOT / "executor" / "templates"

    def template_path(self, kind: str) -> Path:
        local = self.platform_templates_dir / f"plan.{kind}.json"
        return local if local.is_file() else self.templates_dir / f"plan.{kind}.json"

    def validate_project_root(self, value: str | Path | None) -> Path:
        candidate = Path(value).expanduser() if value else REPO_ROOT
        resolved = candidate.resolve(strict=True)
        if not resolved.is_dir():
            raise ValueError("project_root must be a directory")
        for root in self.allowed_project_roots:
            try:
                resolved.relative_to(root.expanduser().resolve(strict=True))
                return resolved
            except (ValueError, OSError):
                continue
        raise ValueError("project_root is outside the configured allowlist")
