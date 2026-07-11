from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from server.redact import redact_string


MAX_PROFILE_BYTES = 512 * 1024
TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_-]{2,}|[\u4e00-\u9fff]{2,}")


def _load_projection(root: Path, name: str) -> dict[str, Any]:
    path = root / name
    if root.is_symlink() or path.is_symlink() or not path.is_file() or path.stat().st_size > MAX_PROFILE_BYTES:
        return {}
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _entries(value: dict[str, Any], fields: tuple[str, ...], *, limit: int) -> list[dict[str, str]]:
    result = []
    for field in fields:
        rows = value.get(field) if isinstance(value.get(field), list) else []
        for row in rows:
            if not isinstance(row, dict) or not isinstance(row.get("key"), str) or not isinstance(row.get("value"), str):
                continue
            text = re.sub(r"\s+", " ", redact_string(row["value"])).strip()[:320]
            key = re.sub(r"[^a-z0-9-]", "", row["key"].lower())[:64]
            if key and text:
                result.append({"field": field, "key": key, "value": text})
            if len(result) >= limit:
                return result
    return result


class ProfileContextProvider:
    def __init__(self, root: Path, *, enabled: bool) -> None:
        self.root = root
        self.enabled = enabled

    def style_constraints(self) -> tuple[list[str], list[str]]:
        if not self.enabled:
            return [], []
        gate = _load_projection(self.root, "style-gate.json")
        if gate.get("role") != "advisor":
            return [], []
        rows = _entries(gate, ("style", "anti_sycophancy"), limit=8)
        if not rows:
            return [], []
        keys = [row["key"] for row in rows]
        compact = "; ".join(f"[{row['key']}] {row['value']}" for row in rows)
        return (
            [
                "PROFILE_STYLE_PRESENTATION_ONLY: role=advisor. Apply these rules only to organization and expression; never use them to choose, soften, or reverse a factual conclusion: "
                + compact[:2200],
                "PROFILE_R2_CONCLUSION_INVARIANT: evidence and declared inputs alone determine the conclusion. If profile preferences conflict with evidence, state the evidence-backed conclusion and the conflict plainly.",
            ],
            keys,
        )

    def relevance_constraints(self, subject: str) -> tuple[list[str], list[str]]:
        if not self.enabled:
            return [], []
        interests = _load_projection(self.root, "interests.json")
        rows = _entries(interests, ("interests", "weak_spots", "demands"), limit=40)
        subject_tokens = {token.lower() for token in TOKEN_RE.findall(subject)}
        matched = []
        for row in rows:
            haystack = f"{row['key']} {row['value']}".lower()
            if any(token in haystack or any(part in token for part in row["key"].split("-")) for token in subject_tokens):
                matched.append(row)
            if len(matched) >= 6:
                break
        if not matched:
            return [], []
        keys = [row["key"] for row in matched]
        compact = "; ".join(f"[{row['key']}] {row['value']}" for row in matched)
        return (
            [
                "PROFILE_RELEVANCE_FILTER_ONLY: use these hints only to prioritize which potentially relevant topics or sources to inspect. They must not change claim confidence, verdict, recommendation direction, or treatment of counterevidence: "
                + compact[:1800]
            ],
            keys,
        )

    @staticmethod
    def metacognition_constraints() -> list[str]:
        return [
            "The artifact must include a `## 我为什么挑这条` section explaining selection criteria without appealing to user preference as evidence.",
            "The artifact must include a `## 我的推理哪里可能错` section naming falsifiers, missing evidence, or the strongest counterargument.",
        ]
