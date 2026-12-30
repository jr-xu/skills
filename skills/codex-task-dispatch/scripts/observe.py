"""Read-only snapshots of TaskBoard jobs and their per-turn usage."""
from contextlib import closing
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess

import agy
import board
from store import TZ, STATE, PENDING, parse, paths, require, check_id
import cfuse
import notify
import subagent
import worker_budget as budget
from worker_budget import session_log, tokens, input_size

EFFORTS = (*budget.EFFORTS, "auto")
MAX_LINE = 4 * 1024 * 1024

def config(home):
    """Keep only displayable launch preferences. No settings are sent to cfuse."""
    effort = os.environ.get("CLAUDE_CODE_EFFORT_LEVEL")
    try:
        path = home/".codefuse/engine/cc/settings.json"
        if path.is_file() and path.stat().st_size <= 512*1024:
            values = json.loads(path.read_bytes())
            effort = effort or values.get("env",{}).get("CLAUDE_CODE_EFFORT_LEVEL") or values.get("effortLevel")
    except (OSError, ValueError, AttributeError, RecursionError):
        pass
    return effort if effort in EFFORTS else None

def processes(jobs):
    """Check the request UUID too, as the OS can recycle a runner PID."""
    ids = {str(job["进程"]) for _,job in jobs if type(job.get("进程")) is int and job["进程"]>0}
    if not ids: return {}
    try:
        ps = subprocess.run(["/bin/ps","-ww","-p",",".join(sorted(ids)),"-o","pid=,stat=,command="],
                            capture_output=True,text=True,errors="replace",timeout=3,check=False)
    except (OSError,subprocess.TimeoutExpired):
        return {}
    result = {}
    for line in ps.stdout.splitlines():
        fields = line.split(None,2)
        if len(fields)==3 and fields[0] in ids and not fields[1].startswith("Z"):
            result[int(fields[0])] = fields[2]
    return result

def transcript(home,job,since):
    """Read only this session, without loading prompt or tool text into the result."""
    sid=job["会话"]
    summary={"模型":None,"推理强度":None,"最近活动":None,"活动":None,"用量":None}
    seen={}
    calls=set()
    last=None
    incomplete=False
    try:
        log=session_log(home,sid)
        if not log: return summary
        with log.open("rb") as stream:
            while raw:=stream.readline(MAX_LINE):
                if not raw.endswith(b"\n"):
                    if len(raw)==MAX_LINE:
                        incomplete=True
                        while raw and not raw.endswith(b"\n"):
                            raw=stream.readline(MAX_LINE)
                    continue
                try:
                    event=json.loads(raw)
                    if not isinstance(event,dict) or event.get("sessionId")!=sid or event.get("isSidechain"):
                        continue
                    if event.get("type") not in ("assistant","user") or not event.get("timestamp"):
                        continue
                    when=datetime.fromisoformat(event["timestamp"])
                    if when.tzinfo is None or when<since: continue
                    when=when.astimezone(TZ)
                except (ValueError,TypeError,RecursionError,OverflowError):
                    incomplete=True
                    continue
                msg=event.get("message")
                if not isinstance(msg,dict): continue
                blocks=[b for b in msg.get("content") or [] if isinstance(b,dict)]
                assistant=event["type"]=="assistant"
                types={b.get("type") for b in blocks if isinstance(b.get("type"),str)}
                if last is None or when>=last:
                    last=when
                    action=("工具调用" if "tool_use" in types else "模型响应") if assistant else (
                            "工具返回" if "tool_result" in types else "接收任务")
                    summary.update(最近活动=when.strftime(board.TIMESTAMP),活动=action)
                if not assistant: continue
                calls.update(b["id"] for b in blocks if b.get("type")=="tool_use" and isinstance(b.get("id"),str))
                model=msg.get("model")
                if isinstance(model,str) and re.fullmatch(r"[\w./:@+\[\]-]{1,128}",model):
                    summary["模型"]=model
                effort=msg.get("reasoning_effort") or msg.get("effort") or event.get("effortLevel")
                if effort in EFFORTS: summary["推理强度"]=effort
                record=tokens(event)
                if record:
                    # Multiple streamed blocks can repeat a response's cumulative usage.
                    uid,counts=record
                    seen[uid]=counts
                    summary["最近输入上下文"]=input_size(counts) or None
                else:
                    summary.pop("最近输入上下文",None)
                    if msg.get("stop_reason"): incomplete=True
    except OSError:
        incomplete=True
    if calls: summary["工具次数"]=len(calls)
    if seen:
        inp,out,write,read=map(sum,zip(*seen.values()))
        summary["用量"]=dict(响应数=len(seen),输入=inp,输出=out,缓存写入=write,缓存读取=read, 含缓存总量=inp+out+write+read,部分统计=incomplete)
    return summary

CODEX_TOOL_ITEMS = {"custom_tool_call", "function_call", "local_shell_call", "web_search_call"}
CODEX_TOOL_OUTPUTS = {"custom_tool_call_output", "function_call_output"}

def _codex_rollout(home, sid):
    db_path = home / ".codex/state_5.sqlite"
    if not db_path.is_file(): return None
    uri = db_path.as_uri() + "?mode=ro&immutable=1"
    try:
        with closing(sqlite3.connect(uri, uri=True, timeout=0.5)) as db:
            row = db.execute("SELECT rollout_path FROM threads WHERE id=?", (sid,)).fetchone()
    except (OSError, sqlite3.Error):
        return None
    if not row or not row[0]: return None
    path = Path(row[0])
    if not path.is_absolute(): path = home / path
    if path.is_symlink() or not path.is_file(): return None
    return path

def _parse_iso(ts):
    if not isinstance(ts, str) or not ts: return None
    try:
        when = datetime.fromisoformat(ts)
        return when.astimezone(TZ) if when.tzinfo is not None else None
    except ValueError:
        return None

def codex_transcript(home, sid, tid):
    """Read turn-scoped tokens, tool calls and latest activity from a Codex rollout JSONL."""
    summary = {"模型": None, "最近活动": None, "活动": None, "用量": None, "工具次数": None}
    path = _codex_rollout(home, sid)
    if not path: return summary
    in_turn = False
    incomplete = False
    calls = set()
    resp_ids = set()
    resp_count = 0
    turn_usage = None
    last_context = None
    pre_total = None
    last_total = None
    fallback_count = 0
    last_when = None
    last_action = None
    try:
        with path.open("rb") as stream:
            while raw := stream.readline(MAX_LINE):
                if not raw.endswith(b"\n"):
                    if len(raw) == MAX_LINE:
                        incomplete = True
                        while raw and not raw.endswith(b"\n"):
                            raw = stream.readline(MAX_LINE)
                    continue
                try:
                    event = json.loads(raw)
                except (ValueError, RecursionError):
                    incomplete = True
                    continue
                if not isinstance(event, dict): continue
                kind = event.get("type")
                payload = event.get("payload")
                if not isinstance(payload, dict): continue
                when = _parse_iso(event.get("timestamp"))
                if kind == "event_msg":
                    etype = payload.get("type")
                    if etype == "task_started":
                        if payload.get("turn_id") == tid:
                            in_turn = True
                        elif in_turn:
                            break
                        continue
                    if etype in ("task_complete", "turn_aborted") and payload.get("turn_id") == tid:
                        in_turn = False
                        continue
                    if etype == "token_count":
                        info = payload.get("info")
                        if isinstance(info, dict):
                            tot = info.get("total_token_usage")
                            lst = info.get("last_token_usage")
                            if not in_turn:
                                if isinstance(tot, dict): pre_total = tot
                            else:
                                fallback_count += 1
                                if isinstance(tot, dict): last_total = tot
                                if isinstance(lst, dict) and isinstance(lst.get("input_tokens"), int):
                                    last_context = lst["input_tokens"]
                        continue
                if kind == "token_usage_record" and payload.get("turn_id") == tid:
                    model = payload.get("model")
                    if isinstance(model, str) and re.fullmatch(r"[\w./:@+\[\]-]{1,128}", model):
                        summary["模型"] = model
                    rid = payload.get("response_id")
                    if isinstance(rid, str) and rid:
                        resp_ids.add(rid)
                    else:
                        resp_count += 1
                    u = payload.get("usage")
                    if isinstance(u, dict) and isinstance(u.get("input_tokens"), int):
                        last_context = u["input_tokens"]
                    tu = payload.get("turn_token_usage")
                    if isinstance(tu, dict):
                        turn_usage = tu
                    continue
                if not in_turn: continue
                if kind == "response_item":
                    itype = payload.get("type")
                    action = None
                    if itype in CODEX_TOOL_ITEMS:
                        cid = payload.get("call_id")
                        calls.add(cid if isinstance(cid, str) and cid else f"{itype}:{len(calls)}:{event.get('timestamp')}")
                        action = "工具调用"
                    elif itype in CODEX_TOOL_OUTPUTS:
                        action = "工具返回"
                    elif itype == "reasoning":
                        action = "模型思考"
                    elif itype == "message" and payload.get("role") == "assistant":
                        action = "模型响应"
                    if action and when and (last_when is None or when >= last_when):
                        last_when = when
                        last_action = action
    except OSError:
        incomplete = True
    if last_when:
        summary["最近活动"] = last_when.strftime(board.TIMESTAMP)
        summary["活动"] = last_action
    if calls:
        summary["工具次数"] = len(calls)
    if last_context:
        summary["最近输入上下文"] = last_context
    usage_src = turn_usage
    rounds = len(resp_ids) + resp_count
    if usage_src is None and last_total:
        base = pre_total or {}
        usage_src = {k: max(0, int(last_total.get(k, 0)) - int(base.get(k, 0)))
                     for k in ("input_tokens", "cached_input_tokens", "cache_write_input_tokens",
                               "output_tokens", "reasoning_output_tokens")}
        rounds = fallback_count
    if isinstance(usage_src, dict):
        raw_in = int(usage_src.get("input_tokens") or 0)
        cached = int(usage_src.get("cached_input_tokens") or 0)
        write = int(usage_src.get("cache_write_input_tokens") or 0)
        out = int(usage_src.get("output_tokens") or 0)
        reasoning = int(usage_src.get("reasoning_output_tokens") or 0)
        # OpenAI input_tokens includes cached_input_tokens; normalize to uncached input to match cfuse semantics.
        uncached_in = max(0, raw_in - cached)
        total = uncached_in + write + cached + out
        if total or out:
            summary["用量"] = dict(响应数=rounds or 1, 输入=uncached_in, 输出=out, 思考输出=reasoning,
                                 缓存写入=write, 缓存读取=cached, 含缓存总量=total, 部分统计=incomplete)
    return summary

def agy_transcript(app_data_dir, conv_id, anchor_step=-1):
    info = agy.parse_transcript(conv_id, {"app_data_dir":app_data_dir}, after_step=anchor_step)
    pending = info.get("pending_tasks") or []
    action = f"等待后台任务（{len(pending)}）" if pending else info["last_action"]
    return dict(模型=info["model"], 最近活动=info["last_activity"], 活动=action,
                用量=agy.usage(info) if info["responses"] else None, 工具次数=info["tool_calls"],
                最近输入上下文=info["last_context"])

def visible(data, project, key):
    groups=data.get("统筹",{})
    allowed=set(groups[project]["子任务"]) if project else None
    selected=set(groups[key]["子任务"]) if key in groups else {key}
    return {r["编号"] for r in data["记录"] if r["编号"].startswith("T-")
            and (allowed is None or r["编号"] in allowed) and (not key or r["编号"] in selected)}

def snapshot(root,home,data,actor,project,key,stamp):
    now=datetime.fromisoformat(stamp).replace(tzinfo=TZ)
    scope=visible(data,project,key)
    jobs=[]
    subagent_jobs=[]
    codex_jobs=[]
    agy_jobs=[]
    for row in data["记录"]:
        number=row["编号"]
        if number not in scope or row["状态"] in ("已取消","已完成"): continue
        item=board.current(data,row)
        job=cfuse.job_for(item)
        if job and not job.get("结束") and re.fullmatch(r"[a-f0-9-]{36}",job["请求"]):
            if subagent.is_subagent_job(job):
                if os.environ.get("TASKBOARD_CFUSE_SESSION") and actor!=job["会话"]: continue
                subagent_jobs.append((row,job))
                continue
            if os.environ.get("TASKBOARD_CFUSE_SESSION") and actor!=job["会话"]: continue
            jobs.append((row,job))
            continue
        cjob=(item or {}).get("Codex委托")
        if cjob and not cjob.get("结束") and not os.environ.get("TASKBOARD_CFUSE_SESSION"):
            codex_jobs.append((row,cjob))
        ajob=(item or {}).get("AGY委托")
        if ajob and not ajob.get("结束") and not os.environ.get("TASKBOARD_CFUSE_SESSION"):
            agy_jobs.append((row,ajob))
    commands=processes(jobs)
    default=config(home) if jobs else None
    rows=[]
    ev_fn=notify.events if home==notify.HOME else (lambda s: notify.events(s,home=home))
    for row,job in subagent_jobs:
        start=datetime.fromisoformat(job["登记"]).replace(tzinfo=TZ)
        elapsed=max(0,int((now-start).total_seconds()))
        file_stat=subagent.stat_result_file(job)
        size=file_stat["size"] if file_stat else job.get("结果字节")
        latest_ts=(datetime.fromtimestamp(file_stat["mtime"],TZ).strftime(board.TIMESTAMP)
                   if file_stat else row.get("最近活动"))
        sub_state=job.get("子代理状态") or "pending"
        if job.get("单轮中止"):
            action="单轮中止中（等待 VM 确认结束）"
        elif sub_state=="needs_attention":
            action="等待确认 (needs_attention)"
        elif sub_state in ("pending","dispatching"):
            action="VM 排队派发中"
        elif size:
            action=f"已写入 result.md ({size:,} B)"
        else:
            action="VM 执行中"
        status="待核实" if job.get("启动状态")=="待核" else "运行中"
        entry=dict(编号=row["编号"],名称=row["名称"],角色=job["角色"],通道=subagent.BACKEND,
                   状态=status,进程=None,登记=job["登记"],运行秒数=elapsed,
                   模型=job.get("模型") or "VM默认",推理强度=None,强度来源=None,
                   最近活动=latest_ts,活动=action,用量=None,工具次数=None,
                   执行级别=job.get("执行级别"),本轮类型=job.get("本轮类型"),
                   子代理任务=job.get("子代理任务"),子代理状态=sub_state,
                   子代理会话=job.get("子代理会话"),结果文件=job.get("结果文件"),
                   结果字节=size,超时分钟=job.get("超时分钟"),允许命令=job.get("允许命令"),
                   复用=bool(job.get("复用")),会话策略=job.get("会话策略"))
        rows.append(entry)
    if agy_jobs:
        app_data_dir=agy.load_config(root)["app_data_dir"]
    for row,job in agy_jobs:
        start=datetime.fromisoformat(job["登记"]).replace(tzinfo=TZ)
        details=agy_transcript(app_data_dir,job["会话"],job.get("anchor_step",-1))
        details["模型"]=details["模型"] or job.get("模型")
        status=job.get("投递状态","已派发")
        if status=="已派发": status="运行中"
        rows.append(dict(编号=row["编号"],名称=row["名称"],角色="agy",通道="agy",状态=status,进程=None,
                         会话=job["会话"],复用=bool(job.get("复用")),登记=job["登记"],
                         运行秒数=max(0,int((now-start).total_seconds())),推理强度=job.get("推理强度"),
                         强度来源="启动配置",**details))
    for row,cjob in codex_jobs:
        start=datetime.fromisoformat(cjob["登记"]).replace(tzinfo=TZ)
        state,last_ts=notify.activity(ev_fn,cjob["会话"],tid=cjob["轮次"])
        status={"busy":"运行中","idle":"待收件"}.get(state,"待核实")
        elapsed=max(0,int((now-start).total_seconds())) if state=="busy" else None
        details=codex_transcript(home,cjob["会话"],cjob["轮次"])
        latest_ts=details["最近活动"] if (state=="busy" and details["最近活动"]) else last_ts
        if state=="busy" and last_ts and latest_ts and last_ts>latest_ts: latest_ts=last_ts
        action=(details["活动"] or "Codex 执行中") if state=="busy" else ("待收件" if state=="idle" else None)
        entry=dict(编号=row["编号"],名称=row["名称"],角色="codex",状态=status,进程=None,
                   会话=cjob["会话"],复用=bool(cjob.get("复用")),登记=cjob["登记"],运行秒数=elapsed,
                   模型=details["模型"] or cjob.get("模型"),推理强度=cjob.get("推理强度"),强度来源="启动配置",
                   最近活动=latest_ts,活动=action,用量=details["用量"],工具次数=details["工具次数"])
        if details.get("最近输入上下文"): entry["最近输入上下文"]=details["最近输入上下文"]
        rows.append(entry)
    for row,job in jobs:
        path=root/"cfuse"/job["请求"]
        if (path/"result.json").exists(): continue
        pid=job.get("进程")
        live=commands.get(pid,"").endswith("/cfuse_worker.py "+str(path))
        start=datetime.fromisoformat(job["登记"]).replace(tzinfo=TZ)
        try:
            since=cfuse.request_start(root,job)
        except OSError:
            since=start
        details=transcript(home,job,since)
        details.update(board.pick(job,"本轮类型","强度依据","会话策略","上次上下文"))
        source="响应" if details["推理强度"] else None
        if not source and job.get("启动强度") in EFFORTS:
            details["推理强度"]=job["启动强度"]
            source="启动配置"
        if (path/"result.json").exists(): continue
        seconds=max(0,int((now-start).total_seconds())) if live else None
        if limits:=job.get("预算"):
            counts=budget.read_counts(path)
            output=(details.get("用量") or {}).get("输出")
            calls=max(details.get("工具次数",0),counts.get("工具次数",0))
            if counts.get("收尾原因"): details["收尾原因"]=counts["收尾原因"]
            details.update(执行级别=job["执行级别"],预算=limits,工具次数=calls or None, 拦截次数=counts.get("拦截次数"),指定强度=job.get("启动强度"),
                           预算提醒=budget.warnings(limits,seconds,calls,output))
        rows.append(dict(编号=row["编号"],名称=row["名称"],角色=job["角色"], 状态="运行中" if live else "待核实",进程=pid,登记=job["登记"],
                         运行秒数=seconds, 强度来源=source,当前默认强度=default,**details))
    return sorted(rows,key=lambda r:(r["登记"],r["编号"]))

def display(rows):
    if not rows: return "当前没有在途任务。"
    lines=[]
    for r in rows:
        elapsed=r["运行秒数"]
        duration="—" if elapsed is None else f"{elapsed//3600:02}:{elapsed//60%60:02}:{elapsed%60:02}"
        if r["角色"] in ("codex","agy"):
            sid=str(r.get("会话") or "")[:8] or "—"
            tag="续用旧会话" if r.get("复用") else "新开会话"
            counts=r.get("用量") or {}
            metrics=[]
            if r.get("工具次数") is not None: metrics.append(f'工具 {r["工具次数"]}')
            if counts:
                metrics.append(f'输出 {counts.get("输出",0):,}')
                metrics.append(f'Token {counts["含缓存总量"]:,}（含缓存）')
            extra=("  "+"  ".join(metrics)) if metrics else ""
            lines.extend([f'{r["编号"]}  {r["角色"]}  {r["状态"]}  {r["名称"]}  会话 {sid}（{tag}）',
                          f'  模型 {r["模型"] or "—"}  推理强度 {r["推理强度"] or "—"}（{r["强度来源"] or "启动配置"}）',
                          f'  运行 {duration}  {r["最近活动"] or "暂无会话记录"} {r["活动"] or ""}{extra}'])
            continue
        if r.get("通道")==subagent.BACKEND:
            tid=r.get("子代理任务") or "—"
            size=f'{r["结果字节"]:,} B' if r.get("结果字节") is not None else "暂无"
            timeout=f'{r["超时分钟"]}m' if r.get("超时分钟") else "—"
            tag="续用旧会话" if r.get("复用") else "新开会话"
            lines.extend([f'{r["编号"]}  {r["角色"]}  {r["状态"]}  {r["名称"]}  [gemini-subagent {tid}]',
                          f'  级别 {r.get("执行级别") or "—"} {r.get("本轮类型") or ""}  超时 {timeout}  模型 {r["模型"] or "VM默认"}  {tag}',
                          f'  运行 {duration}  {r["最近活动"] or "—"} {r["活动"] or ""}  result.md {size}'])
            continue
        counts=r["用量"] or {}
        total=f'{counts["含缓存总量"]:,}（含缓存）' if counts else "尚无可核实用量"
        if counts.get("部分统计"): total+=" 部分统计"
        lines.extend([f'{r["编号"]}  {r["角色"]}  {r["状态"]}  {r["名称"]}  PID {r["进程"] or "—"}',
                      f'  模型 {r["模型"] or "—"}  推理强度 {r["推理强度"] or "—"}（{r["强度来源"] or "未记录"}）',
                      f'  运行 {duration}  {r["最近活动"] or "暂无会话记录"} {r["活动"] or ""}  Token {total}'])
        if r.get("会话策略"):
            previous=f'（上次输入 {r["上次上下文"]:,}）' if r.get("上次上下文") else ""
            lines.append("  会话 "+r["会话策略"]+previous)
        if limits:=r.get("预算"):
            notice="已达预算 "+"、".join(r["预算提醒"]) if r["预算提醒"] else ""
            lines.append(f'  风险 {r["执行级别"]} {r.get("本轮类型","")}  工具 {r["工具次数"] or "—"}/{limits["工具次数"]}  '
                         f'输出 {counts.get("输出","—")}/{limits["输出Token"]}  {notice} {r.get("收尾原因","")}')
    return "\n".join(lines)

def query(root,home,page,actor,a,stamp):
    require(a.patch is None, "用 running [T-编号] [--json]")
    if a.key:
        check_id(a.key)
        require(a.key.startswith("T-"),f"{a.action} 只接受 T 编号")
    # Never repair a transaction or claim a receipt from this read-only path.
    with (root/".lock").open("rb") as lock:
        fcntl.flock(lock,fcntl.LOCK_SH)
        require(not (root/PENDING).exists(),f"看板事务待完成，请稍后重试 {a.action}")
        data=parse((root/STATE).read_bytes())
        require(not page or page==paths(data)[0],"看板与登记路径不符")
    project=board.project_for(data,actor)
    if a.key: board.record(data,a.key)
    rows=snapshot(root,home,data,actor,project,a.key,stamp)
    print(json.dumps(rows,ensure_ascii=False,separators=(",",":")) if a.json else display(rows))
