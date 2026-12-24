from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_AGENTOS_ROOT = Path.home() / "agentos-engine"
DEFAULT_ALLOWED_PROJECT_ROOTS = (REPO_ROOT, Path.home() / "projects", Path.home() / "workspace")
DEFAULT_WIKI_ROOT = Path.home() / "LLMwiki"
DEFAULT_CLAUDE_BIN = "claude"
# Used only when AGENTOS_CLAUDE_BIN points to a wrapper named "reclaude".
DEFAULT_RECLAUDE_CA = Path.home() / ".reclaude/ca.pem"
DEFAULT_RECLAUDE_STATE = Path.home() / ".reclaude/state.json"


def _enabled(value: str | None) -> bool:
    return str(value or "").strip().lower() in {"1", "true", "yes", "enabled"}


def _csv(value: str | None) -> tuple[str, ...]:
    return tuple(part.strip() for part in str(value or "").split(",") if part.strip())


@dataclass(frozen=True)
class ExecutorConfig:
    data_root: Path = REPO_ROOT / "var" / "platform"
    agentos_root: Path = DEFAULT_AGENTOS_ROOT
    allowed_project_roots: tuple[Path, ...] = DEFAULT_ALLOWED_PROJECT_ROOTS
    auto_channel_enabled: bool = False
    claude_bin: str = DEFAULT_CLAUDE_BIN
    reclaude_ca_path: Path = DEFAULT_RECLAUDE_CA
    reclaude_state_path: Path = DEFAULT_RECLAUDE_STATE
    claude_probe_timeout_s: float = 30.0
    codex_channel_enabled: bool = True
    codex_bin: str = "codex"
    codex_adapter: str | None = None
    codex_sandbox: str = "workspace-write"
    codex_model: str | None = None
    reaper_enabled: bool = True
    reaper_interval_s: float = 15.0
    reaper_pause_ttl_s: float = 180.0
    reaper_heartbeat_ttl_s: float = 180.0
    reaper_term_grace_s: float = 2.0
    memory_write_enabled: bool = True
    memory_root: Path | None = None
    companion_writeback_enabled: bool = False
    profile_root: Path = REPO_ROOT / "var" / "profile"
    profile_injection_enabled: bool = False
    public_url: str | None = None
    public_origins: tuple[str, ...] = ()
    trusted_write_networks: tuple[str, ...] = ("127.0.0.0/8", "::1/128")
    ntfy_url: str | None = None
    notification_interval_s: float = 5.0
    qmd_bin: str = "qmd"
    wiki_collection: str = "llmwiki"
    wiki_vault_root: Path = DEFAULT_WIKI_ROOT
    wiki_staging_root: Path | None = None
    wiki_goal_context_enabled: bool = False
    document_scan_limit: int = 5000
    document_index_timeout_s: float = 1200.0
    document_index_max_bytes: int = 256 * 1024 * 1024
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
            claude_bin=os.environ.get("AGENTOS_CLAUDE_BIN") or DEFAULT_CLAUDE_BIN,
            reclaude_ca_path=Path(os.environ.get("AGENTOS_RECLAUDE_CA", DEFAULT_RECLAUDE_CA)).expanduser(),
            reclaude_state_path=Path(os.environ.get("AGENTOS_RECLAUDE_STATE", DEFAULT_RECLAUDE_STATE)).expanduser(),
            claude_probe_timeout_s=float(os.environ.get("AGENTOS_CLAUDE_PROBE_TIMEOUT_S", "30")),
            codex_channel_enabled=not os.environ.get("AGENTOS_CODEX_CHANNEL")
            or _enabled(os.environ.get("AGENTOS_CODEX_CHANNEL")),
            codex_bin=os.environ.get("AGENTOS_CODEX_BIN", "codex"),
            codex_adapter=os.environ.get("AGENTOS_CODEX_ADAPTER") or None,
            codex_sandbox=os.environ.get("AGENTOS_CODEX_SANDBOX", "workspace-write"),
            codex_model=os.environ.get("AGENTOS_CODEX_MODEL") or None,
            reaper_enabled=not os.environ.get("AGENTOS_REAPER") or _enabled(os.environ.get("AGENTOS_REAPER")),
            reaper_interval_s=float(os.environ.get("AGENTOS_REAPER_INTERVAL_S", "15")),
            reaper_pause_ttl_s=float(os.environ.get("AGENTOS_REAPER_PAUSE_TTL_S", "180")),
            reaper_heartbeat_ttl_s=float(os.environ.get("AGENTOS_REAPER_HEARTBEAT_TTL_S", "180")),
            reaper_term_grace_s=float(os.environ.get("AGENTOS_REAPER_TERM_GRACE_S", "2")),
            memory_write_enabled=not os.environ.get("AGENTOS_MEMORY_WRITE") or _enabled(os.environ.get("AGENTOS_MEMORY_WRITE")),
            memory_root=Path(os.environ["AGENTOS_MEMORY_ROOT"]).expanduser() if os.environ.get("AGENTOS_MEMORY_ROOT") else None,
            companion_writeback_enabled=not os.environ.get("AGENTOS_COMPANION_WRITEBACK")
            or _enabled(os.environ.get("AGENTOS_COMPANION_WRITEBACK")),
            profile_root=Path(os.environ.get("AGENTOS_PROFILE_ROOT", REPO_ROOT / "var" / "profile")).expanduser(),
            profile_injection_enabled=not os.environ.get("AGENTOS_PROFILE_INJECTION")
            or _enabled(os.environ.get("AGENTOS_PROFILE_INJECTION")),
            public_url=os.environ.get("AGENTOS_PUBLIC_URL") or None,
            public_origins=_csv(os.environ.get("AGENTOS_PUBLIC_ORIGINS")),
            trusted_write_networks=_csv(os.environ.get("AGENTOS_TRUSTED_WRITE_NETWORKS")) or ("127.0.0.0/8", "::1/128"),
            ntfy_url=os.environ.get("AGENTOS_NTFY_URL") or None,
            notification_interval_s=float(os.environ.get("AGENTOS_NOTIFICATION_INTERVAL_S", "5")),
            qmd_bin=os.environ.get("AGENTOS_QMD_BIN", "qmd"),
            wiki_collection=os.environ.get("AGENTOS_WIKI_COLLECTION", "llmwiki"),
            wiki_vault_root=Path(os.environ.get("AGENTOS_WIKI_ROOT", DEFAULT_WIKI_ROOT)).expanduser(),
            wiki_staging_root=Path(os.environ["AGENTOS_WIKI_STAGING_ROOT"]).expanduser() if os.environ.get("AGENTOS_WIKI_STAGING_ROOT") else None,
            wiki_goal_context_enabled=not os.environ.get("AGENTOS_WIKI_GOAL_CONTEXT")
            or _enabled(os.environ.get("AGENTOS_WIKI_GOAL_CONTEXT")),
            document_scan_limit=int(os.environ.get("AGENTOS_DOCUMENT_SCAN_LIMIT", "5000")),
            document_index_timeout_s=float(os.environ.get("AGENTOS_DOCUMENT_INDEX_TIMEOUT_S", "1200")),
            document_index_max_bytes=int(os.environ.get("AGENTOS_DOCUMENT_INDEX_MAX_BYTES", str(256 * 1024 * 1024))),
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
