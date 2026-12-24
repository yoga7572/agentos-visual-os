"""Location of the external plan engine, which is not part of this repository."""
from __future__ import annotations

import os
from pathlib import Path

ENGINE_ROOT = Path(os.environ.get("AGENTOS_ENGINE_ROOT", Path.home() / "agentos-engine")).expanduser()
ENGINE_COMPILER = ENGINE_ROOT / "plan-compile.js"
