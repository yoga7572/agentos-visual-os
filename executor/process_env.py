from __future__ import annotations

import os
from collections.abc import Mapping


BASE_ENV_KEYS = {
    "CODEX_HOME",
    "COLORTERM",
    "HOME",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "LOGNAME",
    "PATH",
    "SHELL",
    "TERM",
    "TMPDIR",
    "TZ",
    "USER",
    "XDG_CACHE_HOME",
    "XDG_CONFIG_HOME",
}


def isolated_process_env(*, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Build a minimal child environment instead of forwarding ambient credentials."""
    environment = {key: value for key, value in os.environ.items() if key in BASE_ENV_KEYS}
    if extra:
        environment.update({str(key): str(value) for key, value in extra.items()})
    return environment
