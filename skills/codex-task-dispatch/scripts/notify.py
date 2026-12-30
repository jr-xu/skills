"""Collect session events, check DingTalk and deliver durable queue notifications."""
import datetime as dt
from http.client import HTTPException
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import uuid

import agy
import board
from board import TIMESTAMP, pending, seconds, simple_task
from store import TZ

HOME = Path.home()

def codex_cli(root=None):
    return board.host_config("codex", root)["cli"]

CLI = codex_cli()
DING_SERVICE = board.local_config("ding_service", "TASKBOARD_DING_SERVICE", "local.dingcodexnotify")
WINDOW = 30

MAX_LINE_BYTES = 4 * 1024 * 1024

def reverse_lines(path):
    with open(path, "rb") as f:
        pos = f.seek(0, 2)
        rest = b""
        oversized = False
        while pos:
            size = min(pos, 65536)
            pos -= size
            f.seek(pos)
            chunk = f.read(size)
            if oversized:
                if b"\n" not in chunk:
                    continue
                lines = chunk.split(b"\n")
                oversized = False
                rest = lines[0]
                for line in reversed(lines[1:-1]):
                    if len(line) <= MAX_LINE_BYTES:
                        yield line
                continue
            lines = (chunk + rest).split(b"\n")
            if len(lines) == 1:
                if len(lines[0]) > MAX_LINE_BYTES:
                    rest = b""
                    oversized = True
                else:
                    rest = lines[0]
                continue
            rest = lines[0]
            if len(rest) > MAX_LINE_BYTES:
                rest = b""
                oversized = True
            for line in reversed(lines[1:]):
                if len(line) <= MAX_LINE_BYTES:
                    yield line
        if not oversized and rest and len(rest) <= MAX_LINE_BYTES:
            yield rest

def thread(home,tid):
    from contextlib import closing
    uri=(home/".codex/state_5.sqlite").as_uri()+"?mode=ro"
    with closing(sqlite3.connect(uri,uri=True,timeout=3)) as db:
        return db.execute("SELECT rollout_path,model,reasoning_effort FROM threads WHERE id=?",(tid,)).fetchone()

def rollout(tid, home=None):
    row=thread(home or HOME,tid)
    for line in reverse_lines(row[0]) if row else ():
        try:
            yield json.loads(line)
        except ValueError:
            continue

def turn_settings(sid,tid):
    try:
        for event in rollout(sid):
            payload=event.get("payload",{})
            if tid is None and payload.get("type")=="task_started": return None
            if event.get("type")=="turn_context" and (tid is None or tid==payload.get("turn_id")):
                return dict(model=payload.get("model"),thinking=payload.get("effort"))
    except (OSError,sqlite3.Error):
        return None

def events(tid, home=None):
    for d in rollout(tid, home):
        if d.get("type") == "event_msg":
            yield d["payload"], dt.datetime.fromisoformat(d["timestamp"]).astimezone(TZ)

def thread_health(sid, home=None):
    """Read-only health check for a Codex thread: state, recent context, window, compactions, age, and cwd."""
    from contextlib import closing
    h = home or HOME
    info = dict(exists=False, state="unknown", recent_context=None, context_window=None,
                compactions=0, tokens_used=None, created_at=None, age_hours=None, cwd=None)
    uri = (h / ".codex/state_5.sqlite").as_uri() + "?mode=ro"
    rpath = None
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=3)) as db:
            cols = {r[1] for r in db.execute("PRAGMA table_info(threads)").fetchall()}
            want = [c for c in ("rollout_path", "created_at", "tokens_used", "cwd") if c in cols]
            if not want:
                return info
            row = db.execute(f"SELECT {','.join(want)} FROM threads WHERE id=?", (sid,)).fetchone()
            if not row:
                return info
            rec = dict(zip(want, row))
            info["exists"] = True
            info["cwd"] = rec.get("cwd")
            if isinstance(rec.get("tokens_used"), int):
                info["tokens_used"] = rec["tokens_used"]
            if isinstance(rec.get("created_at"), (int, float)) and rec["created_at"] > 0:
                created = dt.datetime.fromtimestamp(rec["created_at"], TZ)
                info["created_at"] = created.strftime(TIMESTAMP)
                info["age_hours"] = round(max(0.0, (dt.datetime.now(TZ) - created).total_seconds() / 3600), 1)
            rpath = rec.get("rollout_path")
    except (OSError, sqlite3.Error, ValueError):
        return info
    if not rpath or not Path(rpath).is_file():
        return info
    try:
        for raw in islice(reverse_lines(rpath), 256):
            if not raw:
                continue
            try:
                ev = json.loads(raw)
            except ValueError:
                continue
            if ev.get("type") != "event_msg":
                continue
            pl = ev.get("payload") or {}
            pt = pl.get("type")
            if info["state"] == "unknown" and pt in ("task_started", "turn_aborted", "task_failed", "task_complete"):
                info["state"] = "busy" if pt == "task_started" else "idle"
            elif info["recent_context"] is None and pt == "token_count":
                tc_info = pl.get("info") or {}
                lu = tc_info.get("last_token_usage") or {}
                if isinstance(lu.get("input_tokens"), int) and lu["input_tokens"] > 0:
                    info["recent_context"] = lu["input_tokens"]
                    win = tc_info.get("model_context_window")
                    if isinstance(win, int) and win >= 1000:
                        info["context_window"] = win
            if info["state"] != "unknown" and info["recent_context"] is not None:
                break
    except (OSError, ValueError):
        pass
    try:
        with open(rpath, "rb") as f:
            while True:
                line = f.readline(MAX_LINE_BYTES + 1)
                if not line:
                    break
                if len(line) > MAX_LINE_BYTES:
                    m = re.search(rb'"type"\s*:\s*"([^"]+)"', line[:256])
                    if m and m.group(1) == b"compacted":
                        info["compactions"] += 1
                    while line and not line.endswith(b"\n"):
                        line = f.readline(65536)
                    continue
                if b'"compacted"' in line or b'"context_compacted"' in line:
                    try:
                        ev = json.loads(line)
                    except ValueError:
                        continue
                    if ev.get("type") == "compacted" or (
                        ev.get("type") == "event_msg"
                        and (ev.get("payload") or {}).get("type") == "context_compacted"
                    ):
                        info["compactions"] += 1
    except OSError:
        pass
    return info

def ding():
    result = subprocess.run([HOME/".local/bin/dingding-dws", "event", "status", "--format", "json"],
                            capture_output=True, timeout=15, check=True)
    live = json.loads(result.stdout)["bus"].get("live") or {}
    keys = {"user_im_message_receive_at":"群聊 @", "user_im_message_receive_o2o_all":"私聊"}
    consumers = [c for c in live.get("consumers", []) if set(c["event_types"]) & keys.keys()]
    types = {t for c in consumers for t in c["event_types"]}
    job = subprocess.run(["/bin/launchctl", "print", f"gui/{os.getuid()}/{DING_SERVICE}"],
                         capture_output=True, timeout=5)
    running = b"state = running" in job.stdout
    source = (live.get("source_state") or {}).get("state")
    missing = [label for k,label in keys.items() if k not in types]
    note = f"服务{'运行中' if running else '未确认运行'}，事件源 {source or '未知'}，"
    note += ("缺少" + "、".join(missing) + "订阅") if missing else "私聊和群聊 @ 均已订阅"
    if not running or source not in ("connected","idle") or missing: return "需检查", note
    received, dropped = (sum(c.get(k, 0) for c in consumers) for k in ("received", "dropped"))
    return "在线", note + f"。本次连接收到 {received} 条，丢弃 {dropped} 条"

def prepare(data, stamp, destination=None, *, root=None):
    """Persist the reservation before running the non-idempotent queue command."""
    root = board.data_root(data,root)
    destination = destination or board.codex_hub(root)
    entries = [(r,i) for _,r,i in pending(data,destination,root)]
    waiting = [(r, i) for r, i in entries if i["通知"] == "待合并" and seconds(stamp, i.get("重试时间", i["收取"])) >= 0]
    if not waiting: return
    urgent = any(i.get("项目事件") or i.get("负责人交付") or i.get("验收收取") or board.direct_job(i)
                 or i["类型"] in {"受阻", "异常"} for _, i in waiting)
    # An unclaimed wake-up always drains all available receipts, including subsequent arrivals.
    if any(i["通知"] == "已入队" for _, i in entries): return
    if board.is_hub(destination,root) and not urgent:
        urgent=any((i.get("执行委托",{}).get("预算版本")==3 or i.get("执行委托",{}).get("通道")=="gemini-subagent")
                   and simple_task(data,r["编号"]) for r,i in waiting)
    elif not board.is_hub(destination,root) and not urgent:
        project=board.project_for(data,destination)
        urgent=bool(project and not board.parallel_work(data,project))
    if not urgent and all(seconds(stamp, i["收取"]) < WINDOW for _, i in waiting): return
    batch = uuid.uuid4().hex[:12]
    for _, item in waiting:
        item.update(通知="投递待核", 批次=batch)
    return batch, waiting

def notification(batch, entries, destination, *, root=None):
    # No worker-supplied prose, file names or commands are forwarded to the hub.
    keys = "、".join(r["编号"] for r, _ in entries[:12])
    role = "统一入口" if board.is_hub(destination,root) else "项目负责人"
    return (f"【{role}任务看板 {batch}】{keys} 等 {len(entries)} 项有新结果。"
           '按 $codex-task-dispatch 执行 taskboard boot --take 一次。new_taken 为空即结束。')

def enqueue(destination, msg, *, wake=None, root=None):
    args = [codex_cli(root), "queue", "--thread", destination]
    if wake is not None: args.append("--resume")
    proc = subprocess.run([*args, "--message", msg], capture_output=True, text=True, timeout=12)
    replies = re.findall(r"^Queued message ([a-f0-9-]{36}) for thread " + re.escape(destination) + r"\.$",
                         (proc.stdout or "") + "\n" + (proc.stderr or ""), re.MULTILINE)
    if proc.returncode or len(replies) != 1 or str(uuid.UUID(replies[0])) != replies[0]:
        raise ValueError("未取得确定的入队回执")
    if wake is not None:
        # queue can succeed while --resume only emits a warning. Keep stderr private.
        warning = (proc.stderr or "").strip() or re.search( r"warn|fail|error", proc.stdout or "", re.I)
        wake["结果"] = "入队有告警，唤醒待核" if warning else "已请求唤醒，待核活动"
    return replies[0]

def agy_notification(batch, entries, destination, *, root=None):
    keys = "、".join(r["编号"] for r, _ in entries[:12])
    count = f"{keys} " if len(entries) == 1 else f"{keys} 等 {len(entries)} 项"
    if board.is_hub(destination, root):
        return f"【AGY统一入口任务看板 {batch}】{count}有新结果"
    return (f"【AGY项目负责人任务看板 {batch}】{count}有新结果。"
            "按 agy-task-dispatch 技能执行 taskboard boot --take 一次，new_taken 为空即结束。")

def agy_enqueue(destination, msg, *, wake=None, root=None):
    cfg = agy.load_config(root)
    model = agy.resolve_wake_model(destination, cfg)
    receipt = agy.deliver_agy_message(destination, msg, model=model, as_user=True, cfg=cfg)
    if wake is not None:
        wake["结果"] = "已请求唤醒，待核活动"
    return receipt

def deliver(batch, entries, stamp, destination=None, recovery=None, *, host=None, data=None, root=None):
    data = data or {}
    root = board.data_root(data,root)
    destination = destination or (board.agy_hub(root) if host=="agy" else board.codex_hub(root))
    host = host or board.host_of_actor(data,destination,root)
    driver = HOST_DRIVERS[host]
    target = board.hub_for(data,board.project_for(data,destination),root) if recovery else destination
    try:
        msg = recovery or driver["notification"](batch,entries,destination,root=root)
        receipt = driver["deliver"](target,msg,root=root)
    except (FileNotFoundError, PermissionError) as exc:
        # Popen could not start. Only this definite pre-send failure is safe to retry.
        for row, item in entries:
            item["尝试"] = item.get("尝试", 0) + 1
            if item["尝试"] < 3:
                item.update(通知="待合并", 重试时间=(dt.datetime.strptime(stamp, TIMESTAMP)
                                            + dt.timedelta(minutes=item["尝试"])).strftime(TIMESTAMP))
            row["回传"] = "回传失败"
        return f"{batch} 无法启动投递程序，{type(exc).__name__}"
    except (subprocess.TimeoutExpired, ValueError, OSError) as exc:
        for row, _ in entries:
            row["回传"] = "回传失败"
        return f"{batch} 投递待核，{type(exc).__name__}。请在收件会话运行 boot --take，禁止盲目重发。"
    for row, item in entries:
        item.update(通知="已入队", 队列凭据=receipt, 入队时间=stamp)
        if recovery: item["负责人配置提醒"] = True
        elif item["类型"] != "异常": row["回传"] = "已发送"

CHECK, RESUME, ESCALATE = 300, 600, 1800

def activity(events, actor, *, tid=None):
    try:
        for payload, when in events(actor):
            if tid is not None and payload.get("turn_id") != tid: continue
            event = payload.get("type")
            if event in ("task_started","turn_aborted","task_failed","task_complete"):
                return ("busy" if event=="task_started" else "idle"), when.strftime(TIMESTAMP)
    except (OSError, sqlite3.Error, ValueError, KeyError):
        pass
    return "unknown", None

def delivery(events,destination,item):
    if item.get("领取"): return "已领取未决"
    if item["通知"]=="投递待核" or not item.get("队列凭据"): return "原投递待核"
    batch=item.get("批次")
    if batch and not item.get("负责人配置提醒"):
        try:
            for event,when in islice(events(destination),256):
                if when.strftime(TIMESTAMP)<item["入队时间"]: break
                message=event.get("item",{})
                parts=message.get("content",[]) if message.get("type")=="UserMessage" else []
                texts=[p.get("text","") for p in parts if isinstance(p,dict)]
                if event.get("type")=="user_message": texts.append(event.get("message",""))
                if any(isinstance(t,str) and t.startswith(("【项目负责人任务看板 ","【统一入口任务看板 ")) and f"任务看板 {batch}】" in t for t in texts):
                    return "会话已见批次，未领取"
        except (OSError,sqlite3.Error,ValueError,KeyError):
            pass
    return "已入队，未确认会话收到"

def agy_activity(events, actor, *, root=None):
    state = None
    when_ts = None
    if os.getenv("ANTIGRAVITY_LS_ADDRESS"):
        try:
            conv = agy.get_conversation(actor)
        except (OSError, ValueError, HTTPException):
            conv = None
        run = agy._run_state(conv)
        if run in ("RUN_STATE_RUNNING", "RUN_STATE_CANCELLING"):
            state = "busy"
        elif run == "RUN_STATE_IDLE":
            state = "idle"
        details = conv.get("state") if isinstance(conv, dict) else None
        if state and isinstance(details, dict):
            when = agy._timestamp(details.get("updateTime") or details.get("update_time"))
            if when:
                when_ts = when.strftime(TIMESTAMP)
                if state == "busy":
                    return state, when_ts
    info = agy.parse_transcript(actor, agy.load_config(root))
    if info.get("pending_tasks"):
        return "busy", info["last_activity"] or when_ts
    if state:
        return state, when_ts or info["last_activity"]
    action = info["last_action"]
    if action == "模型响应" and not info["last_has_tool_calls"]:
        state = "idle"
    else:
        state = "busy" if action else "unknown"
    return state, info["last_activity"]

def agy_delivery(events, destination, item, *, root=None):
    if item.get("领取"): return "已领取未决"
    if item["通知"]=="投递待核" or not item.get("队列凭据"): return "原投递待核"
    if item.get("批次") and item.get("入队时间"):
        marker = f"任务看板 {item['批次']}】"
        for step in agy._steps(destination, agy.load_config(root), {}):
            when = agy._timestamp(step.get("created_at"))
            content = step.get("content")
            if (when and when.strftime(TIMESTAMP) >= item["入队时间"] and step.get("type")=="USER_INPUT"
                    and isinstance(content,str) and marker in content):
                return "会话已见批次，未领取"
    return "已入队，未确认会话收到"

HOST_DRIVERS = {
    "codex": dict(notification=notification, deliver=lambda *a, **kw: enqueue(*a, **kw),
                  activity=lambda events,sid,root=None: activity(events,sid),
                  delivery=lambda events,sid,item,root=None: delivery(events,sid,item)),
    "agy": dict(notification=agy_notification, deliver=agy_enqueue, activity=agy_activity, delivery=agy_delivery),
}

def backlog(data,destination):
    return [dict(编号=r["编号"],升级时间=i["升级通知"],投递核查=i.get("投递核查",{}),通知=i["通知"])
            for _,r,i in pending(data,destination) if i.get("升级通知")]

def reminder_candidate(item):
    return item["通知"] in ("已入队","已领取","投递待核")

def reminder_start(item):
    return item.get("领取") or item.get("入队时间") or item.get("验收收取") or item["收取"]

def prepare_reminder(data, home, destination, stamp, events, *, host=None, root=None, activities=None):
    root = board.data_root(data,root)
    host = host or board.host_of_actor(data,destination,root)
    driver = HOST_DRIVERS[host]
    project = board.project_for(data,destination)
    hub = board.hub_for(data,project,root) if project else destination
    items = [item for _,row,item in pending(data,destination,root) if reminder_candidate(item)]
    if not items: return
    age = seconds(stamp,min(map(reminder_start,items)))
    if age < CHECK or any("升级后复查" in i.get("投递核查",{}) for i in items): return
    # If a reminder became due after probing, defer it to the next refresh.
    if activities is not None and destination not in activities: return
    state, last = activities[destination] if activities is not None else driver["activity"](events,destination,root=root)
    recent = last and seconds(stamp,last)<CHECK
    escalated = max((i.get("升级通知","") for i in items),default="")
    oldest = min(items,key=reminder_start)
    if escalated:
        # Verify once after escalation, never re-enqueue a stalled batch.
        if seconds(stamp,escalated)>=CHECK:
            status = driver["delivery"](events,destination,oldest,root=root)
            for i in items:
                i.setdefault("投递核查",{})["升级后复查"] = dict(时间=stamp,会话=state,最后事件=last,最早回传=status)
        return
    if recent or (state=="busy" and (board.is_hub(destination,root) or age<ESCALATE)): return
    reminded = max((i.get("恢复通知","") for i in items),default="")
    keys = "、".join(i["编号"] for i in items[:10])
    # An uncertain original enqueue must never be retried as a normal board.
    uncertain = any(i["通知"]=="投递待核" for i in items)
    if not reminded and age>=RESUME and state=="idle" and not uncertain:
        warning = board.recovery_message(data,home,destination) if host=="codex" else None
        if warning:
            target = hub
            message = warning.replace("boot --take","boot --resume")
        else:
            target = destination
            skill = "agy-task-dispatch" if host=="agy" else "$codex-task-dispatch"
            message = f"【看板恢复】{keys} 有未决回传。按 {skill} 执行 taskboard boot --resume，先处理未决与新收件，不重派在途任务。"
        phase = "恢复通知"
    elif age>=ESCALATE and (not reminded or seconds(stamp,reminded)>=CHECK):
        target, phase = hub, "升级通知"
        action = ("运行中不重复唤醒，空闲或中断才请原负责人执行 taskboard boot --resume，禁止代领。" if project
                  else "执行 taskboard boot --resume 核实积压，勿重派。")
        message = f"【看板阻塞】{keys} 回传已积压至少30分钟。{action}"
    else:
        return
    if board.host_of_actor(data,target,root)!=host: return
    target_state = state
    if target!=destination:
        if activities is not None and target not in activities: return
        target_state = activities[target][0] if activities is not None else driver["activity"](events,target,root=root)[0]
        if target_state=="busy": return
        label={"busy":"运行中","idle":"空闲或中断","unknown":"未知"}[state]
        message+=f" 项目 {board.project_for(data,destination)} 原负责人 {destination}，{stamp} 检查为{label}。"
        if host=="codex": message+="状态不明或已过时用 read_thread 只查元数据。"
    if host=="agy":
        message+=" 按 agy-task-dispatch 技能用 read_file 核对 transcript.jsonl。"
    status = driver["delivery"](events,destination,oldest,root=root)
    prior = oldest.get("投递核查",{}).get("恢复通知",{}).get("结果")
    if phase=="升级通知":
        message += " 最早回传"+status+"。"
        if prior: message += "上次恢复"+prior+"。"
    current = (oldest.get("验收委托") or [oldest.get("执行委托",{})])[-1]
    wake = bool((current.get("回传协议") or board.direct_job(oldest)) and target_state=="idle" and not uncertain
                and (phase=="恢复通知" or target!=destination))
    for item in items:
        item[phase] = stamp
        item.setdefault("投递核查",{})[phase] = dict(时间=stamp,会话=state,最后事件=last,
            最早回传=status,目标=target,尝试唤醒=wake,结果="已预留，投递待核")
    return target,message,phase,items

def deliver_reminder(target, message, phase, items, *, host=None, data=None, root=None):
    data = data or {}
    root = board.data_root(data,root)
    host = host or board.host_of_actor(data,target,root)
    # Reservation was saved before enqueue. Even an ambiguous timeout consumes this attempt.
    wake = {} if items[0].get("投递核查",{}).get(phase,{}).get("尝试唤醒") else None
    try:
        receipt = HOST_DRIVERS[host]["deliver"](target,message,wake=wake,root=root)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        receipt = "投递待核"
        print(f"{phase}待核 {type(exc).__name__}，禁止重复发送",file=sys.stderr)
    for item in items:
        item[phase+"凭据"] = receipt
        info=item["投递核查"][phase]
        info["结果"] = (wake or {}).get("结果","投递待核" if receipt=="投递待核" else "已入队")
