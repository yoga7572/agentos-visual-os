# AgentOS Cockpit Completion Audit

Date: 2026-07-10 (Asia/Shanghai)

## Round 2 Addendum (authoritative latest state)

| Requirement | Authoritative evidence | Verdict |
|---|---|---|
| Reap stale/stopped/restart-orphan Codex processes | `executor/reaper.py`; real process-group tests in `tests/test_reaper.py` | PROVEN |
| Seal into a recallable memory card | `executor/memory.py`; installed-reader integration in `tests/test_memory_writeback.py` | PROVEN; REAL USER MEMORY ROOT NOT POLLUTED WITHOUT EXTERNAL-WRITE APPROVAL |
| Bounded loop and human-gated ops | local templates + real compiler tests in `tests/test_second_round_templates.py` | PROVEN |
| Observed assets can create controlled work | five ActionBridge kinds, strict sidecar endpoint, P4 real-click goal evidence | PROVEN; STOPS AT PENDING_APPROVAL |
| Launchd exit visibility | white-listed observer + change ledger + live 13/11/2 sample | PROVEN FROM OBSERVER INCEPTION |
| BFF zero-write invariant | BFF OpenAPI only GET; live 18-GET sweep zero diff on 38 non-ambient roots | PROVEN; TWO ACTIVE SESSION JSONL FILES EXPLICITLY EXCLUDED AS AMBIENT WRITERS |
| No autonomous irreversible action | reject/redirect fail closed; launchd disable only creates gated plan | PROVEN |

Latest checks: `177 passed`; Ruff/frontend/JS/shell/diff all green; desktop and 390x844 browser green. See `executor/HANDOFF.md` for exact evidence and limitations.

This audit uses the overnight brief and `PLATFORM-SSOT-v1.md` as acceptance scope. Unit/fake-CLI tests prove specific branches; final real-process claims additionally require the recorded Codex pilot.

| Requirement | Authoritative evidence | Verdict |
|---|---|---|
| One local Web entry instead of scattered tools | `cockpit.sh` starts read BFF `6890` and write sidecar `6891`; five-face browser run | PROVEN |
| Decide, orchestrate, observe, assets, harvest faces | `web/index.html`; desktop and 390×844 browser checks; frontend smoke | PROVEN |
| One sentence → route envelope → reviewable plan | persisted goal/envelope/draft; deterministic route tests; live Cockpit rendering | PROVEN |
| Human approval before execution | immutable `plan.vN.*`; approved plan SHA and compiled SHA gates | PROVEN |
| Reuse real plan-graph compiler | real `node plan-compile.js`; durable/gate audit/index artifacts | PROVEN |
| Codex is the default real runtime | `DispatchRequest=codex`; live health ready; real `codex exec --json` pilot | PROVEN |
| Native dependency-aware execution | topological layers, bounded parallel roots, multi-layer fake CLI | PROVEN |
| Secret-safe live stream | strict Codex projector; adversarial message/command/output/error secret test; real JSONL events | PROVEN |
| Pause/resume/stop owned execution | real fake child process groups; stop-from-SIGSTOP regression | PROVEN |
| Gate question → answer → resume | real filesystem question/answer/recompile; fake Codex pause/answer/resume to completed | PROVEN; REAL LLM GATE INTENTIONALLY NOT AUTO-APPROVED |
| Resume follows durable integrity | artifact path/SHA/schema revalidation; direct drift tests | PROVEN |
| Plan cannot change between approval and worker | service SHA, manager SHA, synchronous in-memory snapshot; three direct tests | PROVEN |
| Completion requires real evidence | all nodes done + artifact validation + explicit Critic PASS + status writer + durable done | PROVEN |
| Critic failure prevents completion | real FAIL pilots and fake `# FAIL` regression both end `FAILED` after fix | PROVEN |
| File/archive closeout | final real pilot completed and sealed to FILED; archive constraints tested | PROVEN |
| Automatic memory/wiki harvest | `seal.json` pointer workflow only; no global hook/settings mutation | **ROUND 1 ROW SUPERSEDED BY ROUND 2 MEMORY-CARD WRITEBACK; NO-HOOK BOUNDARY REMAINS** |
| Read BFF remains zero-write | manifest write audit plus write-sidecar origin/path/symlink tests | PROVEN |
| Honest handoff/no commit/global mutation | DONE state, dirty worktree retained, no commit/push/settings/hooks | PROVEN |

## Real Codex evidence

Final pilot: `g-20260709-220647-915b8f98`

```text
approved plan
  -> real plan-compile
  -> real codex exec --json --ephemeral
  -> thread.started / turn.started / item.* / turn.completed
  -> non-empty critic_review.md with # PASS
  -> critic_review=done
  -> status_writer=done
  -> durable state=completed, next_action=done
  -> platform COMPLETED
  -> seal.json, platform FILED
```

The earlier pilots are important negative evidence: one exposed that a non-empty `# FAIL` Critic could still complete in the first implementation. Completion now parses the verdict and fails closed. Later real FAIL pilots exposed missing integrity and direct-test coverage; the final PASS occurred only after those branches were implemented and exercised.

## Final checks

```text
pytest:                         138 passed (Round 1; superseded by Round 2: 177 passed)
targeted Ruff:                  All checks passed
frontend smoke:                 ok
JavaScript syntax:              ok
shell syntax:                   ok
git diff whitespace:            ok
live health:                    Codex enabled/authenticated/ready
desktop + 390px browser:        ok; no mobile horizontal overflow
```

## Remaining deliberate boundaries

1. Claude Workflow auto is an optional disabled compatibility channel; its isolated config remains unauthenticated.
2. **SUPERSEDED IN ROUND 2:** Knowledge filing was pointer-only; it now writes project memory cards by explicit P5 action while global hooks remain uninstalled.
3. Codex recovery uses durable artifacts, not persistent Codex conversation resume, because node sessions are intentionally ephemeral.
4. No irreversible real gate was approved autonomously. Gate mechanics are fully exercised with a controlled fake CLI.
