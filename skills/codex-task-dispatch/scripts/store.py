"""Record schema, crash-safe persistence and derived project caches."""
import datetime as dt
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
import tempfile
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
FMT = "%Y-%m-%d %H:%M:%S"
MARKER = "<!-- end-auto -->"
STATE = "records.json"
PENDING = "pending.json"
HEARTBEAT = "heartbeat.txt"
AGY_HEARTBEAT = "agy_heartbeat.txt"
TURN_FIELDS = {"状态", "验收", "执行轮次"}
ACTIVE = ("待派发", "已派发", "进行中", "待核实", "受阻", "已中断", "待验收", "取消中")
CLOSED = ("已完成", "已取消", "已停用")
SERVICE = ("监测中", "已停用")
HEALTH = ("在线", "需检查", "待核实")
RECEIPTS = ("待回传", "已发送", "已收到", "回传失败", "无需回传", "未知")
ACCEPTANCE = ("待验收", "通过", "退回", "免验收", "未知")
FIELDS = ("编号 名称 状态 健康 来源 来源会话 执行轮次 开始时间 最近活动 结束时间 归档时间 " "目标 进度 回传 验收 验收依据 结果 产物 下一步 补充 检查方式 检查记录").split()
AUTO = {"编号", "最近活动", "归档时间", "检查记录"}
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
BOARD = "任务看板.md"
ARCHIVE = "任务归档.md"

CHANGELOG = "changelog.jsonl"

def require(ok, msg):
    if not ok: raise ValueError(msg)

def unique(pairs):
    obj = {}
    for k, v in pairs:
        require(k not in obj, f"JSON 重复键 {k}")
        obj[k] = v
    return obj

class ChangeBuffer(list):
    """Keep the data directory out of JSON, including in a copied reservation."""
    def __init__(self, root, changes=()):
        super().__init__(changes)
        self.root = root

def all_changes(data, root=None, *, check=False):
    """Read the committed prefix under the board lock, then unsaved changes."""
    pending = data["变更"]
    root = root or getattr(pending, "root", None)
    end = data.get("变更字节", 0)
    if root is None and end: root = Path(data["看板"]).parent
    if root is not None:
        path = root / CHANGELOG
        if end or (check and path.exists()):
            require(path.is_file() and path.stat().st_size >= end, "变更日志缺失或被截断")
            with path.open("rb") as stream:
                for number, line in enumerate(stream, 1):
                    if not check and stream.tell() > end: break
                    try:
                        change = json.loads(line, object_pairs_hook=unique)
                    except (ValueError, RecursionError) as exc:
                        raise ValueError(f"变更日志第 {number} 行 JSON 无效") from exc
                    require(isinstance(change, dict) and isinstance(change.get("编号"), str), f"变更日志第 {number} 行缺少编号")
                    yield change
                if check: require(stream.tell() == end, "变更日志长度与已提交记录不符")
    yield from pending

def now():
    return dt.datetime.now(TZ).strftime(FMT)

def parse(text):
    return json.loads(text, object_pairs_hook=unique)

def dump(data):
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n"

def valid_text(x):
    return isinstance(x, str) and bool(x.strip()) and MARKER not in x and "\x00" not in x

def check_time(x):
    require(isinstance(x, str) and len(x) in (16, 19), f"时间格式错误 {x}")
    fmt = FMT if len(x) == 19 else FMT[:-3]
    require(dt.datetime.strptime(x, fmt).strftime(fmt) == x, f"时间格式错误 {x}")

def check_id(key):
    require(isinstance(key, str) and re.fullmatch(r"[TS]-[0-9]{3,}", key)
            and int(key[2:]) > 0 and key[2:] == f"{int(key[2:]):03d}", f"编号不规范 {key}")

def validate(r):
    require(set(r) - {"对照检查"} == set(FIELDS), f"字段不符 {set(r) ^ set(FIELDS)}")
    key = r["编号"]
    check_id(key)
    service = key.startswith("S-")
    status = r["状态"]
    require(status in (SERVICE if service else ACTIVE + CLOSED[:2]), f"{key} 状态不合法")
    for k in ("名称", "目标", "来源", "回传", "验收", "检查方式"):
        require(valid_text(r[k]), f"{key} 缺少{k}")
    for k, v in r.items():
        if k in ("产物", "补充"):
            require(isinstance(v, list) and all(valid_text(s) for s in v), f"{key} {k}应为文本数组")
        elif k!="对照检查" and v is not None:
            require(valid_text(v), f"{key} {k}应为非空字符串或 null")
    for k in ("来源会话", "执行轮次"):
        if r[k] is not None: require(re.fullmatch(UUID, r[k]), f"{key} {k}格式错误")
    require(not r["执行轮次"] or r["来源会话"], f"{key} 轮次缺少会话")
    require(len(r["产物"]) == len(set(r["产物"])), f"{key} 重复产物")
    require(r["回传"] in RECEIPTS and r["验收"] in ACCEPTANCE, f"{key} 回传或验收值错误")
    require(r["检查方式"] in (("手动", "钉钉") if service else ("手动", "轮次")), f"{key} 检查方式错误")
    require(r["检查方式"] != "轮次" or r["执行轮次"], f"{key} 需要执行轮次")
    require(r["健康"] in (HEALTH if status == "监测中" else (None,)), f"{key} 健康值错误")
    for k in ("开始时间", "最近活动", "结束时间", "归档时间"):
        if r[k]: check_time(r[k])
    dates = [r[k] for k in ("开始时间", "结束时间", "归档时间") if r[k]]
    require(dates == sorted(dates), f"{key} 时间顺序错误")
    if status not in CLOSED:
        require(r["结束时间"] is None and r["归档时间"] is None, f"{key} 未归档却有结束或归档时间")
        require(not (r["状态"] == "待验收" and r["验收"] == "退回"), "退回时请同步更新任务状态")
        require(r["下一步"], f"{key} 缺少下一步")
        require(r["验收"] not in ("通过", "免验收"), f"{key} 请用 resolve 或 cancel 结案")
    else:
        require(r["结果"], f"{key} 缺少结果或关闭原因")
        require(r["验收"] in (("通过", "免验收", "未知") if status=="已完成" else ("免验收",)), f"{key} 验收不匹配")
        if status=="已完成" and r["验收"]=="免验收":
            require(r["执行轮次"] and r["回传"]=="已收到" and r["归档时间"], f"{key} 免验收须已收取本轮完整交付")
        if r["归档时间"]:
            require(r["验收依据"] and r["结束时间"], f"{key} 归档需依据和结束时间")
            if status == "已完成":
                require(r["验收"] in ("通过","免验收") and r["回传"] in ("已收到", "无需回传"), f"{key} 需已办理验收并确认回传")
    return r

def validate_all(data, root=None):
    import board
    root = board.data_root(data, root)
    hubs = board.hub_ids(root)
    owners = data.get("归属", {})
    require(isinstance(owners, dict), "任务归属须为对象")
    require(data["版本"] == 1, "记录版本不匹配")
    check_time(data["刷新时间"])
    offset = data.get("变更字节", 0)
    require(type(offset) is int and offset >= 0, "变更日志位置无效")
    ids = set()
    for r in data["记录"]:
        validate(r)
        if r["状态"]=="已完成" and r["验收"]=="免验收":
            require(board.recorded_waiver(data,r,board.current(data,r) or {},root),"免验收归档缺少所属调度会话的决定或本轮完整回传")
        require((r["状态"]=="取消中")== (r["编号"] in data.get("取消请求",{})), "取消中必须由 cancel 登记")
        require(r["编号"] not in ids, f"重复编号 {r['编号']}")
        ids.add(r["编号"])
    require(set(data["原始记录"]) <= ids, "缺少已迁移的编号")
    require(all(e["编号"] in ids for e in data["变更"]), "缺少已登记的编号")
    known={key for key in ids if key.startswith("T-")}
    leads=data.get("统筹",{})
    require(all(key in known and isinstance(sid, str) and re.fullmatch(UUID,sid)
            for key,sid in owners.items()), "任务归属须为已登记的任务编号和入口 UUID")
    assigned,people=set(leads),hubs.copy()
    for key,lead in leads.items():
        require(lead.get("host","codex") in board.HOSTS,"项目负责人宿主无效")
        sid=lead["threadId"]
        require(key in known and sid not in people and re.fullmatch(UUID,sid),"项目负责人必须为独立会话")
        require(re.fullmatch(UUID,lead["turnId"]),"缺少委托轮次")
        people.add(sid)
        for child in lead["子任务"]:
            require(child in known and child not in assigned,"子任务归属冲突")
            assigned.add(child)
    require(all(k in known and v in ("按需","必须") for k,v in data.get("验收策略",{}).items()),"验收策略登记无效")
    for key, config in data.get("项目", {}).items():
        ids = config["原计划"] + config["追加"]
        require(key in known and config["原计划"] and set(ids) <= known - {key}
                and len(ids) == len(set(ids)), "项目计划与任务清单不符")
        require("终验" not in config or config["终验"] in ids,"终验须在原计划或追加编号内")
    for tid, item in data.get("调度", {}).items():
        require(tid == item["执行轮次"] and item["编号"] in known and item["来源会话"] not in hubs, "回传绑定无效")
        for value in (tid, item["来源会话"]):
            require(isinstance(value,str) and re.fullmatch(UUID,value), "调度记录需要真实的会话和轮次编号")
        for job in item.get("验收委托",[]):
            require(job["角色"]=="audit" and job["执行轮次"]==tid and job["会话"]!=item["来源会话"], "验收须独立并绑定执行轮次")
        require(len(item.keys() & {"执行委托","Codex委托","AGY委托"}) <= 1, "执行委托、Codex委托与 AGY委托不能并存")
        if "执行委托" in item:
            job=item["执行委托"]
            require(job["角色"]=="worker" and job["请求"]==tid and job["会话"]==item["来源会话"],"cfuse 执行绑定不一致")
        if "Codex委托" in item:
            cjob=item["Codex委托"]
            require(cjob.get("通道")=="codex" and cjob.get("轮次")==tid and cjob.get("会话")==item["来源会话"]
                    and cjob.get("推理强度") in board.CODEX_EFFORTS,"Codex 委托绑定不一致")
        if "AGY委托" in item:
            job = item["AGY委托"]
            require(isinstance(job, dict) and job.get("通道") == "agy" and job.get("轮次") == tid
                    and job.get("会话") == item["来源会话"] and job.get("推理强度") in board.AGY_EFFORTS,
                    "AGY 委托绑定不一致")
        if "收取" in item:
            require(item["类型"] in board.CATEGORIES | {"异常"} and item["通知"] in {"待合并", "投递待核", "已入队", "已领取"}
                    and all(isinstance(item.get(k), str) for k in ("结论", "证据", "风险")), "回传记录不完整")

def ordering(r):
    return (r["编号"][0]=="S",int(r["编号"][2:]))

def atomic(path, raw):
    fd, name = tempfile.mkstemp(prefix=".taskboard-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
        if path.exists(): os.chmod(name, path.stat().st_mode & 0o777)
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)

def paths(data):
    board = Path(data["看板"])
    require(board.name == BOARD and board.is_absolute(), "看板路径错误")
    return (board, board.with_name(ARCHIVE))

def compact(data):
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode()

def compact_change(change):
    # Old snapshots predate field diffs. Keep explicit edits and the turn boundary.
    old = change.get("原记录")
    if not isinstance(old, dict) or not old.keys() >= set(FIELDS): return change
    patch = change["变更内容"]
    keep = TURN_FIELDS | {"结束时间", "归档时间"}
    keep.update(k for k in patch if old.get(k) != patch[k])
    if change["操作"] == "reopen":
        keep.update(("回传", "结果", "验收依据", "产物", "进度", "开始时间", "检查记录", "对照检查"))
    return dict(change, 原记录={k:v for k,v in old.items() if k in keep})

def append_changes(root, data):
    # records.json commits a byte position. A crash before its atomic replace
    # leaves only an invisible suffix, which the next writer can safely discard.
    end = data.get("变更字节", 0)
    path = root / CHANGELOG
    if end: require(path.is_file() and path.stat().st_size >= end, "变更日志缺失或被截断")
    if not data["变更"]: return end
    if not path.exists(): path.touch(mode=0o600, exist_ok=False)
    with path.open("r+b") as stream:
        stream.seek(0, os.SEEK_END)
        if stream.tell() > end:
            # Never discard committed lines from a more recent board snapshot.
            if (root/STATE).exists():
                current = parse((root/STATE).read_bytes())
                require(current.get("变更字节", 0) == end, "变更日志已更新，请重新读取记录")
            stream.truncate(end)
            stream.seek(end)
        for change in data["变更"]:
            stream.write(compact(compact_change(change)))
        stream.flush()
        os.fsync(stream.fileno())
        return stream.tell()

def export_views(root, data):
    import board
    # Markdown board/archive exports are retired in favor of TaskBoard UI.
    # Keep only per-project derived JSON caches; failed cache writes never roll back the board.
    for key in data.get("项目", {}):
        try:
            check_id(key)
            path = root / f"{key}.json"
            raw = dump(board.project(data, key, now())).encode()
            if not path.exists() or path.read_bytes() != raw: atomic(path, raw)
        except Exception as exc:
            print(f"项目摘要更新失败 {key}：{exc}", file=sys.stderr)

def save(root, data):
    validate_all(data, root)
    end = append_changes(root, data)
    committed = dict(data, 变更=ChangeBuffer(root), 变更字节=end)
    atomic(root/STATE, compact(committed))
    data.update(committed)
    export_views(root, data)

def finish(root):
    """Complete a transaction left by the previous version, once under the lock."""
    pending = root / PENDING
    data = parse(pending.read_bytes())["新记录"]
    current = parse((root/STATE).read_bytes()) if (root/STATE).exists() else {}
    if current.get("变更字节", 0) <= data.get("变更字节", 0): save(root, data)
    pending.unlink()

def last_check(root, data):
    latest = data["刷新时间"]
    for name in (HEARTBEAT, AGY_HEARTBEAT):
        try:
            heartbeat = (root/name).read_text().strip()
            check_time(heartbeat)
            latest = max(latest, heartbeat)
        except (OSError, ValueError):
            continue
    return latest

def signature(value):
    """Stable identity shared by inbox snapshots and idempotent decisions."""
    raw=value if isinstance(value,str) else json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"))
    return sha256(raw.encode()).hexdigest()

def query(root, data, a):
    if a.action == "check":
        rows = data["记录"]
        ids = {r["编号"] for r in rows}
        for change in all_changes(data, check=True):
            require(change["编号"] in ids, f"变更日志编号未登记 {change['编号']}")
        n = sum(r["状态"] in CLOSED for r in rows)
        print(f"校验通过。看板 {len(rows)-n}，归档 {n}，共 {len(rows)} 个唯一编号。最近检查 {last_check(root, data)}")
        return
    import board
    row=board.record(data,a.key)
    ledger=data.get("调度",{})
    if a.patch is not None:
        item=ledger.get(a.patch)
        require(item and item["编号"]==a.key and item.get("负责人交付"),"请提供对应的交付轮次")
        return print(dump(item),end="")
    obj=dict(原始记录=data["原始记录"].get(a.key),当前=row,变更=[x for x in all_changes(data) if x["编号"]==a.key],
             调度=[v for v in ledger.values() if v["编号"]==a.key])
    print(dump(obj),end="")
