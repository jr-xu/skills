#!/usr/local/bin/python3 -B
"""统一入口任务记录。命令与定时刷新共用独立的数据目录。"""
import argparse
import copy
import fcntl
import json
from pathlib import Path
import sqlite3
import sys
import time

import agy
import board
import cfuse
import notify
import observe
import store
import subagent
from board import boot, edit, finish_projects, mutate, record, report
from store import (CLOSED, HEARTBEAT, PENDING, STATE, check_id, finish, now,
                   parse, paths, require, save, validate_all)

REGISTRATION_DELAYS = (0.25, 0.5, 1, 2, 4)

def finish_cancellation(data,row,stamp):
    key=row["编号"]
    item=board.current(data,row)
    item["取消后收取"]=stamp
    data.setdefault("取消核对",{})[key]=row["执行轮次"]
    patch=data["取消请求"].pop(key)
    mutate(data,"archive",key,dict(patch,进度="原轮次结束，重开前核对原请求及副作用"),stamp)

DING_INTERVAL = 60

def probe_ding_unlocked(root, stamp):
    """Run the 1.2s DingTalk probe outside the exclusive board lock (throttled to 60s live)."""
    state_path = root / STATE
    try:
        if not state_path.is_file(): return None
        with (root / ".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            data = parse(state_path.read_bytes())
    except (OSError, ValueError):
        return None
    targets = [r for r in data.get("记录", []) if r.get("状态") not in CLOSED and r.get("检查方式") == "钉钉"]
    if not targets: return None
    marker = root / "ding_check.txt"
    if root == board.LIVE and all(r.get("健康") == "在线" for r in targets):
        try:
            last = marker.read_text().strip()
            if board.seconds(stamp, last) < DING_INTERVAL: return None
        except (OSError, ValueError):
            pass
    try:
        result = notify.ding()
    except Exception as exc:
        result = ("待核实", f"无法读取钉钉连接状态（{type(exc).__name__}）")
    if root == board.LIVE:
        try:
            marker.write_text(stamp + "\n")
        except OSError:
            pass
    return result

def _probe_snapshot(root):
    try:
        with (root / ".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            return parse((root / STATE).read_bytes())
    except (OSError, ValueError):
        return {}

def probe_host_info_unlocked(root, action, key, raw_patch):
    if action not in ("worker", "audit") or not key or not raw_patch:
        return None
    try:
        if board.worker_backend(root) != subagent.BACKEND:
            return None
        cfg = subagent.load_config(root)
        patch = parse(raw_patch)
        if not isinstance(patch, dict):
            return None
        if "执行级别" in patch:
            level = patch["执行级别"]
            if level not in subagent.LEVELS or not cfg["levels"][level]["host_commands"]:
                return None
        data = _probe_snapshot(root)
        if not data:
            return None
        data["变更"] = store.ChangeBuffer(root, data["变更"])
        item = board.current(data, record(data, key))
        execution = subagent.previous_execution(data, key, action, item)
        if not subagent.workload(data, key, action, patch, execution, item, cfg)["允许命令"]:
            return None
    except ValueError:
        return None
    return subagent.probe_host_info(root, cfg=cfg)

def probe_agy_unlocked(root, *, activities=None):
    data = _probe_snapshot(root)
    ids = []
    for row in data.get("记录", []):
        job = (board.current(data,row) or {}).get("AGY委托")
        if row["状态"] not in CLOSED and job and not job.get("结束"):
            ids.append(job["会话"])
    # Reminder checks may also reach the LS. Keep all such calls outside the board lock.
    if activities is not None and data:
        stamp = now()
        actors = set()
        for dest, _, item in board.pending(data, root=root):
            if not notify.reminder_candidate(item) or "升级后复查" in item.get("投递核查",{}):
                continue
            age = board.seconds(stamp, notify.reminder_start(item))
            if age < notify.CHECK or board.host_of_actor(data,dest,root)!="agy":
                continue
            actors.add(dest)
            if age >= notify.ESCALATE and (project := board.project_for(data,dest)):
                hub = board.hub_for(data,project,root)
                if board.host_of_actor(data,hub,root)=="agy":
                    actors.add(hub)
        for actor in actors:
            activities[actor] = notify.HOST_DRIVERS["agy"]["activity"](notify.events,actor,root=root)
    return agy.probe_conversations_unlocked(root, ids) if ids else {}

def probe_subagent_unlocked(root, host="codex"):
    """Collect active gemini-subagent task IDs under LOCK_SH, then batch-poll outside the lock."""
    data = _probe_snapshot(root)
    task_ids = []
    for row in data.get("记录", []):
        if row.get("状态") in CLOSED:
            continue
        item = board.current(data, row)
        job = cfuse.job_for(item)
        if subagent.is_subagent_job(job) and not job.get("结束") and job.get("子代理任务"):
            if board.recipient_host(data,row["编号"],root)==host:
                task_ids.append(job["子代理任务"])
    if not task_ids:
        return None
    return subagent.probe_status(root, task_ids)

def refresh(data,stamp,root,request=None,ding_result=None,subagent_status=None,*,host="codex",agy_status=None):
    if not board.host_config(host,root)["enabled"]: return set()
    recipients=set()
    for row in data["记录"]:
        if row["状态"] in CLOSED: continue
        key=row["编号"]
        if row["检查方式"]=="钉钉" and not request:
            if host!="codex" or ding_result is None: continue
            health,msg=ding_result
            step="持续监听" if health=="在线" else "检查服务和订阅"
            if (row["健康"],row["检查记录"],row["下一步"])!=(health,msg,step):
                row.update(健康=health,检查记录=msg,最近活动=stamp,下一步=step)
            continue
        item=board.current(data,row)
        job=cfuse.job_for(item)
        if job and not job.get("结束"):
            if board.recipient_host(data,key,root)!=host: continue
            if subagent.is_subagent_job(job):
                if request: continue
                cancelling=row["状态"]=="取消中"
                if subagent.poll(root,data,row,stamp,subagent_status):
                    if cancelling and job.get("结束"): finish_cancellation(data,row,stamp)
                    recipients.add(board.recipient(data,key,root))
                continue
            if request and job["请求"]!=request: continue
            if request and not (root/"cfuse"/request/"result.json").is_file(): return set()
            cancelling=row["状态"]=="取消中"
            cfuse.poll(root,data,row,stamp,home=notify.HOME)
            if cancelling and job.get("结束"): finish_cancellation(data,row,stamp)
            recipients.add(board.recipient(data,key,root))
            continue
        direct = board.direct_job(item)
        if request or not direct or direct.get("结束") or direct["通道"]!=host: continue
        cancelling=row["状态"]=="取消中"
        if host=="agy":
            done=agy.poll_agy(data,row,stamp,agy_status,cfg=agy.load_config(root))
        else:
            done=board.poll_codex(data,row,stamp,notify.events)
        if done and cancelling and direct.get("结束"): finish_cancellation(data,row,stamp)
    if not request or recipients: finish_projects(data,stamp,host,root)
    if not request: recipients={target for target,_,_ in board.pending(data,root=root)}
    return {target for target in recipients if board.host_of_actor(data,target,root)==host}

class BoardParser(argparse.ArgumentParser):
    def error(self,message):
        raise ValueError(message)

RETIRED = {
    "role": "role 已合并至 boot",
    "show": "show 已合并至 brief 编号 --full",
    "list": "list 已合并至 find（全量用 find --all）",
    "note": 'note 已合并至 update 编号 \'{"补充":"..."}\'',
    "archive": "archive 已改为 cancel 编号（完成结案用 resolve）",
    "review": "batch 中请统一写 resolve（已移除 review 别名）",
}

def active_fields(root=None):
    try:
        backend = board.worker_backend(root)
    except ValueError:
        backend = board.DEFAULT_WORKER_BACKEND
    return subagent.FIELDS if backend == subagent.BACKEND else cfuse.FIELDS

ABORT_ROUND_FIELDS = ("轮次", "原因")
RESOLVE_FIELDS = ("轮次", "决定", "理由", "验收轮次", "下一步", "问题", "产物", "协调结果")

def cli_error(args,exc):
    command=next((a for a in args if not a.endswith(".md")),"")
    fields=active_fields().get(command) or agy.FIELDS.get(command) or {"resolve": RESOLVE_FIELDS, "abort-round": ABORT_ROUND_FIELDS}.get(command)
    if command in RETIRED:
        hint="。"+RETIRED[command]
    else:
        hint="。可用字段为 "+"、".join(sorted(fields)) if fields else "。用 taskboard --help 查看命令"
    return "任务看板操作失败。"+" ".join(str(exc).splitlines())+hint

def locked_state(root, lock, actor, args):
    """Keep the lock for processing, release it while waiting for hub registration."""
    expected = args.expect_project
    delays = iter(REGISTRATION_DELAYS)
    state = root / STATE
    while True:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if (root/PENDING).exists():
            require(not (args.action == "boot" and not args.mode), "看板事务恢复中，请稍后重试只读 boot")
            if actor is not None and not board.is_hub(actor,root):
                require(board.project_for(parse((root/STATE).read_bytes()), actor), "看板事务恢复中，请稍后重试")
            finish(root)
        data = parse(state.read_bytes())
        data["变更"] = store.ChangeBuffer(root, data["变更"])
        project = board.project_for(data, actor)
        if not expected or project:
            require(not expected or expected == project, "预期项目与登记不符，请核实原委托")
            return data, project
        if args.action != "boot": return data, None
        # All commits atomically replace records.json. Avoid parsing the same history on every retry.
        version = state.stat()
        fcntl.flock(lock, fcntl.LOCK_UN)
        for delay in delays:
            time.sleep(delay)
            if state.stat() != version: break
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if state.stat() == version and not (root/PENDING).exists(): return data, None

def refresh_locked(root,data,stamp,finished_request,ding_result=None,subagent_status=None,*,
                   host="codex",agy_status=None,activities=None):
    saved=copy.deepcopy(data)
    def persist():
        nonlocal saved
        if data!=saved:
            data["刷新时间"]=stamp
            save(root,data)
            saved=copy.deepcopy(data)
    recipients=refresh(data,stamp,root,finished_request,ding_result,subagent_status,host=host,agy_status=agy_status)
    for dest in sorted(recipients) if root==board.LIVE else ():
        if batch:=notify.prepare(data,stamp,dest,root=root):
            recovery=board.recovery_message(data,notify.HOME,dest) if host=="codex" else None
            persist()  # Reserve before the non-idempotent queue operation.
            if error:=notify.deliver(*batch,stamp,dest,recovery,host=host,data=data,root=root): print(error,file=sys.stderr)
        elif not finished_request and (notice:=notify.prepare_reminder(
                data,notify.HOME,dest,stamp,notify.events,host=host,root=root,activities=activities)):
            persist()
            notify.deliver_reminder(*notice,host=host,data=data,root=root)
    persist()

COMMANDS = ("refresh check history add update cancel abort-round reopen brief find project plan "
            "batch lead codex agy submit prompt boot resolve worker audit running").split()

def command_parser(default="boot"):
    parser = BoardParser(allow_abbrev=False, description="统一入口任务记录管理。")
    parser.add_argument("action", nargs="?", default=default, choices=COMMANDS)
    parser.add_argument("key", nargs="?", help="T-或 S-编号、查重词或操作名")
    parser.add_argument("patch", nargs="?", help="字段 JSON 对象，或 - 从标准输入读取")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--take", dest="mode", action="store_const", const="take", help="boot 领取新结果")
    mode.add_argument("--resume", dest="mode", action="store_const", const="resume", help="boot 恢复未决并领取新结果")
    parser.add_argument("--host", choices=board.HOSTS, default="codex", help="refresh 仅刷新指定宿主")
    parser.add_argument("--expect-project", metavar="T-123", help="新负责人等待统一入口登记")
    parser.add_argument("--json", action="store_true", help="running 返回 JSON 数组")
    parser.add_argument("--full",action="store_true",help="brief T-编号 --full 查看完整记录与本轮委托")
    parser.add_argument("--all",dest="all_rows",action="store_true",help="find --all 列出含归档的全部记录")
    return parser

def main(root=None,*,finished_request=None):
    if root is None: root = board.LIVE
    args = ["refresh"] if finished_request else sys.argv[1:]
    page = Path(args.pop(0)).resolve() if args and args[0].endswith(".md") else None
    default = "refresh" if page or Path(sys.argv[0]).name == "refresh.py" else "boot"
    a = command_parser(default).parse_args(args)
    actor = board.identity()
    require(a.action=="refresh" or not any(arg=="--host" or arg.startswith("--host=") for arg in args),
            "仅 refresh 支持 --host")
    if a.action=="refresh" and not board.host_config(a.host,root)["enabled"]: return
    require(not a.json or a.action=="running", "仅 running 支持 --json")
    require(not a.full or (a.action=="brief" and a.key),"仅 brief 编号 可用 --full")
    require(not a.all_rows or a.action=="find", "仅 find 支持 --all")
    require(not a.mode or a.action == "boot", "仅 boot 支持 --take 或 --resume")
    if a.expect_project is not None:
        require(a.action == "boot" and a.mode == "resume",
                "仅 boot --resume 可指定 --expect-project")
        check_id(a.expect_project)
        require(a.expect_project.startswith("T-") and actor and not board.is_hub(actor,root), "新负责人须在独立会话中使用项目总编号")
    if a.action == "boot":
        require(a.key is None and a.patch is None, "用 boot、boot --take 或 boot --resume")
    if a.action == "running": return observe.query(root,notify.HOME,page,actor,a,now())
    if a.patch=="-": a.patch=sys.stdin.read()
    if a.action=="batch":
        require(a.key=="-" and a.patch is None,"batch - 需要从标准输入读取操作数组")
        changes=parse(sys.stdin.read())
        require(isinstance(changes,list) and changes,"需要非空操作数组")
    ding_result = subagent_status = agy_status = activities = None
    if a.action == "refresh" and not finished_request:
        require(not a.key and not a.patch, "多余的参数")
        if actor:
            snapshot = {}
            if not board.is_hub(actor,root):
                snapshot = _probe_snapshot(root)
                require(board.project_for(snapshot,actor), "未登记的会话不能刷新")
            board.require_enabled(board.host_of_actor(snapshot,actor,root),root)
        if a.host=="codex":
            ding_result = probe_ding_unlocked(root, now())
        else:
            if root==board.LIVE:
                if (root/"agy_outbox").is_dir():
                    agy.drain_outbox(root)
                activities = {}
            agy_status = probe_agy_unlocked(root, activities=activities)
        subagent_status = probe_subagent_unlocked(root,host=a.host)
    host_info = probe_host_info_unlocked(root, a.action, a.key, a.patch)
    cancel_jobs = []
    with (root/".lock").open("a") as lock:
        data, project = locked_state(root, lock, actor, a)
        require(not page or page == paths(data)[0], "看板与登记路径不符")
        validate_all(data)
        if actor is not None and not board.is_hub(actor,root) and not project:
            require(a.action in ("boot", "check", "history", "find", "brief", "project"),
                    "未登记的会话只能查询，不能调度或刷新")
        if a.action in ("check", "refresh"): require(not a.key and not a.patch, "多余的参数")
        if a.action in ("check","history"): return store.query(root,data,a)
        if a.action=="batch": require(board.is_hub(actor,root) or project, "仅统一入口和对应项目负责人可领取和批处理")
        # Check the actual lead turn once per command, including a multi-edit batch.
        if actor and a.action not in ("refresh","brief","find","project","boot"):
            board.require_enabled(board.host_of_actor(data,actor,root),root)
        if (project and data["统筹"][project].get("host","codex")=="codex"
                and a.action not in ("refresh", "brief", "find", "project")
                and board.host_config("codex",root)["enabled"]):
            board.check_settings(notify.HOME, actor, notify.turn_settings,root=root)
        stamp=now()
        def output(value):
            print(json.dumps(value,ensure_ascii=False,separators=(",",":")))
        if a.action=="boot":
            result=boot(data,actor,project,a.mode,stamp,a.expect_project,root=root)
            if result.get("new_taken"): save(root,data)
            return output(result)
        if a.action=="prompt":
            return output(board.prompt(data,record(data,a.key),parse(a.patch) if a.patch is not None else {}))
        if a.action in ("brief","find","project"):
            require(a.patch is None,"多余参数")
            return output(report(data,a.action,a.key,a.full,a.all_rows))
        if a.action=="agy" or (a.action=="lead" and actor and actor==board.agy_hub(root)):
            require(a.key and a.patch, "需编号及委托 JSON")
            dispatch = agy.dispatch_agy if a.action=="agy" else agy.dispatch_lead
            result = dispatch(root,data,record(data,a.key),parse(a.patch),stamp)
            if not result.get("重复"):
                try:
                    save(root,data)
                except (OSError, ValueError) as exc:
                    raise agy.DispatchUncertainError(f"AGY 会话 {result.get('会话') or result.get('threadId')} 登记待核，勿重派") from exc
            return output(result)
        if a.action in ("worker","audit"):
            require(a.key and a.patch, "需编号及派单 JSON")
            backend = board.worker_backend(root)
            row = record(data,a.key)
            fields = parse(a.patch)
            def reserve(module, **kwargs):
                # Both worker backends recognize direct executions by the Codex key.
                # Present that view only to reserve(), never to persistence or dispatch.
                item = board.current(data,row)
                if a.action!="audit" or not (item or {}).get("AGY委托"):
                    return module.reserve(data,row,a.action,fields,stamp,**kwargs)
                view = item.copy()
                view["Codex委托"] = view.pop("AGY委托")
                ledger = dict(data["调度"])
                ledger[row["执行轮次"]] = view
                result = module.reserve(dict(data,调度=ledger),row,a.action,fields,stamp,**kwargs)
                item["验收委托"] = view["验收委托"]
                return result
            if backend == subagent.BACKEND:
                cfg = subagent.load_config(root)
                subagent.binary(cfg)
                job,prompt = reserve(subagent,root=root,cfg=cfg,host_info=host_info)
                if project: board.resume_work(data,record(data,project),stamp)
                try:
                    dispatched = subagent.dispatch(root,job,prompt,cfg=cfg)
                except subagent.DispatchUncertainError:
                    job["启动状态"]="待核"
                    save(root, data)
                    raise
                job["子代理任务"]=dispatched["task_id"]
                job["子代理状态"]=dispatched["status"]
                job["结果文件"]=dispatched["result_path"]
                if dispatched.get("conv_id"): job["子代理会话"]=dispatched["conv_id"]
                save(root, data)
                reply=dict(编号=a.key,通道=subagent.BACKEND,角色=a.action,请求=job["请求"],会话=job["会话"],复用=job["复用"])
                reply.update(board.round_info(job))
                return output(reply)
            program = cfuse.binary()
            job,prompt = reserve(cfuse,home=notify.HOME)
            if project: board.resume_work(data,record(data,project),stamp)
            save(root, data)
            try:
                job["进程"]=cfuse.start(root,job,program,prompt)
            except OSError as exc:
                raise ValueError(f"cfuse 未确认启动，原请求 {job['请求']} 已保留，勿重复派发") from exc
            save(root, data)
            reply=dict(编号=a.key,通道="cfuse",角色=a.action,请求=job["请求"],会话=job["会话"],复用=job["复用"])
            reply.update(board.round_info(job))
            return output(reply)
        if a.action=="resolve":
            require(a.patch,"需要编号和验收决定")
            result=board.resolve(data,record(data,a.key),parse(a.patch),stamp)
            if not result.get("重复"): save(root,data)
            return output(result)
        if a.action == "refresh":
            refresh_locked(root,data,stamp,finished_request,ding_result,subagent_status,
                           host=a.host,agy_status=agy_status,activities=activities)
            heartbeat = store.AGY_HEARTBEAT if a.host=="agy" else HEARTBEAT
            store.atomic(root/heartbeat, (stamp + "\n").encode())
            return
        if a.action=="abort-round":
            require(a.key and a.patch, "需要编号及单轮中止 JSON")
            row = record(data, a.key)
            abort_job, repeated = board.abort_round(data, row, parse(a.patch), stamp, root=root)
            save(root, data)
            audit = abort_job["单轮中止"]
            reply = dict(编号=a.key, 动作=a.action, 角色=abort_job["角色"], 轮次=audit["轮次"],
                         通道=subagent.BACKEND, 子代理任务=abort_job["子代理任务"], 状态=row["状态"],
                         原因=audit["原因"], 单轮中止=audit)
            if repeated: reply["重复"] = True
            board.next_hint(data, row, reply)
        elif a.action=="batch":
            applied,feedback=0,[]
            for index,command in enumerate(changes,1):
                require(isinstance(command,list) and len(command)==3,f"第 {index} 项需为 [操作,编号,对象]")
                try:
                    applied+=bool(edit(data,*command,stamp,feedback))
                except ValueError as exc:
                    raise ValueError(f"第 {index} 项 {command[0]} 未通过。{exc}") from exc
                if command[0]=="cancel" and command[1] in data.get("取消请求",{}):
                    j=cfuse.job_for(board.current(data,record(data,command[1])))
                    if subagent.is_subagent_job(j) and not j.get("结束"): cancel_jobs.append(dict(j))
            if applied: save(root,data)
            for hint in feedback:
                print("next_hint "+hint)
            print(f"已应用 {applied}/{len(changes)} 项，校验通过")
        else:
            require(a.key and a.patch,"需要编号和更新内容")
            patch=parse(a.patch)
            if not edit(data,a.action,a.key,patch,stamp): return print(f"{a.key} 无变化")
            if a.action=="cancel" and a.key in data.get("取消请求",{}):
                j=cfuse.job_for(board.current(data,record(data,a.key)))
                if subagent.is_subagent_job(j) and not j.get("结束"): cancel_jobs.append(dict(j))
            save(root,data)
            status="取消中，等待原委托收尾" if a.key in data.get("取消请求",{}) else "已保存"
            print(a.key,a.action,status)
    if a.action=="abort-round":
        sent = subagent.cancel(root, abort_job)
        reply["中止已发送"] = sent
        reply["next_hint"] = (
            "已发送单轮中止，等待后台刷新器确认原轮次结束后按回传核对并重派（任务单保留，非已取消）"
            if sent else
            "单轮中止已登记但 VM 取消未确认，可核对 VM 状态后重试 abort-round，确认结束前禁止并发重派"
        )
        return output(reply)
    for cjob in cancel_jobs:
        subagent.cancel(root, cjob)

if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, sqlite3.Error) as exc:
        sys.exit(cli_error(sys.argv[1:], exc))
