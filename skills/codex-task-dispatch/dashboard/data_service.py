"""Read committed TaskBoard snapshots without invoking the CLI or its recovery path."""
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, ExitStack
from copy import deepcopy
from datetime import datetime
import fcntl
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
from threading import Lock
from time import monotonic

import agy
import board
import cfuse
import notify
import observe
import store
import subagent
import worker_budget as budget


LOG_FILES = ("limits.json", "result.json", "runner.log", "stderr.log", "stdout.log",
             "stderr.empty.log", "stdout.empty.log", "stderr.interrupted.log", "stdout.interrupted.log")
SUBAGENT_LOG_FILES = subagent.LOG_FILES
TASK_FIELDS = "编号 名称 状态 健康 来源 开始时间 最近活动 结束时间 归档时间 目标 进度 结果 回传 验收 下一步 检查方式".split()
SORT_FIELDS = {"recent": "最近活动", "start": "开始时间", "end": "结束时间", "archive": "归档时间",
               "id": "编号", "name": "名称", "status": "状态", "rounds": "round_count",
               "rework": "rework_count", "active_duration": "active_duration_sec",
               "total_span": "total_span_sec"}
DURATION_SORTS = ("active_duration", "total_span")


def _parse_ts(value):
    if not isinstance(value, str) or not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    return dt.replace(tzinfo=store.TZ) if dt.tzinfo is None else dt.astimezone(store.TZ)


def _merge_duration_sec(intervals):
    """Merge overlapping [start, end] intervals and return non-overlapping active seconds."""
    valid = sorted((s, max(s, e)) for s, e in intervals if s is not None and e is not None)
    if not valid:
        return None
    cur_s, cur_e = valid[0]
    total = 0.0
    for s, e in valid[1:]:
        if s <= cur_e:
            if e > cur_e:
                cur_e = e
        else:
            total += (cur_e - cur_s).total_seconds()
            cur_s, cur_e = s, e
    total += (cur_e - cur_s).total_seconds()
    return int(round(total))


def _dispatch_jobs(item):
    if cjob := item.get("Codex委托"):
        yield "codex", cjob
    if ajob := item.get("AGY委托"):
        yield "agy", ajob
    if wjob := item.get("执行委托"):
        yield "worker", wjob
    for audit in item.get("验收委托") or ():
        if audit:
            yield "audit", audit


def _stat(path):
    try:
        s = path.stat(follow_symlinks=False)
    except FileNotFoundError:
        return None
    return s.st_dev, s.st_ino, s.st_mtime_ns, s.st_size


@contextmanager
def _shared_lock(root):
    try:
        lock = (root / ".lock").open("rb")
    except FileNotFoundError:
        yield
    else:
        with lock:
            fcntl.flock(lock, fcntl.LOCK_SH)
            yield


@contextmanager
def open_regular(base, *parts):
    """Pin each directory while opening its child. Never follow a swapped symlink."""
    if not parts or any(p in ("", ".", "..") or "/" in p or "\\" in p or "\0" in p for p in parts):
        raise PermissionError("非法路径")
    path = base.joinpath(*parts)
    with ExitStack() as stack:
        parent = None
        flags = os.O_RDONLY | os.O_NOFOLLOW
        try:
            if base.is_symlink() or not path.resolve().is_relative_to(base.resolve()):
                raise PermissionError("路径越界")
            for directory in (base, *parts[:-1]):
                parent = os.open(directory, flags | os.O_DIRECTORY, dir_fd=parent)
                stack.callback(os.close, parent)
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
            stack.callback(os.close, fd)
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise PermissionError("仅允许普通文件")
            stream = stack.enter_context(os.fdopen(fd, "rb", closefd=False))
        except FileNotFoundError:
            raise KeyError(parts[-1]) from None
        except (OSError, RuntimeError) as exc:
            raise PermissionError("无法安全打开文件") from exc
        yield stream


def _available(root, request):
    if not request or not re.fullmatch(store.UUID, request):
        return []
    found = []
    for subdir, names in (("subagent", SUBAGENT_LOG_FILES), ("cfuse", LOG_FILES)):
        folder = root / subdir / request
        if folder.parent.is_symlink() or folder.is_symlink():
            continue
        for name in names:
            if name not in found and not (folder / name).is_symlink() and (folder / name).is_file():
                found.append(name)
    return found


def _load(root):
    data = store.parse((root / store.STATE).read_bytes())
    data["变更"] = store.ChangeBuffer(root, data["变更"])
    end = data.get("变更字节", 0)
    store.require(type(end) is int and end >= 0, "变更日志位置无效")
    raw = b""
    if end:
        # Unbuffered reads also exclude speculative read-ahead past the commit.
        with (root / store.CHANGELOG).open("rb", buffering=0) as stream:
            raw = stream.read(end)
        store.require(len(raw) == end, "变更日志被截断")
    return data, raw


def _changes(data, raw):
    entries = store.ChangeBuffer(data["变更"].root)
    for line in raw.splitlines():
        item = json.loads(line, object_pairs_hook=store.unique)
        store.require(isinstance(item, dict) and isinstance(item.get("编号"), str), "变更日志缺少编号")
        entries.append(item)
    entries.extend(data["变更"])
    return entries


def _commands(key, project=None):
    commands = dict(brief=f"taskboard brief {key}", brief_full=f"taskboard brief {key} --full",
                    history=f"taskboard history {key}", show=f"taskboard show {key}")
    if key.startswith("T-"):
        commands["running"] = f"taskboard running {key} --json"
    if project:
        commands["project"] = f"taskboard project {project}"
    return commands


def _artifact(base, raw):
    link = re.fullmatch(r"\[(.*?)\]\((.+)\)", raw)
    label, target = link.groups() if link else (raw, raw)
    path, exists = None, False
    if not re.match(r"^[a-zA-Z][\w+.-]*://", target):
        try:
            path = (base / target).resolve()
            exists = path.exists()
        except (OSError, RuntimeError, ValueError):
            pass
    return dict(raw=raw, label=label, target=target, resolved_path=str(path) if path else None, exists=exists)


def _ratio(value, limit):
    return value / limit if value is not None and limit else None


def _usage(counts):
    result = {k: counts.get(k, 0) for k in budget.METRICS}
    size = budget.input_size(result.values())
    return dict(result, total_with_cache=sum(result.values()),
                cache_hit_rate=_ratio(result["cache_read_input_tokens"], size))


def _analytics(data, rows, rework):
    totals, decisions, issues = Counter(), Counter(), Counter()
    errors, warnings = Counter(), Counter()
    recoveries = {key: dict(attempted=0, succeeded=0) for key in ("auto_recovery", "empty_extract")}
    by_level, by_role, by_type = {}, {}, {}
    timeline = {"daily": {}, "hourly": {}}
    rounds = measured = config_errors = 0

    def bucket(group, key):
        return group.setdefault(key, dict(rounds=0, total_with_cache=0, output_tokens=0,
                                          rounds_with_usage=0, budget_warnings=0))

    def count(stamp, field):
        if stamp:
            for unit, length in (("daily", 10), ("hourly", 13)):
                entry = timeline[unit].setdefault(stamp[:length], dict(completed=0, dispatches=0))
                entry[field] += 1

    for level in (*budget.PROFILES, "未知"):
        bucket(by_level, level)
    for role in ("worker", "audit"):
        bucket(by_role, role)
    for key, row in rows.items():
        if key.startswith("T-") and row["状态"] == "已完成":
            count(row.get("结束时间") or row.get("归档时间"), "completed")
    for item in data.get("调度", {}).values():
        if decision := item.get("决定"):
            decisions[decision] += 1
        config_errors += bool(item.get("配置异常"))
        jobs = [item["执行委托"]] if item.get("执行委托") else []
        for job in jobs + item.get("验收委托", []):
            count(job.get("登记") or item.get("登记"), "dispatches")
            if not job.get("结束"):
                continue
            rounds += 1
            usage = job.get("用量") or {}
            values = _usage(usage)
            present = any(k in usage for k in budget.METRICS)
            measured += present
            totals.update({k: values[k] for k in budget.METRICS})
            alerts = job.get("预算提醒") or []
            warnings.update(alerts)
            if kind := job.get("异常类型"):
                errors[kind] += 1
            for field, key in (("自动恢复", "auto_recovery"), ("空正文补抽", "empty_extract")):
                if status := job.get(field):
                    recoveries[key]["attempted"] += 1
                    recoveries[key]["succeeded"] += status == "已回传"
            level = job.get("执行级别")
            for group in (bucket(by_level, level if level in budget.PROFILES else "未知"),
                          bucket(by_role, job["角色"]), bucket(by_type, job.get("本轮类型") or "未知")):
                group["rounds"] += 1
                group["rounds_with_usage"] += present
                group["total_with_cache"] += values["total_with_cache"]
                group["output_tokens"] += values["output_tokens"]
                group["budget_warnings"] += len(alerts)
    for group in by_level.values():
        group["avg_output_tokens"] = _ratio(group["output_tokens"], group["rounds_with_usage"])
    top = []
    for key, info in rework.items():
        issues.update(info["未解决问题"])
        if info["累计退回"]:
            top.append(dict(编号=key, 名称=rows[key]["名称"], rework_count=info["累计退回"]))
    top.sort(key=lambda item: -item["rework_count"])
    return dict(
        token_totals=dict(_usage(totals), rounds_with_usage=measured, total_rounds=rounds),
        by_level=by_level, by_role=by_role, by_round_type=by_type,
        rework=dict(total_reworked_tasks=len(top), total_returns=sum(i["rework_count"] for i in top),
                    top_reworked=top[:10], decision_counts=dict(decisions),
                    unresolved_issue_counts=[dict(issue=k, count=n) for k, n in issues.most_common()]),
        anomalies=dict(by_type=dict(errors), budget_warning_counts=dict(warnings),
                       config_anomalies=config_errors, **recoveries),
        timeline={unit: [dict(time=k, **group[k]) for k in sorted(group)] for unit, group in timeline.items()})


class _Snapshot:
    """All indexes belong to one records.json identity. Publish only after construction."""

    def __init__(self, root, version, config_version, data, raw):
        self.config_version = config_version
        self.version = version
        self.data = data
        self.rows = {r["编号"]: r for r in data["记录"]}
        self.changes = _changes(data, raw)
        # store.all_changes yields the in-memory buffer after the disk prefix.
        # Supply the entire committed history there, without altering data's commit offset.
        view = dict(data, 变更=self.changes, 变更字节=0)
        self.rounds, self.rework = board.rounds(view), board.rework(view)
        self.analytics = _analytics(data, self.rows, self.rework)
        self.leads = data.get("统筹", {})
        self.plans = data.get("项目", {})
        self.dispatches = defaultdict(list)
        for entry in data.get("调度", {}).values():
            self.dispatches[entry["编号"]].append(entry)
        self._index_projects(view)
        self.enabled_hosts = board.enabled_hosts(root)
        self.codex_hub = board.codex_hub(root)
        self.agy_hub = board.agy_hub(root)
        self.actors = []
        if "codex" in self.enabled_hosts:
            self.actors.append((self.codex_hub, "统一入口", None, "codex"))
        if "agy" in self.enabled_hosts and self.agy_hub:
            self.actors.append((self.agy_hub, "AGY 统一入口", None, "agy"))
        for key, lead in self.leads.items():
            host = lead.get("host", "codex")
            if host in self.enabled_hosts and self.rows[key]["状态"] not in store.CLOSED:
                self.actors.append((lead["threadId"], "项目负责人", key, host))
        self.services = [board.pick(row, "编号", "名称", "状态", "健康", "检查方式", "检查记录", "最近活动", "下一步")
                         for k, row in self.rows.items() if k.startswith("S-")]
        self.alerts = self._alerts()
        self._index_timings()
        self._index_tasks()

    def _index_timings(self):
        self.timings = {}
        for key, row in self.rows.items():
            closed = row["状态"] in store.CLOSED
            finished, inflight, channels = [], [], []
            for item in self.dispatches.get(key, ()):
                for channel, job in _dispatch_jobs(item):
                    start_dt = _parse_ts(job.get("登记"))
                    if start_dt is None:
                        continue
                    end_dt = _parse_ts(job.get("结束"))
                    if end_dt is not None:
                        end_dt = max(start_dt, end_dt)
                        finished.append((start_dt, end_dt))
                        channels.append((channel, start_dt, end_dt))
                    elif not closed:
                        inflight.append(start_dt)
                        channels.append((channel, start_dt, None))
            row_start = _parse_ts(row.get("开始时间"))
            row_end = _parse_ts(row.get("结束时间") or row.get("归档时间")) if closed else None
            starts = [dt for dt in (row_start, *(s for s, _ in finished), *inflight) if dt is not None]
            earliest_start = min(starts) if starts else None
            latest_end = max((dt for dt in (row_end, *(e for _, e in finished)) if dt is not None), default=None)
            static_active = _merge_duration_sec(finished) if not inflight else None
            static_span = (int(round((latest_end - earliest_start).total_seconds()))
                           if closed and earliest_start is not None and latest_end is not None
                           and latest_end >= earliest_start else None)
            self.timings[key] = dict(
                closed=closed, finished=finished, inflight=inflight, channels=channels,
                earliest_start=earliest_start, latest_end=latest_end,
                static_active=static_active, static_span=static_span)

    def task_timing(self, key, now_dt):
        info = self.timings[key]
        if info["inflight"]:
            intervals = [*info["finished"], *((s, max(s, now_dt)) for s in info["inflight"])]
            active_sec = _merge_duration_sec(intervals)
        else:
            active_sec = info["static_active"]
        if info["closed"]:
            span_sec = info["static_span"]
        elif info["earliest_start"] is not None:
            end_dt = max(now_dt, info["latest_end"]) if info["latest_end"] is not None else now_dt
            span_sec = max(0, int(round((end_dt - info["earliest_start"]).total_seconds())))
        else:
            span_sec = None
        wait_gap = max(0, span_sec - active_sec) if (active_sec is not None and span_sec is not None) else None
        return dict(
            active_duration_sec=active_sec, total_span_sec=span_sec, wait_gap_sec=wait_gap,
            recorded_rounds=len(info["finished"]) + len(info["inflight"]),
            inflight_rounds=len(info["inflight"]), active_ratio=_ratio(active_sec, span_sec))

    def duration_analytics(self, now_dt):
        by_channel = {ch: dict(rounds=0, total_active_sec=0) for ch in ("codex", "agy", "worker", "audit")}
        measured_tasks = span_tasks = total_active_sec = total_span_sec = total_wait_gap_sec = 0
        gaps = []
        for key, row in self.rows.items():
            if not key.startswith("T-"):
                continue
            info = self.timings[key]
            for ch, start_dt, end_dt in info["channels"]:
                sec = max(0, int(round((max(start_dt, end_dt or now_dt) - start_dt).total_seconds())))
                by_channel[ch]["rounds"] += 1
                by_channel[ch]["total_active_sec"] += sec
            timing = self.task_timing(key, now_dt)
            active_sec, span_sec, wait_gap = (
                timing["active_duration_sec"], timing["total_span_sec"], timing["wait_gap_sec"])
            if active_sec is None:
                continue
            measured_tasks += 1
            total_active_sec += active_sec
            if span_sec is not None:
                span_tasks += 1
                total_span_sec += span_sec
                total_wait_gap_sec += wait_gap
            if wait_gap and wait_gap > 0:
                gaps.append(dict(编号=key, 名称=row["名称"], active_duration_sec=active_sec,
                                 total_span_sec=span_sec, wait_gap_sec=wait_gap))
        for ch_stats in by_channel.values():
            ch_stats["avg_sec"] = _ratio(ch_stats["total_active_sec"], ch_stats["rounds"])
        gaps.sort(key=lambda item: (-item["wait_gap_sec"], -item["total_span_sec"], store.ordering(item)))
        return dict(
            measured_tasks=measured_tasks, total_active_sec=total_active_sec,
            total_span_sec=total_span_sec, total_wait_gap_sec=total_wait_gap_sec,
            avg_active_sec=_ratio(total_active_sec, measured_tasks),
            avg_span_sec=_ratio(total_span_sec, span_tasks),
            active_ratio=_ratio(total_active_sec, total_span_sec),
            by_channel=by_channel, top_wait_gaps=gaps[:10])

    def _index_projects(self, view):
        data = self.data
        self.parents = {}
        self.projects = {}
        self.children = {}
        self.issues = {}
        self.plan_groups = {}
        self.final_audits = set()
        self.coordinations = {}
        for item in data.get("调度", {}).values():
            ticket = item.get("协调单")
            if ticket and item.get("编号") in self.rows:
                self.coordinations[ticket] = item["编号"]
        for key in sorted(self.leads.keys() | self.plans.keys()):
            plan = self.plans.get(key, {})
            members = board.members(data, key)
            base_plan = plan.get("原计划", [])
            children = list(dict.fromkeys(base_plan + plan.get("追加", []) + sorted(members)))
            self.children[key] = children
            if final := plan.get("终验"):
                self.final_audits.add(final)
            base_set = set(base_plan)
            for child in children:
                if key in self.leads or child not in self.parents:
                    self.parents[child] = key
                    self.plan_groups[child] = "原计划" if child in base_set else "追加"
            self.projects[key] = (board.project(view, key, store.now()) if plan
                                  else dict(统筹=board.brief(self.rows[key], self.rounds.get(key)), 原计划="未登记"))
            self.issues[key] = []
            for issue in board.open_issues(data, key):
                ticket = self.rows.get(issue.get("协调单"), {})
                self.issues[key].append(dict(board.pick(issue, "编号", "事项", "协调", "影响", "执行轮次",
                                                      "协调单", "补充数", "收取"),
                                             协调单状态=ticket.get("状态"), 协调单名称=ticket.get("名称")))

    def _child_counts(self, key):
        if key not in self.children:
            return None
        kids = [self.rows[k] for k in self.children[key] if k in self.rows]
        plan = self.plans.get(key, {})
        base = plan.get("原计划", [])
        active = sum(r["状态"] not in store.CLOSED for r in kids)
        done = sum(r["状态"] == "已完成" for r in kids)
        closed = sum(r["状态"] in store.CLOSED for r in kids)
        blocked = sum(r["状态"] == "受阻" for r in kids)
        pending_audit = sum(r["状态"] == "待验收" for r in kids)
        plan_done = sum(self.rows[k]["状态"] == "已完成" for k in base if k in self.rows)
        return dict(total=len(kids), active=active, closed=closed, done=done, blocked=blocked,
                    pending_audit=pending_audit, plan_total=len(base), plan_done=plan_done,
                    extra_total=max(0, len(kids) - len(base)))

    def _index_tasks(self):
        data = self.data
        notices = {i["编号"]: i["通知"] for i in self.alerts["pending_inbox"]}
        self.jobs = {}
        self.codex_jobs = {}
        self.agy_jobs = {}
        self.tasks = {}
        for key, row in self.rows.items():
            item = board.current(data, row) or {}
            job = cfuse.job_for(item) or {}
            cjob = item.get("Codex委托") or {}
            ajob = item.get("AGY委托") or {}
            if (row["状态"] not in store.CLOSED and not job.get("结束")
                    and re.fullmatch(store.UUID, job.get("请求") or "")):
                self.jobs[key] = job
            elif row["状态"] not in store.CLOSED and cjob and not cjob.get("结束"):
                self.codex_jobs[key] = cjob
            if row["状态"] not in store.CLOSED and ajob and not ajob.get("结束"):
                self.agy_jobs[key] = ajob
            policy = board.round_audit_policy(data, key, item.get("执行委托", {})) if key.startswith("T-") else None
            info = self.rework.get(key, {})
            commands = _commands(key)
            coord = self.coordinations.get(key)
            group = self.plan_groups.get(key) or ("协调单" if coord else None)
            current_role = job.get("角色") or ("codex" if key in self.codex_jobs else
                                             "agy" if key in self.agy_jobs else None)
            display_status = "验收中" if row["状态"] == "进行中" and current_role == "audit" else row["状态"]
            self.tasks[key] = dict(
                board.pick(row, *TASK_FIELDS), display_status=display_status,
                project_id=self.parents.get(key), is_project=key in self.projects,
                coordination_for=coord, plan_group=group, is_final_audit=key in self.final_audits,
                child_counts=self._child_counts(key),
                audit_policy=policy, round_count=self.rounds.get(key, 0), rework_count=info.get("累计退回", 0),
                unresolved_issues=info.get("未解决问题", {}), current_role=current_role,
                current_level=job.get("执行级别"),
                current_request_id=job.get("请求") or cjob.get("轮次") or ajob.get("轮次"),
                pending_notice=notices.get(key), cli_commands=board.pick(commands, "brief_full", "running", "history"))

    def _alerts(self):
        inbox, backlogs = [], []
        for target, row, item in board.pending(self.data):
            key = row["编号"]
            role = ("AGY 统一入口" if target == self.agy_hub else
                    "统一入口" if target == self.codex_hub else "项目负责人")
            inbox.append(dict(target=target, target_role=role,
                              编号=key, 名称=self.rows[key]["名称"],
                              **{k: item.get(k) for k in ("类型", "通知", "收取", "事项", "项目事件")}))
        for target, role, project, _ in self.actors:
            backlogs.extend(dict(i, target=target, target_role=role, project_id=project)
                            for i in notify.backlog(self.data, target))
        alerts = dict(pending_inbox=inbox, backlogs=backlogs,
                      cancelling=[dict(board.pick(self.rows[k], "编号", "名称", "状态", "下一步"), request=v)
                                  for k, v in self.data.get("取消请求", {}).items()],
                      open_issues=[i for k in self.leads for i in self.issues[k]],
                      unhealthy_services=[s for s in self.services if s["状态"] == "监测中" and s["健康"] != "在线"])
        return dict(alerts, alert_count=sum(map(len, alerts.values())))

    def final_audit(self, key):
        final = self.plans.get(key, {}).get("终验")
        if not final:
            return None
        row = self.rows[final]
        item = board.current(self.data, row) or {}
        audit = (item.get("验收委托") or [{}])[-1]
        start = audit.get("登记")
        evidence = board.audited(self.data, row)
        passed = bool(evidence and start and audit.get("请求") == evidence)
        later = [k for k in self.children[key] if k != final and start and (self.rows[k]["归档时间"] or "") > start]
        return dict(board.pick(row, "编号", "名称", "状态", "验收"),
                    display_status=self.tasks[final]["display_status"],
                    passed=passed, registered_at=start,
                    later_deliveries=later, warning="终验后交付" if later else None)


def _events(path):
    for line in notify.reverse_lines(path):
        try:
            event = json.loads(line)
            if event.get("type") == "event_msg" and isinstance(event.get("payload"), dict):
                yield event["payload"], datetime.fromisoformat(event["timestamp"]).astimezone(store.TZ)
        except (ValueError, TypeError, KeyError, AttributeError, OverflowError, RecursionError):
            continue


def _heartbeat(root, enabled_hosts, refresh, stamp):
    statuses = {}
    for host, filename in (("codex", store.HEARTBEAT), ("agy", store.AGY_HEARTBEAT)):
        enabled = host in enabled_hosts
        heartbeat = None
        if enabled:
            try:
                heartbeat = (root / filename).read_text().strip()
                store.check_time(heartbeat)
            except (ValueError, OSError):
                heartbeat = None
        age = max(0, int(board.seconds(stamp, heartbeat))) if heartbeat else None
        statuses[host] = dict(enabled=enabled, heartbeat=heartbeat, heartbeat_age_sec=age,
                              heartbeat_stale=enabled and (age is None or age > 180))

    primary = statuses["codex" if "codex" in enabled_hosts else "agy"]
    last = max(refresh or "", *(status["heartbeat"] or "" for status in statuses.values()))
    result = dict(enabled_hosts=list(enabled_hosts), hosts_status=statuses, last_check=last or None,
                  heartbeat=primary["heartbeat"], heartbeat_age_sec=primary["heartbeat_age_sec"],
                  heartbeat_stale=any(status["heartbeat_stale"] for status in statuses.values()))
    if "agy" in enabled_hosts:
        result.update(agy_heartbeat=statuses["agy"]["heartbeat"],
                      agy_heartbeat_age_sec=statuses["agy"]["heartbeat_age_sec"],
                      agy_heartbeat_stale=statuses["agy"]["heartbeat_stale"])
    return result


def _change_view(change):
    old = change.get("原记录")
    patch = change["变更内容"]
    diffs = [dict(field=field, before=(old or {}).get(field), after=value)
             for field, value in patch.items() if not old or field not in old or old[field] != value]
    return dict(change, 原记录=old, diffs=diffs)


class TaskBoardDataService:
    def __init__(self, root=None, home=None):
        self.root = Path(root if root is not None else board.LIVE).absolute()
        self.home = Path(home if home is not None else notify.HOME).absolute()
        self._lock = Lock()
        self._actor_lock = Lock()
        self._running_lock = Lock()
        self._cache = None
        self._actors = {}
        self._running = None

    def _snapshot(self):
        with self._lock:
            with _shared_lock(self.root):
                pending = _stat(self.root / store.PENDING) is not None
                if pending and self._cache is not None:
                    return self._cache, True
                version = None if pending else _stat(self.root / store.STATE)
                config_version = _stat(self.root / board.CONFIG)
                if (self._cache is not None and version == self._cache.version
                        and config_version == self._cache.config_version):
                    return self._cache, pending
                if version is None:
                    data, raw = dict(记录=[], 变更=store.ChangeBuffer(self.root), 刷新时间=None), b""
                else:
                    data, raw = _load(self.root)
            self._cache = _Snapshot(self.root, version, config_version, data, raw)
            return self._cache, pending

    def _job_stats(self, snap):
        items = []
        for job in snap.jobs.values():
            req = job["请求"]
            if subagent.is_subagent_job(job):
                res = subagent.stat_result_file(job)
                res_sig = (res["size"], res["mtime_ns"]) if res else None
                items.append((req, _stat(self.root / "subagent" / req / "status.json"), res_sig))
            else:
                items.append((req, *(_stat(self.root / "cfuse" / req / name) for name in ("limits.json", "result.json"))))
        return tuple(items)

    def version_token(self):
        # On unchanged boards even many SSE clients only stat files. A new
        # records version refreshes the request index once, under the reader lock.
        version = _stat(self.root / store.STATE)
        pending = _stat(self.root / store.PENDING) is not None
        with self._lock:
            snap = self._cache
        if snap is None or (not pending and snap.version != version):
            snap, pending = self._snapshot()
            if not pending:
                version = snap.version
        return store.signature([version, _stat(self.root / board.CONFIG), _stat(self.root / store.HEARTBEAT),
                                _stat(self.root / store.AGY_HEARTBEAT), pending, self._job_stats(snap)])

    def _actor(self, sid, host="codex"):
        unknown = dict(state="unknown", last_event_at=None, model=None, effort=None)
        if not sid:
            return unknown
        with self._actor_lock:
            cached = self._actors.get((host, sid))
            if cached and monotonic() < cached[0]:
                return cached[1]
            result = unknown
            try:
                if host == "agy":
                    info = agy.parse_transcript(sid, agy.load_config(self.root))
                    action = info["last_action"]
                    state = "busy" if action else "unknown"
                    if action == "模型响应" and not info["last_has_tool_calls"]:
                        state = "idle"
                    result = dict(state=state, last_event_at=info["last_activity"], model=info["model"], effort=None)
                else:
                    # mode=ro alone can still create SQLite WAL sidecars. Reopen on each TTL.
                    uri = (self.home / ".codex/state_5.sqlite").as_uri() + "?mode=ro&immutable=1"
                    with closing(sqlite3.connect(uri, uri=True, timeout=0.2)) as db:
                        row = db.execute("SELECT rollout_path,model,reasoning_effort FROM threads WHERE id=?",
                                         (sid,)).fetchone()
                    if row and row[0]:
                        path = self.home / row[0]
                        state, last = notify.activity(lambda _: _events(path), sid)
                        result = dict(state=state, last_event_at=last, model=row[1], effort=row[2])
            except (OSError, sqlite3.Error, ValueError, TypeError):
                pass
            self._actors[host, sid] = monotonic() + 3, result
            return result

    def _live_keys(self, snap):
        worker_live = set()
        for k, job in snap.jobs.items():
            if subagent.is_subagent_job(job):
                if not (self.root / "subagent" / job["请求"] / "status.json").exists():
                    worker_live.add(k)
            elif not (self.root / "cfuse" / job["请求"] / "result.json").exists():
                worker_live.add(k)
        return worker_live | set(snap.codex_jobs) | set(snap.agy_jobs)

    def _state(self, snap, pending):
        stamp = store.now()
        refresh = snap.data["刷新时间"]
        # Use the committed version already paired with these records, even during a pending transaction.
        updated = datetime.fromtimestamp(snap.version[2] // 1_000_000_000, store.TZ).strftime("%Y-%m-%d %H:%M:%S") if snap.version else None
        return dict(generated_at=stamp, refresh_time=refresh, data_updated_at=updated, transaction_pending=pending,
                    data_version=store.signature(snap.version) if snap.version else None,
                    running_count=len(self._live_keys(snap)), **_heartbeat(self.root, snap.enabled_hosts, refresh, stamp))

    def event_state(self, version):
        snap, pending = self._snapshot()
        return dict(version=version, **self._state(snap, pending))

    def get_overview(self):
        snap, pending = self._snapshot()
        statuses = Counter(r["状态"] for r in snap.rows.values())
        counts = dict(total=len(snap.rows), active=sum(r["状态"] not in store.CLOSED for k, r in snap.rows.items()
                                                     if k.startswith("T-")),
                      closed=sum(statuses[s] for s in store.CLOSED), services=len(snap.services),
                      projects=len(snap.projects), dispatches=len(snap.data.get("调度", {})),
                      changelog_bytes=snap.data.get("变更字节", 0))
        actors = [dict(thread_id=sid, role=role, project_id=key, host=host, **self._actor(sid, host))
                  for sid, role, key, host in snap.actors]
        return deepcopy(dict(self._state(snap, pending), counts=counts, status_counts=dict(statuses),
                             services=snap.services, actors=actors, alerts=snap.alerts))

    def get_running(self, fresh=False):
        snap, pending = self._snapshot()
        with self._running_lock:
            version = snap.version, snap.config_version, self._job_stats(snap)
            if pending:
                # Preserve the last observed jobs alongside the committed board.
                if self._running and self._running[0][0] == snap.version:
                    return [dict(deepcopy(r), transaction_pending=True) for r in self._running[2]]
                if snap.version is None:
                    return []
            if self._running and self._running[0] == version and not fresh and monotonic() < self._running[1]:
                return deepcopy(self._running[2])
            stamp = store.now()
            if os.environ.get("TASKBOARD_CFUSE_SESSION"):
                # observe restricts each invocation to actor in a worker process.
                sessions = {job["会话"] for job in snap.jobs.values()}
                rows = [row for sid in sessions for row in
                        observe.snapshot(self.root, self.home, snap.data, sid, None, None, stamp)]
                rows.sort(key=lambda r: (r["登记"], r["编号"]))
            else:
                rows = observe.snapshot(self.root, self.home, snap.data, None, None, None, stamp)
            for row in rows:
                key = row["编号"]
                job = snap.jobs.get(key)
                if job:
                    if subagent.is_subagent_job(job):
                        timeout_sec = (job.get("超时分钟") or 0) * 60
                        ratios = dict(tool_ratio=None, output_ratio=None,
                                      time_ratio=_ratio(row.get("运行秒数"), timeout_sec or None))
                        row.update(目标=snap.rows[key].get("目标"), 请求=job["请求"], 会话=job["会话"], 工作区=job.get("工作区"),
                                   验收策略=job.get("验收策略", snap.tasks[key]["audit_policy"]), 预算使用率=ratios,
                                   缓存命中率=None, 日志文件=_available(self.root, job["请求"]))
                    else:
                        counts, limits = row.get("用量") or {}, job.get("预算", {})
                        inputs = sum(counts.get(k, 0) for k in ("输入", "缓存写入", "缓存读取"))
                        ratios = dict(tool_ratio=_ratio(row.get("工具次数"), limits.get("工具次数")),
                                      output_ratio=_ratio(counts.get("输出"), limits.get("输出Token")),
                                      time_ratio=_ratio(row.get("运行秒数"), limits.get("秒数")))
                        row.update(目标=snap.rows[key].get("目标"), 请求=job["请求"], 会话=job["会话"], 工作区=job.get("工作区"),
                                   验收策略=job.get("验收策略", snap.tasks[key]["audit_policy"]), 预算使用率=ratios,
                                   缓存命中率=_ratio(counts.get("缓存读取", 0), inputs), 日志文件=_available(self.root, job["请求"]))
                else:
                    is_agy = row.get("角色") == "agy"
                    direct = (snap.agy_jobs if is_agy else snap.codex_jobs).get(key, {})
                    counts = row.get("用量") or {}
                    inputs = sum(counts.get(k, 0) for k in ("输入", "缓存写入", "缓存读取"))
                    ratios = dict(tool_ratio=None, output_ratio=None, time_ratio=None)
                    row.update(目标=snap.rows[key].get("目标"), 请求=direct.get("轮次"),
                               会话=row.get("会话") or direct.get("会话"),
                               工作区=direct.get("工作区") if is_agy else None,
                               验收策略=snap.tasks[key]["audit_policy"], 预算使用率=ratios,
                               缓存命中率=_ratio(counts.get("缓存读取", 0), inputs), 日志文件=[])
                    if is_agy:
                        row.update(项目ID=direct.get("项目ID"), 投递状态=direct.get("投递状态"))
            self._running = version, monotonic() + 2, rows
            return [dict(deepcopy(r), transaction_pending=True) for r in rows] if pending else deepcopy(rows)

    def get_tasks(self, scope="active", status=None, acceptance=None, receipt=None, project=None,
                  policy=None, q=None, sort="recent", order="desc", page=1, page_size=50, include_services=False):
        store.require(scope in ("active", "all", "archived"), "scope 无效")
        store.require(sort in SORT_FIELDS and order in ("asc", "desc"), "排序参数无效")
        page, page_size = max(1, int(page)), max(1, min(200, int(page_size)))
        snap, pending = self._snapshot()
        scoped = []
        for key, task in snap.tasks.items():
            closed = task["状态"] in store.CLOSED
            if scope == "active" and (closed or (key.startswith("S-") and not include_services)):
                continue
            if scope == "archived" and not closed:
                continue
            scoped.append(task)
        filters = {"display_status": status, "验收": acceptance, "回传": receipt,
                   "project_id": project, "audit_policy": policy}
        facets = {name: sorted({t[k] for t in scoped if t.get(k)})
                  for name, k in (("statuses", "display_status"), ("acceptances", "验收"), ("receipts", "回传"),
                                  ("policies", "audit_policy"))}
        facets["projects"] = [dict(编号=k, 名称=snap.rows[k]["名称"]) for k in snap.projects]
        matches = []
        for task in scoped:
            if any(value and task[k] != value for k, value in filters.items()):
                continue
            if q:
                row = snap.rows[task["编号"]]
                if not any(q.casefold() in (row.get(k) or "").casefold()
                           for k in ("编号", "名称", "来源", "目标", "进度", "下一步", "结果")):
                    continue
            matches.append(task)

        now_dt = _parse_ts(store.now())

        def ordering(task):
            if sort == "id":
                return store.ordering(task)
            if sort in DURATION_SORTS:
                value = snap.task_timing(task["编号"], now_dt)[SORT_FIELDS[sort]]
                return (-1 if value is None else value), store.ordering(task)
            value = task[SORT_FIELDS[sort]]
            return value if value is not None else "", store.ordering(task)

        matches.sort(key=ordering, reverse=order == "desc")
        start = (page - 1) * page_size
        live = self._live_keys(snap)
        items = []
        for t in matches[start:start + page_size]:
            timing = snap.task_timing(t["编号"], now_dt)
            items.append(dict(t, has_running_job=t["编号"] in live,
                              active_duration_sec=timing["active_duration_sec"],
                              total_span_sec=timing["total_span_sec"],
                              wait_gap_sec=timing["wait_gap_sec"]))
        return deepcopy(dict(items=items, total=len(matches), page=page, page_size=page_size,
                             total_pages=(len(matches) + page_size - 1) // page_size, facets=facets,
                             transaction_pending=pending))

    def get_task_detail(self, key):
        store.check_id(key)
        snap, pending = self._snapshot()
        if pending and snap.version is None:
            return dict(transaction_pending=True, data_version=None, record=None)
        row = snap.rows[key]
        task = snap.tasks[key]
        parent = key if task["is_project"] else task["project_id"]
        hint = {}
        current = board.current(snap.data, row)
        if current and current.get("收取"):
            hint = board.receipt_view(snap.data, row, current)
        board.next_hint(snap.data, row, hint)
        now_dt = _parse_ts(store.now())
        closed = row["状态"] in store.CLOSED
        timing = snap.task_timing(key, now_dt)
        entries = sorted(snap.dispatches.get(key, []), key=lambda e: e.get("登记", ""), reverse=True)
        dispatches = deepcopy(entries)
        for item in dispatches:
            intervals = []
            for channel, job in _dispatch_jobs(item):
                start_dt = _parse_ts(job.get("登记"))
                end_dt = _parse_ts(job.get("结束"))
                in_flight = bool(start_dt is not None and end_dt is None and not closed)
                if start_dt is not None and (end_dt is not None or in_flight):
                    eff_end = max(start_dt, end_dt if end_dt is not None else now_dt)
                    intervals.append((start_dt, eff_end))
                    duration_sec = int(round((eff_end - start_dt).total_seconds()))
                else:
                    duration_sec = None
                job.update(duration_sec=duration_sec, in_flight=in_flight)
                if channel in ("worker", "audit"):
                    job.update(available_logs=_available(self.root, job.get("请求")),
                               usage_summary=_usage(job["用量"]) if job.get("用量") else None)
            item["active_duration_sec"] = _merge_duration_sec(intervals)
        base = Path(snap.data["看板"]).parent
        result = dict(record=row, original_record=snap.data.get("原始记录", {}).get(key),
                      display_status=task["display_status"], current_role=task["current_role"],
                      project_id=task["project_id"], is_project=task["is_project"],
                      lead_thread_id=snap.leads.get(parent, {}).get("threadId"), audit_policy=task["audit_policy"],
                      active_duration_sec=timing["active_duration_sec"],
                      total_span_sec=timing["total_span_sec"], wait_gap_sec=timing["wait_gap_sec"],
                      duration_summary=timing,
                      rework=snap.rework.get(key, dict(累计退回=0, 未解决问题={})), next_hint=hint.get("next_hint"),
                      linked_issue=board.linked_issue(snap.data, key), open_issues=snap.issues.get(key, []),
                      project_summary=snap.projects.get(key), artifacts=[_artifact(base, raw) for raw in row["产物"]],
                      cli_commands=_commands(key, parent if parent in snap.plans else None),
                      transaction_pending=pending)
        return dict(deepcopy(result), dispatches=dispatches)

    def get_projects(self):
        snap, pending = self._snapshot()
        live = self._live_keys(snap)
        now_dt = _parse_ts(store.now())
        projects = []
        for key, summary in snap.projects.items():
            owner = snap.leads.get(key, {})
            sid = owner.get("threadId")
            host = owner.get("host", "codex")
            lead = dict(thread_id=sid, turn_id=owner.get("turnId"), registered_at=owner.get("登记"), host=host,
                        **self._actor(sid if host in snap.enabled_hosts else None, host))
            plan = snap.plans.get(key, {})
            children = []
            for k in snap.children[key]:
                timing = snap.task_timing(k, now_dt)
                children.append(dict(snap.tasks[k], has_running_job=k in live,
                                     is_final_audit=k == plan.get("终验"),
                                     active_duration_sec=timing["active_duration_sec"],
                                     total_span_sec=timing["total_span_sec"],
                                     wait_gap_sec=timing["wait_gap_sec"]))
            split = len(plan.get("原计划", []))
            events = [e for e in reversed(snap.data.get("项目事件", [])) if e["编号"] == key]
            projects.append(dict(summary, project_id=key, 目标=snap.rows[key].get("目标"),
                                 lead=lead, plan_tasks=children[:split],
                                 extra_tasks=children[split:], final_audit=snap.final_audit(key),
                                 open_issues=snap.issues[key], events=events, transaction_pending=pending))
        return deepcopy(projects)

    def get_task_changelog(self, key, limit=50, offset=0):
        if key is None:
            raise ValueError("请提供任务编号")
        return self.get_changelog(limit, offset, key=key)

    def get_changelog(self, limit=50, offset=0, action=None, key=None):
        limit, offset = max(1, min(200, int(limit))), max(0, int(offset))
        snap, pending = self._snapshot()
        if key is not None:
            store.check_id(key)
            if key not in snap.rows and not (pending and snap.version is None):
                raise KeyError(key)
        matches = [c for c in reversed(snap.changes) if (not key or c["编号"] == key)
                   and (not action or c["操作"] == action)]
        items = [_change_view(c) for c in matches[offset:offset + limit]]
        return dict(items=deepcopy(items), total=len(matches), offset=offset, limit=limit,
                    has_more=offset + limit < len(matches), transaction_pending=pending)

    def get_analytics(self):
        snap, pending = self._snapshot()
        now_dt = _parse_ts(store.now())
        return dict(deepcopy(snap.analytics), duration=snap.duration_analytics(now_dt),
                    transaction_pending=pending)

    def get_cfuse_log(self, request_id, filename="runner.log", tail_bytes=32768):
        store.require(isinstance(request_id, str) and re.fullmatch(store.UUID, request_id), "请求编号无效")
        if filename in SUBAGENT_LOG_FILES:
            base = self.root / "subagent"
        elif filename in LOG_FILES:
            base = self.root / "cfuse"
        else:
            raise PermissionError("不允许读取此文件")
        tail = max(1024, min(int(tail_bytes), 131072))
        with open_regular(base, request_id, filename) as stream:
            s = os.fstat(stream.fileno())
            size = s.st_size
            pretty = filename.endswith(".json") and size <= 512 * 1024
            if not pretty:
                stream.seek(max(0, size - tail))
            raw = stream.read(size if pretty else min(size, tail))
        parsed = None
        if pretty:
            try:
                parsed = json.loads(raw)
                content = json.dumps(parsed, ensure_ascii=False, indent=2, allow_nan=False)
            except (ValueError, RecursionError):
                pretty, parsed = False, None
        if not pretty:
            content = raw[-tail:].decode("utf-8", "replace")
        return dict(request_id=request_id, filename=filename, available_files=_available(self.root, request_id),
                    total_bytes=size, truncated=not pretty and size > tail, mtime=s.st_mtime,
                    content=content, parsed_json=parsed)
