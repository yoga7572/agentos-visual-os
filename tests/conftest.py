from __future__ import annotations

from pathlib import Path

import pytest

from tests.engine import ENGINE_COMPILER

REQUIRES_ENGINE = {
    line
    for line in (Path(__file__).with_name("requires_engine.txt")).read_text(encoding="utf-8").splitlines()
    if line and not line.startswith("#")
}


def pytest_collection_modifyitems(items):
    if ENGINE_COMPILER.is_file():
        return
    skip = pytest.mark.skip(reason=f"external plan engine not found: {ENGINE_COMPILER}")
    for item in items:
        if {item.nodeid, item.nodeid.split("[", 1)[0]} & REQUIRES_ENGINE:
            item.add_marker(skip)
