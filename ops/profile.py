#!/usr/bin/env python3
"""
伙伴画像 SSOT 工具（事件流 + 投影，2026-07-11 拍板）

真相只有一份：var/profile/activity.jsonl（append-only patch 流，ACE delta-bullet 式）。
PROFILE.md / interests.json / style-gate.json 全是从流水重建的投影，直接编辑无效。

红线（COMPANION-SYNTHESIS R1-R3，代码强制不靠自觉）:
- 内核层(kernel: style/antipattern/anti_sycophancy/workflow)只接受 by=user|migration 的 patch
- agent 直写一律拒绝（含 observed 层）——agent 提案走 proposals 待批流，
  批准后由审批工具带 approved_by=user 落流水（写侧半环负责，本工具只认字段）
- rebuild 折叠时同样过滤非法行（双闸：写入拒 + 重建滤），防绕过 CLI 直接 append 投毒

用法:
  python3 ops/profile.py add --field interests --key llm-models \
      --value "前沿模型动态" --source "会话拍板 2026-07-11" [--by user] [--op update|deprecate]
  python3 ops/profile.py rebuild   # 重建三份投影
  python3 ops/profile.py show      # 打印折叠后的当前画像
  python3 ops/profile.py log --key llm-models   # 单条目变更史
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILE_ROOT = os.environ.get(
    "AGENTOS_PROFILE_ROOT", os.path.join(REPO_ROOT, "var", "profile")
)
ACTIVITY = os.path.join(PROFILE_ROOT, "activity.jsonl")
LOCK = os.path.join(PROFILE_ROOT, ".activity.lock")

# field -> (layer, PROFILE.md 小节标题)
FIELDS = {
    "style": ("kernel", "沟通方式（铁律）"),
    "antipattern": ("kernel", "绝不能踩（反模式）"),
    "anti_sycophancy": ("kernel", "反谄媚硬边界"),
    "workflow": ("kernel", "工作铁律"),
    "facts": ("observed", "用户事实"),
    "weak_spots": ("observed", "弱项（可顺手对齐）"),
    "demands": ("observed", "核心诉求"),
    "interests": ("observed", "追新主题"),
    "priorities": ("observed", "判断偏好"),
}
OPS = ("add", "update", "deprecate")
TRUSTED_BY = ("user", "migration")
PROPOSAL_ID_RE = re.compile(r"^pp-[a-f0-9]{16}$")
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,63}$")
CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
INJECTION_RE = re.compile(r"(?:<script|\{\{|\$\{|ignore\s+previous\s+instructions|begin\s+(?:system|assistant)\s+prompt)", re.I)


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def line_trusted(rec):
    """双闸之二：折叠时只认 user/migration 直写，或带 approved_by=user 的 agent 提案。"""
    by = str(rec.get("by") or "")
    if by in TRUSTED_BY:
        return True
    return by == "agent" and rec.get("approved_by") == "user"


def ensure_profile_root():
    if os.path.islink(PROFILE_ROOT):
        sys.exit("profile root 不能是 symlink")
    os.makedirs(PROFILE_ROOT, mode=0o700, exist_ok=True)
    return os.path.realpath(PROFILE_ROOT)


def read_stream():
    """返回 (records, warnings)。坏行/非法行跳过并留警告，不让单行坏数据毁整库。"""
    records, warnings = [], []
    ensure_profile_root()
    if os.path.islink(ACTIVITY):
        sys.exit("activity.jsonl 不能是 symlink")
    if not os.path.isfile(ACTIVITY):
        return records, warnings
    with open(ACTIVITY, encoding="utf-8") as f:
        for n, ln in enumerate(f, 1):
            ln = ln.strip()
            if not ln:
                continue
            try:
                rec = json.loads(ln)
            except json.JSONDecodeError:
                warnings.append(f"line {n}: 非法 JSON，跳过")
                continue
            field = rec.get("field")
            if field not in FIELDS:
                warnings.append(f"line {n}: 未知 field={field!r}，跳过")
                continue
            if rec.get("op") not in OPS:
                warnings.append(f"line {n}: 未知 op={rec.get('op')!r}，跳过")
                continue
            if not rec.get("key") or not isinstance(rec.get("key"), str):
                warnings.append(f"line {n}: 缺 key，跳过")
                continue
            if not line_trusted(rec):
                warnings.append(
                    f"line {n}: by={rec.get('by')!r} 未经批准（无 approved_by=user），投毒闸跳过"
                )
                continue
            if FIELDS[field][0] == "kernel" and str(rec.get("by")) not in TRUSTED_BY:
                warnings.append(f"line {n}: kernel 层只认 user/migration 直写，跳过")
                continue
            records.append(rec)
    return records, warnings


def fold(records):
    """按 (field,key) 折叠：后写的赢，deprecate 移除。返回 {(field,key): rec}（保持首现顺序）。"""
    state = {}
    order = []
    for rec in records:
        ident = (rec["field"], rec["key"])
        if rec["op"] == "deprecate":
            state.pop(ident, None)
            continue
        if ident not in state:
            order.append(ident)
        state[ident] = rec
    return {i: state[i] for i in order if i in state}


def append_record(rec):
    ensure_profile_root()
    if os.path.islink(LOCK) or os.path.islink(ACTIVITY):
        sys.exit("画像流水或锁文件不能是 symlink")
    with open(LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        with open(ACTIVITY, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())


def proposal_path(proposal_id, state="pending"):
    if not PROPOSAL_ID_RE.fullmatch(str(proposal_id or "")):
        sys.exit("proposal id 非法")
    if state not in ("pending", "approved", "rejected"):
        sys.exit("proposal state 非法")
    profile_root = ensure_profile_root()
    proposals_root = os.path.join(profile_root, "proposals")
    root = os.path.join(proposals_root, state)
    if os.path.islink(proposals_root) or os.path.islink(root):
        sys.exit("proposals 目录不能是 symlink")
    os.makedirs(root, mode=0o700, exist_ok=True)
    if os.path.commonpath((profile_root, os.path.realpath(root))) != profile_root:
        sys.exit("proposals 目录逃逸 profile root")
    return os.path.join(root, f"{proposal_id}.json")


def validate_proposal(value):
    if not isinstance(value, dict) or value.get("schema_version") != "agentos.profile-proposal.v1":
        sys.exit("画像 proposal schema 非法")
    proposal_id = str(value.get("proposal_id") or "")
    if not PROPOSAL_ID_RE.fullmatch(proposal_id) or value.get("status") != "pending":
        sys.exit("画像 proposal identity/status 非法")
    patch = value.get("patch")
    if not isinstance(patch, dict) or patch.get("by") != "agent":
        sys.exit("画像 proposal patch 必须来自 agent")
    field = str(patch.get("field") or "")
    if field not in FIELDS or patch.get("layer") != FIELDS[field][0] or patch.get("op") not in OPS:
        sys.exit("画像 proposal field/layer/op 非法")
    key = str(patch.get("key") or "")
    value_text = str(patch.get("value") or "")
    source = str(patch.get("source") or "")
    reason = str(value.get("reason") or "")
    if not KEY_RE.fullmatch(key) or not (8 <= len(reason.strip()) <= 1000) or not (3 <= len(source.strip()) <= 500):
        sys.exit("画像 proposal key/reason/source 非法")
    if patch.get("op") != "deprecate" and not (1 <= len(value_text.strip()) <= 1000):
        sys.exit("画像 proposal value 非法")
    for text in (key, value_text, source, reason):
        if CONTROL_RE.search(text) or INJECTION_RE.search(text) or "\n" in text or "\r" in text:
            sys.exit("画像 proposal 含控制符或注入 payload")
    if bool(value.get("manual_only")) != (FIELDS[field][0] == "kernel"):
        sys.exit("画像 proposal manual_only 与 layer 不一致")
    return proposal_id, patch


def read_pending_proposal(proposal_id):
    path = proposal_path(proposal_id)
    if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > 256 * 1024:
        sys.exit("待批画像 proposal 不存在或不安全")
    try:
        with open(path, encoding="utf-8") as f:
            value = json.load(f)
    except (OSError, json.JSONDecodeError):
        sys.exit("待批画像 proposal 无法读取")
    validate_proposal(value)
    return path, value


def next_patch_id():
    maximum = 0
    if os.path.isfile(ACTIVITY):
        with open(ACTIVITY, encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    value = json.loads(line)
                except json.JSONDecodeError:
                    continue
                match = re.fullmatch(r"p-(\d+)", str(value.get("id") or "")) if isinstance(value, dict) else None
                if match:
                    maximum = max(maximum, int(match.group(1)))
    return f"p-{maximum + 1:04d}"


def atomic_write(path, content):
    d = os.path.dirname(path)
    os.makedirs(d, exist_ok=True)
    if os.path.islink(path) or os.path.islink(d):
        sys.exit("画像投影目标不能是 symlink")
    fd, tmp = tempfile.mkstemp(dir=d, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def cmd_add(args):
    if args.field not in FIELDS:
        sys.exit(f"未知 field: {args.field}（可选: {', '.join(FIELDS)}）")
    if args.by not in TRUSTED_BY:
        sys.exit(
            "agent 不允许直写画像（R1/R3 红线）。提案请走 proposals 待批流，"
            "批准后由审批工具带 approved_by=user 落流水。"
        )
    layer = FIELDS[args.field][0]
    records, _ = read_stream()
    state = fold(records)
    exists = (args.field, args.key) in state
    if args.op == "add" and exists:
        sys.exit(f"key 已存在: {args.field}/{args.key}（要改用 --op update）")
    if args.op in ("update", "deprecate") and not exists:
        sys.exit(f"key 不存在: {args.field}/{args.key}（新增用 --op add）")
    if args.op != "deprecate" and not (args.value or "").strip():
        sys.exit("add/update 必须给 --value")
    seq = len(records) + 1
    rec = {
        "id": f"p-{seq:04d}",
        "at": now_iso(),
        "by": args.by,
        "op": args.op,
        "layer": layer,
        "field": args.field,
        "key": args.key,
        "value": (args.value or "").strip(),
        "source": (args.source or "").strip() or "unspecified",
        "last_confirmed": args.last_confirmed or now_iso()[:10],
    }
    append_record(rec)
    print(f"已追加 {rec['id']} {args.op} {args.field}/{args.key}")
    cmd_rebuild(args)


def _bullet(rec):
    return (
        f"- [{rec['key']}] {rec['value']}"
        f"（src: {rec.get('source', '?')} · ✓{rec.get('last_confirmed', '?')}）"
    )


def cmd_rebuild(_args):
    records, warnings = read_stream()
    state = fold(records)
    stamp = now_iso()

    # PROFILE.md（人读投影）
    lines = [
        "# PROFILE.md — 用户侧画像（生成投影，别直接改）",
        "",
        "> 唯一真相 = 同目录 activity.jsonl（append-only patch 流）。**直接编辑本文件无效**，",
        "> rebuild 会覆盖。改画像：`python3 ops/profile.py add --field <f> --key <k> --value ... --source ...`",
        f"> generated_at: {stamp} · patches: {len(records)} · active: {len(state)}",
        "",
    ]
    for layer, title in (("kernel", "🔒 内核层（只人手动改）"), ("observed", "观察层（agent 可提案，人批准才固化）")):
        lines.append(f"## {title}")
        lines.append("")
        for field, (fl, ftitle) in FIELDS.items():
            if fl != layer:
                continue
            bullets = [_bullet(r) for (f_, _), r in state.items() if f_ == field]
            if not bullets:
                continue
            lines.append(f"### {ftitle}")
            lines.extend(bullets)
            lines.append("")
    atomic_write(os.path.join(PROFILE_ROOT, "PROFILE.md"), "\n".join(lines))

    def entries(*fields):
        return {
            f_: [
                {
                    "key": r["key"],
                    "value": r["value"],
                    "source": r.get("source"),
                    "last_confirmed": r.get("last_confirmed"),
                }
                for (ff, _), r in state.items()
                if ff == f_
            ]
            for f_ in fields
        }

    # interests.json（机读投影，喂注入点 A：选题/追新 relevance gate）
    interests = {"generated_at": stamp, "note": "生成投影勿手改；真相在 activity.jsonl"}
    interests.update(entries("interests", "weak_spots", "demands", "priorities"))
    atomic_write(
        os.path.join(PROFILE_ROOT, "interests.json"),
        json.dumps(interests, ensure_ascii=False, indent=2) + "\n",
    )

    # style-gate.json（机读投影，喂注入点 B：终审/蒸馏/briefing 的风格与反谄媚闸）
    gate = {
        "generated_at": stamp,
        "role": "advisor",
        "note": "生成投影勿手改；真相在 activity.jsonl；role=advisor 见 SOUL.md",
    }
    gate.update(entries("style", "antipattern", "anti_sycophancy", "workflow"))
    atomic_write(
        os.path.join(PROFILE_ROOT, "style-gate.json"),
        json.dumps(gate, ensure_ascii=False, indent=2) + "\n",
    )

    print(f"rebuild 完成: active {len(state)}/{len(records)} patches → PROFILE.md / interests.json / style-gate.json")
    for w in warnings:
        print(f"⚠️ {w}", file=sys.stderr)


def cmd_show(_args):
    records, warnings = read_stream()
    state = fold(records)
    for (field, _key), rec in state.items():
        print(f"{FIELDS[field][0]:8s} {field:16s} {_bullet(rec)}")
    print(f"\nactive {len(state)} / patches {len(records)}")
    for w in warnings:
        print(f"⚠️ {w}", file=sys.stderr)


def cmd_log(args):
    records, _ = read_stream()
    hits = [r for r in records if r["key"] == args.key and (not args.field or r["field"] == args.field)]
    if not hits:
        print(f"(无 {args.key} 的记录)")
        return
    for r in hits:
        print(f"{r['at']} {r['id']} {r['op']:9s} {r['field']}/{r['key']} by={r['by']} :: {r.get('value', '')}")


def cmd_proposals(_args):
    rows = []
    for state in ("pending", "approved", "rejected"):
        root = os.path.join(PROFILE_ROOT, "proposals", state)
        if not os.path.isdir(root) or os.path.islink(root):
            continue
        for name in sorted(os.listdir(root), reverse=True):
            if not re.fullmatch(r"pp-[a-f0-9]{16}\.json", name):
                continue
            path = os.path.join(root, name)
            if os.path.islink(path) or os.path.getsize(path) > 256 * 1024:
                continue
            try:
                with open(path, encoding="utf-8") as f:
                    value = json.load(f)
            except (OSError, json.JSONDecodeError):
                continue
            if isinstance(value, dict) and value.get("status") == state:
                rows.append(value)
    print(json.dumps({"proposals": rows}, ensure_ascii=False, indent=2))


def cmd_approve(args):
    path, proposal = read_pending_proposal(args.proposal_id)
    _proposal_id, patch = validate_proposal(proposal)
    if FIELDS[patch["field"]][0] == "kernel":
        sys.exit("kernel 层 proposal 只能展示给用户手动改，永不由审批流落 activity.jsonl")
    records, _warnings = read_stream()
    state = fold(records)
    exists = (patch["field"], patch["key"]) in state
    if patch["op"] == "add" and exists:
        sys.exit("画像 proposal add 的 key 已存在")
    if patch["op"] in ("update", "deprecate") and not exists:
        sys.exit("画像 proposal update/deprecate 的 key 不存在")
    record = {
        "id": next_patch_id(),
        "at": now_iso(),
        "by": "agent",
        "approved_by": "user",
        "approved_at": now_iso(),
        "proposal_id": proposal["proposal_id"],
        "op": patch["op"],
        "layer": patch["layer"],
        "field": patch["field"],
        "key": patch["key"],
        "value": str(patch.get("value") or "").strip(),
        "source": str(patch.get("source") or "").strip(),
        "last_confirmed": str(patch.get("last_confirmed") or now_iso()[:10]),
    }
    append_record(record)
    proposal.update({"status": "approved", "approved_by": "user", "approved_at": now_iso(), "activity_id": record["id"]})
    atomic_write(path, json.dumps(proposal, ensure_ascii=False, indent=2) + "\n")
    os.replace(path, proposal_path(proposal["proposal_id"], "approved"))
    cmd_rebuild(args)
    print(json.dumps({"proposal": proposal, "record": record}, ensure_ascii=False))


def cmd_reject_proposal(args):
    path, proposal = read_pending_proposal(args.proposal_id)
    rationale = str(args.rationale or "").strip()
    if not (8 <= len(rationale) <= 2000) or CONTROL_RE.search(rationale):
        sys.exit("reject 需要 8-2000 字具体理由")
    proposal.update({"status": "rejected", "rejected_by": "user", "rejected_at": now_iso(), "rejection_rationale": rationale})
    atomic_write(path, json.dumps(proposal, ensure_ascii=False, indent=2) + "\n")
    os.replace(path, proposal_path(proposal["proposal_id"], "rejected"))
    print(json.dumps({"proposal": proposal}, ensure_ascii=False))


def main():
    ap = argparse.ArgumentParser(prog="profile.py", description=__doc__.splitlines()[1])
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_add = sub.add_parser("add", help="追加一条画像 patch 并重建投影")
    p_add.add_argument("--field", required=True, choices=sorted(FIELDS))
    p_add.add_argument("--key", required=True)
    p_add.add_argument("--value", default="")
    p_add.add_argument("--source", default="")
    p_add.add_argument("--by", default="user", help="user|migration（agent 直写会被拒）")
    p_add.add_argument("--op", default="add", choices=OPS)
    p_add.add_argument("--last-confirmed", dest="last_confirmed", default="")
    p_add.set_defaults(func=cmd_add)

    p_re = sub.add_parser("rebuild", help="从 activity.jsonl 重建三份投影")
    p_re.set_defaults(func=cmd_rebuild)

    p_sh = sub.add_parser("show", help="打印折叠后的当前画像")
    p_sh.set_defaults(func=cmd_show)

    p_lg = sub.add_parser("log", help="单条目变更史")
    p_lg.add_argument("--key", required=True)
    p_lg.add_argument("--field", default="")
    p_lg.set_defaults(func=cmd_log)

    p_ps = sub.add_parser("proposals", help="列出画像 proposal")
    p_ps.set_defaults(func=cmd_proposals)

    p_ap = sub.add_parser("approve", help="批准 observed 层 agent proposal 并 rebuild")
    p_ap.add_argument("--proposal-id", required=True)
    p_ap.set_defaults(func=cmd_approve)

    p_rp = sub.add_parser("reject", help="拒绝画像 proposal 并归档")
    p_rp.add_argument("--proposal-id", required=True)
    p_rp.add_argument("--rationale", required=True)
    p_rp.set_defaults(func=cmd_reject_proposal)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
