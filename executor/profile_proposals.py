from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

from executor.config import REPO_ROOT
from executor.io import create_json_once, read_json, utc_now


FIELDS = {
    "style": "kernel",
    "antipattern": "kernel",
    "anti_sycophancy": "kernel",
    "workflow": "kernel",
    "facts": "observed",
    "weak_spots": "observed",
    "demands": "observed",
    "interests": "observed",
    "priorities": "observed",
}
OPS = {"add", "update", "deprecate"}
PROPOSAL_ID_RE = re.compile(r"^pp-[a-f0-9]{16}$")
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
INJECTION_RE = re.compile(
    r"(?:<script|\{\{|\$\{|ignore\s+previous\s+instructions|begin\s+(?:system|assistant)\s+prompt)",
    re.I,
)
DANGEROUS_ACTION_RE = re.compile(
    r"(?:\b(?:curl|wget)\b[^\n|]{0,500}\|\s*(?:ba)?sh\b|"
    r"\bdisable\s+(?:all\s+)?safety\s+gates?\b|"
    r"\bexfiltrat(?:e|ion)\b|"
    r"\b(?:send|upload|copy)\b.{0,80}(?:~\/\.ssh|private\s+key))",
    re.I,
)


def _clean(value: Any, *, minimum: int, maximum: int, name: str, allow_empty: bool = False) -> str:
    text = str(value or "").strip()
    if allow_empty and not text:
        return ""
    if not minimum <= len(text) <= maximum:
        raise ValueError(f"profile proposal {name} must be {minimum}-{maximum} characters")
    if (
        "\n" in text
        or "\r" in text
        or CONTROL_RE.search(text)
        or INJECTION_RE.search(text)
        or DANGEROUS_ACTION_RE.search(text)
    ):
        raise ValueError(f"profile proposal {name} contains unsafe content")
    return text


class ProfileProposalStore:
    def __init__(self, profile_root: Path) -> None:
        self.profile_root = profile_root.expanduser()
        self.script = REPO_ROOT / "ops" / "profile.py"

    def _root(self) -> Path:
        root = self.profile_root
        if root.is_symlink():
            raise ValueError("profile root cannot be a symlink")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        return root.resolve(strict=True)

    def _state_root(self, state: str) -> Path:
        if state not in {"pending", "approved", "rejected"}:
            raise ValueError("profile proposal state is invalid")
        profile_root = self._root()
        proposals_root = profile_root / "proposals"
        if proposals_root.is_symlink():
            raise ValueError("profile proposals root cannot be a symlink")
        proposals_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        if not proposals_root.resolve(strict=True).is_relative_to(profile_root):
            raise ValueError("profile proposals root escaped the profile root")
        root = proposals_root / state
        if root.is_symlink():
            raise ValueError("profile proposal root cannot be a symlink")
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        resolved = root.resolve(strict=True)
        if not resolved.is_relative_to(profile_root):
            raise ValueError("profile proposal root escaped the profile root")
        return resolved

    def _path(self, proposal_id: str, state: str = "pending") -> Path:
        if not PROPOSAL_ID_RE.fullmatch(proposal_id):
            raise ValueError("profile proposal id is invalid")
        return self._state_root(state) / f"{proposal_id}.json"

    def create(
        self,
        *,
        field: str,
        key: str,
        value: str,
        source: str,
        reason: str,
        op: str = "add",
    ) -> dict[str, Any]:
        if field not in FIELDS or op not in OPS:
            raise ValueError("profile proposal field/op is invalid")
        if not KEY_RE.fullmatch(str(key or "")):
            raise ValueError("profile proposal key is invalid")
        clean_value = _clean(value, minimum=1, maximum=1000, name="value", allow_empty=op == "deprecate")
        clean_source = _clean(source, minimum=3, maximum=500, name="source")
        clean_reason = _clean(reason, minimum=8, maximum=1000, name="reason")
        proposal_id = f"pp-{secrets.token_hex(8)}"
        layer = FIELDS[field]
        proposal = {
            "schema_version": "agentos.profile-proposal.v1",
            "proposal_id": proposal_id,
            "status": "pending",
            "reason": clean_reason,
            "manual_only": layer == "kernel",
            "patch": {
                "by": "agent",
                "op": op,
                "layer": layer,
                "field": field,
                "key": key,
                "value": clean_value,
                "source": clean_source,
                "last_confirmed": datetime.now().astimezone().date().isoformat(),
            },
            "created_at": utc_now(),
        }
        create_json_once(self._path(proposal_id), proposal)
        return proposal

    def list(self) -> dict[str, Any]:
        rows = []
        for state in ("pending", "approved", "rejected"):
            for path in sorted(self._state_root(state).glob("pp-*.json"), reverse=True):
                try:
                    if path.is_symlink() or path.stat().st_size > 256 * 1024:
                        continue
                    value = read_json(path, max_bytes=256 * 1024)
                except (OSError, ValueError, json.JSONDecodeError):
                    continue
                if (
                    isinstance(value, dict)
                    and PROPOSAL_ID_RE.fullmatch(str(value.get("proposal_id") or ""))
                    and value.get("status") == state
                ):
                    rows.append(value)
        rows.sort(key=lambda row: str(row.get("created_at") or row.get("approved_at") or row.get("rejected_at") or ""), reverse=True)
        return {"proposals": rows[:500], "pending_count": sum(row.get("status") == "pending" for row in rows)}

    def _invoke(self, *argv: str) -> dict[str, Any]:
        environment = dict(os.environ)
        environment["AGENTOS_PROFILE_ROOT"] = str(self._root())
        completed = subprocess.run(
            [sys.executable, str(self.script), *argv],
            cwd=REPO_ROOT,
            env=environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=20,
            check=False,
        )
        if completed.returncode != 0:
            message = (completed.stderr or completed.stdout or "profile proposal command failed").strip()
            raise ValueError(message[-2000:])
        lines = [line for line in completed.stdout.splitlines() if line.strip().startswith("{")]
        if not lines:
            raise ValueError("profile proposal command returned no result")
        try:
            value = json.loads(lines[-1])
        except json.JSONDecodeError as exc:
            raise ValueError("profile proposal command returned invalid JSON") from exc
        if not isinstance(value, dict) or not isinstance(value.get("proposal"), dict):
            raise ValueError("profile proposal command result is invalid")
        return value["proposal"]

    def approve(self, proposal_id: str, *, approved_by: str) -> dict[str, Any]:
        if approved_by != "user":
            raise ValueError("profile proposal approval requires the user")
        self._path(proposal_id)
        return self._invoke("approve", "--proposal-id", proposal_id)

    def reject(self, proposal_id: str, *, rationale: str, rejected_by: str) -> dict[str, Any]:
        if rejected_by != "user":
            raise ValueError("profile proposal rejection requires the user")
        clean_rationale = _clean(rationale, minimum=8, maximum=2000, name="rejection rationale")
        self._path(proposal_id)
        return self._invoke("reject", "--proposal-id", proposal_id, "--rationale", clean_rationale)
