from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, ClassVar


VALID_STATUSES = {"ok", "empty", "degraded", "error"}
VALID_ERROR_CODES = {
    "none",
    "cmd_not_found",
    "permission_denied",
    "parse_error",
    "timeout",
    "sqlite_unreadable",
    "schema_drift",
    "truncated",
}


@dataclass(frozen=True)
class SourceResult:
    status: str
    reason: str
    data: Any = field(default_factory=dict)
    error_code: str = "none"
    collected_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    partial: bool = False

    VALID_STATUSES: ClassVar[set[str]] = VALID_STATUSES
    VALID_ERROR_CODES: ClassVar[set[str]] = VALID_ERROR_CODES

    def __post_init__(self) -> None:
        if self.status not in VALID_STATUSES:
            raise ValueError(f"invalid status: {self.status}")
        if self.error_code not in VALID_ERROR_CODES:
            raise ValueError(f"invalid error_code: {self.error_code}")
        if self.partial and self.status not in {"degraded", "error"}:
            raise ValueError("partial=true requires status degraded or error")
        if (self.error_code == "none") != (self.status in {"ok", "empty"}):
            raise ValueError("error_code=none iff status is ok or empty")

    @classmethod
    def empty(cls, reason: str, data: Any | None = None) -> "SourceResult":
        return cls(status="empty", error_code="none", reason=reason, partial=False, data={} if data is None else data)

    @classmethod
    def truncated(cls, reason: str, data: Any | None = None) -> "SourceResult":
        return cls(status="degraded", error_code="truncated", reason=reason, partial=True, data={} if data is None else data)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error_code": self.error_code,
            "reason": self.reason,
            "collected_at": self.collected_at,
            "partial": self.partial,
            "data": self.data,
        }
