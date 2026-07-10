from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from server.adapters.agentos_runs import AgentosRunsAdapter
from server.adapters.cc_live import CCLiveAdapter
from server.adapters.claude_sessions import ClaudeSessionsAdapter
from server.adapters.codex_events import CodexEventsAdapter
from server.adapters.fanout_live import FanoutLiveAdapter
from server.adapters.hooks import HooksAdapter
from server.adapters.mcp_config import McpConfigAdapter
from server.adapters.proc_probe import ProcProbeAdapter
from server.adapters.qmd_freshness import QmdFreshnessAdapter
from server.adapters.sessions_status import SessionsStatusAdapter
from server.adapters.skills import SkillsAdapter
from server.adapters.tmux import TmuxAdapter
from server.adapters.trellis_tasks import TrellisTasksAdapter
from server.contracts import SourceResult


class Adapter(Protocol):
    id: str
    interval: int

    def collect(self) -> SourceResult: ...


@dataclass(frozen=True)
class SourceDefinition:
    id: str
    name: str
    adapter: str
    factory: Callable[[], Adapter] | None = None


SOURCE_DEFINITIONS: list[SourceDefinition] = [
    SourceDefinition("tmux", "tmux", "tmux", TmuxAdapter),
    SourceDefinition("trellis-tasks", "trellis tasks", "trellis_tasks", TrellisTasksAdapter),
    SourceDefinition("trellis-mem", "trellis mem", "trellis_mem"),
    SourceDefinition("claude-sessions", "claude sessions", "claude_sessions", ClaudeSessionsAdapter),
    SourceDefinition("qmd-freshness", "qmd freshness", "qmd_freshness", QmdFreshnessAdapter),
    SourceDefinition("agentos-runs", "agentos runs", "agentos_runs", AgentosRunsAdapter),
    SourceDefinition("skills", "skills", "skills", SkillsAdapter),
    SourceDefinition("mcp-config", "MCP 配置清单（声明态）", "mcp_config", McpConfigAdapter),
    SourceDefinition("hooks", "hooks", "hooks", HooksAdapter),
    SourceDefinition("codex-events", "codex 事件流", "codex_events", CodexEventsAdapter),
    SourceDefinition("cc-live", "Claude Code 实况", "cc_live", CCLiveAdapter),
    SourceDefinition("fanout-live", "fan-out 实况", "fanout_live", FanoutLiveAdapter),
    SourceDefinition("proc-probe", "宿主进程探测", "proc_probe", ProcProbeAdapter),
    SourceDefinition("sessions-status", "Claude sessions status", "sessions_status", SessionsStatusAdapter),
]


SOURCE_IDS = {source.id for source in SOURCE_DEFINITIONS}


def connected_adapters() -> dict[str, Adapter]:
    return {source.id: source.factory() for source in SOURCE_DEFINITIONS if source.factory is not None}
