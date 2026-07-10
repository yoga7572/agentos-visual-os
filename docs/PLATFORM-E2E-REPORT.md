# AgentOS Cockpit E2E / Adversarial Report

Date: 2026-07-10 (Asia/Shanghai)

## Round 2 Addendum (authoritative latest state)

- Full suite: `177 passed`.
- Added real-process reaper coverage for sidecar orphan, stale heartbeat, expired SIGSTOP, dead PID, identity mismatch quarantine, and lifecycle deadlock.
- Added Claude project memory-card writeback plus an end-to-end run of the installed `memory-recall.py` under an isolated HOME.
- Added bounded loop and gated ops templates; compiler auto-gates must now be materialized in reviewable `plan.json` before native Codex dispatch.
- Added five P4 action kinds. A real UI click created PENDING goal `g-20260710-065451-74d88570`; no child process started.
- Added launchd change ledger. Live observer saw 13 declarations, 11 observed services and 2 nonzero last exits; no service was disabled.
- Desktop and 390x844 browser QA passed; mobile `scrollWidth=innerWidth=390`.
- Detailed current evidence and limits are in `executor/HANDOFF.md`.

## Final Result

- Full suite: `138 passed` (**Round 1 record; superseded by the Round 2 addendum**).
- Native Codex suite: `18 passed`, including real child processes, layer concurrency, control signals, gate resume, completion gates, plan TOCTOU, and resume artifact drift.
- Final real Codex pilot `g-20260709-220647-915b8f98`: Critic `# PASS`, durable completed, status writer done, JSONL/token events observed, seal filed.
- Browser: desktop Cockpit rendered with both services online; 390×844 layout had `scrollWidth == clientWidth == 390`.
- Static checks: targeted Ruff, frontend smoke, JS syntax, shell syntax, and diff whitespace all passed.

## Codex Runtime Tests

| Attack/failure | Structural result |
|---|---|
| argv attempts to drift unsafe | Test locks `-a never`, `--ephemeral`, sandbox, stdin prompt; forbidden ignore/bypass flags absent |
| JSONL contains assistant text, command, output, tool input, or error secret | Projector keeps only type/id/status/thread/token metadata; secret absent |
| stderr contains provider/plugin/config details | Stream records byte count only |
| two independent root nodes | Start markers prove both launch before either finishes |
| child exits nonzero immediately | Goal ends FAILED; never sticks at RUNNING |
| Critic artifact empty | Goal ends FAILED |
| Critic says `# FAIL` | Goal ends FAILED; status writer never claims completion |
| plan sets `critic.enabled=false` | Rejected before approval |
| plan omits explicit Critic node | Rejected before approval |
| user pauses/resumes/stops child | Real SIGSTOP/SIGCONT/SIGTERM; stop works even from suspended state |
| gated node has no answer | Real question/paused files; durable gate pause; no gated process starts |
| answer then redispatch | Upstream done node preserved; gated node continues; goal completes |
| done artifact content changes | Recorded SHA mismatch returns node to pending and reruns it |
| durable artifact path changes | Path mismatch returns node to pending and reruns it |
| JSON artifact shape changes and attacker updates recorded SHA | Schema revalidation still detects drift and reruns it |
| plan changes after compile | Service plan SHA blocks dispatch |
| service-to-runner plan changes | Runner's independent exact-byte SHA blocks start |
| disk plan changes after manager start | Worker uses already parsed in-memory snapshot; injected disk nodes are ignored |

## Real-Critic Red Team Loop

The real model was instructed to inspect implementation and tests and issue a hard PASS/FAIL. It was not told to rubber-stamp the build.

1. **FAIL:** health said Codex default, but API and README still defaulted to manual.
2. **Discovered platform bug:** that `# FAIL` artifact still completed because the first completion gate checked only non-empty Critic output.
3. **Fix:** API/docs moved to Codex default and completion began requiring explicit Critic PASS.
4. **PASS with residual risks:** found mandatory-Critic, resume hash/schema, and plan snapshot gaps.
5. **FAIL:** found the new branches lacked direct adversarial tests.
6. **FAIL:** found two remaining untested sub-branches (API default and explicit Critic node).
7. **Final PASS:** all implementation claims had direct tests; the model reran the 18-test Codex suite successfully.

This sequence is preserved in gitignored `var/platform/`. It is stronger evidence than a single happy-path smoke because the platform had to correctly reject its own Critic failures before receiving a final PASS.

## Existing Platform Adversarial Coverage

- Raw goal secrets never persist; only redacted text and raw SHA remain.
- Plan artifacts/inputs/workdirs cannot escape controlled roots.
- Approved plan and compiled workflow hashes are checked independently.
- Cross-origin writes, missing intent headers, and non-JSON writes fail closed.
- Gate answers are matched, option-validated, rationale-required, and append-only.
- Compile-only durable `running` is not displayed as live execution.
- SSE continues after a fixed 500-event tail shifts.
- Direct goals require a non-symlink project-root evidence file and SHA.
- Read BFF endpoint sweep remains zero-write.
- Malformed real LaunchAgent plists degrade instead of crashing P4.

## Deliberate Non-Claims

- Claude auto did not run; it is disabled and isolated auth remains absent.
- No irreversible real gate was approved automatically. Controlled fake-CLI coverage proves the runtime branch.
- No automatic memory/wiki hook was installed. P5 writes only an explicit seal pointer record. **(Round 1 behavior; pointer-only default is superseded by explicit project-memory writeback in Round 2. The no-hook statement remains true.)**
- Codex output text is not exposed in the live event stream; users inspect redacted artifacts after atomic persistence.

## Reproduce

```bash
./cockpit.sh
PYTHONDONTWRITEBYTECODE=1 .venv/bin/pytest -q
PYTHONDONTWRITEBYTECODE=1 ruff check executor server tests --ignore E402 --ignore F401
node tests/frontend_smoke.js
node --check web/app.js
bash -n cockpit.sh run.sh
git diff --check
curl -s 127.0.0.1:6891/health | jq '.default_execution_channel,.execution_channels'
```
