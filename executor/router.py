from __future__ import annotations

import re
from typing import Any


RULES: list[tuple[str, str, re.Pattern[str]]] = [
    ("R2", "irreversible", re.compile(r"\b(?:git\s+push|merge\s+(?:the\s+)?pr|release)\b|推送|合并\s*PR|发版", re.I)),
    ("R3", "irreversible", re.compile(r"\b(?:deploy|restart\s+(?:the\s+)?service|kubectl\s+apply)\b|部署|重启服务|上线", re.I)),
    ("R4", "irreversible", re.compile(r"\b(?:publish|send\s+(?:an?\s+)?external\s+message)\b|对外发布|投稿|群发", re.I)),
    ("R6", "irreversible", re.compile(r"settings\.json|CLAUDE\.md|全局配置|安装\s*hook|install\s+hook", re.I)),
    ("R7", "irreversible", re.compile(r"\b(?:launchctl|crontab|cron\s+job)\b|开机启动|定时任务", re.I)),
    ("R9", "irreversible", re.compile(r"\b(?:DROP\s+TABLE|ALTER\s+TABLE|database\s+migration)\b|删表|数据库迁移|结构变更", re.I)),
    ("R11", "irreversible", re.compile(r"\b(?:destroy|delete\s+(?:the\s+)?(?:volume|cluster|bucket))\b|销毁资源|删除容器卷", re.I)),
    ("R12", "irreversible", re.compile(r"\b(?:archive|move)\s+(?:the\s+)?(?:files?|documents?)\b|归档(?:项目)?(?:过程)?文档|移动.+文件", re.I)),
    ("R5", "m2-approval", re.compile(r"\b(?:spend|paid\s+api|budget)\b|花钱|付费调用|预算", re.I)),
    ("R8", "m2-approval", re.compile(r"\b(?:bulk\s+(?:post|upload)|mass\s+send)\b|批量外发|批量上传", re.I)),
    ("R10", "m2-approval", re.compile(r"\b(?:cookie|password|credential|api[_ -]?key|secret)\b|凭据|密钥|密码", re.I)),
]

TYPE_PATTERNS = {
    "loop": re.compile(r"\bloop\b|长跑|持续(?:执行|巡检|迭代|优化)|反复迭代|直到.+(?:完成|收敛|通过)|watchdog|monitor\s+until", re.I),
    "ops": re.compile(r"部署|发布|push|重启|迁移|清理|禁用|归档|移动.+文件|launchctl|deploy|release|archive\s+(?:files?|documents?)", re.I),
    "review": re.compile(r"审查|复核|核验|对证|查\s*bug|review|code\s+review|audit", re.I),
    "research": re.compile(r"调研|研究|对比|选型|深挖|比较|最佳实践|research|investigate", re.I),
    "implement": re.compile(r"实现|落地|写|改|加|重构|修复|搭建|build|fix|feature|implement", re.I),
}

SINGLE_RE = re.compile(r"单步|一步|一个事实|改一行|看一个文件|single[- ]step", re.I)
LONG_RE = re.compile(r"彻夜|长期|全链路|完整闭环|平台|多项目|端到端|long[- ]chain|overnight|end[- ]to[- ]end", re.I)
TRELLIS_RE = re.compile(r">\s*8|超过\s*8|常驻\s*worker|worker\s*pool|跨\s*Claude\s*\+?\s*Codex", re.I)
NEGATION_RE = re.compile(r"不要|不得|禁止|无需|不允许|do\s+not|don't|without|never", re.I)


def _rule_is_actionable(goal: str, pattern: re.Pattern[str]) -> bool:
    for match in pattern.finditer(goal):
        clause_start = max(goal.rfind(mark, 0, match.start()) for mark in "。；，,;.!?\n") + 1
        prefix = goal[clause_start : match.start()]
        if not NEGATION_RE.search(prefix[-32:]):
            return True
    return False


def classify_goal(goal: str) -> dict[str, Any]:
    matches = [{"rule": rule, "risk": risk} for rule, risk, pattern in RULES if _rule_is_actionable(goal, pattern)]
    risk = "none"
    if any(item["risk"] == "irreversible" for item in matches):
        risk = "irreversible"
    elif any(item["risk"] == "m2-approval" for item in matches):
        risk = "m2-approval"

    task_type = "chat"
    research_intent = TYPE_PATTERNS["research"].search(goal) is not None
    loop_match = TYPE_PATTERNS["loop"].search(goal)
    ops_match = TYPE_PATTERNS["ops"].search(goal)
    if loop_match:
        task_type = "loop"
    elif ops_match:
        task_type = "ops"
    else:
        matches_by_position = []
        for candidate in ("research", "implement", "review"):
            match = TYPE_PATTERNS[candidate].search(goal)
            if match:
                matches_by_position.append((match.start(), candidate))
        if matches_by_position:
            task_type = min(matches_by_position)[1]
    if task_type in {"implement", "ops"} and risk == "none":
        risk = "local-write"

    if LONG_RE.search(goal) or len(goal) > 240:
        scale = "long-chain"
    elif SINGLE_RE.search(goal) and len(goal) < 180:
        scale = "single-step"
    elif task_type == "chat" and len(goal) < 100:
        scale = "single-step"
    else:
        scale = "multi-step"

    if TRELLIS_RE.search(goal):
        route = "trellis-channel"
        route_rule = "RT6"
    elif task_type == "ops" or risk in {"irreversible", "m2-approval"}:
        route = "plan-graph-gated"
        route_rule = "RT7"
    elif scale == "single-step":
        route = "direct"
        route_rule = "RT1" if task_type != "chat" else "RT2"
    elif task_type == "research":
        route = "plan-graph"
        route_rule = "RT3"
    elif task_type == "implement":
        route = "plan-graph"
        route_rule = "RT4"
    elif task_type == "review":
        route = "plan-graph"
        route_rule = "RT5"
    elif task_type == "loop":
        route = "plan-graph"
        route_rule = "RT8"
    else:
        route = "needs-clarification"
        route_rule = "fallback"

    template_kind = task_type if task_type in {"research", "implement", "review", "loop", "ops"} else None
    open_questions = []
    if route == "needs-clarification":
        open_questions.append("这是要直接执行、先调研，还是审查现有产物？")
    gate_type = None
    if risk == "irreversible":
        gate_type = "irreversible"
    elif risk == "m2-approval":
        gate_type = "m2-approval"
    elif task_type == "ops":
        gate_type = "direction"
    return {
        "task_type": task_type,
        "research_intent": research_intent,
        "risk": risk,
        "route": route,
        "route_rule": route_rule,
        "scale": scale,
        "model_mix": {
            "planner": "claude-opus",
            "executor": "codex-runner",
            "critic": "codex-runner",
        },
        "budget": {"token_budget": None, "node_timeout_s": 1200 if task_type == "loop" else 600 if task_type in {"implement", "ops"} else 400},
        "gate_suggestion": {"type": gate_type, "matched_rules": [item["rule"] for item in matches]} if gate_type else None,
        "template_kind": template_kind,
        "schema_version_hint": "p0b" if gate_type else "p0",
        "open_questions": open_questions,
        "rationale": f"{route_rule}: {task_type}/{risk}/{scale}",
    }
