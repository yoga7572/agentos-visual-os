# AgentOS Cockpit Implementation Notes

## 关键取舍

1. **保留双进程边界。** 没在 `server/main.py` 增加任何 POST；`executor.main` 单独绑定 6891。`run.sh` 仍是纯只读启动，`cockpit.sh` 只是同时托管两个独立进程。
2. **草拟先走确定性 route，而不是隐藏后台 planner。** `executor/router.py` 内嵌 RT1-RT8/R1-R11 的保守子集，复用 research/implement/review 并增加本仓 loop/ops 模板；用户能在 UI 看 DAG、编辑 JSON、批准。goal 创建时不启动不可见后台 agent，符合“先看、再批、后执行”。
3. **新增“编译完成但未执行”真状态。** 既有编译器 compile 时就写 `durable.state=running`。平台以 `READY_TO_LAUNCH/AWAITING_MANUAL_START` 覆盖 UI effective state，避免最危险的假绿。
4. **Codex 原生通道默认，Claude 降为兼容。** Codex 按 DAG 节点直接调用前台 `codex exec --json --ephemeral`，使用 per-goal 锁、真实子进程组和 allowlist 事件流。manual 仍只产 `manual-launch.json`；Claude auto 仍用前台 stream-json 和隔离认证，但默认关闭。
5. **控制语义分级。** sidecar 自己的 child 可真 `SIGSTOP/SIGCONT/SIGTERM`；人工外部会话只能收到 `control.json` 协作请求并进入 request 状态。没有跨进程盲杀，也没有把“请求暂停”渲染成“已经暂停”。durable `next_action` 仅在 `resume_workflow/rerun_without_cache` 时允许准备恢复，`inspect_*` 和 gate 不可绕过。
6. **gate decision 必须命中 question options，并且默认拒绝。** sidecar 仍写引擎真实 5 字段，要求配对 question、原子只写一次、rationale 必填；只有明确 approve/allow/proceed 才能运行节点。reject 直接终止，旧 redirect/任意文本也不会误当批准。
7. **compiler gate 必须回到可审计划。** `.gate-audit.json` 中 `suppressed=true` 继续硬阻断；compiler 自动补出但 `plan.json` 没有的 gate、或人工 gate 比规则风险更低，同样进入 `COMPILE_BLOCKED`，防止 native Codex runner 丢掉引擎自动 gate。
8. **resume 以 artifact/durable 为真值。** answer 后仍用 `--answers` 重编译；Codex 路径恢复已验证 done 状态，并在复用前重验 artifact 路径、SHA、大小和 JSON schema。没有宣称不存在的 workflow run id。
9. **知识回流写数据、不改治理。** `trellis 0.6.5` 实测无 `mem add`，因此 seal 写既有 Claude project memory card 并原子补 `MEMORY.md` 索引；文件名按 goal 幂等、内容脱敏、symlink fail closed。未改 `~/.claude/settings.json`、未装 hook。
10. **资产“零调用”只有证据充分才下结论。** 30 天 jsonl 扫描有文件/字节上限；partial 时用 `not_observed_in_sample`，不把样本缺失伪装成吃灰。
11. **禁止把 codex workdir 扩到用户 home。** 中央 artifact 与目标项目的共同 workdir 必须仍落在配置的 project-root allowlist 内；跨 `~/projects` 与 `/workspace` 的 goal 默认拒绝，需把 `AGENTOS_PLATFORM_ROOT` 放到双方认可的受控根后再跑。
12. **Critic 是完成结构件，不是装饰。** plan 必须启用并显式声明 Critic；Codex 完成门只接受明确 `PASS`。真实 Critic 曾返回 FAIL 并揭出平台错误，因此不能只检查产物非空。
13. **计划双重完整性。** dispatch 在 service 层校验 approved SHA；runner 再对同步读取的原始 bytes 校验一次，并把解析后的内存快照交给 worker，消除磁盘 plan 的启动竞态。
14. **reaper 只杀可证明属于平台的进程组。** job v2 持久化 PID/PGID/birth marker；三者和 `pgid==pid` 全匹配才会 `SIGCONT→TERM→KILL`。PID 重用或身份缺失只 quarantine。macOS 使用 `proc_pidinfo`，不依赖可能被 sandbox 禁掉的 `ps`。
15. **观测到动作只生成 goal。** skills/MCP/trellis/launchd action 经实时 inventory 精确校验 target，写 `action.json` 并停在 `PENDING_APPROVAL`；读侧 BFF 没有新增 POST，也没有从 P4 直接起 shell。
16. **launchd 只采白名单字段。** observer 丢弃 `launchctl print` 原文，只保留 state/pid/runs/last exit code；变化写本地有界 ledger。`exit!=0` 是“observer 启用后观测到”，不是对历史的臆测。

## 相对 SSOT 的扩展

- 加入 `READY_TO_LAUNCH`、`AWAITING_MANUAL_START`、`READY_TO_RESUME`、`PAUSED_BY_USER`、`RESUME_REQUESTED`、`STOPPED`、`PROCESS_EXITED_UNVERIFIED`，用于承接真实物理边界；这些状态避免把 compile/process-exit/control-request 当 execution/task-success。
- 提供默认 Codex foreground JSONL channel；SSOT 的 `claude --bg` 被替换为可观测的前台进程，因为“透明可干预”优先于后台便利。
- P4 增加 sidecar-owned launchd observer 与本地 exit-history ledger；历史从 observer 首次启动起算，无法追溯之前的退出事件。

## 未越过的边界

- 没改全局配置、hooks、CLAUDE.md。
- 没改 plan-graph 引擎内部。
- 没 commit/push。
- 没把原始 goal、Claude/Codex message 文本、command/output、tool input、secret 写入 audit/stream/index。
