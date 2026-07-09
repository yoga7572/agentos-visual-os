from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

# Defense in depth only: importing server.main already created the package import
# window, so write-surface convergence must start through run.sh.
os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
sys.dont_write_bytecode = True

from server.approvals_loader import ApprovalsLoadError, load_approvals
from server.contracts import SourceResult
from server.redact import redact_json

HOST = "127.0.0.1"
DEFAULT_PORT = 6890
MAX_LIMIT = 200
MAX_RESPONSE_BYTES = 1_000_000
ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"
APPROVALS_PATH = ROOT / "approvals.yml"

SOURCE_REGISTRY: list[dict[str, str]] = [
    {"id": "tmux", "name": "tmux", "adapter": "tmux"},
    {"id": "trellis-tasks", "name": "trellis tasks", "adapter": "trellis_tasks"},
    {"id": "trellis-mem", "name": "trellis mem", "adapter": "trellis_mem"},
    {"id": "claude-sessions", "name": "claude sessions", "adapter": "claude_sessions"},
    {"id": "qmd-freshness", "name": "qmd freshness", "adapter": "qmd_freshness"},
    {"id": "agentos-runs", "name": "agentos runs", "adapter": "agentos_runs"},
    {"id": "skills", "name": "skills", "adapter": "skills"},
    {"id": "mcp-config", "name": "MCP 配置清单（声明态）", "adapter": "mcp_config"},
    {"id": "hooks", "name": "hooks", "adapter": "hooks"},
    {"id": "codex-events", "name": "codex 事件流", "adapter": "codex_events"},
]
SOURCE_IDS = {source["id"] for source in SOURCE_REGISTRY}

app = FastAPI(title="agentOS Visual OS", docs_url=None, redoc_url=None)


def _json_response(payload: Any, status_code: int = 200) -> JSONResponse:
    redacted = redact_json(payload)
    body = json.dumps(redacted, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_RESPONSE_BYTES:
        truncated = SourceResult.truncated("response exceeded 1MB hard limit").to_dict()
        redacted = redact_json(truncated)
        status_code = 200
    return JSONResponse(content=redacted, status_code=status_code)


def _empty_source(source: dict[str, str], limit: int | None = None) -> dict[str, Any]:
    data: dict[str, Any] = {
        "id": source["id"],
        "name": source["name"],
        "adapter": source["adapter"],
        "items": [],
    }
    if limit is not None:
        data["limit"] = min(limit, MAX_LIMIT)
    return SourceResult.empty("adapter not connected in S1", data=data).to_dict()


@app.get("/api/overview")
def overview() -> JSONResponse:
    return _json_response([_empty_source(source) for source in SOURCE_REGISTRY])


@app.get("/api/approvals")
def approvals() -> JSONResponse:
    try:
        payload = load_approvals(APPROVALS_PATH)
    except ApprovalsLoadError as exc:
        result = SourceResult(status="error", error_code="parse_error", reason=str(exc), partial=False, data={}).to_dict()
        return _json_response(result)
    return _json_response(payload)


@app.get("/api/sources/{source_id}")
def source_detail(source_id: str, page: int = Query(1, ge=1), limit: int = Query(MAX_LIMIT, ge=1)) -> JSONResponse:
    del page
    if source_id not in SOURCE_IDS:
        raise HTTPException(status_code=404, detail="unknown source id")
    bounded_limit = min(limit, MAX_LIMIT)
    source = next(item for item in SOURCE_REGISTRY if item["id"] == source_id)
    return _json_response(_empty_source(source, limit=bounded_limit))


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")


def main() -> None:
    import uvicorn

    port = int(os.environ.get("AVOS_PORT", str(DEFAULT_PORT)))
    uvicorn.run("server.main:app", host=HOST, port=port, reload=False)


if __name__ == "__main__":
    main()
