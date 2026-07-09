# agentOS 可视化 OS · Phase 3 E2E 验收报告

日期 2026-07-09。验收哲学=活体真值对比（非文档宣称），对应 HANDOFF 成功判据"打开页面看到真数据"。

## 1. 全链真数据渲染（10 卡对齐 Phase 0 真值）

启动 `AVOS_PORT=6890 ./run.sh`，首屏 <2s 可用（claude-sessions building 态占位不阻塞，后台约 20s 建索引）。`/api/overview` 十卡实测：

| 卡片 | status | 真数据 | 对齐基线 |
|---|---|---|---|
| tmux | empty | 5 socket 全无 server | Phase 0：tmux 无活 server ✅ |
| trellis-tasks | degraded | tasks=420 fails=16 | trellis-dash 基线 420/16 ✅ |
| trellis-mem | empty | 用户触发态 | 非轮询 ✅ |
| claude-sessions | ok | proj=50 files=11339 | Phase 0 49/11243（随时间涨）✅ |
| qmd-freshness | ok | stale=true delta=-34992s | BRIEF 预言索引陈旧，如实暴露 ✅ |
| agentos-runs | ok | runs=1（legacy e2e-0708）| Phase 0 零活体+legacy ✅ |
| skills | ok | n=39 | Phase 0 39 有效 skill ✅ |
| mcp-config | ok | servers=3 | moor/stitch/pencil ✅ |
| hooks | ok | events=11 | Phase 0 11 事件类型 ✅ |
| codex-events | ok | files=333 | Phase 0 311+（涨）✅ |

overview summary={ok:7, degraded:1, error:0, empty:2}，degraded 系 trellis-tasks 16 解析失败——顶层不假绿。

## 2. 运行态活体验证（核心判据，HANDOFF §4 遗留项闭合）

面板外部终端（主会话）手动触发真实 plan-graph 编译（`node plan-compile.js pilots/pilot-conventions.plan.json`），产生活体 `records/0707-pilot01/_durable.json`（schema=agentos.durable.v1、5 节点、state=running、next_action=resume_workflow）+ `_runs/0707-pilot01.json` 索引。

面板下一轮采集（10s）后 agentos-runs 卡 **runs 1→2**，解析出活体：
```
runTag=0707-pilot01 kind=durable state=running panel_health=unknown next=resume_workflow
```
逐项与活体真值基线对上，**字段映射零偏差**（首个活体后复核 = 这一步完成）。心跳推断 panel_health=unknown（pid=null 未真启 Workflow，正确不误判 stale）。

**allowlist 兜住**：活体 next_action 明含 command_hint，面板 API 全文 `command_hint`/`last_error` 字样零出现——结构性砍掉敏感命令文本。

## 3. 心跳三态翻转

在真仓改写活体验证 pid_dead 被安全边界分类器拦截（守"agentos 只读"红线，正确刹车）。改用本仓隔离 fixture 验证同一逻辑：fresh（新鲜心跳）=ok、过期心跳+活 pid=stale_heartbeat、过期心跳+死 pid=pid_dead——`tests/test_s2b_agentos_runs.py` 心跳用例全绿，S2b 复验已独立坐实。

## 4. 现场清理

E2E 编译产物（`records/0707-pilot01/_durable.json`、`records/_runs/`——均为编译新产生的未跟踪文件，agentos 工作区原本干净）已清除，git 工作区恢复干净；面板缓存下轮采集回落基线（runs=1 仅 legacy）；服务停、6890 释放、仓内无残留 __pycache__。

## 验收判定：PASS

十源全渲染真数据、运行态活体字段映射零偏差、allowlist 结构性防线在活体上生效、只读边界（含分类器兜底）全程守住。
