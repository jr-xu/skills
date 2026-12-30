"""Run one CodeFuse request without scheduler identity, with at most one tool-free follow-up."""
import fcntl
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import uuid
import time

import worker_budget as budget

WATCH_INTERVAL = 10.0

def command(binary, job, plugin):
    args=[binary,"--skip-update","--resume" if job["复用"] else "--session-id",job["会话"],
          "--effort",job["启动强度"],"--plugin-dir",str(plugin)]
    if job.get("仅回传"):
        args.extend(["--tools","","--max-turns","1"])
    elif "轮次上限" in job["预算"]:
        args.extend(["--max-turns",str(job["预算"]["轮次上限"])])
    return [*args,"--output-format","json","-p"]

def decode(text, job):
    # Some CLI builds print startup notices before the single JSON result.
    try:
        obj = json.loads(text)
    except ValueError:
        obj = json.loads(text.strip().splitlines()[-1] if text.strip() else "")
    if not (isinstance(obj,dict) and obj.get("session_id")==job["会话"] and obj.get("type")=="result"):
        raise ValueError("cfuse 返回异常或会话不符")
    result=dict(会话=job["会话"],请求=job["请求"],用量=usage_counts(obj))
    if obj.get("subtype")=="error_max_turns":
        return dict(result,异常="触达本轮响应上限，先核对原请求及副作用，禁止自动续派",预算停止=True,_max_turns=True)
    if obj.get("is_error") is True:
        error=str(obj.get("result","")).strip()
        kind="运行异常"
        if error.startswith(("API Error: Connection closed mid-response","Connection closed mid-response")):
            kind="断流"
        elif "output token maximum" in error.lower():
            kind="思考超限"
            result.update(异常类型=kind,预算停止=True,
                          异常="cfuse 单轮输出触达上限（思考超限），请缩小本轮范围或分步落盘后核对原请求")
            return result
        elif budget.permission_error(error) or obj.get("permission_denials"):
            kind="权限受限"
        result.update(异常类型=kind,异常="cfuse "+kind+"，核对原请求及副作用")
        if kind=="断流":
            result.update(断流次数=1,_clean=obj.get("permission_denials")==[] and obj.get("subtype")=="success")
            if type(obj.get("num_turns")) is int and obj["num_turns"]>0:
                result["已用轮次"]=obj["num_turns"]
        return result
    if obj.get("subtype")!="success" or obj.get("is_error") is not False:
        raise ValueError("cfuse 返回异常")
    raw=obj.get("result")
    if not isinstance(raw,str) or len(raw)>65536:
        return dict(result,异常="缺少有效 JSON 正文或回传超限，核对原请求",异常类型="回执待核")
    if not raw.strip():
        return dict(result,异常="cfuse 成功结束但未输出最终回执",异常类型="回执待核",_empty_result=True)
    return dict(result,末行=raw.strip())

def usage_counts(obj):
    usage=obj.get("usage")
    return {k:v for k,v in usage.items() if k in budget.METRICS and type(v) is int and v>=0} if isinstance(usage,dict) else {}

def _terminate_group(proc):
    for sig,wait in ((signal.SIGTERM,3),(signal.SIGKILL,2)):
        try:
            os.killpg(proc.pid,sig)
        except ProcessLookupError:
            return
        except PermissionError:
            try:
                proc.terminate() if sig==signal.SIGTERM else proc.kill()
            except OSError:
                return
        try:
            proc.wait(timeout=wait)
            return
        except subprocess.TimeoutExpired:
            continue

def execute(argv, *, cwd, env, stdout, stderr, input, folder, job):
    with tempfile.TemporaryFile() as inp:
        inp.write(input)
        inp.seek(0)
        proc=subprocess.Popen(argv,cwd=cwd,env=env,stdin=inp,stdout=stdout,stderr=stderr,start_new_session=True)
    child_file = folder/"child.pid"
    try:
        child_file.write_text(str(proc.pid))
    except OSError:
        pass
    watch=not job.get("仅回传") and (folder/"limits.json").is_file()
    try:
        while True:
            try:
                proc.wait(timeout=WATCH_INTERVAL if watch else None)
                return proc.returncode,None,0
            except subprocess.TimeoutExpired:
                reason,out_tokens=budget.runaway_reason(Path.home(),folder,job)
                if reason:
                    budget.record_stop(Path.home(),folder,reason)
                    _terminate_group(proc)
                    return proc.returncode,reason,out_tokens
    finally:
        _terminate_group(proc)
        try:
            child_file.unlink(missing_ok=True)
        except OSError:
            pass

def format_error(job,raw):
    if job.get("回传协议")!="JSON" or job.get("角色") not in ("worker","audit"):
        return None
    import cfuse
    try:
        cfuse.decode(job,raw)
        return None
    except (ValueError,TypeError,RecursionError) as exc:
        msg=str(exc).splitlines()[0].strip() if str(exc) else ""
        return msg[:120] or "JSON 字段或证据不符合本轮协议"

def invoke(folder,job,plugin,env,prompt):
    with (folder/"stderr.log").open("xb") as err, (folder/"stdout.log").open("xb") as out:
        code,watch_reason,out_tokens=execute(command(job["程序"],job,plugin),cwd=job["工作区"],env=env,
                                             stdout=out,stderr=err,input=prompt.encode(),folder=folder,job=job)
    if watch_reason:
        return dict(会话=job["会话"],请求=job["请求"],
                    用量={"output_tokens":out_tokens} if out_tokens else {},
                    预算停止=True,异常类型="思考超限",
                    异常=watch_reason+"，请缩小本轮范围或分步落盘后核对原请求")
    path=folder/"stdout.log"
    if path.stat().st_size>8*1024*1024: raise ValueError("输出超限")
    try:
        result=decode(path.read_text(),job)
    except ValueError:
        if not code: raise
        result={}
    if code and "异常" not in result:
        result.pop("末行",None)
        result["异常"]=f"cfuse 退出码 {code}，核实登录、权限与原会话"
    if "异常" not in result and "末行" in result:
        err=format_error(job,result["末行"])
        if err: result["_format_error"]=err
    if "异常" not in result and "_format_error" not in result: path.unlink()
    return result

def still_active(folder,job):
    """Re-check the live binding and both cancellation scopes before a single continuation."""
    import board
    import cfuse
    import store
    root=board.LIVE
    if folder!=root/"cfuse"/job["请求"]: return False
    with (root/".lock").open("rb") as lock:
        fcntl.flock(lock,fcntl.LOCK_SH)
        if (root/store.PENDING).exists() or (folder/"result.json").exists(): return False
        data=store.parse((root/store.STATE).read_bytes())
        for row in data["记录"]:
            current=cfuse.job_for(board.current(data,row)) or {}
            if current.get("请求")==job["请求"] and current.get("会话")==job["会话"]:
                return (current.get("预算版本")==3 and not current.get("结束") and row["状态"] in ("已派发","进行中")
                        and not any(k==row["编号"] or row["编号"] in board.members(data,k) for k in data.get("取消请求",{})))
    return False

def checkpoint(folder,job,result):
    state=json.loads((folder/"limits.json").read_bytes())
    if state.get("session")!=job["会话"] or state.get("budget_version")!=3:
        raise ValueError("会话不匹配")
    budget.sample(Path.home(),state)
    meter=state["meter"]
    seen=state.get("reads",{})
    count=state.get("completed",0)
    output=result.get("用量",{}).get("output_tokens")
    safe=bool(meter["complete"] and meter.get("caught_up") and not meter.get("unsafe") and not meter.get("fragments")
              and all(name in budget.READ_TOOLS for name in seen.values())
              and not state.get("unsafe") and not state["denied"] and not state.get("pending")
              and not state.get("stop") and seen==meter["tools"] and len(seen)==count==state["calls"]
              and output and sum(meter["outputs"].values())==output and result.pop("_clean",False))
    result.pop("_clean",None)
    result["断点"]=dict(已完成工具=count,末次成功=state.get("last_success","无"),只读已核实=safe, 中断时缺口="未收到有效末行，核实已有材料与未完成项")
    if (not safe or not count or "input_tokens" not in result["用量"] or job.get("前序断流") or job.get("外发")
            or job.get("仅回传") or state.get("summary_only")
            or not (job.get("本轮类型")=="简单查询" or job["角色"]=="audit")):
        return
    limits=state["limits"]
    if (output>=limits["输出Token"] or count>=limits["工具次数"]
            or time.time()-state["start"]>=limits.get("秒数",float("inf"))
            or result.get("已用轮次",0)>=limits.get("轮次上限",float("inf"))
            or not result.get("已用轮次") or not still_active(folder,job)):
        return
    summary_only(folder,state)
    return True

def summary_only(folder,state):
    state["summary_only"]=True
    budget.write_state(folder,state)

def resume_once(folder,job,plugin,env,first):
    # No replay of the original prompt. Keep the same budget and session.
    empty=first.get("_empty_result")
    bad_format=first.get("_format_error")
    if empty:
        field,suffix="空正文补抽","empty"
    elif bad_format:
        field,suffix="格式补抽","format"
    else:
        field,suffix="自动恢复","interrupted"
    first[field]="未完成"
    for name in ("stdout","stderr"):
        os.replace(folder/(name+".log"),folder/f"{name}.{suffix}.log")
    follow=dict(job,复用=True,仅回传=True)
    if empty:
        summary_only(folder,json.loads((folder/"limits.json").read_bytes()))
        prompt="上轮已完成操作但未输出最终回执。仅按原约定基于本会话已有结果直接输出最终回执，禁止调用工具、重做操作或另发消息。"
    elif bad_format:
        import cfuse
        summary_only(folder,json.loads((folder/"limits.json").read_bytes()))
        prompt=(f"上轮已完成操作但最终回执未通过 JSON 协议校验（原因：{bad_format}）。"
                "仅基于本会话已有结果重新输出一个合法 JSON 对象，禁止调用工具、重做操作或另发消息。"
                +cfuse.instruction(job))
    else:
        prompt="上轮响应断流。仅按原约定用已有证据回传一次，缺证报受阻。禁调工具、重做或另发消息。"
    second=invoke(folder,follow,plugin,env,prompt)
    second.pop("_clean",None)
    usage=second.get("用量",{})
    if not all(k in usage for k in ("input_tokens","output_tokens")): second["用量不全"]=True
    second[field]="已回传" if "末行" in second and "_format_error" not in second else "未完成"
    if not empty and not bad_format: second.update(断点=first["断点"],断流次数=1+int(second.get("异常类型")=="断流"))
    second.update(首次用量=first["用量"], 用量={k:usage.get(k,0)+first["用量"].get(k,0) for k in set(usage)|set(first["用量"])})
    return second

def notify_ready(folder,job):
    if job.get("预算版本")!=3 or not job.get("请求"): return
    import board
    if folder!=board.LIVE/"cfuse"/job["请求"] or folder.resolve()!=folder: return
    # A timer remains the fallback for a failed wake or an interrupted runner.
    import refresh
    refresh.main(finished_request=job["请求"])

def run(folder):
    os.umask(0o077)
    # A given reservation can only be launched once, including after a crash.
    with (folder/"started").open("x") as f:
        f.write(str(os.getpid()))
    request = folder/"request.json"
    job={}
    start=time.monotonic()
    try:
        job = json.loads(request.read_bytes())
        request.unlink()
        if str(uuid.UUID(job["请求"])) != folder.name or str(uuid.UUID(job["会话"])) != job["会话"]:
            raise ValueError("请求与任务目录不符")
        env = {k:v for k,v in os.environ.items() if not k.startswith("CODEX_")}
        env.update(TASKBOARD_CFUSE_SESSION=job["会话"], TASKBOARD_CFUSE_JOB=job["请求"])
        expected=budget.profile(job["执行级别"],job["启动强度"])
        if job["预算"]!=expected["预算"]: raise ValueError("派单预算与级别不符")
        plugin=budget.install(folder,job)
        env["CLAUDE_CODE_EFFORT_LEVEL"]=job["启动强度"]
        result=invoke(folder,job,plugin,env,job["委托"])
        empty=result.get("_empty_result") and not job.get("仅回传")
        bad_format=bool(result.get("_format_error")) and not job.get("仅回传")
        if empty or bad_format or result.get("异常类型")=="断流":
            try:
                if empty or bad_format or checkpoint(folder,job,result):
                    result=resume_once(folder,job,plugin,env,result)
            except (OSError,ValueError,TypeError,KeyError,RecursionError):
                result["恢复待核"]=True
                if result.get("自动恢复") or result.get("空正文补抽") or result.get("格式补抽"):
                    result["首次用量"]=result["用量"]
                    result["用量不全"]=True
            result.pop("_clean",None)
    except (OSError, ValueError, KeyError, TypeError, RecursionError) as exc:
        result = dict(异常=f"cfuse 启动或回执异常（{type(exc).__name__}），核对原请求")
    if isinstance(job,dict) and isinstance(job.get("预算"),dict):
        counts=budget.read_counts(folder)
        counts["秒数"]=int(time.monotonic()-start)
        output=result.get("用量",{}).get("output_tokens")
        alerts=budget.warnings(job["预算"],counts["秒数"],counts.get("工具次数"),output)
        if result.pop("_max_turns",False): alerts.append("轮次上限")
        result.update(会话=job["会话"],请求=job["请求"])
        reason=counts.get("收尾原因","")
        if reason and "末行" not in result:
            result["预算停止"]=True
            result.setdefault("异常",reason+"，核对原请求及副作用，禁止自动续派")
        if result.get("预算停止"):
            kind="预算收尾" if not reason or reason.startswith("达到") else "工具收尾"
            result.setdefault("异常类型","权限受限" if "权限受限" in reason else kind)
        elif "异常" in result:
            result.setdefault("异常类型","回执待核")
        result.update(预算统计=counts,预算提醒=alerts)
    result.pop("_empty_result",None)
    result.pop("_format_error",None)
    result.pop("_max_turns",None)
    tmp = folder/"result.tmp"
    tmp.write_text(json.dumps(result,ensure_ascii=False))
    os.replace(tmp, folder/"result.json")
    if isinstance(job,dict): notify_ready(folder,job)

if __name__ == "__main__":
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    run(Path(sys.argv[1]))
