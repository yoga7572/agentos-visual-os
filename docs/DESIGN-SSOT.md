# agentOS 可视化 OS · v1 架构 SSOT（v1.2 冻结版）

> 拍板人：Fable 主会话（用户已授权决策权）。日期 2026-07-08。
> 版本历史：v1.0 初稿 → codex r1 对抗审判 REWORK（6B/10M/2N）→ v1.1 十八条全裁决 → codex r2 复审判 PASS-WITH-FIXES（15 CLOSED/3 PARTIAL/4 新发现）→ v1.2 吸收 r2 全部 fixes 后**冻结**，为 Phase 2 派工依据。裁决记录见 §9。

## 0. 一句话定位

**本机人在环只读投影面板**：把九类本机真值源聚合成一个 `127.0.0.1` 单页 dashboard，展示真数据 + 待批准队列。不调度、不执行、不写任何源；面板进程不存在任何 spawn agentos/claude/codex 的代码路径（CI 级断言，见 §5-6）。

## 1. 技术路线拍板（三案取 B+C 混合）

| 决策点 | 拍板 | 依据 |
|---|---|---|
| 大路线 | **新起独立薄 BFF**（B），任务队列类目**复用 trellis-dash 扫描逻辑**（C 局部），**不扩展 tmux-agent-dashboard**（否 A） | 勘察坐实 A 是宿主级借鉴非路由级平铺：groups 模型语义不匹配 + node-pty/ws/paneMonitor 攻击面白背 + 前端终端 UI 复用为零 |
| 后端 | **Python 3 + FastAPI + uvicorn**，绑 `127.0.0.1:6890`（host 硬编码，port 可 env）；启动强制 `PYTHONDONTWRITEBYTECODE=1` | 两个直接复用件都是 Python（trellis-dash 扫描、dashboard-regen 脱敏正则）；6890 实测空闲 |
| 前端 | 无构建步骤单页（原生 JS，FastAPI serve） | 自足静态偏好一致；回滚=停进程 |
| 实时性 | v1 纯轮询（面板级差异化 interval）；codex-events 用带 generation 令牌的增量拉取（§3）；SSE 留 v2 | 刷新需求 2-5s~10min 差异大，轮询最简 |
| 鉴权 | v1 无鉴权（loopback-only 即边界） | BRIEF"零鉴权复杂度" |
| 代码落位 | 新仓 `/path/to/agentos-visual-os/`（独立 git init） | B9：投影层不混规划执行主干 |

## 2. 系统结构与统一契约

```
agentos-visual-os/
├── server/{main.py, redact.py, registry.py, adapters/×10}
├── web/                   # index.html + app.js + style.css（零依赖）
├── approvals.yml          # 待批准队列声明式注册表（人手编辑，入仓受审）
├── var/                   # 运行缓存——服务自身唯一预期写路径（gitignored）
└── tests/                 # 单测 + 脱敏对抗语料 + 失败模式 fixture + 写面审计
```

**统一返回契约（每个适配器强制）**：
```json
SourceResult = {
  "status": "ok | empty | degraded | error",
  "error_code": "none | cmd_not_found | permission_denied | parse_error |
                 timeout | sqlite_unreadable | schema_drift | truncated",
  "reason": "人读一句话", "collected_at": ts, "partial": bool, "data": <allowlist后载荷>
}
```
🔴 **状态不变量（r2 修订，违反即测试失败）**：`partial=true ⇒ status ∈ {degraded, error}`（禁止 ok+partial 组合）；`error_code=none ⇔ status ∈ {ok, empty}`；overview 对 degraded/partial 强制黄灯、error 红灯，各配 fixture 断言。
每个适配器必须带失败模式 fixture 测试：命令缺失/权限拒绝/坏 JSON/YAML/编码错误/超时/sqlite 损坏或锁死/schema 漂移，至少各一例。单适配器 error 只降级本卡片，overview 对 degraded/error 显式亮黄/红，**不允许假绿**。

**API 面**（全 GET，无写端点）：
- `GET /api/overview` — 九源摘要卡（status/计数/新鲜度/collected_at）
- `GET /api/sources/{id}?page=&limit=` — limit 服务端硬上限 200，响应体上限 1MB，单请求超时 5s
- `GET /api/sources/codex-events/tail?file=<registered_id>&token=<gen>` — 🔴 r2 修订：token 为**服务端 generation registry 支撑的 opaque id**（客户端不可自造）；registry 每文件保存 {dev, inode, size, offset, **head_1k_hash（文件头 1KB 内容哈希）**}；reset 触发条件三选一即 reset：inode/dev 变更、size<offset、**head_1k_hash 不匹配**（堵同 inode copytruncate 后快速回写超旧 offset 的跨代拼接）；reset 后从新代重建，绝不拼接
- `GET /api/approvals`

**数据流**：adapter 按 interval 采集 → **字段 allowlist 投影**（结构性防线，见 §5-3）→ 内存缓存 → API 出口统一递归 redact → 前端渲染。

**写面收敛（可机械证明，r2 强化）**：服务对九类源路径**零写**；自身写只落 `var/`。验收 = 写面审计测试：启动服务+全 API 打一轮前后，对九类源根 + **本仓 var/ 以外全路径**做 **inode+size+mtime+hash 四元 manifest 前后 diff** 断言零变更（比 find -newer 强：mtime 复原/同戳重建也逃不过 hash）；subprocess 命令类（tmux/trellis）另用 **fs_usage 采样覆盖服务生命周期**抽查；`PYTHONDONTWRITEBYTECODE=1` 由 main.py 启动器强制注入并测试断言。

## 3. 适配器规格（九类源→10 适配器，trellis 拆 tasks/mem；v1.1 修订版）

| 适配器 | interval | 关键约束（含 r1 修订） |
|---|---|---|
| tmux | 5s | 逐 socket 探测（default+tmuxdash*4+$TMUX_TMPDIR）；无 server=`{status:empty}` 正常态 |
| trellis_tasks | 60s | 复用 trellis-dash 扫描；16 解析失败项显式列出；BASE_DIRS 配置化 |
| trellis_mem | 用户触发 | 🔴 injection 防御：UI 只传**服务端枚举的桶 id**（来自 mem projects 缓存），路径由服务端查表，不接受任意 cwd；query 拒绝首字符 `-`、经参数位传递（argv 数组无 shell）；固定 argv 模板+timeout 10s。🔴 只读性未证实：S3 验收必须先跑 fs_usage 零写证明，若 CLI 有写行为（刷 cache/mtime）→ 降级为直读索引文件或砍掉本面板 |
| claude_sessions | 5min | 🔴 索引按**文件粒度 inode+size+mtime+offset**（目录 mtime 会漏 append，r1 修正）；size 增长才增量 tail，size 缩小按截断重建；首次索引后台建、落 var/（只存计数/offset/hash/redacted 标题，**禁 raw 正文落盘**）；jsonl 详情懒加载限 500 行；v1 API 只出 type/时间戳/工具名统计，**不出消息正文** |
| qmd_freshness | 10min | 🔴 只允许 `sqlite3.connect('file:...?mode=ro', uri=True)`；连接失败 **fail-closed** 报 sqlite_unreadable，**禁止回退普通连接**；备选路径（仅当 ro 失败且需恢复功能时）=把 db+wal+shm 复制到 var/ 读副本，绝不触源文件 |
| agentos_runs | 10s | 🔴 发现机制=**配置根列表 + `_runs/*.json` 索引反查 runRoot**（不裸 glob records/**，防未来动态 runRoot 漏看+防全盘 walk）；单轮扫描预算：p95<200ms、文件数上限 5000，超限报 partial；心跳判 stale/crashed 逻辑同前；字段映射标注"源码推断，首个活体后复核" |
| skills | 10min | 排除 SKILLS-MAP.md*；🔴 v1 **不做触发词抽取/分类**（只展示 name+description 原文过脱敏）——整体绕开中文词表碰撞审计面，triggers 留 v2 且届时按 HANDOFF §5-6 过审 |
| mcp_config | 5min | 🔴 面板更名**「MCP 配置清单（声明态）」**，每项带 declared 徽标，明示"配置存在≠服务存活"；白名单字段 {name,type,url_host,command_basename}；握手探活留 v2 |
| hooks | 10min | clawd-hook.js 标"路径待确认"；PermissionRequest(http型) 单独分支 |
| codex_events | 15s(增量) | NDJSON 逐行容错（坏行计数上报 partial）；tail 用 §2 generation 令牌；只出字段名/type/时间戳，**不出 prompt/输出正文** |

## 4. 待批准队列（纯展示，防"变相执行"加固）

- 数据源=仓内 `approvals.yml`（人手编辑、git 入仓、Fable 终审后才 commit——供应链受控）
- schema：`id/title/status/summary/artifact_paths[]/deploy_pointer/commands[]/risk_label`
- 🔴 渲染加固（r1+r2 修订，denylist 思路废除改 allowlist）：命令文本剥离控制字符与不可见 Unicode 后展示；多行命令全量可见不折叠；**命令默认不可复制（display-only），每条命令须在 yml 显式标 `copyable: true` 才渲染复制按钮**（作者写入时逐条决断，穷举 denylist 不可行——python3 -c/find -delete/dd 等永远列不完）；复制内容=剥离后所见文本；`risk_label` 必填；`artifact_paths` 限制在配置根内（realpath 前缀校验）；denylist 降级为额外绊线（命中 rm -rf/curl|sh/sudo 等仍拒载），不再是主防线
- 首批为两条示例
- **无执行按钮、无 POST 端点**；用户人工执行后人手改 status

## 5. 安全铁律落地（全部可机械验收）

1. **只读保证**：九类源零写（写面审计测试，§2）；sqlite ro+uri=True fail-closed；subprocess 固定 argv 白名单模板、无 shell=True、UI 输入只能是枚举 id 不能是路径/参数；~/.claude.json、settings.json 只 open('r')
2. **不 spawn claude/codex/agentos**：CI 级静态断言（grep server/ 无 subprocess 调用目标含 claude|codex|node.*plan-compile）+ 运行时 subprocess 白名单仅 tmux/trellis
3. **脱敏三道（次序固定）**：①适配器**字段 allowlist 投影**（raw row/content/args/env 结构性不进内存缓存）→ ②API 出口**递归遍历 JSON 所有字符串值**统一 redact → ③前端无"显示原文"开关。redact 语料（r1 扩充）：sk-ant/sk-proj/AKIA/ghp_/github_pat_/glpat-/hf_/AIza/xox[bpars]/Bearer/JWT 三段式/PEM 块/URL userinfo 与 query token/cookie 串/长 hex/长 b64/key=value，加中文混排边界用例
4. **var/ 内容策略**：只存计数/offset/hash/mtime/redacted 摘要，禁 raw 正文——var/ 本身不得成为二次泄漏面；测试断言 var/ 全文件跑 redact 扫描零命中
5. **测试门=对抗输入强制**：脱敏与 allowlist 用例必须喂真实形态凭据样本+嵌套 JSON 深埋值+控制字符注入，干净样例自测不算过（0708 双翻车教训）
6. **无任意路径读取端点**：一切 file/id 参数只接受服务端注册表 id；v2 若加预览必须抄 resolveViewPathInBase 双参范式
7. 开发期纪律：调试命令避开 redline-guard 误拦模式（settings.json 全串、find -exec）

## 6. 不做清单（不变）

单次 Workflow() 进度树｜七件执行器编排｜trellis channel 调度｜.trellis 看板重做｜plan-graph 主干｜loop STATE 写入｜tmux Cockpit 投影本体｜写操作代拍｜热改 settings.json/hooks｜手机端（v1 桌面）

## 7. Phase 2 切片计划（验收全部机械化，r1 修订）

| 切片 | 内容 | 机械验收（命令级） |
|---|---|---|
| S1 | 骨架+redact.py+SourceResult 契约+approvals 面板+前端壳+写面审计脚手架 | `pytest tests/ -k "redact or approvals or writeaudit"` 全绿（含对抗语料 ≥20 例、denylist 拒载例）；`curl :6890/api/approvals` 返回两条且与 approvals.yml diff 一致；写面审计脚本跑通输出零变更 |
| S2 | skills/hooks/mcp_config/agentos_runs 四适配器 | `pytest -k "s2"` 含各源失败模式 fixture；`curl /api/sources/mcp-config` 输出跑 redact 扫描零命中且无 url/env 完整值；agentos_runs 对 fixture runRoot 的心跳三态（ok/stale/pid_dead）断言 |
| S3 | tmux/trellis_tasks/trellis_mem | tmux 空态 `{status:empty}` 断言；trellis_tasks 计数与 `python3 trellis-dash.py` 基线数值 diff=0；**fs_usage 零写证明**（mem search 前后 ~/.trellis mtime 快照 diff 空，落 tests/evidence/） |
| S4 | claude_sessions 索引+codex_events 增量 | 启动至 /api/overview 可用 <2s（time 断言）；append/truncate/inode 轮转三个 fixture 场景断言；坏行 fixture 不崩且 partial=true；索引重跑幂等（两次 hash 一致） |
| S5 | qmd_freshness+overview 聚合+前端完善 | ro 连接 fail-closed 用例（喂只写权限 db 断言 error 不回退）；新鲜度差值与手工 `sqlite3 ... 'select...'` + stat 对照一致；九卡片 status 无假绿用例 |
| 纪律 | codex 先 cd 隔离工作区再调；每片 sonnet 异构复验（跑上述命令+补对抗输入）；Fable 终审落主仓 | maker≠checker 全程 |

## 8. E2E 验收（Phase 3，r1 修订）

打开 `http://127.0.0.1:6890`：≥7 类源实时真数据（命令行真值抽查一致）；tmux 诚实空态；待批准队列展示 P2/P3。运行态活体验证：**由人/主会话在面板外部终端手动触发**一次 plan-graph 跑批（面板自身无任何触发路径，验收时同步断言 §5-2 静态检查）生成活体 _durable.json，复核字段映射与心跳翻转；**用非默认 runRoot 跑一次**验证 `_runs` 索引反查发现机制（r1 MAJOR-6）。

## 9. 对抗审裁决记录（两轮收敛）

**r1（判 REWORK，18 条）**：6 BLOCKER 全接受：写面收敛+pycache（§2）｜sqlite uri=True fail-closed（§3）｜trellis_mem 注入（§3）｜mem 只读性存证（§3/S3）｜字段 allowlist 前置（§5-3）｜E2E 外部触发+无 spawn 断言（§8/§5-2）。10 MAJOR：8 条全接受；mcp 探活→更名"声明态"；approvals→消毒+denylist（r2 又升级，见下）。2 MINOR 全接受：limit 上限；skills 触发词 v1 不抽取。
**r2（判 PASS-WITH-FIXES，3 PARTIAL+4 新发现）全部吸收进 v1.2**：tail 令牌加 head_1k_hash + generation registry（堵同 inode copytruncate 跨代拼接）｜SourceResult 强不变量 partial⇒degraded、overview 禁假绿｜approvals 废 denylist 主防线改 **copyable:true 显式 allowlist**（默认 display-only）｜写面审计升级四元 manifest hash diff + fs_usage 生命周期采样。
**冻结声明**：v1.2 为 Phase 2 派工契约；实施若需偏离本文件任何 🔴 条目，必须回 Fable 终审，不得静默变通。
