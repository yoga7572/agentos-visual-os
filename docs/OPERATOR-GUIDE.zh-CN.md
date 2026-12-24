> 中文操作手册，2026-07 开发期写成，描述的是作者本机环境（含外部编排引擎、QMD、trellis、Tailscale）。引擎 `plan-compile.js` 不在本仓，缺了它时哪些功能不可用见根目录 `README.md`。

# agentOS Fable Operator

本机单人、多 agent 的 Fable 工作流操作台：选一个版本化模板、填写目标和并发参数，生成可审任务图，批准后真驱动 Claude/Codex CLI 节点，并从每个 DAG 节点下钻 provider thread/session 事件。原驾驶舱能力保留为收件箱、计划、现场、资产、复盘和知识六个辅助面，不再是产品首页。

平台刻意拆成两个进程：

- `server.main`（`127.0.0.1:6890`）：冻结的只读 BFF，继续保持全 GET、零源写、零 agent spawn。
- `executor.main`（`127.0.0.1:6891`）：受控写 sidecar，负责 `var/platform/`、已批准 run、显式 seal 的项目 memory/wiki-staging 提议和受控子进程；所有写请求要求受信网络、允许的 Origin、JSON、`X-AgentOS-Intent: cockpit-v1`。

两进程始终只绑定 loopback。手机接入使用 Tailscale Serve 的 tailnet 身份认证，外部来源还必须显式配置 HTTPS Origin 和 Tailscale CIDR；不支持裸 `0.0.0.0` 暴露。

## Fable 一键工作流

模板位于 `executor/workflow_templates/`，当前提供 `deep-research`、`adversarial-review`、`loop-until-dry`。每次 run 固化模板版本、模板 SHA、模型别名版本、参数 SHA 和节点 role；`max_lanes` 限生成数量，`concurrency` 独立限同时执行数量。fan-out 只允许只读 research/review，不提供并行改同一产物的模板。

```bash
./agentos templates

# 不带 --approve-plan：只渲染可审 plan，保持 PENDING_APPROVAL
./agentos run deep-research \
  --project /path/to/agentos-visual-os \
  --topic "本地 provider adapter 边界" \
  --lane "Claude headless 与 gate" \
  --lane "Codex thread 与 Critic" \
  --n-lanes 2 --concurrency 2

# 明确批准后才编译、dispatch；在上面的完整命令末尾追加 --approve-plan
./agentos status <goal_id>
./agentos session <goal_id> <node_id>
```

`loop-until-dry` 每轮只生成一张固定 DAG；是否继续由 Python controller 读取 `new_findings_count` 并计算连续 dry，不信任模型自报布尔值。跨轮只复制 AgentOS data root 内经过路径、symlink 和大小检查的 prior artifacts。

fan-out 的 `terminate` 会在任一路失败时停止；`continue/drop` 只对无依赖的 `lane_*` 叶子生效，runner 为失败路写入不含结论的确定性 gap artifact、标记 `skipped`，再让 synthesis/Critic 明确处理证据缺口。synthesis 或 Critic 自身失败仍然 fail closed。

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

## 七面

- **操作台**：选择 Fable 模板、参数化 fan-out/loop、显式批准并启动；DAG 节点可下钻 Claude session 或 Codex thread 的 allowlist text/tool/usage 事件，失败节点同样保留归属。
- **收件箱**：合并 plan approval、plan-graph gate、静态 approvals；同时展示真实 fleet 和 durable 完成项。
- **编排**：goal 脱敏入库，内嵌 mission-route 确定性规则，填充 research/implement/review/loop/ops 五类模板，DAG 审阅、JSON 高级编辑、批准与编译。
- **观测**：节点状态、heartbeat、durable `next_action`、artifact 脱敏预览、append-only audit、Codex JSONL/Claude stream-json allowlist 投影；支持暂停/继续/停止和安全恢复准备。
- **资产**：skills/MCP/hooks/trellis 的声明态与 30 天有界调用样本；每个可用能力都能一键生成待批准 goal。LaunchAgent 由 sidecar 采样 `launchctl print` 的白名单字段，并从启用时起记录退出状态变化。
- **复盘**：completed-but-unfiled 队列、审计线、`seal.json`，以及两类人工审批队列。Critic PASS 的 completed run 自动起草带 provenance 的 delta 蒸馏卡；改后批准才写 agentOS 专属 memory。画像观察只进 proposals，observed 层批准后才带 `approved_by=user` 落 activity 流，kernel 永不由审批流落库。
- **知识**：LLMwiki 优先走 QMD vector search，失败时明确降级 BM25；创建 goal 时最多取 3 条结果进入只读执行上下文。任意允许项目可显式构建隔离 QMD 向量索引，并按 frontmatter、正文 superseded/SSOT 标记和引用关系做分层体检。归档先生成不可逆 gate，批准后才由清单驱动 mover 执行。

## 真实状态边界

- 编译器会在纯 compile 时初始化 `state=running` 的 durable ledger；平台额外维护 `READY_TO_LAUNCH`，不会把“编译过”显示成“正在执行”。
- 每次人工批准都会固化不可变 `plan.vN.json + plan.vN.meta.json`；direct route 只有登记 project_root 内证据文件及 SHA 后才能进入 COMPLETED。
- 普通 goal 的默认真执行通道仍是 `codex`。Operator 则按每个节点的 provider binding 调用 Claude 或 Codex：Claude 节点调用 `AGENTOS_CLAUDE_BIN` 指定的 CLI（默认 `claude`，以 `-p` 运行）；只读节点使用 stream-json、`dontAsk` 和只读工具 allowlist。Codex 只读 research/review 节点强制 `-s read-only`，其他节点才使用配置的 sandbox。层内受 `limits.concurrency` 约束并发。
- Operator Codex 节点默认使用 `codex app-server --stdio`：`thread/start` 固化 `approvalPolicy=on-request` 与 `approvalsReviewer=user`，server request 会落成正常 gate，回答后沿同一 JSON-RPC turn 续跑。`AGENTOS_CODEX_ADAPTER=exec` 只保留为回退/测试兼容路径。
- 本机 app-server 账号对模型可用性会动态拒绝：默认先试 `gpt-5.4`，只在明确 `model is not supported` 时 fail-closed 重开 `gpt-5.4-mini` thread；最终 PASS run 显式使用 mini。其他 provider/error 不会被伪装成 fallback 成功。
- `executor/runtime-profiles.yaml` 是 provider binding registry；Claude stream、Codex JSON-RPC 与 Cursor 预留 ACP 都投影成 `agentos.provider-event.v1`。Codex thread 和 Claude session 均返回只作逃生舱的 terminal resume argv，SSOT 仍是 goal/node/artifact/gate；Codex 完成节点可在 tile 内只追问该 thread 并把结果落到 `_reviews/`。
- 默认的 `claude` 只检查命令是否存在，不预先验证登录。只有 `AGENTOS_CLAUDE_BIN` 指向名为 `reclaude` 的网关包装器时，才在启动含 Claude 节点的 DAG 前检查其 CA、daemon PID、gateway health，并真跑 `reclaude -p "ping" --output-format json`；只有 `result.is_error=false` 才放行。headless 节点仍对 `result.is_error=true` fail closed，并保留 session id、`terminal_reason` 和 token usage。
- Codex 通道只读复用现有用户认证/Provider 配置，不修改 `~/.codex/config.toml`；不会使用 `--ignore-user-config`、sandbox bypass 或 hook-trust bypass。认证探活丢弃 stdout/stderr，事件流只保留类型、item 元数据和 token 计数。
- Claude manual/auto 保留为兼容通道。manual 生成明确标注“尚未执行”的 `Workflow({ scriptPath })` 信封；Operator 的 Claude provider 走 `AGENTOS_CLAUDE_BIN` 指定的 CLI。
- `/health` 暴露不含凭据的 `execution_channels.codex/claude` 预检；Codex 探测用户配置，Claude 检查命令是否存在（使用 `reclaude` 包装器时另加 runtime 与真实 ping），任一通道未 ready 时都在起节点进程前 fail closed。
- Codex 进程 exit 0 不是完成条件：所有节点 artifact 必须非空/合法，Critic 必须明确 `PASS`，`status_writer` 必须落盘，durable 必须 `completed + next_action=done`，平台 goal 才进入 `COMPLETED`。
- sidecar 只对自己启动的进程发送 `SIGSTOP/SIGCONT/SIGTERM`。人工通道的控制只原子写 `control.json`，不会假装已暂停外部会话。
- reaper 周期核对 executor 与子进程的 PID/PGID/出生标记：暂停超 TTL、heartbeat stale、真正的 owner 死亡孤儿都先 `SIGCONT` 再 `SIGTERM`，必要时 `SIGKILL`；仍存活且 birth marker 匹配的外部 `./agentos` owner 不会被 sidecar 误杀，身份不匹配只 quarantine。
- compiler 自动发现但未进入可审 `plan.json` 的 gate 会触发 `COMPILE_BLOCKED`；只有明确 `approve` 才能运行 gated node，reject/redirect 默认 fail closed。
- `trellis 0.6.5` 没有 `mem add`。知识真写侧因此使用现有 Claude project memory 卡 + `MEMORY.md` 索引，和本机 `memory-recall.py` 的读取格式一致。
- Wiki 写回 resolve 后必须位于 `LLMwiki/raw-staging/` 子树，默认进 `raw-staging/agentos/`；越界或 symlink 配置 fail closed。写回必须在 seal 表单显式勾选，正式 wiki 页仍由人工 review 后晋升。
- 项目文档索引绝不随搜索自动构建；只有点击“构建/更新语义索引”才启动一个有超时、可随 sidecar 停止的 QMD 子进程。平台先把允许的 Markdown 投影到 `var/platform/qmd-projects/<project-hash>/`（因此能覆盖 `.reverse` 等隐藏过程稿，同时排除 `var/node_modules/vendor` 等生成树），QMD 的 SQLite/YAML 也只落该目录；项目目录保持只读，模型缓存复用本机现有缓存。
- 14 核机器的 Workflow 活跃上限显示为 12，超出节点显示为排队；agentOS 不虚构尚未落地的多-goal全局队列。

## 手机与常驻（默认未通电）

仓内提供三个需用户显式执行的交付件，Codex 不会自动安装或启用：

- `ops/stage-runtime.sh`：把 Cockpit 与 plan compiler 暂存到 `~/Library/Application Support/agentOS/cockpit/`，并把仓内 `var/platform` 一次性复制到 `~/.agentos/platform`；两边非空且不一致时拒绝覆盖/合并。
- `ops/com.lambsmall.agentos-cockpit.plist`：已准备但未复制、未 load 的 LaunchAgent。
- `ops/tailscale-serve.sh`：默认只检查；只有 `apply` 加 `AGENTOS_REMOTE_APPROVED=YES` 才改变 Tailscale Serve。
- `ops/verify-deployment.sh`：只读检查 launchd、两个 loopback 服务、QMD、Tailscale Serve 和近期 TCC/exit 126 痕迹；不会执行 load/apply/授权或发送通知。
- `ops/remote-trigger-run.sh` + `ops/remotetrigger-preset.example.json`：RemoteTrigger 的 allowlist 启动脚手架；必须显式设置 `AGENTOS_REMOTE_TRIGGER_APPROVED=YES`，本轮未创建手机 trigger、未声称实机通过。
- `/mobile.html` 是手机异步拍板页，只列 paused gate、理由输入与 approve/reject；同源 `/executor` 仍走 Tailscale 身份和 sidecar 写边界，不镜像 terminal。

运行时配置模板是 `ops/agentos.env.example`，目标位置 `~/.agentos/cockpit.env`。`cockpit.sh` 只解析 allowlist 中的键，不执行该文件里的 shell。stage 脚本会在本机 node/qmd 可用时生成 launchd-safe QMD wrapper；手机访问时前端自动把 sidecar 定位到同源 `/executor`。

注意：运行时与 compiler 搬出 Desktop 后可以启动，但读取仍位于 Desktop 的项目/fleet 数据仍受 launchd TCC 约束。要看完整 Desktop 数据，需要用户在系统设置授予相应 Full Disk Access；平台不会代授权。

Cursor Desktop 本机版本为 `3.8.11`，低于调研要求的 `3.9.8`。`CursorACPAdapter` 与 registry 已 fail-closed 落地，升级前不会 spawn 或计入已接通 provider；Agent CLI/ACP handshake 仍待用户升级后实测。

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
├── qmd-projects/<project-hash>/ # 显式构建的只读投影 + QMD SQLite/YAML/状态
└── locks/                       # Claude 全局锁 + Codex per-goal 锁
```

启用真写回时默认写入 agentOS 专属目录：`~/.claude/projects/<project-key>/memory/agentos-<goal_id>.md` 和该目录自己的 `MEMORY.md`，不会沿父目录查找或改写用户主记忆索引。可用 `AGENTOS_MEMORY_ROOT` 显式覆盖；目标为 symlink 时 fail closed。

伙伴 C1 另有两条受控写链：`var/platform/companion/memory-proposals/` 保存蒸馏卡 pending/approved/rejected；`var/profile/proposals/` 保存画像提案。浏览器写操作仍只走 6891 的受信网络/Origin/JSON/intent 四重边界。`ops/profile.py approve|reject` 是画像落流水的唯一实现，`var/profile/SOUL.md` 永不由代码写。`activity.jsonl` 由外置 0600 key/head state 和逐行 HMAC ledger 绑定；rebuild 会先验完整性、再做内容闸与 approved proposal/activity 回验，伪造 `by`/`approved_by` 或直接 append 会 fail closed。legacy 流只允许在人工审阅后用 `AGENTOS_PROFILE_INTEGRITY_BOOTSTRAP=YES python3 ops/profile.py integrity-bootstrap` 一次性封存。模板只把 style 注入 synthesis/critic 的表达约束、把 interests 注入相关性 lane；objective/success/agent/verify 不随画像改变。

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

# 显式启动隔离的项目文档向量索引；立即返回 BUILDING，状态用 GET 查询
curl -s -X POST 127.0.0.1:6891/api/documents/index \
  -H 'Content-Type: application/json' \
  -H 'X-AgentOS-Intent: cockpit-v1' \
  --data '{"project_root":"/path/to/demo-project"}'
curl -sG 127.0.0.1:6891/api/documents/index-status \
  --data-urlencode 'project_root=/path/to/demo-project'
```

reaper/记忆/launchd observer 均可用环境变量调节：`AGENTOS_REAPER_*`、`AGENTOS_MEMORY_WRITE`、`AGENTOS_MEMORY_ROOT`、`AGENTOS_LAUNCHD_OBSERVER*`、`AGENTOS_LAUNCHD_PROBE_*`。

手机/知识相关变量：`AGENTOS_PUBLIC_URL`、`AGENTOS_PUBLIC_ORIGINS`、`AGENTOS_TRUSTED_WRITE_NETWORKS`、`AGENTOS_NTFY_URL`、`AGENTOS_QMD_BIN`、`AGENTOS_WIKI_ROOT`、`AGENTOS_WIKI_COLLECTION`、`AGENTOS_WIKI_STAGING_ROOT`、`AGENTOS_WIKI_GOAL_CONTEXT`、`AGENTOS_DOCUMENT_SCAN_LIMIT`、`AGENTOS_DOCUMENT_INDEX_TIMEOUT_S`、`AGENTOS_DOCUMENT_INDEX_MAX_BYTES`。

完整端点见 FastAPI `/docs`（6891）。

## 验证

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/pytest -q
node tests/frontend_smoke.js
git diff --check

# 服务启动后，复验只读 BFF 没有污染外部真值源
PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tests/writeaudit_service.py --port 6890
```

平台对抗结论见 `PLATFORM-E2E-REPORT.md`，逐项完成审计见 `COMPLETION-AUDIT.md`；实现取舍见 `executor/IMPL-NOTES.md`。
