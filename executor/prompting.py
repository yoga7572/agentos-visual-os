from __future__ import annotations

import re
from typing import Any

from executor.router import classify_goal
from server.redact import redact_string


CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")

PROMPT_TEMPLATES = {
    "research": {
        "label": "证据型调研",
        "prompt": "调研 <主题>。先复用 research-cognition，至少交叉核验三类来源；区分事实、推断和未知；输出结论、证据链接、反例、风险与下一步，不做实现。",
    },
    "review": {
        "label": "对抗审查",
        "prompt": "审查 <范围>。优先找行为回归、安全边界、并发/失败路径与缺测；按严重度给出 file:line、复现输入和最小修复建议；没有发现也要写残余风险。",
    },
    "implement": {
        "label": "可验收实现",
        "prompt": "实现 <目标>。先读现有契约和测试，保持既有边界；完成代码、直接对抗测试和最小文档；验收以可重跑命令与真实产物为准，不以 exit 0 代替成功。",
    },
}


class PromptCoach:
    def templates(self) -> dict[str, Any]:
        return {key: dict(value) for key, value in PROMPT_TEMPLATES.items()}

    def coach(self, goal: str) -> dict[str, Any]:
        goal = str(goal or "").strip()
        if not 2 <= len(goal) <= 32768 or CONTROL_RE.search(goal):
            raise ValueError("prompt coach input is invalid")
        clean = redact_string(goal)
        envelope = classify_goal(clean)
        task_type = envelope["task_type"]
        deliverable = {
            "research": "一份区分事实/推断/未知的证据报告，含反例与推荐方案",
            "review": "按严重度排序的 findings、复现输入、修复建议与残余风险",
            "implement": "可运行代码、对抗测试、验证命令和变更说明",
            "ops": "只读现状、回滚方案、人工 gate 后的最小动作及事后验证",
            "loop": "有预算上限、退出条件和独立评估证据的迭代结果",
        }.get(task_type, "明确结论、可验证证据和下一步")
        process = "先读项目规则与已有沉淀，再执行；不要重复造轮子。"
        guidance = []
        if envelope.get("research_intent"):
            process = "先使用 research-cognition 做多源交叉，再形成结论；不要把单源摘要当事实。"
            guidance.append("这类目标建议先走 research-cognition；这里只提示，不自动替你启动调研。")
        if envelope["risk"] in {"irreversible", "m2-approval"}:
            guidance.append("命中高风险规则；不可逆动作必须停在人工 gate。")
        if len(clean) < 40:
            guidance.append("原目标偏短；补充了交付物、证据门和边界，提交前仍应检查项目范围。")
        improved = (
            f"目标：{clean}\n\n"
            f"交付：{deliverable}。\n\n"
            "验收：必须给出可重跑命令或可检查产物；主动喂失败、越界和残缺输入；exit 0 不单独算成功。\n\n"
            f"流程：{process}\n\n"
            "边界：不改全局配置，不代拍不可逆动作，不 commit/push；发现阻塞时写清已验证事实与下一步。"
        )
        return {
            "original": clean,
            "improved": improved,
            "task_type": task_type,
            "route": envelope["route"],
            "risk": envelope["risk"],
            "guidance": guidance,
        }
