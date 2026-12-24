# agentOS Visual OS

A local web cockpit for one person running several coding agents (Claude Code, Codex) on a Mac.
It shows live agent sessions, tasks and approvals in one read-only panel, and a separate local service drafts plans that you approve before anything runs.
Run it with `./cockpit.sh` and open <http://127.0.0.1:6890>. Compiling and running plans needs an external engine that is **not in this repository** (see below).

The web UI and most of the documents under `docs/` are in Chinese.

## Quick start

Requires Python 3 (tested on 3.12, macOS on Apple Silicon). Node is only needed for the front-end smoke test and for the external engine.

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
./cockpit.sh        # panel on :6890, executor on :6891
./run.sh            # read-only panel alone
```

Change the ports with `AVOS_PORT` and `AGENTOS_EXECUTOR_PORT`.

## The missing engine

Plans are compiled by `plan-compile.js`, which lives in a separate project and is not published here. Point `AGENTOS_ENGINE_ROOT` (default `~/agentos-engine`) at a directory that holds `plan-compile.js` and `mission-route/templates/`. Without it:

| Works without the engine | Needs the engine |
|---|---|
| The read-only panel and all its GET endpoints | Compiling any approved plan |
| The approvals list (`approvals.yml`) | Dispatching nodes to Codex or Claude, and everything downstream: gates, resume, seal |
| Drafting and approving `ops` and `loop` goals (their templates are in `executor/templates/`) | Drafting `research`, `implement` and `review` goals (their templates ship with the engine) |
| Document search and audit over allowed project folders | `./agentos run ...` for all three workflow templates |
| Listing workflow templates with `./agentos templates` | `ops/stage-runtime.sh` |

`GET /health` on the executor reports `engine_available`.

## How it is put together

- `server/` is the panel backend on port 6890. It has GET endpoints only and never starts an agent. Adapters read tmux, Claude Code sessions, Codex events, skills, hooks, MCP config, trellis tasks and a QMD index. A source you do not have shows as empty or as an error card.
- `executor/` is the write side on port 6891: goals, plans, approvals, gates, process control. Write requests need JSON, an allowed origin, a trusted network and the header `X-AgentOS-Intent: cockpit-v1`.
- `server/redact.py` masks strings that look like secrets before they leave the API.
- `web/` is plain HTML, CSS and JavaScript with no build step.
- `ops/` has optional scripts for launchd, Tailscale Serve and phone triggers. Each one that changes something needs an explicit approval variable.

Both services bind to 127.0.0.1. Runtime data goes to `var/`, which git ignores. Filing a finished goal can also write a memory card under `~/.claude/projects/`; set `AGENTOS_MEMORY_WRITE=0` to turn that off.

## Configuration

| Variable | Meaning |
|---|---|
| `AGENTOS_ENGINE_ROOT` | Folder of the external plan engine |
| `AGENTOS_ALLOWED_PROJECT_ROOTS` | Folders goals may work in, separated by `:`. Default: this repo, `~/projects`, `~/workspace` |
| `AGENTOS_CLAUDE_BIN` | Claude command for Claude nodes. Default: `claude`. `/health` only checks that the command exists, not that you are logged in. A wrapper named `reclaude` (a local gateway) gets extra CA and daemon checks |
| `TRELLIS_TASKS_BASE_DIRS`, `CODEX_EVENTS_ROOTS`, `AGENTOS_RUNS_ROOTS` | Folders the panel scans, separated by `:` |
| `AVOS_TRELLIS_BIN` | Path to `trellis` if it is not on `PATH` |

`ops/agentos.env.example` lists more. `ops/com.lambsmall.agentos-cockpit.plist` contains `/Users/you`; replace it with your home folder before use.

## Tests

```bash
.venv/bin/python -m pytest -q
node tests/frontend_smoke.js
```

Without the engine, the tests listed in `tests/requires_engine.txt` are skipped. The last run without it gave 173 passed and 81 skipped. The skipped tests have not been re-run since the project was prepared for publication. The key-shaped strings in `tests/` are made-up inputs for the redaction tests.

## Documents

- `docs/OPERATOR-GUIDE.zh-CN.md`: full operator guide (Chinese)
- `docs/DESIGN-SSOT.md`: design contract of the read-only panel (Chinese)
- `docs/E2E-REPORT.md`, `docs/PLATFORM-E2E-REPORT.md`, `docs/COMPLETION-AUDIT.md`: test records from July 2026, taken on the author's machine with the engine installed

## License

MIT. See [LICENSE](LICENSE).
