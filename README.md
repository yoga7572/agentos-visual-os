# agentOS Visual OS

本机只读聚合面板 S1 骨架。服务只绑定 `127.0.0.1`，默认端口 `6890`，可用 `AVOS_PORT` 覆盖。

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

## 测试

```bash
PYTHONDONTWRITEBYTECODE=1 .venv/bin/pytest -q
```

## API 快查

```bash
curl -s 127.0.0.1:6890/api/approvals
curl -s 127.0.0.1:6890/api/overview
curl -s '127.0.0.1:6890/api/sources/tmux?limit=500'
```

## 写面审计脚手架

S1 提供 `tests/writeaudit.py`：生成 `inode+size+mtime+sha256` 四元 manifest，并可 diff 快照。S2+ 对十源真实根做全量审计时，将十源根目录作为 snapshot 输入，启动服务并打 API 后再次 snapshot，断言 `diff_manifests(before, after) == []`；服务自身写入只允许落 `var/`。
