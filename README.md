# agentOS Visual OS

本机人在环只读聚合面板。服务只绑定 `127.0.0.1`，默认端口 `6890`，可用 `AVOS_PORT` 覆盖；前端是零依赖静态页，只发 GET 请求。

## 安装

```bash
python3 -m venv .venv
PYTHONDONTWRITEBYTECODE=1 .venv/bin/pip install -r requirements.txt
```

## 启动

必须经 `run.sh` 启动；裸起 `uvicorn` 不保证写面收敛。`server/main.py` 内的 `PYTHONDONTWRITEBYTECODE=1` 与 `sys.dont_write_bytecode = True` 只作为纵深防御，不能覆盖包导入前窗口。

```bash
./run.sh
# open http://127.0.0.1:6890
```

指定端口：

```bash
AVOS_PORT=6897 ./run.sh
```

## 测试

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/pytest -q
```

## API 快查

```bash
curl -s 127.0.0.1:6890/api/approvals
curl -s 127.0.0.1:6890/api/overview
curl -s '127.0.0.1:6890/api/sources/tmux?limit=500'
curl -s 127.0.0.1:6890/api/sources/qmd-freshness
```

## 十源清单

- `tmux`：socket/pane 只读探测，空态为正常 `empty`。
- `trellis-tasks`：扫描 `.trellis/tasks/*/task.json`，解析失败按 `degraded`。
- `trellis-mem`：用户触发搜索，UI 只传服务端枚举 bucket id。
- `claude-sessions`：按文件粒度索引 jsonl，只出统计/时间线字段。
- `qmd-freshness`：ro URI 打开 `~/.cache/qmd/index.sqlite`，对比索引更新时间与 wiki 最新 md mtime。
- `agentos-runs`：配置根 + `_runs/*.json` 反查 runRoot。
- `skills`：读取 `SKILL.md` frontmatter，不抽取触发词。
- `mcp-config`：MCP 配置清单声明态，只展示白名单字段。
- `hooks`：读取 hooks 配置，命令只投影脚本 basename/类型。
- `codex-events`：注册事件文件并支持 generation token tail。

## 写面审计脚手架

`tests/writeaudit.py` 生成 `inode+size+mtime+sha256` 四元 manifest，并可 diff 快照。全链审计：

```bash
AVOS_PORT=6897 ./run.sh
PYTHONDONTWRITEBYTECODE=1 python3 tests/writeaudit_service.py --port 6897
```

脚本会对十源真实根（含 `~/.cache/qmd/index.sqlite*` 与 wiki 目录）做前后 manifest diff，打 `/api/overview`、`/api/sources/{id}`、`/api/approvals` 及只读辅助 GET；服务自身写入只允许落 `var/`。

## E2E 验收占位

- `PYTHONDONTWRITEBYTECODE=1 .venv/bin/pytest -q`
- `AVOS_PORT=6897 ./run.sh` 后 `curl /api/sources/qmd-freshness` 与手工 sqlite/stat 对照。
- `curl /api/overview` 返回 10 源，`summary` 不因 degraded/partial 假绿。
- `PYTHONDONTWRITEBYTECODE=1 python3 tests/writeaudit_service.py --port 6897` 返回 `RESULT: ZERO_WRITE`。
- 浏览器或 `curl -I http://127.0.0.1:6897/` 首页 200，`/app.js`、`/style.css` 本地加载。
