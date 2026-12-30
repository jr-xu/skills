"""Request-local CodeFuse limits. No global settings, full prompts or command logs."""
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import sys
import tempfile
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

TZ = ZoneInfo("Asia/Shanghai")
METRICS = ("input_tokens","output_tokens","cache_creation_input_tokens","cache_read_input_tokens")
# The caller holds the board lock. Bound I/O even for very long sessions.
TAIL_BYTES = 512 * 1024

def session_log(home,sid):
    if not isinstance(sid,str) or not re.fullmatch(r"[a-f0-9-]{36}",sid): return None
    folder=home/".codefuse/engine/cc/projects"
    logs=[p for p in folder.glob("*/"+sid+".jsonl") if not p.parent.is_symlink() and not p.is_symlink() and p.is_file()]
    return logs[0] if len(logs)==1 else None

def tokens(event):
    msg = event.get("message")
    if not isinstance(msg,dict): return None
    uid = msg.get("id") or event.get("requestId")
    usage = msg.get("usage")
    if not isinstance(uid,str) or not uid or not isinstance(usage,dict): return None
    counts = tuple(usage.get(name,0) for name in METRICS)
    if ("input_tokens" not in usage or "output_tokens" not in usage
            or any(type(x) is not int or x<0 for x in counts) or not any(counts)):
        return None
    return uid,counts

def input_size(counts):
    uncached,_,write,read=counts
    return uncached+write+read

def last_context(home,job):
    """Only the last main-chain response of this completed request counts, even after compaction."""
    sid=job["会话"]
    try:
        log=session_log(home,sid)
        if not log: return None
        start=datetime.fromisoformat(job["登记"]).replace(tzinfo=TZ)
        end=datetime.fromisoformat(job["结束"]).replace(tzinfo=TZ)+timedelta(seconds=1)
        with log.open("rb") as stream:
            offset=max(0,os.fstat(stream.fileno()).st_size-TAIL_BYTES)
            stream.seek(offset)
            lines=stream.read(TAIL_BYTES).splitlines()
        for raw in reversed(lines[1:] if offset else lines):
            if not raw.strip(): continue
            event=json.loads(raw)
            if (not isinstance(event,dict) or event.get("sessionId")!=sid or event.get("isSidechain")
                    or event.get("type")!="assistant"):
                continue
            when=datetime.fromisoformat(event.get("timestamp"))
            record=tokens(event)
            if not record or when.tzinfo is None or not start<=when<end: return None
            return input_size(record[1]) or None
    except (OSError,TypeError,ValueError,OverflowError,RecursionError):
        return None
    return None

def start_meter(home,state):
    """Snapshot EOF before cfuse starts. Never charge a resumed request for old turns."""
    meter=state["meter"]=dict(offset=0,outputs={},tools={},fragments={},complete=True)
    try:
        path=session_log(home,state["session"])
        if path:
            stat=path.stat()
            meter.update(file=[stat.st_dev,stat.st_ino],offset=stat.st_size)
    except OSError:
        meter["complete"]=False

def sample(home,state):
    """Bound work per hook. Only persist counters and hashes, never the transcript."""
    meter=state["meter"]
    meter["caught_up"]=False
    try:
        path=session_log(home,state["session"])
        if not path: return
        with path.open("rb") as stream:
            stat=os.fstat(stream.fileno())
            ident=[stat.st_dev,stat.st_ino]
            if meter.setdefault("file",ident)!=ident or stat.st_size<meter["offset"]:
                meter.update(complete=False,file=ident,offset=0)
            stream.seek(meter["offset"])
            raw=stream.read(4*TAIL_BYTES)
            stop=raw.rfind(b"\n")+1
            if not stop and len(raw)==4*TAIL_BYTES:
                meter.update(complete=False,offset=stream.tell())
                return
            meter["offset"]+=stop
            meter["caught_up"]=meter["offset"]==stat.st_size
        for line in raw[:stop].splitlines():
            try:
                entry=json.loads(line)
                if entry.get("sessionId")==state["session"] and entry.get("type")=="assistant":
                    sample_response(meter,entry,state["start"])
            except (AttributeError,ValueError,TypeError,OverflowError,RecursionError):
                meter["complete"]=False
    except OSError:
        meter["complete"]=False

def sample_response(meter,event,start):
    when=datetime.fromisoformat(event.get("timestamp"))
    if event.get("isSidechain") or when.tzinfo is None:
        meter["complete"]=False
        return
    if when.timestamp()<start: return
    msg=event["message"]
    blocks=msg.get("content") or []
    fragments=meter.setdefault("fragments",{})
    if value:=tokens(event):
        uid,counts=value
        meter["outputs"][digest(uid)]=counts[1]
        fragments.pop(digest(uid),None)
    elif not event.get("isApiErrorMessage"):
        uid=msg.get("id") or event.get("requestId")
        if not isinstance(uid,str) or not uid or msg.get("stop_reason"):
            meter["complete"]=False
        elif not blocks or not all(x.get("type")=="thinking" for x in blocks):
            fragments[digest(uid)]=True
    if msg.get("stop_reason")=="end_turn": meter["unsafe"]=True
    sr=msg.get("stop_reason")
    if sr=="max_tokens":
        acted=any(isinstance(b,dict) and (b.get("type")=="tool_use"
                  or (b.get("type")=="text" and str(b.get("text") or "").strip())) for b in blocks)
        if not acted:
            key_id=digest(str(msg.get("id") or event.get("requestId") or event.get("timestamp")))
            seen_mt=meter.setdefault("max_tokens_ids",[])
            if key_id not in seen_mt:
                seen_mt.append(key_id)
                meter["max_tokens_streak"]=meter.get("max_tokens_streak",0)+1
    elif sr in ("tool_use","end_turn"):
        meter["max_tokens_streak"]=0
    for block in blocks:
        if block.get("type")=="tool_use":
            if block.get("name") not in READ_TOOLS or not isinstance(block.get("id"),str):
                meter["unsafe"]=True
            else:
                meter["tools"][digest(block["id"])]=block["name"]

READ_TOOLS=("Read","Glob","Grep")

def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()[:24]

# Target seconds, tool calls, output tokens, hard turn limit in print mode.
# Larger engineering jobs use alerts so an active change is never cut off.
PROFILES = { "L0": ( 120,  14,  16000, 20), "L1": ( 180,  24,  32000, 32), "L2": ( 600,  60,  90000, None),
    "L3": (None, 120, 180000, None), }
ROUND_EFFORTS = { "简单查询":"low", "断点恢复":"medium", "补充证据":"medium", "定向核对":"medium",
    "常规执行":"medium", "独立验收":"medium", "定向修复":"high", "根因诊断":"xhigh", "复杂根因分析":"max", "关键决策":"max", }
EFFORTS = ("low","medium","high","xhigh","max")

def profile(level, effort=None, *, round_type="常规执行"):
    if level not in PROFILES: raise ValueError("执行级别须为 L0、L1、L2 或 L3")
    seconds,calls,tokens,turns=PROFILES[level]
    if round_type not in ROUND_EFFORTS: raise ValueError("本轮类型可选 "+"、".join(ROUND_EFFORTS))
    if effort is not None and effort not in EFFORTS: raise ValueError("推理强度须为 low、medium、high、xhigh 或 max")
    budget=dict(工具次数=calls,输出Token=tokens)
    if seconds: budget["秒数"]=seconds
    if turns: budget["轮次上限"]=turns
    return dict(执行级别=level,启动强度=effort or ROUND_EFFORTS[round_type],预算=budget)

def guidance(job):
    limits=job["预算"]
    duration=f'{limits["秒数"]//60}分钟、' if "秒数" in limits else ""
    pacing="先小步核对并尽早落盘，避免单轮超长思考触达输出上限。" if job["执行级别"] in ("L2","L3") else ""
    return (f'{job["执行级别"]}，目标{duration}{limits["工具次数"]}次工具、{limits["输出Token"]}输出Token内。'
            f'优先已知定位和已有证据，禁止无范围递归搜索。{pacing}同一操作连续两次权限受限即停，不得绕过。' '达标或收到收尾提示立即停止工具并回传已有证据，缺证报受阻，禁止为补证重做有副作用的操作。')

def warnings(limits, seconds, calls, output):
    return [k for k,v in (("秒数",seconds),("工具次数",calls),("输出Token",output))
            if k in limits and v is not None and v>=limits[k]]

def install(folder,job):
    """Only the current print invocation loads this hook. Never replace cfuse's --settings."""
    plugin=folder/"limits-plugin"
    plugin.mkdir(mode=0o700)
    (plugin/".claude-plugin").mkdir()
    (plugin/".claude-plugin/plugin.json").write_text(json.dumps({"name":"taskboard-limits","version":"1.0.0"}))
    cmd=shlex.join([sys.executable,"-I","-B",str(Path(__file__).resolve()),str(folder)])
    hooks=[{"matcher":".*","hooks":[dict(type="command",command=cmd,timeout=4)]}]
    (plugin/"hooks").mkdir()
    (plugin/"hooks/hooks.json").write_text(json.dumps({"hooks":{name:hooks for name in
                                              ("PreToolUse","PostToolUse","PostToolUseFailure")}}))
    state=dict(session=job["会话"],start=time.time(),audit=job["角色"]=="audit",level=job["执行级别"],
               limits=job["预算"],calls=0,denied=0,budget_version=3)
    start_meter(Path.home(),state)
    write_state(folder,state)
    return plugin

def _expand_vars(token, env_vars):
    if "$" not in token or not env_vars:
        return token
    return re.sub(r"\$(?:\{([A-Za-z_][A-Za-z0-9_]*)\}|([A-Za-z_][A-Za-z0-9_]*))",
                  lambda m: env_vars.get(m.group(1) or m.group(2), m.group(0)), token)

def _find_paths(args):
    """Extract target paths from BSD/GNU find args, skipping leading -H/-L/-P/-E/-X/-d/-s/-x and -f path."""
    paths, i = [], 0
    while i < len(args):
        arg = args[i]
        if arg in ("-H", "-L", "-P", "-E", "-X", "-d", "-s", "-x"):
            i += 1
        elif arg == "-f" and i + 1 < len(args):
            paths.append(args[i + 1])
            i += 2
        elif arg == "--":
            i += 1
            break
        else:
            break
    while i < len(args):
        arg = args[i]
        if arg.startswith("-") or arg in ("(", "!"):
            break
        paths.append(arg)
        i += 1
    return paths

def wide_path(path, cwd, base=None):
    if not path or not isinstance(path,str): return True
    raw=os.path.expanduser(path.rstrip("/") or "/")
    if raw in ("*","**","~","$HOME","${HOME}","$PWD") or raw.startswith("**/"): return True
    p=Path(os.path.abspath(os.path.join(cwd,raw)))
    root=Path(os.path.abspath(base or cwd))
    return p==Path.home() or p.parent==p or p==root or p in root.parents

def commands(text):
    from itertools import groupby
    for line in text.splitlines():
        parser=shlex.shlex(line,posix=True,punctuation_chars="|;&")
        parser.whitespace_split=True
        try:
            for separator,words in groupby(parser,lambda w:w in ("|","|&","||",";","&","&&")):
                if not separator: yield list(words)
        except ValueError:
            continue

def classify(name,inputs,cwd,light):
    """Recognize common unbounded searches, not an authorization or shell parser."""
    if name in ("Grep","Glob"):
        target=inputs.get("path")
        if name=="Glob" and not target:
            pattern=inputs.get("pattern","")
            target=pattern.split("/",1)[0] if "/" in pattern else None
        return "search",wide_path(target,cwd)
    if name!="Bash": return name,False
    base_cwd=Path(os.path.abspath(cwd))
    cur_cwd=str(base_cwd)
    env_vars={}
    for words in commands(inputs.get("command","")):
        assigns=[]
        idx=0
        while idx<len(words) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=.*",words[idx]):
            k,v=words[idx].split("=",1)
            assigns.append((k,v))
            idx+=1
        if idx==len(words):
            for k,v in assigns:
                env_vars[k]=_expand_vars(v,env_vars)
            continue
        words=words[idx:]
        binary,args=os.path.basename(words[0]),words[1:]
        if binary=="cd":
            target=next((a for a in args if a not in ("-L","-P","--")),None)
            if target is None:
                cur_cwd=str(Path.home())
            elif target!="-":
                expanded=_expand_vars(target,env_vars)
                if "$" not in expanded:
                    cur_cwd=os.path.abspath(os.path.join(cur_cwd,os.path.expanduser(expanded)))
            continue
        if binary=="find":
            paths=[_expand_vars(p,env_vars) for p in _find_paths(args)]
            depth=args[args.index("-maxdepth")+1:] if "-maxdepth" in args else []
            if depth and paths and not any(p.rstrip("/") in ("~","$HOME","${HOME}") for p in paths):
                resolved=[Path(os.path.abspath(os.path.join(cur_cwd,os.path.expanduser(p)))) for p in paths]
                if all(p==base_cwd and p!=Path.home() and p.parent!=p for p in resolved):
                    if (not light and depth[0] in ("0","1","2","3")) or (
                            depth[0] in ("0","1","2") and ("AGENTS.md" in args or "CLAUDE.md" in args)):
                        continue
        elif binary in ("rg","grep","ggrep","egrep","fgrep"):
            if binary!="rg" and not any(re.fullmatch(r"-[a-zA-Z]*[rR][a-zA-Z]*",w)
                                        or w in ("--recursive","--dereference-recursive") for w in args):
                continue
            fields=[]
            it=iter(args)
            for arg in it:
                if arg in ("-g","--glob","-t","--type","-m","--max-count","--max-depth","--include","--exclude","--exclude-dir"):
                    next(it,None)
                elif not arg.startswith("-") and not re.match(r"^\d?>",arg):
                    fields.append(arg)
            paths=[_expand_vars(p,env_vars) for p in (fields if "--files" in args else fields[1:])]
        else:
            continue
        if not paths or any(wide_path(p,cur_cwd,base_cwd) or (light and Path(os.path.abspath(os.path.join(
                cur_cwd,os.path.expanduser(p)))).name in ("work","outputs","node_modules",".git")) for p in paths):
            return "search",True
    return name,False

PERMISSION = re.compile( r"permission denied|operation not permitted|requires approval|requested permissions? to|"
    r"haven't granted|was blocked\. for security|not allowed to (?:write|edit|run)|"
    r"权限不足|无权(?:写入|执行)|拒绝访问|需要审批", re.I)

def operation(event):
    args=event.get("tool_input") or {}
    if event.get("tool_name") in ("Write","Edit","NotebookEdit"):
        target=args.get("file_path") or args.get("notebook_path")
        if isinstance(target,str) and target:
            # A denied write retried in another folder under the same filename is still a retry.
            args=Path(target).name
    return digest(json.dumps([event.get("tool_name"),args],sort_keys=True))

def permission_error(error):
    # Test stdout may contain incidental warnings before the actual failing exception.
    text=str(error).strip()
    if not text.lower().startswith("exit code "): return PERMISSION.search(text[:2048])
    for line in reversed(text[-8192:].splitlines()):
        line=line.strip()
        if not line or re.match(r"^\d{4}-\d\d-\d\d[ T]\d\d:",line): continue
        if re.search(r"\b\w*(Error|Exception):",line):
            return bool(re.search(r"\b(PermissionError|OSError):",line) and PERMISSION.search(line))
        return bool(re.search(r"(permission denied|operation not permitted)\s*$",line,re.I))
    return False

def observe(state,scope,error=None):
    if error and permission_error(error):
        if state.get("last_denial")==scope: state.setdefault("stop","同一目标或操作连续两次权限受限")
        state["last_denial"]=scope
    else:
        state.pop("last_denial",None)

def missed_results(state,event):
    """The engine can deny before execution without firing PostToolUseFailure."""
    path=event.get("transcript_path")
    if not isinstance(path,str) or not path: return
    pending=state.setdefault("pending",{})
    try:
        log=Path(path).resolve()
        projects=Path.home()/".codefuse/engine/cc/projects"
        if log.name!=state["session"]+".jsonl" or log.parent.parent!=projects.resolve(): return
        with log.open("rb") as f:
            end=f.seek(0,os.SEEK_END)
            offset=state.get("offset",end) if pending else end
            f.seek(min(end,max(offset,end-TAIL_BYTES)))
            raw=f.read(end-f.tell())
            complete=raw.rfind(b"\n")+1
            state["offset"]=end-len(raw)+complete
        for line in raw[:complete].splitlines():
            if b'"tool_result"' not in line: continue
            try:
                entry=json.loads(line)
                if entry.get("type")!="user" or entry.get("isSidechain") or entry.get("sessionId")!=state["session"]:
                    continue
                for block in entry["message"]["content"]:
                    uid=block.get("tool_use_id")
                    if block.get("type")=="tool_result" and uid in pending:
                        observe(state,pending.pop(uid)[1],block.get("content") if block.get("is_error") else None)
            except (AttributeError,KeyError,TypeError,ValueError,RecursionError):
                continue
    except (OSError,RuntimeError,ValueError):
        return

def budget_stage(state):
    limits=state["limits"]
    output=sum(state.get("meter",{}).get("outputs",{}).values())
    ratios={"输出Token":output/limits["输出Token"],"工具次数":state["calls"]/limits["工具次数"]}
    key=max(ratios,key=ratios.get)
    for phase,hint in ((100,"停止工具并立即回传已有证据和未完成项"),(90,"只做必要收尾"),(70,"聚焦剩余核心目标")):
        if ratios[key]>=phase/100 and phase>state.get("phase",0):
            state["phase"]=phase
            if phase==100: state["advisory"]=f"达到{key}上限"
            return f"{key}已达预算{phase}%，{hint}。"

def _audit_write_allowed(state, inputs, cwd):
    """Audit may only write temp files (/tmp, $TMPDIR) or new/self-created files under <cwd>/{outputs,work}."""
    raw = inputs.get("file_path") or inputs.get("notebook_path")
    if not isinstance(raw, str) or not raw.strip():
        return False
    base = Path(os.path.abspath(cwd))
    base_real = base.resolve()
    target = Path(os.path.abspath(os.path.join(str(base), os.path.expanduser(raw)))).resolve()
    temp_roots = [Path("/tmp").resolve(), Path(tempfile.gettempdir()).resolve()]
    if (not target.is_relative_to(base_real)) and any(target != root and target.is_relative_to(root) for root in temp_roots):
        return True
    report_roots = [(base_real / d).resolve() for d in ("outputs", "work")]
    if not any(target != root and target.is_relative_to(root) for root in report_roots):
        return False
    created = state.setdefault("audit_created", [])
    key = str(target)
    if key in created:
        return True
    if target.exists():
        return False
    if len(created) < 64:
        created.append(key)
    return True

def evaluate(state,event,now):
    kind,name,uid=(event.get(k) for k in ("hook_event_name","tool_name","tool_use_id"))
    pending=state.setdefault("pending",{})
    if kind!="PreToolUse":
        saved=pending.pop(uid,None)
        success=kind=="PostToolUse"
        if not uid or saved:
            observe(state,saved[1] if saved else operation(event),None if success else event.get("error"))
        if not success or not isinstance(uid,str) or state.get("reads",{}).get(digest(uid))!=name:
            state["unsafe"]=True
        if success:
            state["last_success"]=name if name in READ_TOOLS else "其他"
            state["completed"]=state.get("completed",0)+1
        return
    if "meter" in state: sample(Path.home(),state)
    if name in READ_TOOLS and isinstance(uid,str) and uid:
        state.setdefault("reads",{})[digest(uid)]=name
    else:
        state["unsafe"]=True
    missed_results(state,event)
    inputs=event.get("tool_input") or {}
    cwd_str=event.get("cwd") or os.getcwd()
    family,wide=classify(name,inputs,cwd_str,state["level"] in ("L0","L1"))
    state["calls"]+=1
    advisory=budget_stage(state)
    reason=None
    if state.get("stop"):
        state["after_stop"]=state.get("after_stop",0)+1
        reason=state["stop"]+"。本轮收尾，停止调用工具，立即如实回传已有证据、缺口与副作用，缺证据报受阻，禁止重试。"
        if state["after_stop"]>=3:
            state["denied"]+=1
            return {"continue":False,"stopReason":reason}
    elif state.get("summary_only"):
        reason="断点恢复仅回传已有结果，禁止工具调用。"
    elif wide:
        reason="禁止无范围递归检索。改为已知文件或指定业务子目录。"
    elif name in ("Write","Edit","NotebookEdit"):
        if state["level"]=="L0":
            reason="本轮禁止生成额外材料或越权修改。"
        elif state.get("audit"):
            if not _audit_write_allowed(state,inputs,cwd_str):
                reason="独立验收仅允许写 /tmp 临时文件或工作区 outputs/、work/ 下的新报告/核验文件，禁止修改产品代码和原交付。"
        elif state["level"]=="L1" and Path(inputs.get("file_path","")).name in (
                "verification.json","report.md","evidence.json","manifest.sha256"):
            reason="本轮禁止生成额外材料或越权修改。"
    output={"hookEventName":"PreToolUse"}
    if reason:
        state["denied"]+=1
        observe(state,None)
        output.update(permissionDecision="deny",permissionDecisionReason=reason)
    else:
        if uid: pending[uid]=[family,operation(event)]
        if not advisory: return
        output["additionalContext"]=advisory
    return {"hookSpecificOutput":output}

def _catch_up(home, state, limit=32):
    meter=state["meter"]
    for _ in range(limit):
        prev=meter.get("offset",0)
        sample(home,state)
        if meter.get("caught_up") or meter.get("offset",0)==prev:
            break

def runaway_reason(home, folder, job, *, max_streak=2):
    """Detect repeated tool-less max_tokens thinking loops that bypass tool hooks."""
    try:
        state=json.loads((folder/"limits.json").read_bytes())
        if not isinstance(state,dict) or state.get("session")!=job.get("会话") or "meter" not in state:
            return None,0
        _catch_up(home,state)
        meter=state["meter"]
        streak=meter.get("max_tokens_streak",0)
        output=sum(meter.get("outputs",{}).values())
        limit=job.get("预算",{}).get("输出Token",0)
        if streak>=max_streak:
            return f"单轮连续 {streak} 次触达输出上限且未产出工具调用或正文，已中止空转",output
        if streak>=1 and limit and output>=limit:
            return "输出Token已达上限且单轮思考截断，已中止空转",output
        return None,output
    except (OSError,KeyError,TypeError,ValueError,RecursionError):
        return None,0

def record_stop(home, folder, reason):
    with (folder/"limits.lock").open("a") as stream:
        fcntl.flock(stream,fcntl.LOCK_EX)
        state=json.loads((folder/"limits.json").read_bytes())
        if "meter" in state: _catch_up(home,state)
        state.setdefault("stop",reason)
        write_state(folder,state)

def read_counts(folder):
    try:
        state=json.loads((folder/"limits.json").read_bytes())
        if isinstance(state,dict) and (state.get("calls") or state.get("stop") or state.get("advisory")):
            counts=dict(工具次数=state.get("calls",0),拦截次数=state.get("denied",0))
            if "meter" in state:
                counts.update(预警阶段=state.get("phase",0),工具前输出=sum(state["meter"]["outputs"].values()))
            if reason:=state.get("stop") or state.get("advisory"): counts["收尾原因"]=reason
            return counts
    except (OSError,KeyError,ValueError):
        pass
    return {}

def write_state(folder,state):
    tmp=folder/"limits.tmp"
    tmp.write_text(json.dumps(state))
    os.replace(tmp,folder/"limits.json")

def hook(folder):
    event=json.load(sys.stdin)
    if folder.name!=os.environ.get("TASKBOARD_CFUSE_JOB"): return
    with (folder/"limits.lock").open("a") as stream:
        fcntl.flock(stream,fcntl.LOCK_EX)
        state=json.loads((folder/"limits.json").read_bytes())
        if state["session"]!=event.get("session_id"): return
        reply=evaluate(state,event,time.time())
        write_state(folder,state)
    if reply: print(json.dumps(reply,ensure_ascii=False))

if __name__=="__main__": hook(Path(sys.argv[1]))
