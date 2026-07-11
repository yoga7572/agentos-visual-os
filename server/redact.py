from __future__ import annotations

import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

CONTROL_AND_INVISIBLE_RE = re.compile(
    r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b\u200c\u200d\ufeff\u202a-\u202e\u2060-\u206f]"
)

PEM_RE = re.compile(
    r"-----BEGIN (?:[A-Z0-9]+ )?PRIVATE KEY-----.*?-----END (?:[A-Z0-9]+ )?PRIVATE KEY-----",
    re.DOTALL,
)
TOKEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("openai", re.compile(r"(?<![A-Za-z0-9_])sk-(?:ant|proj)-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_])")),
    ("openai_generic", re.compile(r"(?<![A-Za-z0-9_])sk-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_])")),
    ("aws_access_key", re.compile(r"(?<![A-Za-z0-9_])AKIA[0-9A-Z]{16}(?![A-Za-z0-9_])")),
    ("github_token", re.compile(r"(?<![A-Za-z0-9_])ghp_[A-Za-z0-9_]{30,}(?![A-Za-z0-9_])")),
    ("github_pat", re.compile(r"(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9_]{20,}(?![A-Za-z0-9_])")),
    ("gitlab_pat", re.compile(r"(?<![A-Za-z0-9_])glpat-[A-Za-z0-9_-]{16,}(?![A-Za-z0-9_])")),
    ("huggingface", re.compile(r"(?<![A-Za-z0-9_])hf_[A-Za-z0-9]{20,}(?![A-Za-z0-9_])")),
    ("google_api_key", re.compile(r"(?<![A-Za-z0-9_])AIza[0-9A-Za-z_-]{20,}(?![A-Za-z0-9_])")),
    ("slack_token", re.compile(r"(?<![A-Za-z0-9_])xox[bpars]-[A-Za-z0-9-]{10,}(?![A-Za-z0-9_])")),
    ("bearer", re.compile(r"(?<![A-Za-z0-9_])Bearer\s+[A-Za-z0-9._~+/=-]{20,}(?![A-Za-z0-9_])", re.IGNORECASE)),
    ("jwt", re.compile(r"(?<![A-Za-z0-9_])eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_])")),
    ("long_hex", re.compile(r"(?<![A-Za-z0-9_])[0-9a-fA-F]{40,}(?![A-Za-z0-9_])")),
    ("long_b64", re.compile(r"(?<![A-Za-z0-9+=])[A-Za-z0-9+]{48,}={0,2}(?![A-Za-z0-9+=])")),
]
PREFIX_TRIPWIRE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(rf"(?<![A-Za-z0-9_]){prefix}[A-Za-z0-9_\u4e00-\u9fff-]{{8,64}}")
    for prefix in [
        r"sk-ant-",
        r"sk-proj-",
        r"sk-",
        r"ghp_",
        r"github_pat_",
        r"glpat-",
        r"hf_",
        r"AIza",
        r"AKIA",
        r"xox[bpars]-",
    ]
]
KEY_VALUE_RE = re.compile(
    r"(?i)\b([A-Za-z0-9_.-]*(?:api[_-]?key|secret|token|cookie|password|passwd|pwd|session|authorization|dsn|database[_-]?url|db[_-]?url)[A-Za-z0-9_.-]*\s*(?:=|:)\s*)(?!\[REDACTED:)[^\s&;,'\"]+"
)
QUERY_SECRET_KEYS = re.compile(r"(?i)(token|cookie|secret|password|passwd|pwd|key|session|authorization)")
URL_RE = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s<>\"']+", re.IGNORECASE)


def _strip_invisible(value: str) -> str:
    return CONTROL_AND_INVISIBLE_RE.sub("", value)


def _redact_url(match: re.Match[str]) -> str:
    raw = match.group(0)
    try:
        parts = urlsplit(raw)
    except ValueError:
        return raw

    netloc = parts.netloc
    if "@" in netloc:
        host = netloc.rsplit("@", 1)[1]
        netloc = f"[REDACTED:url_userinfo]@{host}"

    if parts.query:
        query_pairs = parse_qsl(parts.query, keep_blank_values=True)
        safe_pairs: list[str] = []
        changed = False
        for key, value in query_pairs:
            if QUERY_SECRET_KEYS.search(key):
                safe_pairs.append(f"{key}=[REDACTED:query]")
                changed = True
            else:
                safe_pairs.append(urlencode([(key, value)]))
        query = "&".join(safe_pairs) if changed else parts.query
    else:
        query = parts.query

    return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))


def redact_string(value: str) -> str:
    redacted = _strip_invisible(value)
    redacted = PEM_RE.sub("[REDACTED:pem]", redacted)
    redacted = URL_RE.sub(_redact_url, redacted)
    redacted = KEY_VALUE_RE.sub(lambda m: f"{m.group(1)}[REDACTED:key_value]", redacted)
    for secret_type, pattern in TOKEN_PATTERNS:
        redacted = pattern.sub(f"[REDACTED:{secret_type}]", redacted)
    for pattern in PREFIX_TRIPWIRE_PATTERNS:
        redacted = pattern.sub("[REDACTED:prefix_tripwire]", redacted)
    return redacted


def redact_json(value: Any) -> Any:
    if isinstance(value, str):
        return redact_string(value)
    if isinstance(value, list):
        return [redact_json(item) for item in value]
    if isinstance(value, tuple):
        return tuple(redact_json(item) for item in value)
    if isinstance(value, dict):
        return {key: redact_json(item) for key, item in value.items()}
    return value
