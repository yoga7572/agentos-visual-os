from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager
from copy import deepcopy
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
from server.adapters.trellis_mem import TrellisMemService
from server.adapters.claude_sessions import ClaudeSessionsAdapter
from server.adapters.codex_events import CodexEventsAdapter
from server.contracts import SourceResult
from server.fleet import build_fleet
from server.redact import redact_json
from server.registry import SOURCE_DEFINITIONS, SOURCE_IDS, connected_adapters
from server.scheduler import SourceScheduler

HOST = "127.0.0.1"
DEFAULT_PORT = 6890
MAX_LIMIT = 200
MAX_RESPONSE_BYTES = 1_000_000
ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "web"
APPROVALS_PATH = ROOT / "approvals.yml"

ADAPTERS = connected_adapters()
scheduler = SourceScheduler(SOURCE_DEFINITIONS, ADAPTERS)
trellis_mem_service = TrellisMemService()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await scheduler.start()
    try:
        yield
    finally:
        await scheduler.stop()


app = FastAPI(title="agentOS Visual OS", docs_url=None, redoc_url=None, lifespan=lifespan)


def _json_response(payload: Any, status_code: int = 200) -> JSONResponse:
    redacted = redact_json(payload)
    body = json.dumps(redacted, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_RESPONSE_BYTES:
        truncated = SourceResult.truncated("response exceeded 1MB hard limit").to_dict()
        redacted = redact_json(truncated)
        status_code = 200
    return JSONResponse(content=redacted, status_code=status_code)


def _paginate_result(result: dict[str, Any], page: int, limit: int) -> dict[str, Any]:
    payload = deepcopy(result)
    data = payload.get("data")
    if not isinstance(data, dict) or not isinstance(data.get("items"), list):
        return payload

    bounded_limit = min(limit, MAX_LIMIT)
    start = (page - 1) * bounded_limit
    total_items = len(data["items"])
    data["items"] = data["items"][start : start + bounded_limit]
    data["page"] = page
    data["limit"] = bounded_limit
    data["total_items"] = total_items
    return payload


@app.get("/api/overview")
def overview() -> JSONResponse:
    return _json_response(scheduler.overview())


@app.get("/api/approvals")
def approvals() -> JSONResponse:
    try:
        payload = load_approvals(APPROVALS_PATH)
    except ApprovalsLoadError as exc:
        result = SourceResult(status="error", error_code="parse_error", reason=str(exc), partial=False, data={}).to_dict()
        return _json_response(result)
    return _json_response(payload)


@app.get("/api/fleet")
def fleet() -> JSONResponse:
    source_cache = {source.id: scheduler.source(source.id) for source in SOURCE_DEFINITIONS}
    return _json_response(build_fleet(source_cache))


@app.get("/api/sources/{source_id}")
def source_detail(source_id: str, page: int = Query(1, ge=1), limit: int = Query(MAX_LIMIT, ge=1)) -> JSONResponse:
    if source_id not in SOURCE_IDS:
        raise HTTPException(status_code=404, detail="unknown source id")
    return _json_response(_paginate_result(scheduler.source(source_id), page=page, limit=limit))


@app.get("/api/sources/trellis-mem/buckets")
def trellis_mem_buckets() -> JSONResponse:
    return _json_response(trellis_mem_service.refresh_buckets().to_dict())


@app.get("/api/sources/trellis-mem/search")
def trellis_mem_search(bucket: str = Query(...), q: str = Query(...)) -> JSONResponse:
    result = trellis_mem_service.search(bucket, q)
    status_code = 400 if result.status == "error" and result.error_code in {"permission_denied", "parse_error"} else 200
    return _json_response(result.to_dict(), status_code=status_code)


@app.get("/api/sources/claude-sessions/files")
def claude_session_files(project: str = Query(...)) -> JSONResponse:
    adapter = ADAPTERS.get("claude-sessions")
    if not isinstance(adapter, ClaudeSessionsAdapter):
        raise HTTPException(status_code=404, detail="claude sessions adapter unavailable")
    result = adapter.project_files_result(project)
    status_code = 400 if result.status == "error" and result.error_code == "permission_denied" else 200
    return _json_response(result.to_dict(), status_code=status_code)


@app.get("/api/sources/claude-sessions/session")
def claude_session_detail(project: str = Query(...), file: str = Query(...)) -> JSONResponse:
    adapter = ADAPTERS.get("claude-sessions")
    if not isinstance(adapter, ClaudeSessionsAdapter):
        raise HTTPException(status_code=404, detail="claude sessions adapter unavailable")
    result = adapter.session_result(project, file)
    status_code = 400 if result.status == "error" and result.error_code == "permission_denied" else 200
    return _json_response(result.to_dict(), status_code=status_code)


@app.get("/api/sources/codex-events/tail")
def codex_events_tail(file: str = Query(...), token: str | None = Query(None)) -> JSONResponse:
    adapter = ADAPTERS.get("codex-events")
    if not isinstance(adapter, CodexEventsAdapter):
        raise HTTPException(status_code=404, detail="codex events adapter unavailable")
    result = adapter.tail_result(file, token)
    status_code = 400 if result.status == "error" and result.error_code == "permission_denied" else 200
    return _json_response(result.to_dict(), status_code=status_code)


app.mount("/", StaticFiles(directory=WEB_DIR, html=True), name="web")


def main() -> None:
    import uvicorn

    port = int(os.environ.get("AVOS_PORT", str(DEFAULT_PORT)))
    uvicorn.run("server.main:app", host=HOST, port=port, reload=False)


if __name__ == "__main__":
    main()
