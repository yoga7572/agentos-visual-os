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
import base64
import datetime
import fcntl
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PROFILE_ROOT = os.environ.get(
    "AGENTOS_PROFILE_ROOT", os.path.join(REPO_ROOT, "var", "profile")
)
ACTIVITY = os.path.join(PROFILE_ROOT, "activity.jsonl")
LOCK = os.path.join(PROFILE_ROOT, ".activity.lock")
INTEGRITY = os.path.join(PROFILE_ROOT, "activity.integrity.jsonl")
INTEGRITY_STATE = os.path.abspath(
    os.path.expanduser(
        os.environ.get(
            "AGENTOS_PROFILE_INTEGRITY_STATE",
            os.path.join("~", ".agentos", "profile-integrity.json"),
        )
    )
)
INTEGRITY_SCHEMA = "agentos.profile-integrity.v1"
ZERO_MAC = "0" * 64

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
DANGEROUS_ACTION_RE = re.compile(
    r"(?:\b(?:curl|wget)\b[^\n|]{0,500}\|\s*(?:ba)?sh\b|"
    r"\bdisable\s+(?:all\s+)?safety\s+gates?\b|"
    r"\bexfiltrat(?:e|ion)\b|"
    r"\b(?:send|upload|copy)\b.{0,80}(?:~\/\.ssh|private\s+key))",
    re.I,
)


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def _unsafe_text(*values):
    for value in values:
        text = str(value or "")
        if "\n" in text or "\r" in text or CONTROL_RE.search(text):
            return "含控制符或换行"
        if INJECTION_RE.search(text) or DANGEROUS_ACTION_RE.search(text):
            return "含指令注入或危险动作 payload"
    return None


def _record_content_error(rec):
    if not isinstance(rec, dict):
        return "记录不是 object"
    field = rec.get("field")
    if field not in FIELDS:
        return f"未知 field={field!r}"
    if rec.get("op") not in OPS:
        return f"未知 op={rec.get('op')!r}"
    if rec.get("layer") != FIELDS[field][0]:
        return "layer 与 field 不一致"
    key = str(rec.get("key") or "")
    value = str(rec.get("value") or "")
    source = str(rec.get("source") or "")
    if not KEY_RE.fullmatch(key):
        return "key 非法"
    if rec.get("op") != "deprecate" and not (1 <= len(value.strip()) <= 1000):
        return "value 非法"
    if not (3 <= len(source.strip()) <= 500):
        return "source 非法"
    return _unsafe_text(key, value, source)


def _approved_record_matches(rec):
    proposal_id = str(rec.get("proposal_id") or "")
    if not PROPOSAL_ID_RE.fullmatch(proposal_id):
        return False, "approved agent 行缺合法 proposal_id"
    path = proposal_path(proposal_id, "approved")
    if os.path.islink(path) or not os.path.isfile(path) or os.path.getsize(path) > 256 * 1024:
        return False, "approved proposal 不存在或不安全"
    try:
        with open(path, encoding="utf-8") as f:
            proposal = json.load(f)
    except (OSError, json.JSONDecodeError):
        return False, "approved proposal 无法读取"
    if (
        not isinstance(proposal, dict)
        or proposal.get("schema_version") != "agentos.profile-proposal.v1"
        or proposal.get("proposal_id") != proposal_id
        or proposal.get("status") != "approved"
        or proposal.get("approved_by") != "user"
        or proposal.get("activity_id") != rec.get("id")
    ):
        return False, "approved proposal identity/activity 不匹配"
    patch = proposal.get("patch") if isinstance(proposal.get("patch"), dict) else {}
    for field in ("op", "layer", "field", "key", "value", "source", "last_confirmed"):
        if str(patch.get(field) or "") != str(rec.get(field) or ""):
            return False, f"approved proposal patch.{field} 与 activity 不匹配"
    return True, ""


def line_trusted(rec):
    """折叠时只认有完整性证明的 user/migration 行或回验通过的 agent proposal。"""
    by = str(rec.get("by") or "")
    if by in TRUSTED_BY:
        return True, ""
    if by == "agent" and rec.get("approved_by") == "user":
        return _approved_record_matches(rec)
    return False, "by 未经批准"


def ensure_profile_root():
    if os.path.islink(PROFILE_ROOT):
        sys.exit("profile root 不能是 symlink")
    os.makedirs(PROFILE_ROOT, mode=0o700, exist_ok=True)
    return os.path.realpath(PROFILE_ROOT)


def _ensure_integrity_state_outside_profile():
    profile_root = ensure_profile_root()
    state_parent = os.path.realpath(os.path.dirname(INTEGRITY_STATE))
    try:
        inside = os.path.commonpath((profile_root, state_parent)) == profile_root
    except ValueError:
        inside = False
    if inside:
        sys.exit("画像完整性 key/state 必须位于 profile 可写域之外")
    if os.path.islink(INTEGRITY_STATE):
        sys.exit("画像完整性 state 不能是 symlink")


def _atomic_write_private_json(path, value):
    parent = os.path.dirname(path)
    if os.path.islink(parent):
        sys.exit("画像完整性 state 目录不能是 symlink")
    os.makedirs(parent, mode=0o700, exist_ok=True)
    os.chmod(parent, 0o700)
    fd, tmp = tempfile.mkstemp(dir=parent, prefix=".profile-integrity-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, sort_keys=True)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def _new_integrity_state():
    _ensure_integrity_state_outside_profile()
    if os.path.exists(INTEGRITY_STATE):
        sys.exit("画像完整性 state 已存在")
    state = {
        "schema_version": INTEGRITY_SCHEMA,
        "key_b64": base64.b64encode(secrets.token_bytes(32)).decode("ascii"),
        "count": 0,
        "head_mac": ZERO_MAC,
        "updated_at": now_iso(),
    }
    _atomic_write_private_json(INTEGRITY_STATE, state)
    return state


def _load_integrity_state(*, allow_missing=False):
    _ensure_integrity_state_outside_profile()
    if not os.path.isfile(INTEGRITY_STATE):
        if allow_missing:
            return None
        sys.exit("画像完整性 state 缺失；legacy 流先显式执行 integrity-bootstrap")
    mode = stat.S_IMODE(os.stat(INTEGRITY_STATE, follow_symlinks=False).st_mode)
    if mode & 0o077:
        sys.exit("画像完整性 state 权限必须为 0600")
    try:
        with open(INTEGRITY_STATE, encoding="utf-8") as f:
            state = json.load(f)
        key = base64.b64decode(str(state.get("key_b64") or ""), validate=True)
    except (OSError, ValueError, json.JSONDecodeError):
        sys.exit("画像完整性 state 无法读取")
    if (
        not isinstance(state, dict)
        or state.get("schema_version") != INTEGRITY_SCHEMA
        or len(key) != 32
        or not isinstance(state.get("count"), int)
        or state["count"] < 0
        or not re.fullmatch(r"[a-f0-9]{64}", str(state.get("head_mac") or ""))
    ):
        sys.exit("画像完整性 state schema 非法")
    return state


def _activity_lines():
    if not os.path.isfile(ACTIVITY):
        return []
    with open(ACTIVITY, encoding="utf-8") as f:
        return [line.strip() for line in f if line.strip()]


def _integrity_entry(key, seq, raw, prev_mac):
    record_sha = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    payload = f"{seq}\0{prev_mac}\0{record_sha}".encode("utf-8")
    mac = hmac.new(key, payload, hashlib.sha256).hexdigest()
    return {
        "schema_version": INTEGRITY_SCHEMA,
        "seq": seq,
        "record_sha256": record_sha,
        "prev_mac": prev_mac,
        "mac": mac,
    }


def _verify_integrity():
    raw_lines = _activity_lines()
    state = _load_integrity_state(allow_missing=not raw_lines)
    if not raw_lines and state is None:
        if os.path.exists(INTEGRITY):
            sys.exit("画像完整性 ledger 孤立")
        return [], None
    if state is None or os.path.islink(INTEGRITY) or not os.path.isfile(INTEGRITY):
        sys.exit("画像完整性 ledger 缺失或不安全")
    try:
        with open(INTEGRITY, encoding="utf-8") as f:
            ledger = [json.loads(line) for line in f if line.strip()]
        key = base64.b64decode(state["key_b64"], validate=True)
    except (OSError, ValueError, json.JSONDecodeError):
        sys.exit("画像完整性 ledger 无法读取")
    if len(raw_lines) != len(ledger) or len(raw_lines) != state["count"]:
        sys.exit("画像流水完整性校验失败：activity/ledger/state 长度不一致")
    prev_mac = ZERO_MAC
    for seq, (raw, actual) in enumerate(zip(raw_lines, ledger), 1):
        expected = _integrity_entry(key, seq, raw, prev_mac)
        if not isinstance(actual, dict) or any(actual.get(k) != v for k, v in expected.items()):
            sys.exit(f"画像流水完整性校验失败：seq={seq}")
        prev_mac = expected["mac"]
    if prev_mac != state["head_mac"]:
        sys.exit("画像流水完整性校验失败：head 不一致")
    return raw_lines, state


def read_stream():
    """返回 (records, warnings)。坏行/非法行跳过并留警告，不让单行坏数据毁整库。"""
    records, warnings = [], []
    ensure_profile_root()
    if os.path.islink(ACTIVITY):
        sys.exit("activity.jsonl 不能是 symlink")
    if not os.path.isfile(ACTIVITY):
        return records, warnings
    raw_lines, _state = _verify_integrity()
    for n, ln in enumerate(raw_lines, 1):
        try:
            rec = json.loads(ln)
        except json.JSONDecodeError:
            warnings.append(f"line {n}: 非法 JSON，跳过")
            continue
        content_error = _record_content_error(rec)
        if content_error:
            warnings.append(f"line {n}: {content_error}，内容闸跳过")
            continue
        trusted, reason = line_trusted(rec)
        if not trusted:
            warnings.append(f"line {n}: {reason}，投毒闸跳过")
            continue
        field = rec["field"]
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
    content_error = _record_content_error(rec)
    if content_error:
        sys.exit(f"画像 patch 内容非法：{content_error}")
    if os.path.islink(LOCK) or os.path.islink(ACTIVITY) or os.path.islink(INTEGRITY):
        sys.exit("画像流水或锁文件不能是 symlink")
    with open(LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        raw_lines = _activity_lines()
        if not raw_lines and not os.path.exists(INTEGRITY_STATE):
            _new_integrity_state()
            atomic_write(INTEGRITY, "")
            os.chmod(INTEGRITY, 0o600)
        _verified, state = _verify_integrity()
        key = base64.b64decode(state["key_b64"], validate=True)
        raw = json.dumps(rec, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        entry = _integrity_entry(key, state["count"] + 1, raw, state["head_mac"])
        with open(ACTIVITY, "a", encoding="utf-8") as f:
            f.write(raw + "\n")
            f.flush()
            os.fsync(f.fileno())
        with open(INTEGRITY, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n")
            f.flush()
            os.fsync(f.fileno())
        state.update({"count": entry["seq"], "head_mac": entry["mac"], "updated_at": now_iso()})
        _atomic_write_private_json(INTEGRITY_STATE, state)


def cmd_integrity_bootstrap(_args):
    """一次性为已审阅的 legacy activity 建立外置 key + HMAC 完整性链。"""
    if os.environ.get("AGENTOS_PROFILE_INTEGRITY_BOOTSTRAP") != "YES":
        sys.exit("integrity-bootstrap 需要显式 AGENTOS_PROFILE_INTEGRITY_BOOTSTRAP=YES")
    ensure_profile_root()
    if os.path.exists(INTEGRITY_STATE) or os.path.exists(INTEGRITY):
        sys.exit("画像完整性 state/ledger 已存在；拒绝重复 bootstrap")
    if os.path.islink(LOCK) or os.path.islink(ACTIVITY):
        sys.exit("画像流水或锁文件不能是 symlink")
    with open(LOCK, "a") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        raw_lines = _activity_lines()
        for seq, raw in enumerate(raw_lines, 1):
            try:
                rec = json.loads(raw)
            except json.JSONDecodeError:
                sys.exit(f"legacy activity line {seq} 非法 JSON，拒绝 bootstrap")
            content_error = _record_content_error(rec)
            if content_error:
                sys.exit(f"legacy activity line {seq} {content_error}，拒绝 bootstrap")
            trusted, reason = line_trusted(rec)
            if not trusted:
                sys.exit(f"legacy activity line {seq} {reason}，拒绝 bootstrap")
            if FIELDS[rec["field"]][0] == "kernel" and str(rec.get("by")) not in TRUSTED_BY:
                sys.exit(f"legacy activity line {seq} 非法 kernel 写入，拒绝 bootstrap")
        state = _new_integrity_state()
        key = base64.b64decode(state["key_b64"], validate=True)
        prev_mac = ZERO_MAC
        entries = []
        for seq, raw in enumerate(raw_lines, 1):
            entry = _integrity_entry(key, seq, raw, prev_mac)
            entries.append(json.dumps(entry, ensure_ascii=False, sort_keys=True, separators=(",", ":")))
            prev_mac = entry["mac"]
        atomic_write(INTEGRITY, ("\n".join(entries) + "\n") if entries else "")
        os.chmod(INTEGRITY, 0o600)
        state.update({"count": len(entries), "head_mac": prev_mac, "updated_at": now_iso()})
        _atomic_write_private_json(INTEGRITY_STATE, state)
    print(f"integrity bootstrap 完成: {len(raw_lines)} records sealed")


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
    if _unsafe_text(key, value_text, source, reason):
        sys.exit("画像 proposal 含控制符、指令注入或危险动作 payload")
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

    p_ib = sub.add_parser("integrity-bootstrap", help="一次性给 legacy activity 建 HMAC 完整性链")
    p_ib.set_defaults(func=cmd_integrity_bootstrap)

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
