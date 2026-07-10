# agentOS Cockpit

本机单人、多 agent 的 goal 全生命周期驾驶舱：一句话 goal 进入后，在同一套 Web UI 内完成确定性分诊、plan 草拟、人工批准、plan-graph 编译、可见执行、gate 拍板、过程观测、控制请求、审计与项目记忆回流。

平台刻意拆成两个进程：

- `server.main`（`127.0.0.1:6890`）：冻结的只读 BFF，继续保持全 GET、零源写、零 agent spawn。
- `executor.main`（`127.0.0.1:6891`）：受控写 sidecar，负责 `var/platform/`、已批准 run、显式 seal 的项目 memory card 和受控子进程；所有写请求要求 loopback、JSON、`X-AgentOS-Intent: cockpit-v1`。

## 启动

```bash
./cockpit.sh
# open http://127.0.0.1:6890
```

只启动原只读投影层：

```bash
./run.sh
```

端口可覆盖：

```bash
AVOS_PORT=6897 AGENTOS_EXECUTOR_PORT=6898 ./cockpit.sh
```

## 五面

- **今日**：合并 plan approval、plan-graph gate、静态 approvals；同时展示真实 fleet 和 durable 完成项。
- **编排**：goal 脱敏入库，内嵌 mission-route 确定性规则，填充 research/implement/review/loop/ops 五类模板，DAG 审阅、JSON 高级编辑、批准与编译。
- **观测**：节点状态、heartbeat、durable `next_action`、artifact 脱敏预览、append-only audit、Codex JSONL/Claude stream-json allowlist 投影；支持暂停/继续/停止和安全恢复准备。
- **资产**：skills/MCP/hooks/trellis 的声明态与 30 天有界调用样本；每个可用能力都能一键生成待批准 goal。LaunchAgent 由 sidecar 采样 `launchctl print` 的白名单字段，并从启用时起记录退出状态变化。
- **复盘**：completed-but-unfiled 队列、审计线、`seal.json` 与 Claude project `memory/<goal>.md` 真写回；可显式取消勾选退回 pointer-only。平台不改 settings/hooks。

## 真实状态边界

- 编译器会在纯 compile 时初始化 `state=running` 的 durable ledger；平台额外维护 `READY_TO_LAUNCH`，不会把“编译过”显示成“正在执行”。
- 每次人工批准都会固化不可变 `plan.vN.json + plan.vN.meta.json`；direct route 只有登记 project_root 内证据文件及 SHA 后才能进入 COMPLETED。
- 默认真执行通道是 `codex`：批准并编译后，sidecar 按 DAG 分层调用前台 `codex -a never exec --json --ephemeral -s workspace-write`，层内受 `limits.concurrency` 约束并发。
- Codex 通道只读复用现有用户认证/Provider 配置，不修改 `~/.codex/config.toml`；不会使用 `--ignore-user-config`、sandbox bypass 或 hook-trust bypass。认证探活丢弃 stdout/stderr，事件流只保留类型、item 元数据和 token 计数。
- Claude manual/auto 保留为兼容通道。manual 生成明确标注“尚未执行”的 `Workflow({ scriptPath })` 信封；auto 仍要求独立且已认证的 `CLAUDE_CONFIG_DIR`，并需 `AGENTOS_AUTO_CHANNEL=1`。
- `/health` 暴露不含凭据的 `execution_channels.codex/claude` 预检；任一通道未认证时都在起进程前 fail closed。
- Codex 进程 exit 0 不是完成条件：所有节点 artifact 必须非空/合法，Critic 必须明确 `PASS`，`status_writer` 必须落盘，durable 必须 `completed + next_action=done`，平台 goal 才进入 `COMPLETED`。
- sidecar 只对自己启动的进程发送 `SIGSTOP/SIGCONT/SIGTERM`。人工通道的控制只原子写 `control.json`，不会假装已暂停外部会话。
- reaper 周期核对持久化 PID/PGID/进程出生标记：暂停超 TTL、heartbeat stale、sidecar 重启孤儿都先 `SIGCONT` 再 `SIGTERM`，必要时 `SIGKILL`；身份不匹配只 quarantine，绝不猜 PID 盲杀。
- compiler 自动发现但未进入可审 `plan.json` 的 gate 会触发 `COMPILE_BLOCKED`；只有明确 `approve` 才能运行 gated node，reject/redirect 默认 fail closed。
- `trellis 0.6.5` 没有 `mem add`。知识真写侧因此使用现有 Claude project memory 卡 + `MEMORY.md` 索引，和本机 `memory-recall.py` 的读取格式一致。

## 数据布局

```text
var/platform/
├── goals/<goal_id>/
│   ├── goal.json                # 脱敏标题 + raw_sha256，无 raw goal
│   ├── envelope.json
│   ├── plan.draft.json
│   ├── plan.json
│   ├── plan.v1.meta.json
│   ├── audit.ndjson             # append-only
│   ├── control.json
│   ├── seal.json
│   └── runs/<runTag>/           # _compiled.js/_durable.json/_gates/artifacts
├── audit/YYYY-MM-DD.ndjson
├── index/goals.json             # 可重建物化索引
├── runtime/
│   ├── reaper-status.json
│   ├── launchd-status.json
│   └── launchd-history.ndjson
└── locks/                       # Claude 全局锁 + Codex per-goal 锁
```

启用真写回时默认写入 agentOS 专属目录：`~/.claude/projects/<project-key>/memory/agentos-<goal_id>.md` 和该目录自己的 `MEMORY.md`，不会沿父目录查找或改写用户主记忆索引。可用 `AGENTOS_MEMORY_ROOT` 显式覆盖；目标为 symlink 时 fail closed。

权威 schema 在 `executor/schemas/`。运行数据全部 gitignored。

## API 快查

只读 BFF：

```bash
curl -s 127.0.0.1:6890/api/fleet
curl -s 127.0.0.1:6890/api/overview
curl -s 127.0.0.1:6890/api/approvals
```

写 sidecar：

```bash
curl -s 127.0.0.1:6891/health
curl -s 127.0.0.1:6891/api/cockpit
curl -s -X POST 127.0.0.1:6891/api/goals \
  -H 'Content-Type: application/json' \
  -H 'X-AgentOS-Intent: cockpit-v1' \
  --data '{"goal":"调研一个完整主题并独立复核","project_root":"/path/to/agentos-visual-os"}'

# 批准、编译后默认 dispatch 即 Codex；也可显式传 {"channel":"codex"}

# 从当前资产清单生成待批准 goal；不会自动 approve/compile/dispatch
curl -s -X POST 127.0.0.1:6891/api/actions/goals \
  -H 'Content-Type: application/json' \
  -H 'X-AgentOS-Intent: cockpit-v1' \
  --data '{"kind":"mcp.probe","target":"moor","objective":"握手探活并留下证据","project_root":"/path/to/agentos-visual-os"}'
```

reaper/记忆/launchd observer 均可用环境变量调节：`AGENTOS_REAPER_*`、`AGENTOS_MEMORY_WRITE`、`AGENTOS_MEMORY_ROOT`、`AGENTOS_LAUNCHD_OBSERVER*`、`AGENTOS_LAUNCHD_PROBE_*`。

完整端点见 FastAPI `/docs`（6891）。

## 验证

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/pytest -q
node tests/frontend_smoke.js
git diff --check

# 服务启动后，复验只读 BFF 没有污染外部真值源
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tests/writeaudit_service.py --port 6890
```

平台对抗结论见 `docs/PLATFORM-E2E-REPORT.md`，逐项完成审计见 `docs/COMPLETION-AUDIT.md`；实现取舍见 `executor/IMPL-NOTES.md`。
