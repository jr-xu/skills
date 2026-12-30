"""Task, project and independent review state transitions."""
import datetime as dt
from collections import Counter, defaultdict
import json
import os
from pathlib import Path
import re
import sqlite3
import uuid

from store import (FMT as TIMESTAMP, AUTO, UUID, CLOSED, FIELDS, TURN_FIELDS, all_changes, check_id, now,
                   ordering, require, signature, unique, valid_text, validate as validate_record)

LIVE = Path.home() / "Library/Application Support/CodexTaskBoard"
CONFIG = "config.json"

def local_config(key, env_name, default):
    if value := os.environ.get(env_name, "").strip():
        return value
    try:
        cfg = json.loads((LIVE / CONFIG).read_bytes())
        if isinstance(cfg, dict) and isinstance(cfg.get(key), str) and cfg[key].strip():
            return cfg[key].strip()
    except (OSError, ValueError):
        pass
    return default

WORKER_BACKENDS = ("gemini-subagent", "cfuse")
DEFAULT_WORKER_BACKEND = "gemini-subagent"
WORKER = {"channel": DEFAULT_WORKER_BACKEND, "execute": "worker", "accept": "audit"}

def load_local_config(root=None):
    path = (Path(root) if root is not None else LIVE) / CONFIG
    try:
        cfg = json.loads(path.read_bytes())
    except (OSError, ValueError):
        return {}
    return cfg if isinstance(cfg, dict) else {}

CODEX_EFFORTS = ("low", "medium", "high", "xhigh", "max")
AGY_EFFORTS = ("low", "medium", "high", "xhigh", "max")
HOSTS = ("codex", "agy")
DEFAULT_CLI = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
DEFAULT_MODELS = {level: "gemini-4-neon-" + level for level in AGY_EFFORTS}
DEFAULT_MODELS["max"] = "gemini-4-carbon-high"

def _hub_id(host, config, options, fallback):
    env, legacy = (("TASKBOARD_HUB_THREAD_ID", "hub_thread_id") if host == "codex"
                   else ("TASKBOARD_AGY_HUB_ID", "agy_hub_conversation_id"))
    legacy_id = config.get(legacy)
    # Legacy placeholders are not task owners. Keep the original entry binding.
    if not isinstance(legacy_id, str) or not re.fullmatch(UUID, legacy_id.strip()):
        legacy_id = None
    for value in (os.environ.get(env), options.get("hub_id"), legacy_id):
        if isinstance(value, str) and value.strip():
            return value.strip()
    return fallback

def _initial_hub(host, fallback=None):
    cfg = load_local_config()
    hosts = cfg.get("hosts")
    opts = hosts.get(host) if isinstance(hosts, dict) else None
    return _hub_id(host, cfg, opts if isinstance(opts, dict) else {}, fallback)

HUB = _INITIAL_HUB = _initial_hub("codex", str(uuid.UUID(int=0)))
AGY_HUB = _INITIAL_AGY_HUB = _initial_hub("agy")

def host_config(host, root=None):
    require(host in HOSTS, "不支持的宿主，仅支持 codex 或 agy")
    config = load_local_config(root)
    hosts = config.get("hosts", {})
    require(isinstance(hosts, dict) and isinstance(hosts.get(host, {}), dict), f"hosts.{host} 须为对象")
    opts = hosts.get(host, {})
    codex = host == "codex"
    is_live = root is None or Path(root).resolve() == LIVE.resolve()
    agy_fallback = (AGY_HUB or "") if (is_live or AGY_HUB != _INITIAL_AGY_HUB) else ""
    hub = _hub_id(host, config, opts, HUB if codex else agy_fallback)
    if codex and HUB != _INITIAL_HUB and root is None and not os.getenv("TASKBOARD_HUB_THREAD_ID") and hub==_INITIAL_HUB:
        hub = HUB
    if not codex and AGY_HUB != _INITIAL_AGY_HUB and root is None and not os.getenv("TASKBOARD_AGY_HUB_ID") and hub==(_INITIAL_AGY_HUB or ""):
        hub = AGY_HUB or ""
    enabled = opts.get("enabled", codex or bool(hub))
    flag = os.getenv(f"TASKBOARD_{host.upper()}_ENABLED", "").strip().lower()
    if flag:
        require(flag in ("0","false","no","1","true","yes"), f"{host} enabled 环境变量无效")
        enabled = flag in ("1","true","yes")
    require(type(enabled) is bool, f"hosts.{host}.enabled 须为布尔值")
    reuse = dict(max_rounds=12, max_context=210000 if codex else 280000,
                 inherit_max_context=160000 if codex else 180000, max_age_hours=24.0, max_tasks=2)
    if codex:
        reuse.update(context_ratio=0.80, inherit_context_ratio=0.62)
    overrides = opts.get("reuse", {})
    require(isinstance(overrides, dict), f"hosts.{host}.reuse 须为对象")
    for k in reuse.keys() & overrides.keys():
        v = overrides[k]
        require(type(v) in (int, float) and v > 0, f"reuse.{k} 须为正数")
        reuse[k] = v
    cfg = dict(enabled=enabled, hub_id=hub, default_effort=opts.get("default_effort","medium" if codex else "high"),
               lead_effort=opts.get("lead_effort","xhigh" if codex else "high"), reuse=reuse)
    if codex:
        choices = opts.get("thinking_choices", list(CODEX_EFFORTS))
        require(isinstance(choices, list) and choices and all(x in CODEX_EFFORTS for x in choices),
                "Codex thinking_choices 无效")
        cfg.update(model=opts.get("model","gpt-6.3-astra"), cli=opts.get("cli",DEFAULT_CLI), thinking_choices=choices)
        require(all(valid_text(cfg[k]) and cfg[k].isprintable() for k in ("model","cli")), "Codex model 和 cli 需为非空单行文本")
    else:
        models = opts.get("models", {})
        require(isinstance(models,dict) and models.keys() <= DEFAULT_MODELS.keys()
                and all(valid_text(v) and v.isprintable() for v in models.values()), "AGY models 需按推理强度指定非空单行模型名")
        hub_model = opts.get("hub_model", "")
        require(isinstance(hub_model, str) and (not hub_model or (valid_text(hub_model) and hub_model.isprintable())),
                "AGY hub_model 需为空或非空单行模型名")
        delegate = opts.get("code_delegate","codex")
        require(delegate in ("codex","self"), "AGY code_delegate 仅支持 codex 或 self")
        cfg.update(code_delegate=delegate, models=DEFAULT_MODELS | models, hub_model=hub_model.strip())
        for name, directory in (("app_data_dir","antigravity"), ("config_dir","config")):
            path = opts.get(name, str(Path.home()/".gemini"/directory))
            require(valid_text(path), f"AGY {name} 路径无效")
            cfg[name] = str(Path(path).expanduser())
    efforts = CODEX_EFFORTS if codex else AGY_EFFORTS
    require(all(cfg[k] in efforts for k in ("default_effort","lead_effort")), f"{host} 默认推理强度无效")
    return cfg

def enabled_hosts(root=None):
    return tuple(host for host in HOSTS if host_config(host, root)["enabled"])

def codex_hub(root=None):
    return host_config("codex", root)["hub_id"]

def agy_hub(root=None):
    return host_config("agy", root)["hub_id"] or None

def hub_ids(root=None):
    return {hub for hub in (HUB, codex_hub(root), agy_hub(root)) if hub}

def is_hub(actor, root=None):
    return bool(actor and actor in hub_ids(root))

def data_root(data, root=None):
    return root if root is not None else getattr(data.get("变更"), "root", None)

def hub_for(data, key, root=None):
    return data.get("归属", {}).get(key) or codex_hub(data_root(data, root))

def host_of_actor(data, actor, root=None):
    if actor and (actor == agy_hub(data_root(data, root)) or any(
            lead["threadId"] == actor and lead.get("host") == "agy" for lead in data.get("统筹", {}).values())):
        return "agy"
    return "codex"

def recipient(data, key, root=None):
    for lead in data.get("统筹", {}).values():
        if key in lead["子任务"]:
            return lead["threadId"]
    return hub_for(data, key, root)

def recipient_host(data, key, root=None):
    return host_of_actor(data, recipient(data, key, root), root)

def require_enabled(host, root=None):
    require(host_config(host, root)["enabled"], f"{host} 宿主已禁用，只允许查询")

def lead_params(root=None):
    cfg = host_config("codex", root)
    return dict(model=cfg["model"], thinking=cfg["lead_effort"])

def codex_params(root=None):
    cfg = host_config("codex", root)
    return dict(model=cfg["model"], thinking_choices=cfg["thinking_choices"])

LEAD = lead_params()
CODEX = codex_params()

def worker_backend(root=None):
    raw = os.environ.get("TASKBOARD_WORKER_BACKEND", "").strip()
    if not raw:
        val = load_local_config(root).get("worker_backend")
        if val is not None:
            require(isinstance(val, str) and bool(val.strip()), "config.json 的 worker_backend 须为非空文本")
            raw = val.strip()
    backend = raw or DEFAULT_WORKER_BACKEND
    require(backend in WORKER_BACKENDS, f"不支持的 worker_backend：{backend}（仅支持 {'、'.join(WORKER_BACKENDS)}）")
    return backend

def worker_params(root=None):
    return {"channel": worker_backend(root), "execute": "worker", "accept": "audit"}
CATEGORIES = {"完成", "阶段完成", "受阻"}
REPORT_FIELDS = ("类型","结论","证据","风险")
LIMITS = (180, 320, 160)
REVIEWABLE = {"待验收", "受阻", "已中断"}

def pick(obj,*keys):
    return {k:obj[k] for k in keys if k in obj}

def new_record(key,patch,stamp):
    check_id(key)
    svc=key.startswith("S-")
    row=dict.fromkeys(FIELDS)
    row.update(编号=key,状态="监测中" if svc else "待派发",健康="待核实" if svc else None,
               回传="无需回传" if svc else "待回传",验收="待验收",产物=[],补充=[],最近活动=stamp,
               检查方式="轮次" if patch.get("执行轮次") and not svc else "手动")
    return row | patch

def expire(data,key,stamp):
    for event in data.get("项目事件",[]):
        if event["编号"]==key: event["失效"]=stamp

def mutate(data,action,key,patch,stamp):
    check_id(key)
    require(isinstance(patch,dict),"参数应为 JSON 对象")
    row=next((r for r in data["记录"] if r["编号"]==key),None)
    before=row.copy() if row else None
    patch=patch.copy()
    reason=patch.pop("原因",None) if action=="reopen" else None
    allowed=set(FIELDS)-AUTO
    require(patch.keys()<=allowed,f"不可设置字段 {patch.keys()-allowed}")
    if "补充" in patch:
        notes=[patch["补充"]] if isinstance(patch["补充"],str) else patch["补充"]
        require(isinstance(notes,list) and bool(notes) and all(map(valid_text,notes)),"补充需非空文本或文本数组")
        patch["补充"]=list(dict.fromkeys((row["补充"] if row else [])+notes))
    note_only=False
    if action=="add":
        require(not row,"编号已存在，请 update 或 reopen")
        row=new_record(key,patch,stamp)
        data["记录"].append(row)
    else:
        require(row,f"未登记 {key}")
        closed=row["状态"] in CLOSED
        note_only=closed and action=="update" and set(patch)=={"补充"}
        if action=="reopen":
            require(closed and valid_text(reason) and patch.get("下一步"),"重开归档须提供原因和下一步")
            expire(data,key,stamp)
            keep=pick(row,"名称","来源","来源会话","目标")
            if key.startswith("S-"): keep["检查方式"]=row["检查方式"]
            row.update(new_record(key,keep,stamp))
            row["补充"]=before["补充"]+[f"{stamp} 重开，原因为{reason}。上次{before['状态']}，详见 history。"]
        elif closed and action=="archive" and all(row[k]==v for k,v in patch.items()):
            return False
        elif not note_only:
            require(not closed,"归档被冻结，仅可用 update 补充或 reopen 重开")
        if "执行轮次" in patch and patch["执行轮次"]!=row["执行轮次"]:
            row.update(检查方式="轮次" if patch["执行轮次"] and key.startswith("T-") else "手动",检查记录=None)
            if before["执行轮次"] and key.startswith("T-"): row.update(回传="待回传",验收="待验收")
        if "产物" in patch:
            require(isinstance(patch["产物"],list) and all(map(valid_text,patch["产物"])),"产物需文本数组")
            patch["产物"]=list(dict.fromkeys(row["产物"]+patch["产物"]))
        row.update(patch)
        if action=="archive":
            expire(data,key,stamp)
            for issue in open_issues(data,key):
                issue.update(解除时间=stamp,解除依据="项目归档")
            row.update(归档时间=stamp,结束时间=row["结束时间"] or stamp,健康=None,下一步=patch.get("下一步"))
        if before!=row: row["最近活动"]=stamp
    require(note_only or (action=="archive")==(row["状态"] in CLOSED),"终态只能用 resolve 或 cancel 设置")
    validate_record(row)
    if before==row: return False
    if before:
        changed={k for k in before if before[k]!=row[k]}
        if action=="reopen" or "状态" in changed or patch.get("验收")=="退回":
            changed.update(TURN_FIELDS)
        before=pick(before,*changed)
    data["变更"].append(dict(时间=stamp,操作=action,编号=key,原记录=before,变更内容=patch))
    return True

def record(data, key):
    row = next((r for r in data["记录"] if r["编号"] == key), None)
    require(row is not None, "请提供已登记的编号")
    return row

def edit(data, action, key, patch, stamp, feedback=None):
    import notify
    require(isinstance(action, str), "操作名需为文本")
    require(isinstance(patch, dict), "需要 JSON 对象")
    check_id(key)
    if action=="resolve":
        result=resolve(data,record(data,key),patch,stamp)
        if feedback is not None and result.get("next_hint"):
            feedback.append(key+" "+result["next_hint"])
        return not result.get("重复")
    actor, root = identity(), data_root(data)
    authorize_actor(data,action,key,patch,actor,root)
    patch=patch.copy()
    note_only=action=="update" and set(patch)=={"补充"}
    if key in data.get("取消请求",{}) and not note_only:
        require(action=="cancel","取消中，先等原轮次结束，禁止重开或重派")
        return False
    if action=="add" and "事项" in patch:
        issue=find_issue(data,patch.get("来源"),patch.pop("事项"))
        require(is_hub(actor,root) and actor==hub_for(data,issue["编号"]) and key.startswith("T-") and issue["编号"] not in data.get("取消请求",{}),"不可新建协调单")
        require(not issue.get("协调单"),f"已有协调单 {issue.get('协调单')}，请更新原编号")
        issue["协调单"]=key
    if action=="update" and "事项" in patch:
        require(patch.pop("协调结果",None)=="已落实" and "解除协调" not in patch,"仅明确落实后填协调结果=已落实和进度")
        patch["解除协调"]=find_issue(data,key,patch.pop("事项"))["执行轮次"]
    if action=="update" and "解除协调" in patch:
        return release_issue(data,record(data,key),patch,stamp)
    if action=="cancel":
        closed_state="已取消" if key.startswith("T-") else "已停用"
        require(patch.get("状态",closed_state)==closed_state and patch.get("验收","免验收")=="免验收"
                and valid_text(patch.get("结果")) and valid_text(patch.get("验收依据")),
                "取消须提供结果和验收依据，不得标记通过")
        require(set(patch)<={"状态","验收","结果","验收依据","回传","产物"}, "取消保留原绑定和跟踪方式")
        require(isinstance(patch.get("产物",[]),list) and all(valid_text(v) for v in patch.get("产物",[])), "产物需文本数组")
        patch=dict(patch,状态=closed_state,验收="免验收")
        if key.startswith("T-"):
            result=cancel_pending(data,record(data,key),patch,stamp)
            if result is not None: return result
        return mutate(data,"archive",key,patch,stamp)
    if action=="reopen" and (key in data.get("取消核对",{}) or "核对依据" in patch):
        basis=patch.pop("核对依据",None)
        require(valid_text(basis),"重开前须核对原请求及副作用，填写核对依据，不得盲重派")
        tid=data.get("取消核对",{}).pop(key,None)
        if tid in data.get("调度",{}): data["调度"][tid]["重开核对"]=basis
        require(valid_text(patch.get("原因")),"请注明重开原因")
        patch["原因"]+="。核对依据 "+basis
    if action=="lead": return register(data,record(data,key),patch,stamp,notify)
    if action=="codex": return register_codex(data,record(data,key),patch,stamp,notify)
    if action == "submit": return submit(data, record(data,key), patch, stamp, notify.events)
    if action=="plan": return plan(data,record(data,key),patch)
    require(action in ("add", "update", "reopen"), "不支持此操作")
    changed=action in ("add","update","reopen") and "验收策略" in patch and set_policy(data,key,patch.pop("验收策略"))
    applied = mutate(data,action,key,patch,stamp)
    if action=="add" and key.startswith("T-") and actor and actor==agy_hub(root) and not project_for(data, actor):
        data.setdefault("归属", {})[key] = actor
    return applied or changed

def direct_job(item):
    if item:
        return item.get("Codex委托") or item.get("AGY委托")

def abort_round(data, row, patch, stamp, *, root=None):
    import cfuse
    import subagent
    key, actor = row["编号"], identity()
    authorize_actor(data, "abort-round", key, {}, actor, root)
    require(actor and actor == recipient(data, key, root) and key.startswith("T-")
            and key not in data.get("统筹", {}) and key not in data.get("项目", {}),
            "仅所属入口或负责人可中止简单任务或子任务轮次")
    require(isinstance(patch, dict) and set(patch) == {"轮次", "原因"}, "需提供轮次和原因")
    tid, reason = patch["轮次"], patch["原因"]
    require(isinstance(tid, str) and re.fullmatch(UUID, tid), "轮次须为 UUID")
    require(valid_text(reason) and reason.isprintable() and "<!--" not in reason, "原因须为非空单行可打印文本")
    require(row["状态"] not in CLOSED, "已归档任务不可中止轮次")
    require(row["状态"] != "取消中", "任务正在取消中，无需单轮中止")
    item = current(data, row)
    job = cfuse.job_for(item) or direct_job(item)
    require(item and job, "当前无在途委托轮次")
    require(not job.get("结束"), "该轮次已结束，不可中止")
    expected = job.get("请求", job.get("轮次"))
    require(tid == expected, f"轮次不匹配，当前在途轮次为 {expected}")
    if not subagent.is_subagent_job(job):
        channel = job.get("通道") or "cfuse"
        raise ValueError(f"通道 {channel} 暂不支持 abort-round，仅支持在途 gemini-subagent 执行或验收轮次")
    task_id = job.get("子代理任务")
    require(isinstance(task_id, str) and subagent.SUBAGENT_TASK_ID_RE.fullmatch(task_id),
            "缺少有效子代理任务编号，请先核对启动状态")
    repeated = bool(job.get("单轮中止"))
    if repeated:
        job["单轮中止"]["最近重试时间"] = stamp
    else:
        job["单轮中止"] = dict(时间=stamp, 操作人=actor, 原因=reason.strip(), 轮次=expected, 角色=job["角色"])
        mutate(data, "update", key, dict(状态="进行中", 进度=f"单轮中止中（{job['角色']}），等待 VM 确认结束",
                                        下一步="等待刷新器确认原轮次结束后按回传核对并重派"), stamp)
    return job, repeated

def cancel_pending(data,row,patch,stamp):
    import cfuse
    key=row["编号"]
    if key in data.get("统筹",{}):
        if not unfinished(data,key): return
        expire(data,key,stamp)
        project_event(data,key,"项目取消中",stamp)
        step="原负责人取消未结子任务，刷新器自动归档总单"
    else:
        item=current(data,row)
        job=cfuse.job_for(item) or direct_job(item)
        if not job or job.get("结束") or row["状态"] in CLOSED: return
        step="保留绑定，禁止重开和重派，等待原轮次结束"
    data.setdefault("取消请求",{})[key]=dict(patch,回传="无需回传")
    return mutate(data,"update",key,dict(状态="取消中",进度="等待取消收尾",下一步=step),stamp)

def finish_projects(data,stamp,host=None,root=None):
    # Evaluate explicitly cancelled projects after polling every original request.
    for key in list(data.get("取消请求",{})):
        if key not in data.get("统筹",{}) or unfinished(data,key): continue
        if host and recipient_host(data,key,root)!=host: continue
        patch=data["取消请求"].pop(key)
        mutate(data,"archive",key,dict(patch,进度="子任务已归档，整项取消"),stamp)
        project_event(data,key,"项目已取消",stamp,结果=patch["结果"])

def seconds(now, then):
    return (dt.datetime.fromisoformat(now) - dt.datetime.fromisoformat(then)).total_seconds()

def simple_task(data,key):
    plans=data.get("项目",{})
    return (key.startswith("T-") and is_hub(recipient(data,key),data_root(data)) and key not in data.get("统筹",{})
            and key not in plans and not any(key in members(data,parent) for parent in plans))

def audit_policy(data,key):
    final=any(plan.get("终验")==key for plan in data.get("项目",{}).values())
    return "必须" if final else data.get("验收策略",{}).get(key,"按需")

def round_audit_policy(data,key,job):
    if job.get("执行级别")=="L3" or job.get("验收策略")=="必须": return "必须"
    if not simple_task(data,key) and (is_hub(recipient(data,key),data_root(data)) or job.get("执行级别") not in ("L0","L1","L2")):
        return "必须"
    return audit_policy(data,key)

def set_policy(data,key,policy):
    require(key.startswith("T-") and policy in ("按需","必须"),"任务验收策略只能为按需或必须")
    require(policy=="必须" or audit_policy(data,key)=="按需","终验或已要求验收的任务不能改为按需")
    if policy=="必须" and data.get("验收策略",{}).get(key)!=policy:
        data.setdefault("验收策略",{})[key]=policy
        return True
    return False

def optional_audit(data, item):
    return (item.get("类型")=="完成" and not item.get("负责人交付") and not item.get("验收委托") and not item.get("配置异常")
            and (audit_policy(data,item["编号"])=="按需" if direct_job(item)
                 else round_audit_policy(data,item["编号"],item.get("执行委托",{}))=="按需"))

def recorded_waiver(data,row,item,root=None):
    proof=item.get("验收证据",{})
    reason=proof.get("理由")
    return (row["验收"]=="免验收" and item.get("决定")=="免验收" and item.get("类型")=="完成" and item.get("通知")=="已领取"
            and not item.get("验收委托") and proof.get("决定人")==recipient(data,row["编号"],root)
            and isinstance(reason,str) and bool(reason.strip()))

def current(data, row):
    item = data.get("调度", {}).get(row["执行轮次"])
    if item and item["编号"] == row["编号"] and item["来源会话"] == row["来源会话"]: return item

def outstanding(data):
    for row in data["记录"]:
        item = current(data, row)
        # A coordination request can be pending while other project work continues.
        local_request=row["状态"]=="进行中" and item and item.get("负责人交付") and item.get("类型")=="受阻"
        if ((row["状态"] in REVIEWABLE or local_request) and item and "收取" in item and "决定" not in item
                and (row["回传"] not in {"已收到", "无需回传"} or item["通知"] == "已领取")):
            yield row, item

def linked_issue(data, key):
    return next((i for i in data.get("调度",{}).values() if i.get("协调单")==key and not i.get("解除时间")), None)

def compare(item):
    snapshot=signature([item[k] for k in REPORT_FIELDS])
    if "证据扫描版本" in item:
        return snapshot
    require(item.get("收件快照",snapshot)==snapshot,"收件后证据变化，核对原回执")
    return snapshot

def next_hint(data,row,result):
    item=current(data,row) or {}
    hint=result.get("待办")
    if hint and linked_issue(data,row["编号"]): hint+="，协调单结案时填写协调结果"
    if row["状态"] in CLOSED: hint="已归档，按结论转达"
    elif row["状态"]=="取消中": hint="等待原委托收尾，禁止重派"
    elif item.get("负责人交付"): return
    elif row["状态"] in ("已派发","进行中"): hint="已有在途委托，请立即结束本轮等后台自动唤醒，禁止 wait_threads/sleep/setTimeout 或循环轮询，禁止重派"
    elif item.get("决定"):
        hint="核对副作用后按下一步续办，外发禁止重发"
        if direct_job(item) and item["决定"] in ("阶段通过","退回","受阻") and rounds(data).get(row["编号"],0)>=3:
            channel="AGY" if item.get("AGY委托") else "Codex"
            hint+=f"；该任务 {channel} 已累计多轮未结案，请复判根因、拆分目标或与用户对齐范围和标准"
    elif item.get("验收委托") and item.get("通知")=="已领取": hint="按独立报告 resolve 或补验"
    elif item.get("收取") and not hint: hint="boot --resume 核对未决回传"
    if hint: result["next_hint"]=hint

def project_event(data,key,kind,stamp,**details):
    """Project notifications use the durable queue, without creating a worker turn."""
    data.setdefault("项目事件",[]).append(dict(编号=key,类型=kind,项目事件=kind, 通知="待合并",收取=stamp,**details))

def unfinished(data,key):
    team=set(data["统筹"][key]["子任务"])
    return [r for r in data["记录"] if r["编号"] in team and r["状态"] not in ("已完成","已取消")]

def pending(data,destination=None,root=None):
    cancelling={k for parent,cfg in data.get("统筹",{}).items() if parent in data.get("取消请求",{}) for k in cfg["子任务"]}
    for row,item in outstanding(data):
        target=recipient(data,row["编号"],root)
        if (destination is None or destination==target) and row["编号"] not in cancelling:
            yield target,row,item
    for event in data.get("项目事件",[]):
        target=hub_for(data,event["编号"],root) if event["项目事件"]=="项目已取消" else data["统筹"][event["编号"]]["threadId"]
        if event.get("失效") or (destination is not None and target!=destination): continue
        if event["通知"]=="已领取" and event["项目事件"]!="项目取消中": continue
        if event["项目事件"]=="项目取消中" and not any(
                r["状态"]!="取消中" for r in unfinished(data,event["编号"])):
            continue
        # Failed queue delivery may only affect the notice, never the parent record.
        yield target,{"编号":event["编号"]},event

def event_view(data,event):
    info=pick(event,"编号","类型","项目事件","通知","事项","协调单","进度","结果")
    key=event["编号"]
    if event["项目事件"]=="项目取消中":
        info["未结子任务"]=[r["编号"] for r in unfinished(data,key) if r["状态"]!="取消中"]
        info.update(验收依据=data["取消请求"][key]["验收依据"],next_hint="用 cancel 取消所列子任务，等待刷新器归档总单")
    return info

def summary_fields(report,limits=LIMITS):
    fields=pick(report,*REPORT_FIELDS,"决定")
    for k,limit in zip(REPORT_FIELDS[1:],limits):
        value=fields.get(k,"")
        if len(value)>limit:
            fields[k]=value[:limit-54]+"…略…"+value[-50:]
            fields["已截短"]=True
    return fields

def delivery_summary(item):
    view=pick(item,"编号","执行轮次","通知","配置异常","负责人交付","协调","事项","影响","补充数",
              "协调单","领取前投递待核","归档阻塞","恢复通知","升级通知","投递核查","取消后收取")
    view.update(summary_fields(item))
    if view.pop("已截短",False) or item.get("协调补充"):
        if item.get("负责人交付"):
            view["完整交付"]=f"taskboard history {item['编号']} {item['执行轮次']}"
        else:
            view["完整执行"]=f"taskboard brief {item['编号']} --full"
    return view

def audit_panel(item):
    audit=item["验收委托"][-1]
    fields=summary_fields(audit.get("结果",{"决定":"等待回传"}),(600,)*3)
    if fields.pop("已截短",False): fields["完整验收"]=f"taskboard brief {item['编号']} --full"
    return dict(验收轮次=audit["请求"],标准=audit.get("标准"),**fields)

def round_info(job):
    keys=("单轮中止","通道","子代理任务","子代理状态","子代理会话","结果文件","结果字节","超时分钟","允许命令","审批模式","自动对账",
          "本轮类型","强度依据","会话策略","上次上下文","最终上下文","异常类型","连续断流","断点","自动恢复","空正文补抽","格式补抽","用量不全","恢复待核","回传协议","预算提醒","执行级别")
    result=pick(job,*keys)
    if "启动强度" in job: result["推理强度"]=job["启动强度"]
    if stop:=job.get("预算统计",{}).get("收尾原因"): result["收尾原因"]=stop
    return result

def receipt_view(data,row,item):
    result=delivery_summary(item)
    if cjob:=direct_job(item):
        name = "AGY" if cjob["通道"]=="agy" else "Codex"
        reader = "read_file 读取 transcript.jsonl" if name=="AGY" else "read_thread"
        if name=="AGY":
            result.update(pick(cjob,"投递状态","实际投递时间","工具次数","用量"))
        result.update(通道=cjob["通道"],会话=cjob["会话"],模型=cjob.get("模型"),推理强度=cjob.get("推理强度"),
                      复用=bool(cjob.get("复用")))
        if item.get("验收委托"):
            result.update(pick(item["验收委托"][-1],"单轮中止"))
            result["独立验收"]=audit_panel(item)
            return result
        if item.get("决定") or not item.get("收取"):
            return result
        entry=is_hub(recipient(data,item["编号"]),data_root(data))
        owner="入口" if entry else "负责人"
        backend=worker_backend(data_root(data))
        if item["类型"]=="完成":
            if entry:
                result["待办"]=f"入口核对 {name} 会话结果后 resolve（通过/退回/受阻），必要时用 {reader} 查完整回复"
            elif optional_audit(data,item):
                result["待办"]=f"负责人核对 {name} 结果后可派 audit、resolve 阶段通过交 {backend} 回归，或按需 resolve 决定=免验收并填理由"
            else:
                result["待办"]=f"负责人核对 {name} 结果后派 audit（或 resolve 阶段通过交 {backend} 回归），不可未经独验直接通过或免验收"
                result["验收策略"]="必须"
        else:
            result["待办"]=f"{owner}用 {reader} 核对原会话后 resolve 登记受阻，再按需续办"
        return result
    job=(item.get("验收委托") or [item.get("执行委托",{})])[-1]
    result.update(round_info(job))
    if item.get("验收委托"):
        result["独立验收"]=audit_panel(item)
    elif item.get("决定") or item.get("负责人交付") or not item.get("收取"):
        return result
    elif optional_audit(data,item):
        owner="入口" if is_hub(recipient(data,item["编号"]),data_root(data)) else "负责人"
        result["待办"] = owner+"按需 audit 或 resolve 决定=免验收并填理由"
        result["标准"] = item.get("执行委托",{}).get("标准") or row["验收依据"] or row["目标"]
    elif item["类型"] == "受阻":
        result["待办"] = "登记受阻并协调"
    elif item["类型"] == "阶段完成":
        owner="入口" if is_hub(recipient(data,item["编号"]),data_root(data)) else "负责人"
        result["待办"] = owner+"可按需 audit，或直接 resolve（阶段通过/退回/受阻）推进下轮"
    elif item["类型"] in CATEGORIES:
        result["待办"] = "audit"
        if round_audit_policy(data,item["编号"],job)=="必须": result["验收策略"]="必须"
    return result

def inbox(data, stamp=None, destination=None, root=None):
    root = data_root(data,root)
    destination = destination or codex_hub(root)
    if stamp: require_enabled(host_of_actor(data,destination,root),root)
    results = []
    for _,row,item in pending(data,destination,root):
        prior = item["通知"]
        if stamp:
            if prior == "已领取": continue
            if prior == "投递待核": item["领取前投递待核"] = True
            item.update(通知="已领取", 领取=stamp)
            if not item.get("项目事件") and item["类型"] != "异常": row.update(回传="已收到", 最近活动=stamp)
        if item.get("项目事件"):
            results.append(event_view(data,item))
            continue
        result=receipt_view(data,row,item)
        if stamp and item.get("负责人交付"):
            relay(data,row,item,result,stamp)
        else:
            next_hint(data,row,result)
        results.append(result)
    return results

def rounds(data):
    seen=defaultdict(set)
    for change in all_changes(data):
        if tid:=change["变更内容"].get("执行轮次"): seen[change["编号"]].add(tid)
    for row in data["记录"]:
        if row["执行轮次"]: seen[row["编号"]].add(row["执行轮次"])
    return {k:len(v) for k,v in seen.items()}

def rework(data):
    returned,issues=defaultdict(set),defaultdict(Counter)
    for change in all_changes(data):
        key,patch=change["编号"],change["变更内容"]
        prev=change.get("原记录") or {}
        if patch.get("验收")=="退回" and prev.get("验收")!="退回":
            if tid:=prev.get("执行轮次") or patch.get("执行轮次"): returned[key].add(tid)
        item=data.get("调度",{}).get(patch.get("执行轮次"),{})
        decision=item.get("决定")
        issue=item.get("复核",{}).get("问题")
        if change["操作"]=="reopen" or decision in ("通过","免验收"):
            issues.pop(key,None)
        elif decision=="退回":
            tid=item["执行轮次"]
            if issue and tid not in returned[key]: issues[key][issue]+=1
            returned[key].add(tid)
        elif issue and decision=="阶段通过":
            issues[key].pop(issue,None)
    return {k:dict(累计退回=len(v),未解决问题=dict(issues[k])) for k,v in returned.items()}

def brief(row,count,returns=None):
    info=pick(row,"编号","名称","状态","回传","验收")
    info.update({k:row[k][:100] for k in ("进度","下一步","健康") if row[k]})
    if count: info["累计派发"]=count
    return info | (returns or {})

def plan(data,row,patch):
    key=row["编号"]
    plans=data.setdefault("项目",{})
    old=plans.get(key,{})
    base,extra=patch.get("原计划",old.get("原计划")),patch.get("追加",[])
    require(key.startswith("T-") and patch and patch.keys()<={"原计划","追加","终验"} and base,"首次登记需列出原计划编号")
    require(isinstance(base,list) and isinstance(extra,list) and all(map(valid_text,base+extra)),"计划需编号数组")
    known={r["编号"] for r in data["记录"] if r["编号"].startswith("T-")}-{key}
    team=data.get("统筹",{}).get(key,{}).get("子任务",known)
    if key not in data.get("统筹",{}):
        require(all(recipient(data,k)==recipient(data,key) for k in base+extra), "计划不得跨入口或项目")
    require(set(base+extra)<=set(team) and len(set(base+extra))==len(base+extra),"计划只能包含不重复的本项目子任务")
    require(not old or base==old["原计划"],"保留原计划基线，后续任务请列入追加")
    updated=dict(old,原计划=base,追加=list(dict.fromkeys(old.get("追加",[])+extra)))
    if "终验" in patch:
        final=patch["终验"]
        require(final in base+updated["追加"] and old.get("终验",final)==final,"终验须在计划内且不可变更")
        updated["终验"]=final
    plans[key]=updated
    return updated!=old

def sources(text):
    require(isinstance(text, str), "来源需为文本")
    return set(re.findall(r"T-[0-9]+", text))

def members(data, key):
    cfg = data.get("项目", {}).get(key, {})
    if key in data.get("统筹", {}): return set(data["统筹"][key]["子任务"])
    owner = hub_for(data,key)
    linked = {r["编号"] for r in data["记录"] if r["编号"].startswith("T-")
              and key in sources(r["来源"]) and recipient(data,r["编号"])==owner}
    return (set(cfg.get("原计划", [])) | set(cfg.get("追加", [])) | linked) - {key}

def project(data,key,stamp):
    cfg=data.get("项目",{}).get(key)
    require(cfg,"请先登记原计划")
    base=cfg["原计划"]
    ids=members(data,key) | set(base) | set(cfg["追加"])
    rows={k:record(data,k) for k in sorted(ids)}
    counts,returns=rounds(data),rework(data)
    active=[brief(r,counts.get(k),returns.get(k)) for k,r in rows.items() if r["状态"] not in CLOSED]
    done=sum(rows[k]["状态"]=="已完成" for k in base)
    result=dict(统筹=brief(record(data,key),counts.get(key)),原计划完成=f"{done}/{len(base)}",
                追加数=len(ids)-len(base),子任务状态=dict(Counter(r["状态"] for r in rows.values())),
                原计划未结案=[k for k in base if rows[k]["状态"] not in CLOSED],
                原计划已取消=[k for k in base if rows[k]["状态"]=="已取消"],未结案=active,
                独验通过=[k for k,r in rows.items() if audited(data,r)],
                免验收=[k for k,r in rows.items() if r["状态"]=="已完成" and r["验收"]=="免验收"])
    legacy=[k for k,r in rows.items() if not audited(data,r) and legacy_passed(data,r)]
    if legacy: result["历史已验数"]=len(legacy)
    result.update(pick(cfg,"终验"))
    if key in data.get("统筹",{}): result["负责人"]=data["统筹"][key]["threadId"]
    return result

def audited(data,row):
    item=current(data,row) or {}
    return row["状态"]=="已完成" and row["验收"]=="通过" and item.get("验收证据",{}).get("验收轮次")

def legacy_passed(data,row):
    """Pre-v2 archived subtasks already passed before 验收证据/执行委托/Codex委托 existed."""
    item=current(data,row)
    return (row["状态"]=="已完成" and row["验收"]=="通过" and valid_text(row.get("验收依据"))
            and (not item or ("执行委托" not in item and not direct_job(item)
                              and "验收证据" not in item and item.get("决定")=="通过")))

def check_final_audit_ready(data, key):
    for proj, cfg in data.get("项目", {}).items():
        if cfg.get("终验") == key:
            open_others = sorted(k for k in members(data, proj) if k != key and record(data, k)["状态"] not in CLOSED)
            require(not open_others, f"终验前尚有未结案子任务 {open_others}，请先结案或取消后再派终验")

def check_project(data,key):
    plan=data.get("项目",{}).get(key,{})
    team=set(data["统筹"][key]["子任务"])
    require(set(plan.get("原计划",[])+plan.get("追加",[]))<=team,"项目缺少计划目标")
    confirmed=set()
    rows={k:record(data,k) for k in team}
    for number,row in rows.items():
        item=current(data,row) or {}
        if row["状态"]=="已取消":
            require(valid_text(row["验收依据"]),f"{number} 取消缺少验收依据")
        elif audited(data,row):
            confirmed.add(number)
        elif legacy_passed(data,row):
            pass
        else:
            require(row["状态"]=="已完成",f"{number} 未结案")
            require(recorded_waiver(data,row,item) and optional_audit(data,item),f"{number} 缺独立验收")
    require(confirmed,"完成须有已确认的独立验收结果")
    if final:=plan.get("终验"):
        require(final in confirmed,f"缺终验 {final}")
        item=current(data,rows[final])
        audits=item.get("验收委托",[])
        require(audits and audits[-1].get("登记") and audits[-1]["请求"]==audited(data,rows[final]),"缺少终验委托")
        later=[k for k,r in rows.items() if k!=final and (r["归档时间"] or "")>audits[-1]["登记"]]
        require(not later,f"终验后交付 {later}，请重新终验")

def identity():
    return os.environ.get("TASKBOARD_CFUSE_SESSION") or os.environ.get("CODEX_THREAD_ID") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID")

def project_for(data,actor):
    return next((key for key,lead in data.get("统筹",{}).items() if lead["threadId"]==actor),None)

def cfuse_stalls(data,key):
    return sum(1 for item in data.get("调度",{}).values()
               if item.get("编号")==key and "执行委托" in item
               and (item.get("决定") in ("退回","受阻","阶段通过") or item.get("类型") in ("受阻","异常","阶段完成")))

def codex_busy_with(data, sid, exclude_key=None):
    """Return another active task ID currently using Codex session `sid`, if any."""
    for r in data["记录"]:
        if r["编号"] == exclude_key or r["状态"] not in ("已派发", "进行中", "取消中"):
            continue
        item = current(data, r)
        if item and item.get("Codex委托", {}).get("会话") == sid and not item["Codex委托"].get("结束"):
            return r["编号"]
    return None

def _latest_codex_item(data, key):
    matches = [i for i in data.get("调度", {}).values() if i.get("编号") == key and i.get("Codex委托")]
    if not matches:
        return None
    matches.sort(key=lambda i: i["Codex委托"].get("登记", ""))
    return matches[-1]

def _handoff_summary(data, src_key, item):
    src_row = record(data, src_key)
    summary = dict(编号=src_key)
    if item:
        summary.update(pick(summary_fields(item), "类型", "结论", "证据", "风险"))
    elif src_row.get("结果") or src_row.get("进度"):
        summary["结论"] = (src_row.get("结果") or src_row.get("进度"))[:180]
    if src_row.get("产物"):
        summary["产物"] = src_row["产物"][:6]
    return summary if len(summary) > 1 else None

def _codex_session_advice(data, row, options, actor):
    import notify
    key = row["编号"]
    reuse = host_config("codex",data_root(data))["reuse"]
    inherit = options.get("继承")
    if inherit:
        check_id(inherit)
        require(inherit != key and inherit.startswith("T-") and inherit not in data.get("统筹", {})
                and recipient(data, inherit) == actor, "继承来源须为同责任范围的其他非项目总单任务编号")
        src_key = inherit
    else:
        src_key = key
    prior = _latest_codex_item(data, src_key)
    if not prior:
        if inherit:
            return dict(session_action="create_new", session_reason=f"{inherit} 无可继承的 Codex 会话，请新开",
                        _handoff=_handoff_summary(data, inherit, None))
        return dict(session_action="create_new", session_reason="新任务默认新开独立会话（一任务一会话）")
    sid = prior["Codex委托"]["会话"]
    sid_items = [i for i in data.get("调度", {}).values() if i.get("Codex委托", {}).get("会话") == sid]
    sid_rounds = len(sid_items)
    sid_tasks = {i["编号"] for i in sid_items}
    health = notify.thread_health(sid)
    busy = codex_busy_with(data, sid, exclude_key=key)
    win = health.get("context_window")
    ctx = health.get("recent_context")
    if inherit:
        ctx_limit = min(reuse['inherit_max_context'], int(win * reuse['inherit_context_ratio'])) if win else reuse['inherit_max_context']
    else:
        ctx_limit = int(win * reuse['context_ratio']) if win else reuse['max_context']
    reasons = []
    if busy:
        reasons.append(f"会话 {sid[:8]} 正被在途任务 {busy} 占用")
    if health["state"] == "busy":
        reasons.append(f"会话 {sid[:8]} 当前仍在执行中")
    if sid_rounds >= reuse['max_rounds']:
        reasons.append(f"会话 {sid[:8]} 已累计 {sid_rounds} 轮（≥{reuse['max_rounds']}），建议换新防上下文膨胀")
    if health.get("compactions"):
        reasons.append(f"会话 {sid[:8]} 已发生 {health['compactions']} 次上下文压缩，建议换新防细节丢失")
    if ctx and ctx >= ctx_limit:
        if win:
            reasons.append(f"会话 {sid[:8]} 最近上下文已达 {ctx:,}/{win:,}（{ctx * 100 // win}%，≥{ctx_limit:,}）")
        else:
            reasons.append(f"会话 {sid[:8]} 最近上下文已达 {ctx:,}（≥{ctx_limit:,}）")
    if health["age_hours"] is not None and health["age_hours"] >= reuse['max_age_hours']:
        reasons.append(f"会话 {sid[:8]} 已创建 {health['age_hours']} 小时（≥{int(reuse['max_age_hours'])}h）")
    if inherit and len(sid_tasks) >= reuse['max_tasks']:
        reasons.append(f"会话 {sid[:8]} 已跨 {len(sid_tasks)} 个任务，不再继续叠加跨任务上下文")
    if reasons:
        return dict(session_action="create_new", session_reason="；".join(reasons),
                    previous_threadId=sid, _handoff=_handoff_summary(data, src_key, prior))
    detail = f"沿用原会话 {sid[:8]}（已用 {sid_rounds} 轮"
    if ctx:
        detail += f"，最近上下文 {ctx:,}/{win:,}（{ctx * 100 // win}%）" if win else f"，最近上下文 {ctx:,}"
    detail += "）"
    return dict(session_action="resume", threadId=sid, session_reason=detail)

def check_codex_effort(effort,cfg):
    choices = cfg["thinking_choices"]
    allowed = "、".join(choices[:-1])+" 或 "+choices[-1] if len(choices)>1 else choices[0]
    require(effort in choices, f"Codex 会话推理强度须为 {allowed}")

def prompt(data, row, options):
    key, actor = row["编号"], identity()
    root = data_root(data)
    cfg = host_config("codex",root)
    require_enabled("codex",root)
    lead_project = project_for(data, actor)
    require(actor and actor == recipient(data, key) and (is_hub(actor,root) or bool(lead_project)) and key.startswith("T-"),
            "仅所属入口或项目负责人可生成委托提示")
    require(isinstance(options,dict) and all(isinstance(v,str) and v.strip() and v.isprintable() for v in options.values()),
            "委托字段须为非空单行文本")
    require_enabled(host_of_actor(data,actor,root),root)
    mode = options.get("委托","负责人" if (actor == codex_hub(root) and key in data.get("项目",{})) else "执行")
    require(mode in ("执行","负责人"), "委托类型仅支持 执行 或 负责人")
    require(mode == "执行" or actor == codex_hub(root), "仅统一入口可委托项目负责人")
    if lead_project:
        backend=worker_backend(data_root(data))
        require(cfuse_stalls(data,key)>=2,f"项目子任务须先经至少 2 轮 {backend} 执行未收敛（退回/受阻/异常/阶段完成），才可升级委托独立 Codex 会话")
    lines = [f"{key} {row['名称']}", "目标　"+row["目标"]]
    if row["验收依据"]: lines.append("交付标准　"+row["验收依据"])
    lines.extend(k+"　"+options[k] for k in ("本轮","范围","输入","验收") if k in options)
    if mode=="执行":
        require(set(options)<={"委托","推理强度","本轮","范围","输入","验收","继承"},
                "执行委托仅支持 委托、推理强度、本轮、范围、输入、验收、继承")
        effort=options.get("推理强度",cfg["default_effort"])
        check_codex_effort(effort,cfg)
        require(key not in data.get("统筹",{}) and key not in data.get("项目",{}) and row["状态"] not in CLOSED and row["状态"]!="取消中", "当前状态不可直接委托")
        cur=current(data,row)
        require(not cur or cur.get("决定"), "原轮次尚未处理，请先核实或 resolve")
        advice=_codex_session_advice(data, row, options, actor)
        handoff=advice.pop("_handoff", None)
        if advice["session_action"]=="create_new" and handoff:
            lines.append("上轮交接（换新会话自动带入，仅供定位勿重做已完成步骤）　"
                         +json.dumps(handoff,ensure_ascii=False,separators=(",",":")))
        lines.append("你是该任务的直接执行 Codex 会话，请在对应工作区直接完成执行、验证与交付。"
                     "不要转派、不要操作 taskboard 修改看板、不要调用 codex queue 或另设负责人，遵守工作区规则和原授权。"
                     "完成或受阻后，在最终回复中清晰给出结论、关键证据或文件路径，以及剩余风险或未完成项。")
        lines.append("执行效率：合并同类只读检查、搜索（rg/find）与文件读取到单次 exec 脚本（多 await/Promise.all/组合命令），"
                     "避免每轮仅跑一条小命令或碎片 sed -n；一次读清目标代码段，减少截断重读和重复扫描。")
        lines.append("远程长任务：预计耗时超 5 分钟的远程作业（如 ODPS/Dataphin SQL、云端构建部署），"
                     "禁止短间隔紧密轮询空转；优先拉长单次等待间隔或后台提交后异步回查。")
        return dict(model=cfg["model"],thinking=effort,**advice,prompt="\n".join(lines))
    require(set(options)<={"委托","本轮","范围","输入","验收"}, "负责人委托仅支持 委托、本轮、范围、输入、验收")
    require(key not in data.get("统筹",{}), "请用 lead_params 续办原负责人")
    require(not row["执行轮次"] and row["状态"] in ("待派发","进行中","受阻"),"请核实原委托")
    backend=worker_backend(data_root(data))
    lines.append(f"按 $codex-task-dispatch 执行 taskboard boot --resume --expect-project {key}。"
                 "仅在返回 lead 后做架构拆单、制定契约与交付标准、宿主机隔离副本准备/合版、协调与质量拍板。"
                 f"把全仓源码摸底、编码、回归测试、多产物长报告汇总与独立验收默认用 taskboard worker、audit 交给 {backend}（L0 只读可同仓并行扇出，并行写入用独立 git clone）；"
                 f"仅做极轻查证（目录树/回执/result.md 顶部摘要）与终稿微调，不把整仓源码或长报告全文拉入负责人上下文，不亲自改业务代码、不替 worker 跑全套测试、不替代独立验收、不转设负责人；"
                 f"涉宿主机凭据/外发/未挂载路径直接 submit 协调单，仅 {backend} 连续 2 轮卡壳的极难 bug 才用 taskboard codex 破局并把回归与独验交回 {backend}。"
                 "宿主实渲或核查已证实阻断时直接 resolve 退回，无需先派独验。宿主交付已附完整校验时勿单派只读对账 worker。需求追加先暂停旧版终验，待前置子单结案或取消后再派终验。"
                 "派发后立即结束当前回合，严禁使用 sleep、setTimeout、wait_threads 或循环 boot/running 原地轮询，等后台刷新器自动唤醒。"
                 "沿用原授权，仅用 submit 交付总结果。")
    return dict(lead_params(root),prompt="\n".join(lines))

def register_codex(data,row,patch,stamp,notify):
    key, actor = row["编号"], identity()
    root = data_root(data)
    cfg = host_config("codex",root)
    require_enabled("codex",root)
    lead_project = project_for(data, actor)
    require(actor and actor == recipient(data, key) and (is_hub(actor,root) or bool(lead_project))
            and isinstance(patch,dict) and {"threadId","turnId"}<=set(patch)<={"threadId","turnId","推理强度"},
            "仅统一入口或所属项目负责人可登记 Codex 会话，需提供 threadId 和 turnId，可选推理强度")
    authorize_actor(data, "codex", key, patch, actor)
    if lead_project:
        backend=worker_backend(data_root(data))
        require(cfuse_stalls(data,key)>=2,f"项目子任务须先经至少 2 轮 {backend} 执行未收敛（退回/受阻/异常/阶段完成），才可升级委托独立 Codex 会话")
    sid, tid = patch["threadId"], patch["turnId"]
    require(all(isinstance(v,str) and re.fullmatch(UUID,v) for v in (sid,tid)), "需要会话和轮次 UUID")
    require(not is_hub(sid,root) and sid!=actor and key.startswith("T-") and key not in data.get("统筹",{}) and key not in data.get("项目",{}),
            "仅可为非项目总单登记独立 Codex 执行会话")
    require(not project_for(data,sid), "项目负责人会话不能兼任 Codex 执行会话")
    require(row["状态"] not in CLOSED and row["状态"]!="取消中", "归档或取消中任务不可登记新轮次")
    cur=current(data,row)
    if row["来源会话"]==sid and row["执行轮次"]==tid and cur and cur.get("Codex委托"):
        if "推理强度" in patch:
            require(patch["推理强度"]==cur["Codex委托"].get("推理强度"), "已登记轮次推理强度不符")
        return False
    require(not cur or cur.get("决定"), "已有在途或未决轮次，请先等待结束或 resolve")
    busy=codex_busy_with(data,sid,exclude_key=key)
    require(not busy, f"该 Codex 会话正被在途任务 {busy} 占用，请 create_thread 新开会话或等 {busy} 结束")
    existing=data.get("调度",{}).get(tid)
    if existing:
        require(existing["编号"]==key and existing["来源会话"]==sid, "该轮次已绑定其他任务")
        raise ValueError("历史轮次不可重复登记，请核对新轮次 UUID")
    terminal=("task_started","task_complete","turn_aborted","task_failed")
    require(any(p.get("type") in terminal and p.get("turn_id")==tid for p,_ in notify.events(sid)),
            "尚未匹配委托轮次，核实同一回执后重试，不要重新派发")
    actual=notify.turn_settings(sid,tid) or {}
    effort=patch.get("推理强度") or actual.get("thinking") or cfg["default_effort"]
    check_codex_effort(effort,cfg)
    if actual.get("thinking"):
        require(actual["thinking"]==effort, f"会话实际推理强度 {actual['thinking']} 与登记 {effort} 不符")
    model=actual.get("model") or cfg["model"]
    reused=(row["来源会话"]==sid or any(i.get("来源会话")==sid for i in data.get("调度",{}).values())
            or any(r["编号"]!=key and r["来源会话"]==sid for r in data["记录"]))
    if lead_project: resume_work(data, record(data, lead_project), stamp)
    mutate(data,"update",key,dict(状态="进行中",来源会话=sid,执行轮次=tid,开始时间=row["开始时间"] or stamp,
           检查方式="轮次",回传="待回传",验收="待验收",进度=f"Codex 会话执行中（{effort}）",
           下一步="等待 Codex 会话完成并收取结果"),stamp)
    data.setdefault("调度",{})[tid]=dict(编号=key,来源会话=sid,执行轮次=tid,登记=stamp,
            Codex委托=dict(通道="codex",会话=sid,轮次=tid,登记=stamp,模型=model,推理强度=effort,复用=reused))
    return True

def poll_codex(data,row,stamp,events):
    item=current(data,row)
    cjob=(item or {}).get("Codex委托")
    if not cjob or cjob.get("结束"): return False
    sid,tid=cjob["会话"],cjob["轮次"]
    found=None
    try:
        for payload,_ in events(sid):
            if payload.get("turn_id")!=tid: continue
            kind=payload.get("type")
            if kind in ("task_complete","turn_aborted","task_failed"):
                found=payload
                break
            if kind=="task_started":
                break
    except (OSError,sqlite3.Error,ValueError,KeyError):
        return False
    if not found: return False
    ev=found["type"]
    cjob.update(结束=stamp,终态事件=ev)
    if ev=="task_complete":
        raw=found.get("last_agent_message") or ""
        clean=re.sub(r"[\r\n\t\u2028\u2029]+"," ",str(raw).replace("\x00","")).replace("<!--","< !--").strip()
        if clean:
            summary=clean[:1200]+("…" if len(clean)>1200 else "")
            report=dict(类型="完成",结论=summary,证据=f"Codex 会话 {sid} 轮次 {tid}",风险="无")
            state,progress="待验收","已收取 Codex 会话回复，等待领取"
        else:
            report=dict(类型="受阻",结论="Codex 会话已结束但未返回末条正文，请用 read_thread 核对原会话",
                        证据=f"Codex 会话 {sid} 轮次 {tid}",风险="缺少末条正文")
            state,progress="受阻","Codex 会话未返回末条正文"
        receipt_state="待回传"
    else:
        report=dict(类型="异常",结论=f"Codex 会话轮次中断（{ev}），请用 read_thread 核对原会话进度",
                    证据=f"Codex 会话 {sid} 轮次 {tid}",风险="原轮次未正常完成")
        state,progress,receipt_state="已中断","Codex 会话轮次中断","回传失败"
    item.update(report,收取=stamp,通知="待合并")
    item["收件快照"]=compare(item)
    owner="统一入口" if is_hub(recipient(data,row["编号"]),data_root(data)) else "项目负责人"
    row.update(状态=state,验收="待验收",回传=receipt_state,进度=progress,
               下一步=f"{owner}领取结果并决定结案或续办",检查记录="脚本收件：Codex "+report["类型"],最近活动=stamp)
    return True

def configured(home,sid,root=None):
    import notify
    row=notify.thread(home,sid)
    lead=lead_params(root)
    return row and row[1:]==(lead["model"],lead["thinking"])

def check_settings(home, sid, turn_settings, tid=None, *, root=None):
    label = "负责人首轮" if tid else "负责人当前轮次"
    lead = lead_params(root)
    require(configured(home, sid,root) and turn_settings(sid, tid) == lead,
            f"{label}和会话设置均需 {lead['model']} {lead['thinking']}，请核实原会话，勿重复派发")

def recovery_message(data,home,sid):
    root = data_root(data)
    if not is_hub(sid,root) and host_of_actor(data,sid,root)=="codex" and not configured(home,sid,root):
        lead = lead_params(root)
        return (f"【项目负责人配置提醒】{project_for(data,sid)} 核实原会话 {sid}，请显式指定 "
                f"model={lead['model']}、thinking={lead['thinking']} 续办 taskboard boot --take，不重派或代领。")

def lead_children(data,row,actor,root=None):
    key = row["编号"]
    require(key.startswith("T-") and is_hub(actor,root) and recipient(data,key,root)==actor, "不能自派或嵌套委托负责人")
    require(not row["执行轮次"] and row["状态"] in {"待派发", "进行中", "受阻"}, "需未绑定执行轮次的统筹任务")
    children = sorted(members(data,key))
    require(all(recipient(data,k,root)==actor and k not in data.get("统筹",{}) for k in children),
            "已有其他项目负责这些任务")
    return children

def register(data,row,patch,stamp,notify,*,root=None):
    key, actor, root = row["编号"], identity(), data_root(data,root)
    require(is_hub(actor,root) and recipient(data,key,root)==actor and set(patch)=={"threadId","turnId"},
            "仅统一入口可用真实委托回执登记项目负责人")
    host = host_of_actor(data,actor,root)
    require_enabled(host,root)
    sid, tid = patch["threadId"], patch["turnId"]
    require(all(isinstance(v,str) and re.fullmatch(UUID,v) for v in (sid,tid)), "需要会话和轮次 UUID")
    require(not is_hub(sid,root), "不能自派或嵌套委托负责人")
    leads = data.setdefault("统筹", {})
    if key in leads:
        require(pick(leads[key],"threadId","turnId")==patch, "本项目已有负责人，请续用原会话")
        return False
    require(not project_for(data, sid) and not any(r["来源会话"] == sid for r in data["记录"])
            and not any(i.get("来源会话") == sid for i in data.get("调度",{}).values()),
            "请使用独立项目会话，勿兼任执行会话")
    children = lead_children(data,row,actor,root)
    if host=="codex":
        check_settings(notify.HOME,sid,notify.turn_settings,tid,root=root)
        require(any(p.get("type") == "task_started" and p.get("turn_id") == tid for p,_ in notify.events(sid)),
                "尚未匹配委托轮次，核实同一回执后重试，不要重新派发")
    leads[key] = dict(threadId=sid, turnId=tid, 子任务=children, 登记=stamp)
    if host=="agy": leads[key]["host"]=host
    for r, item in outstanding(data):
        if r["编号"] in children and item["通知"] in ("已入队","投递待核","已领取"):
            item.update(通知="待合并")
            r["回传"] = "待回传"
    mutate(data, "update", key, dict(来源会话=sid, 状态="进行中", 回传="待回传",
            检查方式="手动", 开始时间=row["开始时间"] or stamp, 下一步="负责人规划分工、明确交付标准、协调独立验收"), stamp)
    return True

def authorize_actor(data,action,key,patch,actor,root=None):
    root = data_root(data,root)
    if actor: require_enabled(host_of_actor(data,actor,root),root)
    project=project_for(data,actor)
    leads=data.get("统筹",{})
    note_only=action=="update" and set(patch)=={"补充"}
    require(actor is None or is_hub(actor,root) or project,"仅统一入口或已登记负责人可修改看板")
    if key.startswith("T-"):
        if action in ("add","update","reopen"):
            require(not {"执行轮次","来源会话"} & patch.keys(),"执行身份由委托脚本登记")
        if action=="update" and key not in leads and record(data,key)["执行轮次"]:
            require(not {"检查方式","回传","状态","验收","目标","验收依据"} & patch.keys(),"已绑定轮次只能按回传办理")
    if project:
        parent=record(data,project)
        require(parent["状态"] not in CLOSED,"本项目已关闭")
        cancelling=parent["状态"]=="取消中"
        require(not cancelling or action=="cancel" or note_only,"项目取消中，只能取消剩余子任务或补记")
        pending=current(data,parent) or {}
        require(cancelling or pending.get("决定") or action=="submit" or pending.get("类型")!="完成","等待入口领取")
        if action=="add":
            require(key.startswith("T-") and project in sources(patch.get("来源","")),"请在来源写明本项目编号")
            leads[project]["子任务"].append(key)
        elif key==project:
            require(action in ("plan","update","submit"),"总任务仅接受计划、进度或交付")
        else:
            require(key in leads[project]["子任务"] and action not in ("lead","submit","plan"),"超出本项目范围")
    else:
        owner = recipient(data,key,root)
        if action=="add" and key.startswith("T-") and actor and actor==agy_hub(root):
            owner = actor
        require(is_hub(owner,root) and (actor is None or actor==owner),"仅所属入口或项目负责人可办理")
        require(actor or (action not in ("resolve","lead","codex","agy","abort-round") and key not in leads),"需统一入口或授权负责人")
        require(action!="submit","仅项目负责人可提交总结果")
        require(key not in leads or action in ("reopen","update","cancel","lead"),"项目由负责人管理")
    if key in leads and action=="update":
        allowed={"进度","下一步","产物","补充","解除协调","事项","协调结果","验收依据" if project else "目标"}
        require(patch.keys()<=allowed,"不能覆盖委托归属")

def open_issues(data,key):
    return [i for i in data.get("调度",{}).values() if i["编号"]==key and i.get("负责人交付")
            and i.get("事项") and not i.get("解除时间")]

def issue_summary(data,key):
    return [pick(item,"事项","协调","影响","执行轮次","协调单","补充数") for item in open_issues(data,key)]

def find_issue(data,key,name):
    require(isinstance(key,str) and key in data.get("统筹",{}),"来源须为关联项目总编号")
    require(identity() in (hub_for(data,key),data["统筹"][key]["threadId"]), "仅所属入口或项目负责人可办理协调")
    match=[i for i in open_issues(data,key) if i["事项"]==name]
    require(len(match)==1 and match[0].get("决定")=="已领取","未找到本项目唯一已领取的未解除事项")
    return match[0]

def release_issue(data,row,patch,stamp):
    key=row["编号"]
    require(key in data.get("统筹",{}) and identity() in (hub_for(data,key),data["统筹"][key]["threadId"]), "仅入口或原负责人可解除本项目协调")
    fields=patch.copy()
    tid=fields.pop("解除协调")
    issue=next((i for i in open_issues(data,key) if i["执行轮次"]==tid),None)
    require(issue and issue.get("决定")=="已领取" and isinstance(fields.get("进度"),str)
            and fields["进度"].strip() not in ("","无","未知","未核实","待确认"),"请提供本项目已领取的协调轮次和落实依据")
    require(row["状态"] not in ("取消中","已取消","已完成"),"项目已关闭或取消中")
    linked=issue.get("协调单")
    require(not linked or record(data,linked)["状态"] in CLOSED,f"先处理协调单 {linked}")
    issue.update(解除时间=stamp,解除依据=fields["进度"])
    bound=current(data,row)
    if not bound or bound.get("决定"):
        if not any(i["影响"]=="整体" for i in open_issues(data,key)):
            fields.update(状态="进行中")
            fields.setdefault("下一步","项目负责人继续办理")
        mutate(data,"update",key,fields,stamp)
    if identity()==hub_for(data,key):
        project_event(data,key,"协调已落实",stamp,事项=issue["事项"],进度=fields["进度"][:180], **({"协调单":linked} if linked else {}))
    return True

def parallel_work(data,key):
    return any(r["状态"] in ("已派发","进行中","待核实") for r in unfinished(data,key))

def resume_work(data,row,stamp):
    if row["状态"]=="待派发":
        mutate(data,"update",row["编号"],dict(状态="进行中"),stamp)
        return
    if row["状态"]!="受阻": return
    bound=current(data,row)
    if not bound or bound.get("类型")!="受阻" or not bound.get("负责人交付"): return
    for issue in open_issues(data,row["编号"]):
        issue["影响"]="局部"
    mutate(data,"update",row["编号"],dict(状态="进行中",下一步="项目负责人并行推进，保留原协调事项"),stamp)

def submit(data, row, patch, stamp, events):
    sid, key = identity(), row["编号"]
    require(project_for(data,sid)==key and row["状态"] not in ("已完成","已取消"), "无有效统筹委托")
    blocked=patch.get("类型")=="受阻"
    required=set(REPORT_FIELDS)|({"协调","事项"} if blocked else set())
    require(set(patch)==required or (blocked and set(patch)==required|{"影响"}),
            "受阻需协调、事项，可选影响。项目内问题用 resolve 或 update" if blocked else "需要类型、结论、证据、风险")
    require(all(isinstance(v, str) and v and v == v.strip() and v.isprintable()
                and "<!--" not in v and "｜" not in v for v in patch.values()), "交付字段需为非空单行文本，不含全角竖线或 HTML 注释")
    require(patch["类型"] in CATEGORIES, "类型应为完成、阶段完成或受阻")
    agy_lead = data["统筹"][key].get("host")=="agy"
    require_enabled("agy" if agy_lead else "codex",data_root(data))
    tid = str(uuid.uuid4()) if agy_lead else next((p.get("turn_id") for p,_ in events(sid) if p.get("type")=="task_started"), None)
    require(tid, "无法核验负责人当前轮次")
    ledger = data.setdefault("调度", {})
    if blocked:
        require(patch["协调"] in ("新增授权","用户决策","跨项目资源") and patch["证据"] not in ("无","未核实","未知"),
                "仅新增授权、用户决策或跨项目资源可协调，附已核实依据。内部受阻用 resolve")
        patch={"影响":"局部",**patch}
        require(patch["影响"] in ("局部","整体"),"影响仅限局部或整体")
    if agy_lead:
        previous = current(data,row)
        if (previous and previous.get("负责人交付") and not previous.get("解除时间") and previous["来源会话"]==sid
                and all(previous.get("申请影响" if k=="影响" else k)==v for k,v in patch.items())):
            return False
    if tid in ledger:
        prior=ledger[tid]
        require(prior["编号"]==key and all(prior.get("申请影响" if k=="影响" else k)==v for k,v in patch.items()),"本轮已有其他结论")
        return False
    if blocked:
        for issue in open_issues(data,key):
            if issue["事项"]!=patch["事项"]: continue
            fields=pick(patch,"结论","证据","风险")
            history=issue.setdefault("协调补充",[])
            if any(fields.items()<=entry.items() for entry in [issue,*history]): return False
            history.append(dict(时间=stamp,轮次=tid,**fields))
            issue["补充数"]=len(history)
            return True
    old = current(data,row)
    require(not old or old.get("决定"), "统一入口尚未处理上一次交付")
    if patch["类型"]=="完成": check_project(data,key)
    state="待验收"
    if blocked:
        for notice in data.get("项目事件",[]):
            if notice["编号"]==key and notice.get("事项")==patch["事项"]: notice["失效"]=stamp
        patch["申请影响"]=patch["影响"]
        if parallel_work(data,key): patch["影响"]="局部"
        whole=patch["影响"]=="整体" or any(i["影响"]=="整体" for i in open_issues(data,key))
        state="受阻" if whole else "进行中"
    mutate(data, "update", key, dict(来源会话=sid, 执行轮次=tid, 检查方式="手动", 回传="待回传", 状态=state,
           验收="待验收", 进度=patch["结论"], 下一步="统一入口转达项目结论或协调阻塞"), stamp)
    ledger[tid] = dict(编号=key, 来源会话=sid, 执行轮次=tid, 登记=stamp, 收取=stamp, 通知="待合并", 负责人交付=True, **patch)
    return True

def relay(data,row,item,result,stamp):
    key=row["编号"]
    item.update(决定="已领取",核验时间=stamp)
    if item["类型"]=="完成":
        try:
            check_project(data,key)
        except ValueError as exc:
            item.update(决定="受阻",归档阻塞=str(exc))
            result.update(类型="受阻",结论=str(exc),风险="交付后状态变化，请原负责人处理，禁止按完成转达")
            return mutate(data,"update",key,dict(状态="受阻",进度=str(exc),下一步="原负责人复核并重新提交"),stamp)
        item["决定"]="通过"
        values=dict(状态="已完成",验收="通过",验收依据=item["证据"],结果=item["结论"]+"。风险与边界："+item["风险"])
        return mutate(data,"archive",key,values,stamp)
    if item.get("事项") and parallel_work(data,key): item["影响"]=result["影响"]="局部"
    whole=any(i["影响"]=="整体" for i in open_issues(data,key))
    values=dict(状态="受阻" if whole else "进行中",下一步="统一入口协调所需决定" if whole else "项目负责人继续办理")
    mutate(data,"update",key,values,stamp)

def resolve(data, row, patch, stamp):
    key,actor=row["编号"],identity()
    require(isinstance(patch,dict), "需要验收决定对象")
    authorize_actor(data, "resolve", key, patch, actor)
    require(key not in data.get("统筹",{}), "负责人交付由入口领取")
    item = current(data, row)
    require(item and item.get("通知") == "已领取" and item["执行轮次"] == patch.get("轮次"), "请先领取对应轮次")
    decision=patch.get("决定")
    cjob = direct_job(item)
    entry = is_hub(actor,data_root(data)) and actor==hub_for(data,key)
    name = "AGY" if item.get("AGY委托") else "Codex"
    has_audit=bool(item.get("验收委托"))
    fields={"理由"} if decision=="免验收" else ({"验收轮次","下一步"} if has_audit else ({"理由","下一步"} if (cjob or decision=="退回") else {"验收轮次","下一步"}))
    require(patch.keys()<=fields|{"轮次","决定","产物","问题","协调结果"},"验收决定字段不符")
    if "决定" in item:
        require(item.get("处理请求")==signature(patch),"本轮已处理，禁止覆盖或重派")
        return dict(编号=key,重复=True,决定=item["决定"])
    accepted = ("通过","阶段通过")
    require(row["状态"] in REVIEWABLE and (item.get("执行委托") or cjob),"当前状态不能复核")
    require(item.get("收件快照"),"缺少收件快照")
    proof=dict(快照=compare(item))
    if "证据扫描版本" in item:
        item["收件快照"]=proof["快照"]
        item.pop("证据扫描版本",None)
    if audits:=item.get("验收委托"):
        audit=audits[-1]
        require(audit.get("结束") and audit["请求"]==patch.get("验收轮次")
                and audit["会话"]!=item["来源会话"] and audit["执行轮次"]==item["执行轮次"], "请领取并指定本执行轮次对应的独立验收轮次")
        report = audit["结果"]
        verdict = report["决定"]
        if verdict=="异常":
            require(decision=="受阻","验收异常，请核对原派单后补验或登记受阻")
        elif entry:
            require(decision is None or decision==verdict,"入口只转录独立验收结论")
            decision=verdict
        else:
            require(decision==verdict or decision=="受阻" or (decision=="退回" and verdict in accepted),
                    "负责人须确认验收结论，不能提高验收结果")
        if decision in accepted:
            require(audit.get("会话已核实") and audit.get("快照")==proof["快照"],"验收后证据变化或会话未核实")
        proof.update(验收轮次=audit["请求"],验收会话=audit["会话"],独立依据=report["证据"],标准=audit["标准"])
        if cjob:
            proof.update(通道=cjob["通道"],会话=cjob["会话"],推理强度=cjob.get("推理强度"))
        short=summary_fields(report,(600,)*3)
        basis = short["结论"]+"。证据 "+short["证据"]+"。风险 "+short["风险"]
        if short.get("已截短"): basis+=f"。完整验收见 taskboard brief {key} --full"
    elif cjob:
        require(actor==recipient(data,key) and decision in ("通过","免验收","阶段通过","退回","受阻") and "验收轮次" not in patch,
                f"{name} 委托由所属入口或负责人复核（通过/免验收/阶段通过/退回/受阻）")
        if not entry:
            backend=worker_backend(data_root(data))
            require(decision!="通过",f"项目子任务的 {name} 委托须先派独立验收（audit）才可判通过；也可按需免验收（填理由）或阶段通过交 {backend} 回归")
        reason=patch.get("理由")
        if reason is not None:
            require(valid_text(reason) and reason.isprintable() and "<!--" not in reason,"理由需为非空单行文本")
            reason=reason.strip()
        if decision=="免验收":
            require(optional_audit(data,item),"显式要求独立验收或终验的任务不能免验收")
            require(bool(reason),"免验收需填写单行理由")
        proof.update(决定人=actor,通道=cjob["通道"],会话=cjob["会话"],推理强度=cjob.get("推理强度"))
        if reason: proof["理由"]=reason
        owner="统一入口" if entry else "项目负责人"
        if decision=="免验收":
            basis=owner+"免验收。"+reason
        elif decision=="通过":
            basis=f"{owner}确认 {name} 会话结果（{cjob.get('推理强度','')}）。"+(reason or item["结论"][:180])
        else:
            basis=f"{owner}复核 {name} 会话（{decision}）。"+item["结论"]
        if item["风险"]!="无": basis+="。执行回传风险 "+item["风险"]
    elif decision == "免验收":
        require(actor==recipient(data,key) and optional_audit(data,item), "仅所属入口或负责人可对按需、完整回传且尚未派验的轮次免验收")
        reason=patch.get("理由")
        require(valid_text(reason) and reason.isprintable() and "<!--" not in reason,"免验收需填写单行理由")
        proof.update(决定人=actor,理由=reason.strip())
        basis = ("统一入口" if entry else "项目负责人")+"免验收。"+reason.strip()
        if item["风险"]!="无": basis += "。执行回传风险 "+item["风险"]
    elif item["类型"] == "阶段完成" and decision in ("阶段通过","退回","受阻") and "验收轮次" not in patch:
        require(actor==recipient(data,key), "仅所属入口或负责人可办理阶段回传")
        proof.update(决定人=actor,阶段复核=True)
        basis = ("统一入口" if entry else "项目负责人")+f"阶段复核（{decision}）。"+item["结论"]
        if item["风险"]!="无": basis += "。执行回传风险 "+item["风险"]
    elif item["类型"] == "完成" and decision == "退回" and "验收轮次" not in patch:
        require(actor==recipient(data,key), "仅所属入口或负责人可退回未派验轮次")
        reason=patch.get("理由")
        if reason is not None:
            require(valid_text(reason) and reason.isprintable() and "<!--" not in reason,"理由需为非空单行文本")
            reason=reason.strip()
        proof.update(决定人=actor,直退复核=True)
        if reason: proof["理由"]=reason
        basis=("统一入口" if entry else "项目负责人")+"复核退回。"+(reason or item["结论"])
        if item["风险"]!="无": basis+="。执行回传风险 "+item["风险"]
    else:
        require(item["类型"] in ("受阻","异常") and decision=="受阻" and "验收轮次" not in patch, "请先派独立验收，符合按需条件时可决定免验收并填理由")
        basis = item["结论"]+"。"+item["风险"]
    issue=linked_issue(data,key)
    if "协调结果" in patch:
        require(issue and decision in ("通过","免验收") and patch["协调结果"] in ("已落实","未落实"), "仅关联协调单结案时填协调结果=已落实或未落实")
    require(decision!="退回" or "问题" in patch,"退回须给稳定的问题标识")
    if "问题" in patch:
        name=patch["问题"]
        require(decision!="受阻" and valid_text(name) and name==name.strip() and len(name)<=80
                and name.isprintable(),"问题需为稳定短标识，受阻不计失败")
    if decision in ("通过","免验收"):
        require(item["类型"]=="完成" and row["状态"]=="待验收" and row["回传"]=="已收到","本轮不满足结案条件")
        action="archive"
        values=dict(状态="已完成",验收=decision,验收依据=basis,结果=item["结论"])
    else:
        require(decision!="阶段通过" or item["类型"] in ("完成","阶段完成"),"异常或受阻不可判为通过")
        require(valid_text(patch.get("下一步")),"未结案时请提供下一步")
        action="update"
        status={"阶段通过":"待验收","退回":"待派发","受阻":"受阻"}[decision]
        values=dict(状态=status,进度=basis,下一步=patch["下一步"],验收="退回" if decision=="退回" else "待验收")
    mutate(data,action,key,values|pick(patch,"产物"),stamp)
    item.update(决定=decision,复核=dict(patch,决定=decision,依据=basis),核验时间=stamp)
    item.update(验收证据=proof,处理请求=signature(patch))
    if issue and row["状态"]=="已完成":
        item["协调结果"]=patch.get("协调结果","待确认")
        if item["协调结果"]=="已落实":
            parent=record(data,issue["编号"])
            release_issue(data,parent,dict(解除协调=issue["执行轮次"], 进度=f"{key} 已落实。"+item["结论"][:140]),stamp)
    result=dict(编号=key,决定=decision,状态=row["状态"])
    next_hint(data,row,result)
    return result

def next_task(data):
    largest = max((int(r["编号"][2:]) for r in data["记录"] if r["编号"].startswith("T-")), default=0)
    return f"T-{largest+1:03d}"

def boot(data,actor,parent_id,mode,stamp,expected=None,*,root=None):
    import notify
    root = data_root(data,root)
    if not is_hub(actor,root) and not parent_id:
        return dict(role="pending_lead",project_id=expected) if expected else dict(role="worker")
    result=dict(role="lead",project_id=parent_id) if parent_id else dict(role="entry")
    host = host_of_actor(data,actor,root)
    if host=="agy":
        cfg = host_config(host,root)
        params = pick(cfg,"models","default_effort","lead_effort","code_delegate")
        result.update(host=host,enabled_hosts=list(enabled_hosts(root)),agy_params=dict(params,thinking_choices=list(AGY_EFFORTS)))
    pending=inbox(data,destination=actor,root=root) if mode!="take" else []
    unresolved=[i for i in pending if i["通知"]=="已领取"]
    if mode:
        result["new_taken"]=inbox(data,stamp,actor,root)
        if mode=="take": return result
        result["pending_inbox"]=unresolved
    elif pending:
        result["inbox_counts"]=dict(未领取=len(pending)-len(unresolved),已领取未决=len(unresolved))
    result.update(worker_params=worker_params(root),next_id=next_task(data))
    if host=="codex":
        result.update(codex_params=codex_params(root),lead_params=lead_params(root))
    if parent_id:
        parent=record(data,parent_id)
        summary=project(data,parent_id,stamp) if parent_id in data.get("项目",{}) else dict(
            原计划="未登记",未结案=[brief(r,0) for r in unfinished(data,parent_id)])
        summary.update(状态=parent["状态"],下一步=parent["下一步"])
        return dict(result,project_brief=summary,协调中=issue_summary(data,parent_id))
    result.update(projects=[],tasks=[])
    for row in data["记录"]:
        key=row["编号"]
        if not key.startswith("T-") or row["状态"] in CLOSED or recipient(data,key,root)!=actor:
            continue
        view=brief(row,0)
        if key in data.get("统筹",{}):
            sid=data["统筹"][key]["threadId"]
            view.update(负责人=sid,协调中=issue_summary(data,key),积压复查=notify.backlog(data,sid))
            result["projects"].append(view)
        else:
            result["tasks"].append(view)
    return result

def report(data, action, key, full=False, all_rows=False):
    if action=="project": return project(data,key,now())
    if action=="find":
        rows=sorted(data["记录"],key=ordering)
        if key:
            return [(r["编号"],r["名称"],r["状态"]) for r in rows
                    if key.casefold() in " ".join(r[k] for k in ("编号","名称","目标","来源")).casefold()]
        if all_rows:
            return [(r["编号"],r["名称"],r["状态"]) for r in rows]
        destination=identity() if project_for(data,identity()) or is_hub(identity(),data_root(data)) else codex_hub(data_root(data))
        return [(r["编号"],r["名称"],r["状态"]) for r in rows
                if r["状态"] not in CLOSED and recipient(data,r["编号"])==destination]
    require(key,"brief 须指定编号，列任务请用 find 或 boot")
    counts,returns=rounds(data),rework(data)
    row=record(data,key)
    info=(dict(row) | (dict(累计派发=counts[key]) if counts.get(key) else {}) | (returns.get(key) or {})) if full else brief(row,counts.get(key),returns.get(key))
    if not full:
        info.update(pick(row,"目标","执行轮次","验收依据"))
    if key in data.get("统筹",{}):
        info.update(负责人=data["统筹"][key]["threadId"],协调中=issue_summary(data,key))
    elif not is_hub(recipient(data,key),data_root(data)):
        info["负责人"]=recipient(data,key)
    item=current(data,row)
    if key.startswith("T-"):
        info["验收策略"]=round_audit_policy(data,key,item["执行委托"]) if (item and item.get("执行委托")) else audit_policy(data,key)
    if full:
        if item: info["本轮"]=item
    elif item:
        summary=info["本轮"]=receipt_view(data,row,item)
        if reason:=item.get("验收证据",{}).get("理由"): summary["免验收理由"]=reason
        for layer in (info,summary,summary.get("独立验收",{})):
            for k,v in layer.items():
                if isinstance(v,str) and len(v)>140: layer[k]=v[:139]+"…"
        info["详情"]=f"taskboard brief {key} --full"
    next_hint(data,row,info)
    return info
