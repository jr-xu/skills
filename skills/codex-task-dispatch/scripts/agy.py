"""Antigravity conversations, local transcripts and durable Sidecar delivery."""
from contextlib import contextmanager
from functools import partial
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import time
import urllib.parse
import urllib.request
import uuid

import board
import store
from store import require

BACKEND = "agy"
EFFORTS = board.AGY_EFFORTS
STARTUP_GRACE_SECONDS = 30
OUTBOX_DISPATCH_GRACE_SECONDS = 60
MAX_TRANSCRIPT_LINE_BYTES = 4 * 1024 * 1024
_BG_TASK_START = re.compile(r"Tool is running as a background task with task id:\s*(" + store.UUID + r"/task-\d+)")
_BG_TASK_CRON = re.compile(r"(?m)^Task Description:\s*Cron:")
_BG_TASK_DONE = re.compile(r'Task id "(' + store.UUID + r'/task-\d+)" (?:finished|failed|was canceled) with result:')
_BG_TASK_CANCEL = re.compile(r'Task "(' + store.UUID + r'/task-\d+)" (?:cancelled\.|is not running \(status: DONE\))')
FIELDS = {"agy": {"工作区", "推理强度", "本轮", "范围", "输入", "验收", "继承", "复用", "项目ID"},
          "lead": {"工作区", "本轮", "范围", "输入", "验收", "项目ID"}}


class DispatchUncertainError(ValueError):
    """The service may have started a conversation. Never retry blindly."""


def load_config(root=None):
    return board.host_config(BACKEND, root)


def _uuid(value):
    return isinstance(value, str) and re.fullmatch(store.UUID, value)


@contextmanager
def _directory(base, *parts, create=False):
    """Anchor every descendant lookup to an open directory, including logs and ack."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(base, flags)
    try:
        for name in parts:
            if create:
                try:
                    os.mkdir(name, 0o700, dir_fd=fd)
                except FileExistsError:
                    pass
            child = os.open(name, flags, dir_fd=fd)
            os.close(fd)
            fd = child
            if create:
                require(os.fstat(fd).st_uid == os.geteuid(), "AGY 投递目录所有者不符")
                os.fchmod(fd, 0o700)
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _file(folder, name, *, create=False):
    flags = os.O_NOFOLLOW | os.O_NONBLOCK | (os.O_RDWR | os.O_CREAT if create else os.O_RDONLY)
    fd = os.open(name, flags, 0o600, dir_fd=folder)
    with os.fdopen(fd, "r+b" if create else "rb") as stream:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid(), "AGY 文件类型或所有者不符")
        yield stream


def match_project_id(workspace, cfg):
    path = Path(workspace).expanduser().resolve()
    best, depth = None, -1
    try:
        with _directory(cfg["config_dir"], "projects") as folder:
            for name in sorted(os.listdir(folder)):
                if not name.endswith(".json"):
                    continue
                try:
                    with _file(folder, name) as f:
                        project = json.load(f)
                    if not isinstance(project, dict) or not store.valid_text(project.get("id")):
                        continue
                    resources = project.get("projectResources", {}).get("resources", [])
                    for resource in resources:
                        git = resource.get("gitFolder") if isinstance(resource, dict) else None
                        uri = git.get("folderUri") if isinstance(git, dict) else None
                        if not isinstance(uri, str):
                            continue
                        prefix = Path(urllib.parse.unquote(uri.removeprefix("file://")))
                        if not prefix.is_absolute():
                            continue
                        prefix = prefix.resolve()
                        if path.is_relative_to(prefix) and len(prefix.parts) > depth:
                            best, depth = project["id"], len(prefix.parts)
                except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
                    continue
    except OSError:
        pass
    return best


def transcript_paths(conv_id, cfg):
    require(_uuid(conv_id), "需要 AGY 会话 UUID")
    logs = Path(cfg["app_data_dir"]) / "brain" / conv_id / ".system_generated" / "logs"
    return logs / "transcript.jsonl", logs / "transcript_full.jsonl"


def _steps(conv_id, cfg, info, *, full=False):
    path = transcript_paths(conv_id, cfg)[int(full)]
    base = Path(cfg["app_data_dir"])
    try:
        with _directory(base, *path.parent.relative_to(base).parts) as folder, _file(folder, path.name) as f:
            info["exists"] = True
            while raw := f.readline(MAX_TRANSCRIPT_LINE_BYTES + 1):
                if len(raw) > MAX_TRANSCRIPT_LINE_BYTES:
                    info["incomplete"] = True
                    while raw and not raw.endswith(b"\n"):
                        raw = f.readline(65536)
                    continue
                try:
                    step = json.loads(raw)
                except (ValueError, RecursionError):
                    info["incomplete"] = True
                    continue
                if not isinstance(step, dict) or type(step.get("step_index")) is not int:
                    info["incomplete"] = True
                    continue
                yield step
    except (OSError, ValueError):
        info["incomplete"] = True


def _timestamp(value):
    if isinstance(value, str):
        try:
            when = dt.datetime.fromisoformat(value)
            return (when if when.tzinfo else when.replace(tzinfo=store.TZ)).astimezone(store.TZ)
        except (ValueError, OverflowError):
            pass


def parse_transcript(conv_id, cfg, *, after_step=-1):
    info = dict(exists=False, created_at=None, age_hours=None, incomplete=False,
                started=False, user_step=None, last_step_index=-1, end_step_index=-1,
                last_context=None, last_reply=None, last_activity=None, last_action=None, last_has_tool_calls=False,
                pending_tasks=[], model=None, responses=0, tool_calls=0,
                input_tokens=0, cache_read_tokens=0, output_tokens=0)
    actions = {"GENERIC": "工具调用", "PLANNER_RESPONSE": "模型响应",
               "USER_INPUT": "接收任务", "SYSTEM_MESSAGE": "后台任务回传"}
    pending_tasks = set()
    truncated = None
    for step in _steps(conv_id, cfg, info):
        idx, kind = step["step_index"], step.get("type")
        info["last_step_index"] = max(idx, info["last_step_index"])
        when = _timestamp(step.get("created_at"))
        if when and not info["created_at"]:
            info["created_at"] = when.strftime(store.FMT)
            info["age_hours"] = max(0, (dt.datetime.now(store.TZ) - when).total_seconds() / 3600)
        if idx <= after_step:
            continue
        if kind == "USER_INPUT" and not info["started"]:
            info.update(started=True, user_step=idx)
        if after_step != -1 and not info["started"]:
            continue
        if info["started"] and idx < info["user_step"]:
            continue
        info["end_step_index"] = max(idx, info["end_step_index"])
        if isinstance(kind, str) and kind in actions:
            info["last_action"] = actions[kind]
            info["last_has_tool_calls"] = kind == "PLANNER_RESPONSE" and bool(step.get("tool_calls"))
            if when:
                info["last_activity"] = when.strftime(store.FMT)
        if kind == "USER_INPUT":
            continue
        content_raw = step.get("content")
        if kind == "GENERIC":
            info["tool_calls"] += 1
            if isinstance(content_raw, str):
                if not _BG_TASK_CRON.search(content_raw):
                    for task_id in _BG_TASK_START.findall(content_raw):
                        pending_tasks.add(task_id)
                for task_id in _BG_TASK_CANCEL.findall(content_raw):
                    pending_tasks.discard(task_id)
        elif kind == "SYSTEM_MESSAGE":
            if isinstance(content_raw, str):
                for task_id in _BG_TASK_DONE.findall(content_raw):
                    pending_tasks.discard(task_id)
        if store.valid_text(step.get("model")) and step["model"].isprintable():
            info["model"] = step["model"]
        for field in ("input_tokens", "cache_read_tokens", "output_tokens"):
            count = step.get(field, 0 if field == "cache_read_tokens" else None)
            if type(count) is int and count >= 0:
                info[field] += count
            elif kind == "PLANNER_RESPONSE" or field in step:
                info["incomplete"] = True
        if kind != "PLANNER_RESPONSE":
            continue
        info["responses"] += 1
        inp, cached = step.get("input_tokens"), step.get("cache_read_tokens", 0)
        if type(inp) is int and type(cached) is int and min(inp, cached) >= 0:
            info["last_context"] = inp + cached
        fields = step.get("truncated_fields")
        cut = isinstance(fields, (list, dict)) and "content" in fields
        content = step.get("content")
        if cut or (isinstance(content, str) and content.strip()):
            info["last_reply"] = content if isinstance(content, str) else None
            truncated = idx if cut else None
    if truncated is not None:
        for step in _steps(conv_id, cfg, info, full=True):
            if step["step_index"] == truncated and store.valid_text(step.get("content")):
                info["last_reply"] = step["content"]
                break
        else:
            info["incomplete"] = True
    info["pending_tasks"] = sorted(pending_tasks)
    return info


def usage(info):
    inp, out, cached = info["input_tokens"], info["output_tokens"], info["cache_read_tokens"]
    return dict(响应数=info["responses"], 输入=inp, 输出=out, 缓存写入=0, 缓存读取=cached,
                含缓存总量=inp+out+cached, 部分统计=info["incomplete"])


def ls_request(method, body, *, timeout=20):
    addr = os.getenv("ANTIGRAVITY_LS_ADDRESS")
    csrf = os.getenv("ANTIGRAVITY_CSRF_TOKEN")
    require(addr and csrf, "缺少 ANTIGRAVITY_LS_ADDRESS 或 ANTIGRAVITY_CSRF_TOKEN")
    url = f"http://{addr}/product.v1.ConversationService/{method}"
    request = urllib.request.Request(url, data=store.compact(body), method="POST",
              headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                       "x-antigravity-csrf-token": csrf})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(request, timeout=timeout) as response:
        return json.load(response)


def create_conversation(prompt, *, model, title, project_id=None, tags=None, ls_fn=None):
    body = dict(prompt=[dict(text=prompt)], model=model, title=title)
    if project_id:
        body["projectId"] = project_id
    if tags is not None:
        body["tags"] = tags
    try:
        result = (ls_fn or ls_request)("CreateConversation", body)
        conv_id = result.get("conversation", {}).get("id")
        require(_uuid(conv_id), "AGY 未返回有效会话 UUID")
    except (OSError, ValueError, AttributeError) as exc:
        lookup = f" 请按标签 {', '.join(tags)} 核对会话。" if tags else ""
        raise DispatchUncertainError(f"AGY 未确认创建会话，请核对原请求，勿重复派发。{exc}{lookup}") from exc
    return conv_id


def get_conversation(conv_id, *, ls_fn=None):
    require(_uuid(conv_id), "需要 AGY 会话 UUID")
    result = (ls_fn or ls_request)("GetConversation", {"conversationId": conv_id})
    require(isinstance(result, dict), "AGY 会话状态无效")
    return result.get("conversation", result)


def resolve_wake_model(conv_id, cfg, *, explicit_model=None):
    is_hub = bool(cfg.get("hub_id") and conv_id == cfg["hub_id"])
    for candidate in (explicit_model, cfg.get("hub_model") if is_hub else None):
        if store.valid_text(candidate) and candidate.isprintable():
            return candidate.strip()
    model = None
    for step in _steps(conv_id, cfg, {}):
        if step.get("type") != "PLANNER_RESPONSE":
            continue
        candidate = step.get("model")
        if store.valid_text(candidate) and candidate.isprintable():
            model = candidate.strip()
    return model


def deliver_agy_message(recipient_id, content, *, model=None, title=None, as_user=True, bin_path=None, cfg=None):
    require(_uuid(recipient_id) and store.valid_text(content), "需要 AGY 收件会话 UUID 和正文")
    program = bin_path or shutil.which("agentapi") or Path((cfg or load_config())["app_data_dir"]) / "bin/agentapi"
    args = [str(program), "send-message"]
    if title:
        args.extend(["--title", title])
    if as_user:
        args.append("--as-user")
        if model:
            args.append(f"--model={model}")
    try:
        proc = subprocess.run([*args, recipient_id, content], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError(f"agentapi 投递未确认（{type(exc).__name__}）") from exc
    require(proc.returncode == 0, f"agentapi 投递失败（退出码 {proc.returncode}）")
    return (proc.stdout or "").strip() or str(uuid.uuid4())


def _private_json(folder, name, value):
    temp = "." + str(uuid.uuid4())
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=folder)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(store.compact(value))
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp, name, src_dir_fd=folder, dst_dir_fd=folder)
    finally:
        try:
            os.unlink(temp, dir_fd=folder)
        except FileNotFoundError:
            pass


def enqueue_outbox(root, kind, payload):
    require(kind in ("agy_resume", "ding_message") and isinstance(payload, dict), "AGY 投递类型或内容无效")
    item_id = str(uuid.uuid4())
    entry = dict(payload, id=item_id, kind=kind, created_at=store.now())
    with _directory(root, "agy_outbox", create=True) as folder:
        _private_json(folder, f"{kind}_{item_id}.json", entry)
    return item_id


def sidecar_heartbeat_age(root, stamp=None):
    try:
        with _directory(root) as folder, _file(folder, store.AGY_HEARTBEAT) as f:
            heartbeat = f.read(128).decode().strip()
        store.check_time(heartbeat)
        return board.seconds(stamp or store.now(), heartbeat)
    except (OSError, ValueError):
        return None


def require_sidecar_fresh(root, max_age=45, stamp=None):
    age = sidecar_heartbeat_age(root, stamp)
    require(age is not None and -max_age <= age <= max_age,
            "AGY Sidecar 心跳缺失或已过期，请先恢复 Sidecar，再续用原会话")


def _resume_state(root, entry, state=None):
    """Check the committed binding before sending and again when committing the result."""
    with _directory(root) as folder, _file(folder, ".lock", create=True) as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        with _file(folder, store.STATE) as f:
            data = store.parse(f.read())
        data["变更"] = store.ChangeBuffer(root, data["变更"])
        item = data.get("调度", {}).get(entry.get("round_id"))
        job = (item or {}).get("AGY委托")
        if (not job or job.get("结束") or job.get("投递状态") != "待Sidecar投递"
                or job["会话"] != entry["recipient_id"] or job.get("outbox_id", entry["id"]) != entry["id"]):
            return False
        row = board.record(data, item["编号"])
        if board.current(data, row) is not item:
            return False
        if not state and row["状态"] == "取消中":
            state = "投递失败"
        if state:
            job["投递状态"] = state
            if state == "已派发":
                job["实际投递时间"] = entry["delivered_at"]
            store.save(root, data)
        return not state


def _json_files(folder):
    files = []
    for name in os.listdir(folder):
        if name.startswith(".") or not name.endswith(".json"):
            continue
        try:
            st = os.stat(name, dir_fd=folder, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(st.st_mode) and st.st_uid == os.geteuid():
            files.append((st.st_mtime, name))
    return sorted(files)


def _drain_one(root, folder, ack, name, deliver_fn, cfg):
    with _file(folder, name) as f:
        entry = store.parse(f.read())
    require(isinstance(entry, dict), "AGY 投递记录无效")
    kind, item_id = entry.get("kind"), entry.get("id")
    require(kind in ("agy_resume", "ding_message") and _uuid(item_id) and name == f"{kind}_{item_id}.json",
            "AGY 投递标识不匹配")
    resume = kind == "agy_resume"
    recipient = entry.get("recipient_id") or entry.get("conv_id") or entry.get("conversation_id")
    content = entry.get("content") or entry.get("prompt") or entry.get("message")
    require(_uuid(recipient) and store.valid_text(content), "AGY 投递会话或正文无效")
    entry["recipient_id"] = recipient
    if resume and not _resume_state(root, entry):
        os.unlink(name, dir_fd=folder)
        return
    # Keep ambiguous sends reserved across crashes. A recorded success needs only local commit.
    if entry.get("sending"):
        return
    if not entry.get("delivered_at") and entry.get("attempts", 0) < 3:
        _private_json(folder, name, dict(entry, sending=True))
        try:
            options = dict(as_user=True)
            if resume:
                options.update(model=entry.get("model") or resolve_wake_model(recipient, cfg))
            else:
                model = resolve_wake_model(recipient, cfg, explicit_model=entry.get("model"))
                if model:
                    options["model"] = model
            deliver_fn(recipient, content, **options)
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
            entry["attempts"] = entry.get("attempts", 0) + 1
        else:
            entry["delivered_at"] = store.now()
        _private_json(folder, name, entry)
    if not entry.get("delivered_at"):
        if entry["attempts"] < 3:
            return
        if resume:
            _resume_state(root, entry, "投递失败")
        else:
            _private_json(ack, item_id + ".json", dict(id=item_id, ok=False, failed_at=store.now()))
    elif resume:
        _resume_state(root, entry, "已派发")
    else:
        _private_json(ack, item_id + ".json", dict(id=item_id, ok=True, delivered_at=entry["delivered_at"]))
    os.unlink(name, dir_fd=folder)


def drain_outbox(root, *, cfg=None, deliver_fn=None):
    root = Path(root)
    cfg = cfg or load_config(root)
    if deliver_fn is None:
        deliver_fn = partial(deliver_agy_message, cfg=cfg)
    with _directory(root, "agy_outbox", create=True) as folder:
        try:
            fcntl.flock(folder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        with _directory(root, "agy_outbox", "ack", create=True) as ack:
            for mtime, name in _json_files(ack):
                if time.time() - mtime > 3600:
                    os.unlink(name, dir_fd=ack)
            for _, name in _json_files(folder):
                try:
                    _drain_one(root, folder, ack, name, deliver_fn, cfg)
                except (OSError, ValueError, RecursionError) as exc:
                    print(f"AGY 投递记录待核 {name}（{type(exc).__name__}）", file=sys.stderr)


def agy_busy_with(data, sid, exclude_key=None):
    for row in data["记录"]:
        if row["编号"] == exclude_key or row["状态"] not in ("已派发", "进行中", "取消中"):
            continue
        job = (board.current(data, row) or {}).get("AGY委托", {})
        if job.get("会话") == sid and not job.get("结束"):
            return row["编号"]


def _run_state(result):
    if isinstance(result, str):
        return result
    if isinstance(result, dict):
        conv = result.get("conversation", result)
        if isinstance(conv, dict):
            state = conv.get("state")
            if isinstance(state, dict):
                state = state.get("runState") or state.get("run_state")
            value = state or conv.get("runState") or conv.get("run_state")
            return value if isinstance(value, str) else None


def probe_conversations_unlocked(root, conv_ids, *, cfg=None, ls_fn=None):
    statuses = {}
    for sid in dict.fromkeys(conv_ids):
        try:
            statuses[sid] = _run_state(get_conversation(sid, ls_fn=ls_fn))
        except (OSError, ValueError):
            statuses[sid] = None
    return statuses


def session_advice(data, row, options, actor, cfg, *, ls_fn=None):
    key = row["编号"]
    inherit = options.get("继承")
    if inherit:
        store.check_id(inherit)
        require(inherit.startswith("T-") and inherit != key and inherit not in data.get("统筹", {})
                and board.recipient(data, inherit) == actor, "继承来源须为同责任范围的其他非项目总单任务编号")
    source = inherit or key
    history = [i for i in data.get("调度", {}).values() if i.get("AGY委托")]
    prior = next((i for i in reversed(history) if i["编号"] == source), None)
    if not prior:
        advice = dict(session_action="create_new", session_reason="无可复用的 AGY 会话，新开独立会话")
        if inherit:
            advice["_handoff"] = board._handoff_summary(data, source, None)
        return advice
    sid = prior["AGY委托"]["会话"]
    rounds = [i for i in history if i["AGY委托"]["会话"] == sid]
    tasks = {i["编号"] for i in rounds}
    limits = cfg["reuse"]
    health = parse_transcript(sid, cfg)
    reasons = []
    if options.get("复用") is False:
        reasons.append("已指定不复用")
    if busy := agy_busy_with(data, sid, exclude_key=key):
        reasons.append(f"AGY 会话正被在途任务 {busy} 占用")
    if len(rounds) >= limits["max_rounds"]:
        reasons.append(f"会话已累计 {len(rounds)} 轮")
    limit = limits["inherit_max_context" if inherit else "max_context"]
    if (health["last_context"] or 0) >= limit:
        reasons.append(f"最近上下文已达 {health['last_context']:,}（≥{limit:,}）")
    if (health["age_hours"] or 0) >= limits["max_age_hours"]:
        reasons.append(f"会话已创建 {health['age_hours']:.1f} 小时")
    if inherit and len(tasks) >= limits["max_tasks"]:
        reasons.append(f"会话已跨 {len(tasks)} 个任务")
    if not reasons and (ls_fn or os.getenv("ANTIGRAVITY_LS_ADDRESS")):
        state = _run_state(get_conversation(sid, ls_fn=ls_fn))
        if state and state != "RUN_STATE_IDLE":
            reasons.append("AGY 会话当前仍在执行中")
    if not reasons and health.get("pending_tasks"):
        reasons.append("AGY 会话仍有运行中的后台任务")
    if reasons:
        return dict(session_action="create_new", session_reason="；".join(reasons),
                    previous_threadId=sid, _handoff=board._handoff_summary(data, source, prior))
    return dict(session_action="resume", threadId=sid, session_reason=f"沿用 AGY 会话 {sid[:8]}（已用 {len(rounds)} 轮）")


def make_prompt(row, options, *, handoff=None, mode="agy", cfg=None):
    cfg = cfg or load_config()
    key = row["编号"]
    lines = [f"{key} {row['名称']}", "目标　" + row["目标"]]
    if row.get("验收依据"):
        lines.append("交付标准　" + row["验收依据"])
    lines.extend(k + "　" + options[k] for k in ("本轮", "范围", "输入", "验收", "工作区") if k in options)
    if handoff:
        lines.append("上轮交接（仅供定位，勿重复已完成步骤）　" + json.dumps(handoff, ensure_ascii=False))
    if mode == "lead":
        lines.extend([
            f"按 agy-task-dispatch 技能执行 taskboard boot --resume --expect-project {key}，核对负责人身份和项目编号。",
            "作为 AGY 项目负责人，负责拆单、制定标准与汇总交付。将重型执行和独立验收分别交给 taskboard worker 和 taskboard audit（gemini-subagent），使用不同会话。",
            "仅同一子任务的 worker 连续至少 2 轮卡壳时才可用 taskboard agy 破局。不得另设负责人，最终用 taskboard submit 交付。",
            "宿主实渲或核查已证实阻断时直接 resolve 退回，无需先派独验。宿主交付已附完整校验时勿单派只读对账 worker。需求追加先暂停旧版终验，待前置子单结案或取消后再派终验。",
            "派发后立即结束当前回合，等后台通知，严禁轮询或原地等待。",
        ])
    else:
        if cfg["code_delegate"] == "codex":
            lines.extend([
                "调研、分析、文档、钉钉、邮件、日历和综合整理等非代码任务由本 AGY 会话直接完成。",
                "常规代码修改、构建和测试通过 ~/.agents/skills/codex-phased-delivery/scripts/codex_handoff.py 轻量单次调用 Codex（codex app-server --stdio），默认推理强度为 medium，仅判断问题特别难时才主动上调（high/xhigh/max），无需 staging 或 clone。微小配置和几行调整可直接完成。本会话须核实 diff 和测试结果。",
                "仅多阶段并行变更或修改正在运行的服务及其现场状态时用完整 codex-phased-delivery（隔离 staging、分波 waves、原子部署），默认推理强度同样为 medium，仅难题主动上调。",
            ])
        else:
            lines.append("所有代码、构建、测试及非代码工作均由本 AGY 会话直接完成，禁止委托给 Codex。")
        lines.append(
            "若本任务包含特别耗 Token 的子工作（如大仓库/多文件源码深读与审查、长文或日志综合分析、大范围研究对比、多轮复核等），自动按 gemini-subagent 技能路由给 gemini-subagent（MCP 或 CLI）执行并由本会话核验汇总；若源码不在 VM 共享挂载内且可脱敏独立分析，不放宽 VM 挂载，可仅将纯源码/文档（git clone --no-hardlinks 或只拷贝纯代码文件，严禁带入 .env/密钥/凭据/运行态库）暂存到已挂载共享目录（由 get_subagent_health/vm-doctor 返回的 effective_dispatch_roots）下的临时目录交由 gemini-subagent 分析，结束后务必删除临时目录。简单查询、微小改动、交互调试或依赖宿主本地工具/凭据/SSH/浏览器/钉钉/邮件/日历的操作直接本地完成。"
        )
        lines.append("遵守原授权和工作区边界。严禁操作 taskboard 修改看板、用 agentapi 通知入口或另设项目负责人。最终回复给出结论、关键证据、路径及剩余风险。")
    return "\n".join(lines)


def _validate_options(mode, patch):
    require(isinstance(patch, dict) and patch.keys() <= FIELDS[mode], "AGY 委托字段不符")
    require(type(patch.get("复用", False)) is bool and all(
        store.valid_text(v) and v.isprintable() and "<!--" not in v for k, v in patch.items() if k != "复用"),
        "委托字段应为非空单行文本，复用应为布尔值")


def _project_id(patch, cfg):
    return patch.get("项目ID") or (match_project_id(patch["工作区"], cfg) if patch.get("工作区") else None)


def dispatch_agy(root, data, row, patch, stamp, *, cfg=None, ls_fn=None):
    cfg = cfg or load_config(root)
    actor, key = board.identity(), row["编号"]
    require(cfg["enabled"], "agy 宿主已禁用")
    require(actor and actor == board.recipient(data, key, root) and key.startswith("T-")
            and key not in data.get("统筹", {}) and key not in data.get("项目", {}), "仅所属入口或负责人可派发 AGY 任务")
    _validate_options("agy", patch)
    board.authorize_actor(data, "agy", key, patch, actor, root)
    require(row["状态"] not in store.CLOSED and row["状态"] != "取消中", "归档或取消中任务不可委托")
    current = board.current(data, row)
    require(not current or current.get("决定"), "已有在途或未决轮次，请先等待结束或 resolve")
    require(not row["执行轮次"] or current or row["回传"] in ("已收到", "无需回传"), "原委托尚未核清")
    project = board.project_for(data, actor)
    if project:
        require(board.cfuse_stalls(data, key) >= 2, "项目子任务须先经至少 2 轮 worker 未收敛，才可委托 AGY")
    effort = patch.get("推理强度", cfg["default_effort"])
    require(effort in EFFORTS, "AGY 推理强度须为 low、medium、high、xhigh 或 max")
    model = cfg["models"][effort]
    advice = session_advice(data, row, patch, actor, cfg, ls_fn=ls_fn)
    prompt = make_prompt(row, patch, handoff=advice.get("_handoff"), cfg=cfg)
    tid = str(uuid.uuid4())
    reuse = advice["session_action"] == "resume"
    job = dict(通道=BACKEND, 轮次=tid, 登记=stamp, 模型=model, 推理强度=effort, 复用=reuse,
               会话策略=advice["session_reason"], **board.pick(patch, "工作区", "继承"))
    if reuse:
        sid = advice["threadId"]
        require_sidecar_fresh(root, stamp=stamp)
        anchor = parse_transcript(sid, cfg)["last_step_index"]
        # A missing or rolled-back log would make an older reply look like the new turn.
        last_end = max((i["AGY委托"].get("end_step_index", 0) for i in data["调度"].values()
                        if i.get("AGY委托", {}).get("会话") == sid), default=0)
        require(anchor >= last_end, "AGY 原会话日志缺失或被截断，无法确定续用起点，请核实 transcript.jsonl")
        job.update(anchor_step=anchor, 投递状态="待Sidecar投递")
    else:
        project_id = _project_id(patch, cfg)
        sid = create_conversation(prompt, model=model, title=f"{key} {row['名称']}",
                                  project_id=project_id, tags=["taskboard", f"task:{key}", f"round:{tid[:8]}"],
                                  ls_fn=ls_fn)
        job.update(anchor_step=-1, 投递状态="已派发", 项目ID=project_id)
    require(not board.is_hub(sid, root) and not board.project_for(data, sid)
            and not agy_busy_with(data, sid, exclude_key=key), "AGY 执行会话须独立且空闲")
    job["会话"] = sid
    if project:
        board.resume_work(data, board.record(data, project), stamp)
    board.mutate(data, "update", key, dict(来源会话=sid, 执行轮次=tid, 状态="进行中",
                 开始时间=row["开始时间"] or stamp, 检查方式="轮次", 回传="待回传", 验收="待验收",
                 进度=f"AGY 会话执行中（{effort}）", 下一步="等待 AGY 会话完成并收取结果"), stamp)
    data.setdefault("调度", {})[tid] = dict(编号=key, 来源会话=sid, 执行轮次=tid, 登记=stamp, AGY委托=job)
    if reuse:
        job["outbox_id"] = enqueue_outbox(root, "agy_resume", dict(
            recipient_id=sid, round_id=tid, content=prompt, model=model))
    return dict(编号=key, 通道=BACKEND, 会话=sid, 轮次=tid, 模型=model, 推理强度=effort, 复用=reuse,
                投递状态=job["投递状态"], session_action=advice["session_action"], session_reason=advice["session_reason"])


def dispatch_lead(root, data, row, patch, stamp, *, cfg=None, ls_fn=None):
    cfg = cfg or load_config(root)
    actor, key = board.identity(), row["编号"]
    require(actor and actor == board.agy_hub(root) and cfg["enabled"], "仅已启用的 AGY 入口可委托项目负责人")
    require(isinstance(patch, dict), "需要负责人委托参数")
    board.authorize_actor(data, "lead", key, patch, actor, root)
    if set(patch) == {"threadId", "turnId"}:
        receipt = patch
    else:
        _validate_options("lead", patch)
        require(key not in data.get("统筹", {}), "本项目已有负责人，请续用原会话")
        board.lead_children(data, row, actor, root)
        sid = create_conversation(make_prompt(row, patch, mode="lead", cfg=cfg),
                                  model=cfg["models"][cfg["lead_effort"]], title=f"{key} 负责人 {row['名称']}",
                                  project_id=_project_id(patch, cfg), tags=["taskboard", f"project:{key}", "role:lead"],
                                  ls_fn=ls_fn)
        receipt = dict(threadId=sid, turnId=str(uuid.uuid4()))
    changed = board.register(data, row, receipt, stamp, None, root=root)
    return dict(编号=key, 通道=BACKEND, host=BACKEND, 重复=not changed, **receipt)


def poll_agy(data, row, stamp, status_map, *, cfg=None):
    item = board.current(data, row)
    job = (item or {}).get("AGY委托")
    if not job or job.get("结束"):
        return False
    sid, tid = job["会话"], job["轮次"]
    state = _run_state((status_map or {}).get(sid))
    delivery = job.get("投递状态")
    age = board.seconds(stamp, job.get("实际投递时间") or job["登记"])
    failure = None
    if delivery == "投递失败":
        failure = "Sidecar 投递失败"
    elif delivery == "待Sidecar投递":
        if age < OUTBOX_DISPATCH_GRACE_SECONDS:
            return False
        failure = "Sidecar 超时未确认投递"
    elif state != "RUN_STATE_IDLE":
        return False
    if not failure:
        info = parse_transcript(sid, cfg or load_config(board.data_root(data)), after_step=job.get("anchor_step", -1))
        if age < STARTUP_GRACE_SECONDS and (not info["started"] or not info["responses"]):
            return False
        if info["pending_tasks"]:
            return False
        if (info["last_action"] == "后台任务回传" and info["last_activity"]
                and board.seconds(stamp, info["last_activity"]) < STARTUP_GRACE_SECONDS):
            return False
        if not info["started"]:
            failure = "未找到本轮 USER_INPUT"
        else:
            job.update(end_step_index=info["end_step_index"], 工具次数=info["tool_calls"], 用量=usage(info),
                       最终上下文=info["last_context"])
    evidence = f"AGY 会话 {sid} 轮次 {tid}"
    if failure:
        state, progress, receipt = "已中断", "AGY 会话轮次中断", "回传失败"
        report = dict(类型="异常", 结论=f"{failure}，用 read_file 核对 transcript.jsonl，禁止盲重派",
                      证据=evidence, 风险="原轮次执行情况待核")
    else:
        reply = re.sub(r"[\r\n\t\u2028\u2029]+", " ", (info["last_reply"] or "").replace("\x00", "")).replace("<!--", "< !--").strip()
        receipt = "待回传"
        if reply:
            state, progress = "待验收", "已收取 AGY 会话回复，等待领取"
            summary = reply[:1200] + ("…" if len(reply) > 1200 else "")
            report = dict(类型="完成", 结论=summary, 证据=evidence, 风险="无")
        else:
            state, progress = "受阻", "AGY 会话未返回正文"
            report = dict(类型="受阻", 结论="AGY 会话缺少正文，用 read_file 核对 transcript.jsonl",
                          证据=evidence, 风险="缺少末条正文")
    job.update(结束=stamp, 终态事件=failure or "RUN_STATE_IDLE")
    item.update(report, 收取=stamp, 通知="待合并")
    item["收件快照"] = board.compare(item)
    owner = "统一入口" if board.is_hub(board.recipient(data, row["编号"]), board.data_root(data)) else "项目负责人"
    row.update(状态=state, 验收="待验收", 回传=receipt, 进度=progress, 最近活动=stamp,
               下一步=f"{owner}领取结果并决定结案或续办", 检查记录="脚本收件：AGY " + report["类型"])
    return True
