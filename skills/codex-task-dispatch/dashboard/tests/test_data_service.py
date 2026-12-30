"""Exercise the monitor against a private board, unrelated export and mock home."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import UUID

from dashboard.data_service import TaskBoardDataService, board, notify, observe, store


BASE = Path(__file__).resolve().parents[2]
STAMP = "2026-12-22 11:00:00"
LATER = "2026-12-22 11:01:00"


def uid(n):
    return str(UUID(int=n))


def record(key, name, **fields):
    return board.new_record(key, dict(名称=name, 来源="测试", 目标="核验", 下一步="跟进", **fields), STAMP)


def job(n, role="worker", **fields):
    return dict(角色=role, 请求=uid(n), 会话=uid(n + 100), 登记=STAMP, 工作区=str(BASE), **fields)


def dispatch(key, worker, **fields):
    return dict(编号=key, 执行轮次=worker["请求"], 来源会话=worker["会话"], 登记=worker["登记"],
                执行委托=worker, **fields)


class Fixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=BASE)
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.root = self.home / "state"
        self.root.mkdir()
        self.export = self.home / "export"
        self.export.mkdir()
        self.logs = self.root / "cfuse" / uid(2)
        self.logs.mkdir(parents=True)
        (self.logs / "runner.log").write_text("启动")
        (self.logs / "limits.json").write_text('{"calls": 5, "denied": 1}')
        (self.logs / "request.json").write_text("private")
        (self.export / "proof.txt").write_text("ok")
        self.rows = [
            record("T-001", "项目", 状态="进行中"),
            record("T-002", "Render", 状态="进行中", 来源会话=uid(102), 执行轮次=uid(2),
                   产物=["[证明](proof.txt)", "missing.txt", str(self.export / "proof.txt")]),
            record("T-003", "终验", 状态="已完成", 验收="通过", 来源会话=uid(103), 执行轮次=uid(3),
                   归档时间=STAMP, 结束时间=STAMP, 回传="已收到"),
            record("T-004", "补充材料", 状态="已完成", 验收="免验收", 归档时间=LATER, 结束时间=LATER),
            record("T-005", "协调单", 状态="待验收", 来源会话=uid(105), 执行轮次=uid(5), 最近活动=LATER),
            record("T-006", "取消", 状态="取消中"),
            record("S-001", "服务", 健康="需检查"),
        ]
        usage = dict(input_tokens=10, cache_read_input_tokens=50, cache_creation_input_tokens=40, output_tokens=6)
        current = job(2, 执行级别="L2", 预算=dict(工具次数=10, 输出Token=20, 秒数=100), 验收策略="按需")
        previous = job(1, 结束=STAMP, 执行级别="L1", 本轮类型="定向核对", 用量=usage,
                       异常类型="断流", 自动恢复="已回传", 预算提醒=["工具次数"])
        previous["登记"] = "2026-12-22 10:59:00"
        audit = job(30, "audit", 结束=LATER, 执行级别="L3", 本轮类型="独立验收", 用量=usage, 空正文补抽="未完成")
        entries = [
            dispatch("T-002", previous, 决定="退回", 复核={"问题": "布局"}),
            dispatch("T-002", current),
            dispatch("T-003", job(3, 结束=STAMP), 决定="通过", 验收证据={"验收轮次": uid(30)}, 验收委托=[audit]),
            dispatch("T-005", job(5, 结束=STAMP), 类型="完成", 收取=STAMP, 通知="已入队", 升级通知=LATER,
                     结论="交付", 证据="依据", 风险="无"),
            dict(编号="T-001", 来源会话=uid(90), 执行轮次=uid(9), 登记=STAMP, 负责人交付=True,
                 事项="确认", 协调单="T-005", 配置异常=True, 决定="已领取"),
        ]
        changes = [
            dict(时间=STAMP, 操作="update", 编号="T-002", 变更内容=dict(执行轮次=uid(1)), 原记录=None),
            dict(时间=STAMP, 操作="add", 编号="T-005", 变更内容=dict(名称="协调单"), 原记录=None),
            dict(时间=LATER, 操作="update", 编号="T-002", 变更内容=dict(状态="进行中", 执行轮次=uid(2)),
                 原记录=dict(状态="待派发", 执行轮次=uid(1))),
        ]
        prefix = b"".join(map(store.compact, changes))
        dirty = store.compact(dict(changes[0], 变更内容=dict(执行轮次=uid(99)))) + b"\xffbroken"
        (self.root / store.CHANGELOG).write_bytes(prefix + dirty)
        (self.export / store.CHANGELOG).write_bytes(b"wrong directory")
        self.data = dict(记录=self.rows, 原始记录={"T-002": {"名称": "初稿"}}, 刷新时间=STAMP,
                         看板=str(self.export / store.BOARD), 变更=[], 变更字节=len(prefix),
                         统筹={"T-001": dict(threadId=uid(90), turnId=uid(91), 登记=STAMP,
                                           子任务=["T-002", "T-003", "T-004"])},
                         项目={"T-001": dict(原计划=["T-002", "T-003"], 追加=["T-004"], 终验="T-003")},
                         调度={e["执行轮次"]: e for e in entries}, 取消请求={"T-006": {"结果": "取消"}},
                         项目事件=[dict(编号="T-001", 类型="协调已落实", 项目事件="协调已落实", 通知="待合并", 收取=LATER)])
        self.save()
        self.service = TaskBoardDataService(self.root, self.home)

    def save(self):
        (self.root / store.STATE).write_bytes(store.compact(self.data))

    def tree(self):
        return {p.relative_to(self.home): (p.stat().st_mtime_ns, p.read_bytes() if p.is_file() else None)
                for p in self.home.rglob("*")}


class DataTests(Fixture):
    def test_no_writes_shared_lock_and_isolated_responses(self):
        initial = self.tree()
        view = self.service.get_overview()
        view["alerts"]["pending_inbox"][0]["通知"] = "已领取"
        self.assertEqual(initial, self.tree())
        self.assertFalse((self.root / ".lock").exists())
        (self.root / ".lock").touch()
        initial = self.tree()
        flock = fcntl.flock

        def check(stream, mode):
            self.assertEqual((stream.mode, mode), ("rb", fcntl.LOCK_SH))
            return flock(stream, mode)

        with patch.object(fcntl, "flock", side_effect=check) as lock:
            detail = self.service.get_task_detail("T-002")
            detail["record"]["产物"].clear()
            detail["dispatches"][0]["执行委托"].clear()
            self.assertEqual(len(self.service.get_task_detail("T-002")["record"]["产物"]), 3)
            self.assertEqual(self.service.get_overview()["alerts"]["pending_inbox"][0]["通知"], "已入队")
            for method in (self.service.get_running, self.service.get_tasks, self.service.get_projects,
                           self.service.get_changelog, self.service.get_analytics):
                json.dumps(method())
            self.assertTrue(lock.called)
        self.assertEqual(initial, self.tree())

    def test_pending_warm_cold_recovery_and_stat_cache(self):
        token = self.service.version_token()
        before = self.service.get_overview()
        observed = self.service.get_running()
        marker = self.root / store.PENDING
        marker.write_bytes(b"do not parse")
        (self.root / store.STATE).write_bytes(b"uncommitted")
        initial = self.tree()
        with patch.object(store, "finish", side_effect=AssertionError):
            self.assertNotEqual(token, self.service.version_token())
            warm = self.service.get_overview()
            self.assertTrue(warm["transaction_pending"])
            self.assertEqual(warm["data_version"], before["data_version"])
            self.assertEqual(warm["counts"], before["counts"])
            self.assertEqual(self.service.get_task_changelog("T-002")["total"], 2)
            with patch.object(observe, "snapshot", side_effect=AssertionError):
                self.assertEqual(self.service.get_running(fresh=True), [dict(observed[0], transaction_pending=True)])
            service = TaskBoardDataService(self.root, self.home)
            cold = service.get_overview()
            self.assertIsNone(service.get_task_detail("T-002")["record"])
            self.assertTrue(service.get_task_changelog("T-002")["transaction_pending"])
            self.assertEqual(cold["counts"]["total"], 0)
            self.assertTrue(cold["transaction_pending"])
        self.assertEqual(initial, self.tree())
        marker.unlink()
        self.rows[1]["名称"] = "新名称"
        self.save()
        self.assertEqual(self.service.get_task_detail("T-002")["record"]["名称"], "新名称")

    def test_concurrent_cache_and_committed_boundary(self):
        with patch.object(store, "parse", wraps=store.parse) as parse:
            with ThreadPoolExecutor(6) as pool:
                versions = list(pool.map(lambda _: self.service.get_overview()["data_version"], range(12)))
            self.assertEqual(len(set(versions)), 1)
            self.assertEqual(parse.call_count, 1)
        task, = self.service.get_tasks(q="T-002")["items"]
        self.assertEqual((task["round_count"], task["rework_count"], task["unresolved_issues"]), (2, 1, {"布局": 1}))
        self.assertEqual(self.service.get_projects()[0]["未结案"][0]["累计派发"], 2)
        self.assertEqual(self.service.get_changelog()["total"], 3)
        change = self.service.get_task_changelog("T-002", limit=1)
        self.assertEqual(change["items"][0]["diffs"][0], dict(field="状态", before="待派发", after="进行中"))
        self.assertTrue(change["has_more"])
        older = self.service.get_changelog(offset=1, action="update", key="T-002")
        self.assertEqual(older["items"][0]["diffs"][0]["after"], uid(1))
        self.assertFalse(older["has_more"])
        with self.assertRaises(KeyError):
            self.service.get_task_changelog("T-999")

    def test_version_stat_only_and_atomic_replacement(self):
        token = self.service.version_token()
        with patch.object(Path, "open", side_effect=AssertionError("should only stat")):
            self.assertEqual(self.service.version_token(), token)
        state = self.root / store.STATE
        old = state.stat()
        replacement = self.root / "new"
        self.rows[1]["名称"] = "RENDER"
        replacement.write_bytes(store.compact(self.data))
        os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
        replacement.replace(state)
        self.assertEqual(old.st_size, state.stat().st_size)
        self.assertEqual(old.st_mtime_ns, state.stat().st_mtime_ns)
        self.assertNotEqual(token, self.service.version_token())
        self.assertEqual(self.service.get_task_detail("T-002")["record"]["名称"], "RENDER")

    def test_overview_heartbeat_and_alerts(self):
        heartbeat = self.root / store.HEARTBEAT
        heartbeat.write_text(LATER)
        with patch.object(store, "now", return_value="2026-12-22 11:04:00"):
            result = self.service.get_overview()
            self.assertEqual(result["heartbeat_age_sec"], 180)
            self.assertFalse(result["heartbeat_stale"])
            self.assertEqual(result["last_check"], LATER)
            token = self.service.version_token()
            heartbeat.write_text("invalid")
            self.assertNotEqual(token, self.service.version_token())
            self.assertTrue(self.service.get_overview()["heartbeat_stale"])
        self.assertEqual(result["running_count"], 1)
        self.assertEqual(result["counts"]["active"], 4)
        self.assertEqual(result["counts"]["closed"], 2)
        self.assertEqual(result["counts"]["services"], 1)
        self.assertEqual(result["status_counts"]["已完成"], 2)
        alerts = result["alerts"]
        self.assertEqual(alerts["alert_count"], 6)
        self.assertEqual(alerts["pending_inbox"][1]["target"], uid(90))
        self.assertEqual(alerts["backlogs"][0]["target"], board.HUB)
        self.assertEqual(alerts["cancelling"][0]["编号"], "T-006")
        self.assertEqual(alerts["unhealthy_services"][0]["编号"], "S-001")
        self.assertEqual(alerts["open_issues"][0]["协调单名称"], "协调单")
        self.assertEqual([a["state"] for a in result["actors"]], ["unknown", "unknown"])

    def test_actor_home_ttl_missing_and_invalid(self):
        db = self.home / ".codex/state_5.sqlite"
        db.parent.mkdir()
        db.write_bytes(b"not a database")
        self.assertEqual(self.service.get_overview()["actors"][0]["state"], "unknown")
        db.unlink()
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("CREATE TABLE threads (id, rollout_path, model, reasoning_effort)")
            for sid in (board.HUB, uid(90)):
                conn.execute("INSERT INTO threads VALUES(?,?,?,?)", (sid, str(self.home / sid), "example", "high"))
            conn.commit()

        def event(sid, kind):
            (self.home / sid).write_text(json.dumps(dict(type="event_msg", timestamp="2026-12-22T03:00:00Z",
                                                        payload=dict(type=kind))) + "\ninvalid\n")

        event(board.HUB, "task_started")
        event(uid(90), "task_complete")
        service = TaskBoardDataService(self.root, self.home)
        initial = self.tree()
        with patch.object(notify, "HOME", self.export), patch("dashboard.data_service.monotonic", return_value=1) as clock:
            hub, lead = service.get_overview()["actors"]
            self.assertEqual((hub["state"], hub["last_event_at"], hub["effort"]), ("busy", STAMP, "high"))
            self.assertEqual((lead["state"], lead["model"]), ("idle", "example"))
            self.assertEqual(initial, self.tree())
            (self.home / board.HUB).unlink()
            self.assertEqual(service.get_overview()["actors"][0]["state"], "busy")
            clock.return_value = 4.1
            self.assertEqual(service.get_overview()["actors"][0]["state"], "unknown")

    def test_running_real_transcript_env_ttl_and_result(self):
        log = self.home / ".codefuse/engine/cc/projects/fixture" / (uid(102) + ".jsonl")
        log.parent.mkdir(parents=True)
        usage = dict(input_tokens=10, cache_creation_input_tokens=10, cache_read_input_tokens=60, output_tokens=30)
        log.write_bytes(store.compact(dict(sessionId=uid(102), type="assistant", timestamp="2026-12-22T03:00:01Z",
                                           message=dict(id="response", usage=usage))))
        with patch.dict(os.environ, TASKBOARD_CFUSE_SESSION="unrelated"), patch.object(
                observe, "snapshot", wraps=observe.snapshot) as snapshot:
            row, = self.service.get_running()
            self.assertEqual(os.environ["TASKBOARD_CFUSE_SESSION"], "unrelated")
            self.assertEqual((row["请求"], row["会话"], row["工作区"], row["验收策略"]), (uid(2), uid(102), str(BASE), "按需"))
            self.assertEqual(row["目标"], "核验")
            self.assertEqual(row["日志文件"], ["limits.json", "runner.log"])
            self.assertEqual(row["预算使用率"], dict(tool_ratio=.5, output_ratio=1.5, time_ratio=None))
            self.assertEqual(row["缓存命中率"], .75)
            row.clear()
            self.assertTrue(self.service.get_running()[0])
            self.assertEqual(snapshot.call_count, 1)
            self.service.get_running(fresh=True)
            self.assertEqual(snapshot.call_count, 2)
        first = self.service.version_token()
        (self.logs / "limits.json").write_text("{}")
        second = self.service.version_token()
        self.assertNotEqual(first, second)
        (self.logs / "result.json").write_text("{}")
        self.assertNotEqual(second, self.service.version_token())
        self.assertEqual(self.service.get_running(), [])
        self.assertEqual(self.service.get_overview()["running_count"], 0)

    def test_running_includes_independent_audit_in_worker_environment(self):
        self.rows[2].update(状态="进行中", 验收="待验收", 归档时间=None, 结束时间=None)
        item = self.data["调度"][uid(3)]
        item["验收委托"].append(job(31, "audit", 执行级别="L3", 执行轮次=uid(3)))
        self.save()
        with patch.dict(os.environ, TASKBOARD_CFUSE_SESSION=uid(102)):
            worker, audit = self.service.get_running()
        self.assertEqual((worker["请求"], audit["请求"]), (uid(2), uid(31)))
        self.assertEqual((audit["角色"], audit["验收策略"]), ("audit", "必须"))
        self.assertIsNone(audit["缓存命中率"])
        self.assertIsNone(audit["预算使用率"]["tool_ratio"])

    def test_filter_sort_page_and_detail(self):
        tasks = self.service.get_tasks
        self.assertEqual(tasks()["total"], 4)
        self.assertEqual(tasks(include_services=True)["total"], 5)
        self.assertEqual(tasks(scope="archived")["total"], 2)
        self.assertEqual(tasks(scope="all", page_size=300)["page_size"], 200)
        result = tasks(sort="id", order="asc", page=2, page_size=1)
        self.assertEqual(result["total_pages"], 4)
        self.assertEqual(result["items"][0]["编号"], "T-002")
        self.assertIn("进行中", result["facets"]["statuses"])
        item, = tasks(q="render", status="进行中", project="T-001", acceptance="待验收",
                      receipt="待回传", policy="按需")["items"]
        self.assertTrue(item["has_running_job"])
        self.assertEqual(item["current_request_id"], uid(2))
        self.assertEqual(item["目标"], "核验")
        self.assertEqual(item["plan_group"], "原计划")
        self.assertFalse(item["is_final_audit"])
        parent, = tasks(q="T-001")["items"]
        self.assertEqual(parent["child_counts"]["total"], 3)
        self.assertEqual(parent["child_counts"]["active"], 1)
        self.assertEqual(parent["child_counts"]["done"], 2)
        coord, = tasks(q="协调单")["items"]
        self.assertEqual(coord["coordination_for"], "T-001")
        self.assertEqual(coord["plan_group"], "协调单")
        self.assertEqual(tasks(sort="rounds")["items"][0]["编号"], "T-002")
        self.assertEqual(tasks(sort="rework")["items"][0]["编号"], "T-002")
        self.assertEqual(tasks(q="协调单")["items"][0]["pending_notice"], "已入队")
        detail = self.service.get_task_detail("T-002")
        self.assertEqual(set(detail["record"]), set(store.FIELDS))
        self.assertEqual(detail["original_record"], {"名称": "初稿"})
        self.assertEqual(detail["lead_thread_id"], uid(90))
        self.assertIn("禁止重派", detail["next_hint"])
        self.assertEqual(detail["cli_commands"]["brief_full"], "taskboard brief T-002 --full")
        self.assertEqual(detail["cli_commands"]["project"], "taskboard project T-001")
        proof, missing, absolute = detail["artifacts"]
        self.assertEqual(proof["label"], "证明")
        self.assertEqual(proof["resolved_path"], str(self.export / "proof.txt"))
        self.assertTrue(proof["exists"] and absolute["exists"])
        self.assertFalse(missing["exists"])
        self.assertEqual([d["执行轮次"] for d in detail["dispatches"]], [uid(2), uid(1)])
        by_id = {d["执行轮次"]: d["执行委托"] for d in detail["dispatches"]}
        self.assertEqual(by_id[uid(1)]["usage_summary"]["total_with_cache"], 106)
        self.assertIn("runner.log", by_id[uid(2)]["available_logs"])
        self.assertEqual(self.service.get_task_detail("T-005")["linked_issue"]["事项"], "确认")
        with self.assertRaises(ValueError):
            self.service.get_task_detail("T-1")
        with self.assertRaises(KeyError):
            self.service.get_task_detail("T-789")

    def test_project_gate_and_unplanned_lead(self):
        p, = self.service.get_projects()
        self.assertEqual(p["原计划完成"], "1/2")
        self.assertEqual(p["目标"], "核验")
        self.assertEqual(p["lead"]["thread_id"], uid(90))
        self.assertTrue(p["plan_tasks"][1]["is_final_audit"])
        self.assertEqual(p["extra_tasks"][0]["编号"], "T-004")
        self.assertEqual(p["open_issues"][0]["协调单状态"], "待验收")
        self.assertEqual(p["events"][0]["通知"], "待合并")
        self.assertTrue(p["final_audit"]["passed"])
        self.assertEqual(p["final_audit"]["later_deliveries"], ["T-004"])
        self.rows[3]["归档时间"] = STAMP
        self.data["调度"][uid(3)]["验收证据"] = {}
        self.save()
        audit = self.service.get_projects()[0]["final_audit"]
        self.assertFalse(audit["passed"])
        self.assertIsNone(audit["warning"])
        self.data["项目"].clear()
        self.save()
        self.assertEqual(len(self.service.get_projects()[0]["extra_tasks"]), 3)

    def test_plan_only_with_linked_child(self):
        self.data["统筹"].clear()
        self.data["项目事件"].clear()
        self.rows[5]["来源"] = "项目 T-001"
        self.save()
        p, = self.service.get_projects()
        self.assertIsNone(p["lead"]["thread_id"])
        self.assertEqual(p["lead"]["state"], "unknown")
        self.assertEqual([r["编号"] for r in p["extra_tasks"]], ["T-004", "T-006"])
        self.assertEqual(self.service.get_task_detail("T-006")["project_id"], "T-001")

    def test_closed_project_excluded_from_active_actors(self):
        self.rows[0].update(状态="已取消", 结束时间=LATER, 归档时间=LATER, 验收="免验收",
                            验收依据="取消", 结果="已取消", 下一步=None)
        self.save()
        self.assertEqual([a["project_id"] for a in self.service.get_overview()["actors"]], [None])
        p, = self.service.get_projects()
        self.assertEqual(p["lead"]["thread_id"], uid(90))
        self.assertEqual(p["统筹"]["状态"], "已取消")

    def test_running_handles_direct_codex_delegation(self):
        turn = uid(55)
        sid = uid(155)
        (self.home / ".codex").mkdir(exist_ok=True)
        roll = self.home / "codex_rollout.jsonl"
        roll.write_text("\n".join(json.dumps(x) for x in [
            dict(type="event_msg", timestamp="2026-12-22T03:00:00+00:00", payload=dict(type="task_started", turn_id=turn)),
            dict(type="response_item", timestamp="2026-12-22T03:00:05+00:00", payload=dict(type="custom_tool_call", call_id="k1", name="exec")),
            dict(type="token_usage_record", timestamp="2026-12-22T03:00:06+00:00", payload=dict(
                turn_id=turn, response_id="r1", model="gpt-6.3-astra",
                usage=dict(input_tokens=1000, cached_input_tokens=900, cache_write_input_tokens=0, output_tokens=250, reasoning_output_tokens=40),
                turn_token_usage=dict(input_tokens=1000, cached_input_tokens=900, cache_write_input_tokens=0, output_tokens=250, reasoning_output_tokens=40))),
        ]) + "\n")
        with sqlite3.connect(self.home / ".codex/state_5.sqlite") as db:
            db.execute("CREATE TABLE IF NOT EXISTS threads(id TEXT PRIMARY KEY, rollout_path TEXT, model TEXT, reasoning_effort TEXT)")
            db.execute("INSERT OR REPLACE INTO threads VALUES(?,?,?,?)", (sid, str(roll), "gpt-6.3-astra", "xhigh"))
        self.rows.append(record("T-007", "Codex直委", 状态="进行中", 来源会话=sid, 执行轮次=turn))
        self.data["调度"][turn] = dict(
            编号="T-007", 来源会话=sid, 执行轮次=turn, 登记=LATER,
            Codex委托=dict(通道="codex", 会话=sid, 轮次=turn, 登记=LATER, 模型="gpt-6.3-astra", 推理强度="xhigh", 复用=False),
        )
        self.save()
        self.assertEqual(self.service.get_overview()["running_count"], 2)
        rows = self.service.get_running(fresh=True)
        codex_row, = [r for r in rows if r["编号"] == "T-007"]
        self.assertEqual(codex_row["角色"], "codex")
        self.assertEqual(codex_row["目标"], "核验")
        self.assertEqual(codex_row["会话"], sid)
        self.assertEqual(codex_row["工具次数"], 1)
        self.assertEqual(codex_row["用量"]["输出"], 250)
        self.assertEqual(codex_row["用量"]["含缓存总量"], 1250)
        self.assertEqual(codex_row["缓存命中率"], 0.9)
        self.assertEqual(codex_row["日志文件"], [])

    def test_auditing_display_status_separates_from_in_progress(self):
        # T-002 is running a worker job -> display_status stays 进行中
        # Add an active audit job on T-005 (状态=进行中, 角色=audit) -> display_status becomes 验收中
        audit_job = job(50, "audit", 执行级别="L3", 本轮类型="独立验收")
        self.data["调度"][uid(5)]["验收委托"] = [audit_job]
        self.rows[4].update(状态="进行中", 进度="cfuse 独立验收中")
        self.save()
        active = self.service.get_tasks(scope="active")
        by_id = {item["编号"]: item for item in active["items"]}
        self.assertEqual(by_id["T-002"]["display_status"], "进行中")
        self.assertEqual(by_id["T-005"]["display_status"], "验收中")
        self.assertIn("验收中", active["facets"]["statuses"])
        self.assertIn("进行中", active["facets"]["statuses"])
        only_auditing = self.service.get_tasks(scope="active", status="验收中")["items"]
        self.assertEqual([i["编号"] for i in only_auditing], ["T-005"])
        only_running = self.service.get_tasks(scope="active", status="进行中")["items"]
        self.assertNotIn("T-005", [i["编号"] for i in only_running])
        self.assertIn("T-002", [i["编号"] for i in only_running])
        detail = self.service.get_task_detail("T-005")
        self.assertEqual(detail["display_status"], "验收中")
        self.assertEqual(detail["current_role"], "audit")

    def test_analytics(self):
        result = self.service.get_analytics()
        t = result["token_totals"]
        self.assertEqual((t["total_rounds"], t["rounds_with_usage"], t["total_with_cache"]), (4, 2, 212))
        self.assertEqual(t["cache_hit_rate"], .5)
        self.assertEqual(result["by_level"]["L1"]["avg_output_tokens"], 6)
        self.assertEqual(result["by_level"]["未知"]["rounds"], 2)
        self.assertEqual(result["by_role"]["audit"]["total_with_cache"], 106)
        self.assertEqual(result["by_round_type"]["独立验收"]["rounds"], 1)
        self.assertEqual(result["rework"]["total_returns"], 1)
        self.assertEqual(result["rework"]["unresolved_issue_counts"], [dict(issue="布局", count=1)])
        self.assertEqual(result["anomalies"]["auto_recovery"], dict(attempted=1, succeeded=1))
        self.assertEqual(result["anomalies"]["empty_extract"], dict(attempted=1, succeeded=0))
        self.assertEqual(result["anomalies"]["config_anomalies"], 1)
        self.assertEqual(result["anomalies"]["budget_warning_counts"], {"工具次数": 1})
        self.assertEqual(result["timeline"]["daily"][0]["completed"], 2)
        self.assertEqual(result["timeline"]["daily"][0]["dispatches"], 5)
        self.assertEqual([(b["time"], b["dispatches"]) for b in result["timeline"]["hourly"]],
                         [("2026-12-22 10", 1), ("2026-12-22 11", 4)])
        t.clear()
        self.assertEqual(t.get("total_rounds"), None)
        self.assertEqual(self.service.get_analytics()["token_totals"]["total_rounds"], 4)

    def test_active_duration_vs_total_span_multi_turn_gap(self):
        # Mirror T-302: 4 Codex rounds totaling 1028s across an 11306s (188.4m) total span.
        sid = uid(201)
        row = record(
            "T-302", "长间隔多轮任务", 状态="已完成", 验收="通过", 回传="已收到",
            开始时间="2026-12-25 11:38:09", 最近活动="2026-12-25 14:46:35",
            结束时间="2026-12-25 14:46:35", 归档时间="2026-12-25 14:46:35",
            来源会话=sid, 执行轮次=uid(304), 验收依据="核验通过", 结果="完成",
        )
        row["下一步"] = None
        self.rows.append(row)
        intervals = [
            (301, "2026-12-25 11:38:09", "2026-12-25 11:42:53"),  # 284s
            (302, "2026-12-25 11:46:12", "2026-12-25 11:54:18"),  # 486s
            (303, "2026-12-25 11:55:35", "2026-12-25 11:57:38"),  # 123s
            (304, "2026-12-25 14:44:06", "2026-12-25 14:46:21"),  # 135s (after ~166m user wait)
        ]
        for n, start, end in intervals:
            tid = uid(n)
            self.data["调度"][tid] = dict(
                编号="T-302", 来源会话=sid, 执行轮次=tid, 登记=start, 收取=end,
                类型="完成", 决定="通过" if n == 304 else "受阻",
                Codex委托=dict(通道="codex", 会话=sid, 轮次=tid, 登记=start, 结束=end,
                               模型="gpt-6.3-astra", 推理强度="high", 复用=n != 301),
            )
        self.save()
        archived = self.service.get_tasks(scope="archived", q="T-302")["items"]
        self.assertEqual(len(archived), 1)
        item = archived[0]
        self.assertEqual(item["开始时间"], "2026-12-25 11:38:09")
        self.assertEqual(item["结束时间"], "2026-12-25 14:46:35")
        self.assertEqual(item["active_duration_sec"], 1028)
        self.assertEqual(item["total_span_sec"], 11306)
        self.assertEqual(item["wait_gap_sec"], 10278)

        detail = self.service.get_task_detail("T-302")
        self.assertEqual(detail["active_duration_sec"], 1028)
        self.assertEqual(detail["total_span_sec"], 11306)
        self.assertEqual(detail["wait_gap_sec"], 10278)
        self.assertEqual(detail["duration_summary"]["recorded_rounds"], 4)
        self.assertEqual(detail["duration_summary"]["inflight_rounds"], 0)
        self.assertAlmostEqual(detail["duration_summary"]["active_ratio"], 1028 / 11306, places=6)
        self.assertEqual([d["active_duration_sec"] for d in detail["dispatches"]], [135, 123, 486, 284])
        self.assertEqual([d["Codex委托"]["duration_sec"] for d in detail["dispatches"]], [135, 123, 486, 284])
        self.assertTrue(all(d["Codex委托"]["in_flight"] is False for d in detail["dispatches"]))

        with patch.object(store, "now", return_value="2026-12-22 11:02:00"):
            analytics = self.service.get_analytics()["duration"]
        self.assertEqual(analytics["by_channel"]["codex"]["rounds"], 4)
        self.assertEqual(analytics["by_channel"]["codex"]["total_active_sec"], 1028)
        self.assertEqual(analytics["top_wait_gaps"][0]["编号"], "T-302")
        self.assertEqual(analytics["top_wait_gaps"][0]["active_duration_sec"], 1028)
        self.assertEqual(analytics["top_wait_gaps"][0]["total_span_sec"], 11306)
        self.assertEqual(analytics["top_wait_gaps"][0]["wait_gap_sec"], 10278)

    def test_active_duration_merges_overlapping_parallel_rounds(self):
        # Overlapping worker (10:00..10:10), audit (10:05..10:15), nested audit (10:06..10:08),
        # plus disjoint second worker round (10:30..10:35) => merged = 900 + 300 = 1200s (not 1620s).
        row = record(
            "T-008", "并行重叠轮次", 状态="已完成", 验收="通过", 回传="已收到",
            开始时间="2026-12-22 10:00:00", 最近活动="2026-12-22 10:36:00",
            结束时间="2026-12-22 10:36:00", 归档时间="2026-12-22 10:36:00",
            来源会话=uid(108), 执行轮次=uid(402), 验收依据="通过", 结果="完成",
        )
        row["下一步"] = None
        self.rows.append(row)
        w1 = dict(job(401, "worker", 结束="2026-12-22 10:10:00"), 登记="2026-12-22 10:00:00")
        a1 = dict(job(411, "audit", 结束="2026-12-22 10:15:00"), 登记="2026-12-22 10:05:00")
        a2 = dict(job(412, "audit", 结束="2026-12-22 10:08:00"), 登记="2026-12-22 10:06:00")
        w2 = dict(job(402, "worker", 结束="2026-12-22 10:35:00"), 登记="2026-12-22 10:30:00")
        self.data["调度"][uid(401)] = dispatch("T-008", w1, 验收委托=[a1, a2])
        self.data["调度"][uid(402)] = dispatch("T-008", w2)
        self.save()

        detail = self.service.get_task_detail("T-008")
        self.assertEqual(detail["active_duration_sec"], 1200)
        self.assertEqual(detail["total_span_sec"], 2160)
        self.assertEqual(detail["wait_gap_sec"], 960)
        self.assertEqual(detail["duration_summary"]["recorded_rounds"], 4)
        by_id = {d["执行轮次"]: d for d in detail["dispatches"]}
        self.assertEqual(by_id[uid(401)]["active_duration_sec"], 900)
        self.assertEqual(by_id[uid(402)]["active_duration_sec"], 300)

    def test_active_duration_inflight_dynamic_and_reopen_and_sort(self):
        # T-009: finished round 10:00..10:05 (300s), gap 55m, in-flight round started 11:00.
        self.rows.append(record(
            "T-009", "在途任务", 状态="进行中", 开始时间="2026-12-22 10:00:00",
            来源会话=uid(109), 执行轮次=uid(502),
        ))
        w_done = dict(job(501, "worker", 结束="2026-12-22 10:05:00"), 登记="2026-12-22 10:00:00")
        w_live = dict(job(502, "worker"), 登记="2026-12-22 11:00:00")
        self.data["调度"][uid(501)] = dispatch("T-009", w_done)
        self.data["调度"][uid(502)] = dispatch("T-009", w_live)
        # T-010: reopened closed task where 开始时间 was reset to later cycle, and one closed legacy job lacks 结束.
        row10 = record(
            "T-010", "重开归档任务", 状态="已完成", 验收="通过", 回传="已收到",
            开始时间="2026-12-22 12:00:00", 结束时间="2026-12-22 12:02:00", 归档时间="2026-12-22 12:02:00",
            来源会话=uid(110), 执行轮次=uid(504), 验收依据="通过", 结果="完成",
        )
        row10["下一步"] = None
        self.rows.append(row10)
        self.data["调度"][uid(503)] = dispatch("T-010", dict(job(503, "worker", 结束="2026-12-22 10:10:00"), 登记="2026-12-22 10:00:00"))
        self.data["调度"][uid(504)] = dispatch("T-010", dict(job(504, "worker", 结束="2026-12-22 12:01:00"), 登记="2026-12-22 12:00:00"),
                                               验收委托=[dict(job(505, "audit"), 登记="2026-12-22 12:01:00")])
        self.save()

        # First query at 11:03:00 (caches _Snapshot), then advance clock to 11:05:00 without touching records.json.
        with patch.object(store, "now", return_value="2026-12-22 11:03:00"):
            d1 = self.service.get_task_detail("T-009")
            self.assertEqual(d1["active_duration_sec"], 480)
            self.assertEqual(d1["total_span_sec"], 3780)
            self.assertEqual(d1["wait_gap_sec"], 3300)
            self.assertEqual(d1["duration_summary"]["inflight_rounds"], 1)
            by_id = {d["执行轮次"]: d["执行委托"] for d in d1["dispatches"]}
            self.assertEqual((by_id[uid(502)]["duration_sec"], by_id[uid(502)]["in_flight"]), (180, True))
            self.assertEqual((by_id[uid(501)]["duration_sec"], by_id[uid(501)]["in_flight"]), (300, False))

        with patch.object(store, "now", return_value="2026-12-22 11:05:00"):
            d2 = self.service.get_task_detail("T-009")
            self.assertEqual(d2["active_duration_sec"], 600)
            self.assertEqual(d2["total_span_sec"], 3900)
            self.assertEqual(d2["wait_gap_sec"], 3300)
            # Reopened closed task: earliest start is 10:00 -> 12:02 (7320s), active = 600 + 60 = 660s;
            # missing 结束 on closed audit does NOT leak now().
            d10 = self.service.get_task_detail("T-010")
            self.assertEqual(d10["active_duration_sec"], 660)
            self.assertEqual(d10["total_span_sec"], 7320)
            self.assertEqual(d10["wait_gap_sec"], 6660)
            self.assertEqual(d10["duration_summary"]["inflight_rounds"], 0)
            # Tasks with no delegation rounds (T-004, T-001) return None for active_duration_sec and sort cleanly.
            self.assertIsNone(self.service.get_task_detail("T-004")["active_duration_sec"])
            self.assertIsNone(self.service.get_task_detail("T-001")["active_duration_sec"])
            ordered = self.service.get_tasks(scope="all", sort="active_duration", order="desc")["items"]
            self.assertEqual(ordered[0]["编号"], "T-010")
            self.assertEqual(ordered[1]["编号"], "T-009")
            span_ordered = self.service.get_tasks(scope="all", sort="total_span", order="desc")["items"]
            self.assertEqual(span_ordered[0]["编号"], "T-010")
            # Projects include active_duration_sec on child tasks.
            proj = self.service.get_projects()[0]
            t2_child = next(c for c in proj["plan_tasks"] if c["编号"] == "T-002")
            self.assertEqual(t2_child["active_duration_sec"], 360)  # 10:59..11:00 (60s) + 11:00..11:05 (300s)

    def test_allowlist_json_and_bounded_tail(self):
        read = self.service.get_cfuse_log
        for request in ("../", "invalid", uid(2) + "\n", "A" + uid(2)[1:]):
            with self.assertRaises(ValueError):
                read(request)
        for name in ("../runner.log", "limits.lock", "request.json", "/runner.log", "stderr\\.log"):
            with self.assertRaises(PermissionError):
                read(uid(2), name)
        with self.assertRaises(KeyError):
            read(uid(2), "stderr.log")
        self.assertEqual(read(uid(2), "limits.json")["parsed_json"]["calls"], 5)
        self.assertNotIn("request.json", read(uid(2))["available_files"])
        (self.logs / "runner.log").write_bytes(b"x" * 200000)
        self.assertEqual(len(read(uid(2), tail_bytes=1)["content"]), 1024)
        self.assertEqual(len(read(uid(2), tail_bytes=300000)["content"]), 131072)
        path = self.logs / "result.json"
        for raw in (b"!" * 2048, json.dumps("x" * 524288).encode()):
            path.write_bytes(raw)
            result = read(uid(2), "result.json", 1024)
            self.assertTrue(result["truncated"])
            self.assertIsNone(result["parsed_json"])
            self.assertEqual(result["content"], raw[-1024:].decode())

    def test_no_symlinks_at_any_log_path_component(self):
        for path in (self.logs / "runner.log", self.logs, self.logs.parent):
            with self.subTest(path=path):
                original = path.rename(path.with_name("renamed"))
                path.symlink_to(original)
                with self.assertRaises(PermissionError):
                    self.service.get_cfuse_log(uid(2))
                path.unlink()
                original.rename(path)


class HostTests(Fixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(os.environ, TASKBOARD_HUB_THREAD_ID="", TASKBOARD_AGY_HUB_ID="",
                                     TASKBOARD_CODEX_ENABLED="", TASKBOARD_AGY_ENABLED="", TASKBOARD_CFUSE_SESSION=""))
        self.enterContext(patch.object(store, "now", return_value="2026-12-22 11:04:00"))
        self.app = self.home / "app"

    def configure(self, *, codex=True, agy=True):
        hosts = dict(codex=dict(enabled=codex, hub_id=uid(80)),
                     agy=dict(enabled=agy, hub_id=uid(81), app_data_dir=str(self.app)))
        (self.root / board.CONFIG).write_bytes(store.compact(dict(hosts=hosts)))

    def transcript(self, sid, *steps):
        path = self.app / "brain" / sid / ".system_generated/logs/transcript.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"".join(store.compact(dict(step_index=i, **step)) for i, step in enumerate(steps)))

    def test_switch_hosts_without_records_change(self):
        self.configure(agy=False)
        codex = self.root / store.HEARTBEAT
        agy = self.root / store.AGY_HEARTBEAT
        codex.write_text(LATER)
        agy.write_text(STAMP)
        view = self.service.get_overview()
        self.assertEqual(view["enabled_hosts"], ["codex"])
        self.assertEqual([(a["host"], a["thread_id"]) for a in view["actors"]],
                         [("codex", uid(80)), ("codex", uid(90))])
        self.assertFalse(view["heartbeat_stale"])
        self.assertNotIn("agy_heartbeat", view)
        self.assertEqual(view["hosts_status"]["agy"], dict(enabled=False, heartbeat=None,
                                                         heartbeat_age_sec=None, heartbeat_stale=False))
        self.assertEqual(view["alerts"]["pending_inbox"][0]["target_role"], "统一入口")
        token = self.service.version_token()
        self.configure()
        self.assertNotEqual(token, self.service.version_token())
        dual = self.service.get_overview()
        self.assertEqual(dual["enabled_hosts"], ["codex", "agy"])
        self.assertEqual([(a["host"], a["role"]) for a in dual["actors"]],
                         [("codex", "统一入口"), ("agy", "AGY 统一入口"), ("codex", "项目负责人")])
        self.assertEqual((dual["heartbeat"], dual["heartbeat_age_sec"]), (LATER, 180))
        self.assertFalse(dual["hosts_status"]["codex"]["heartbeat_stale"])
        self.assertEqual((dual["agy_heartbeat"], dual["agy_heartbeat_age_sec"]), (STAMP, 240))
        self.assertTrue(dual["agy_heartbeat_stale"])
        self.assertTrue(dual["heartbeat_stale"])
        token = self.service.version_token()
        agy.write_text("2026-12-22 11:03:00")
        state = self.service.event_state(self.service.version_token())
        self.assertNotEqual(token, state["version"])
        self.assertEqual(state["last_check"], state["agy_heartbeat"])
        self.assertFalse(state["heartbeat_stale"])
        codex.unlink()
        self.assertTrue(self.service.get_overview()["heartbeat_stale"])

        self.configure(codex=False)
        pure = self.service.get_overview()
        self.assertEqual(pure["enabled_hosts"], ["agy"])
        self.assertEqual([a["thread_id"] for a in pure["actors"]], [uid(81)])
        self.assertFalse(pure["hosts_status"]["codex"]["heartbeat_stale"])
        for field in ("heartbeat", "heartbeat_age_sec", "heartbeat_stale"):
            self.assertEqual(pure[field], pure["agy_" + field])
            self.assertEqual(pure[field], pure["hosts_status"]["agy"][field])
        self.assertEqual((pure["heartbeat_age_sec"], pure["heartbeat_stale"]), (60, False))
        agy.write_text("invalid")
        self.assertTrue(self.service.get_overview()["heartbeat_stale"])

    def test_agy_actors_use_only_local_transcripts_and_route_alerts(self):
        self.configure(codex=False)
        self.data["统筹"]["T-001"]["host"] = "agy"
        self.data["归属"] = {"T-005": uid(81)}
        self.save()
        response = dict(type="PLANNER_RESPONSE", created_at="2026-12-22T03:01:00Z", model="example")
        self.transcript(uid(81), dict(response, tool_calls=[{"name": "read"}]))
        self.transcript(uid(90), response)
        before = self.tree()
        with patch.dict(os.environ, ANTIGRAVITY_LS_ADDRESS="unused"), \
                patch("agy.ls_request", side_effect=AssertionError), patch.object(sqlite3, "connect", side_effect=AssertionError):
            view = self.service.get_overview()
            hub, lead = view["actors"]
            self.assertEqual((hub["host"], hub["model"], hub["state"], hub["effort"]), ("agy", "example", "busy", None))
            self.assertEqual((lead["host"], lead["state"], lead["last_event_at"]), ("agy", "idle", LATER))
            project = self.service.get_projects()[0]["lead"]
            self.assertEqual((project["host"], project["state"]), ("agy", "idle"))
            self.assertEqual([i["target_role"] for i in view["alerts"]["pending_inbox"]], ["AGY 统一入口", "项目负责人"])
            self.assertEqual(view["alerts"]["backlogs"][0]["target_role"], "AGY 统一入口")
            self.assertEqual(before, self.tree())

    def test_agy_live_metrics_and_archived_dispatch(self):
        self.configure()
        sid, tid = uid(171), uid(71)
        ajob = dict(通道="agy", 会话=sid, 轮次=tid, 登记=LATER, 模型="configured", 推理强度="high",
                    复用=True, anchor_step=0, 工作区=str(self.export), 项目ID="sample", 投递状态="已派发", 会话策略="续用")
        self.rows.append(record("T-007", "AGY执行", 状态="进行中", 来源会话=sid, 执行轮次=tid))
        self.data["调度"][tid] = dict(编号="T-007", 来源会话=sid, 执行轮次=tid, 登记=LATER, AGY委托=ajob)
        self.save()
        self.transcript(sid, dict(type="PLANNER_RESPONSE", input_tokens=1000, output_tokens=500),
                        dict(type="USER_INPUT"), dict(type="GENERIC"),
                        dict(type="PLANNER_RESPONSE", model="observed", created_at=LATER,
                             input_tokens=20, cache_read_tokens=80, output_tokens=42))
        before = self.tree()
        overview = self.service.get_overview()
        self.assertEqual(overview["running_count"], 2)
        self.assertEqual(overview["actors"][1]["state"], "unknown")
        row, = [r for r in self.service.get_running() if r["编号"] == "T-007"]
        self.assertEqual((row["角色"], row["通道"], row["请求"], row["目标"]), ("agy", "agy", tid, "核验"))
        for field in ("会话", "工作区", "项目ID", "投递状态", "推理强度", "复用"):
            self.assertEqual(row[field], ajob[field])
        self.assertEqual((row["模型"], row["最近活动"], row["活动"]), ("observed", LATER, "模型响应"))
        self.assertEqual((row["工具次数"], row["最近输入上下文"], row["用量"]["含缓存总量"]), (1, 100, 142))
        self.assertEqual((row["缓存命中率"], row["日志文件"]), (.8, []))
        self.assertEqual(row["预算使用率"], dict(tool_ratio=None, output_ratio=None, time_ratio=None))
        task, = self.service.get_tasks(q="T-007")["items"]
        self.assertEqual(row["验收策略"], task["audit_policy"])
        self.assertEqual((task["current_role"], task["current_request_id"], task["has_running_job"]), ("agy", tid, True))
        self.assertEqual(task["active_duration_sec"], 180)
        detail = self.service.get_task_detail("T-007")
        self.assertEqual(detail["current_role"], "agy")
        self.assertTrue(detail["dispatches"][0]["AGY委托"]["in_flight"])
        self.assertEqual(self.service.get_analytics()["duration"]["by_channel"]["agy"]["total_active_sec"], 180)
        self.assertEqual(before, self.tree())

        end = "2026-12-22 11:03:00"
        ajob.update(结束=end, 终态事件="RUN_STATE_IDLE", 用量=row["用量"], 工具次数=1, 最终上下文=100)
        self.save()
        self.assertEqual(self.service.get_overview()["running_count"], 1)
        self.assertEqual([r["编号"] for r in self.service.get_running()], ["T-002"])
        self.assertIsNone(self.service.get_tasks(q="T-007")["items"][0]["current_role"])
        self.rows[-1].update(状态="已完成", 结束时间=end, 归档时间=end)
        self.save()
        self.configure(agy=False)
        task, = self.service.get_tasks(scope="archived", q="T-007")["items"]
        self.assertFalse(task["has_running_job"])
        self.assertEqual(task["active_duration_sec"], 120)
        item, = self.service.get_task_detail("T-007")["dispatches"]
        self.assertEqual(item["AGY委托"], dict(ajob, duration_sec=120, in_flight=False))
        self.assertEqual(self.service.get_analytics()["duration"]["by_channel"]["agy"],
                         dict(rounds=1, total_active_sec=120, avg_sec=120))

    def test_pure_agy_keeps_codex_history(self):
        self.configure(codex=False)
        sid, tid = uid(172), uid(72)
        self.rows.append(record("T-008", "历史委托", 状态="已完成", 结束时间=LATER, 归档时间=LATER, 来源会话=sid, 执行轮次=tid))
        cjob = dict(通道="codex", 会话=sid, 轮次=tid, 登记=STAMP, 结束=LATER)
        self.data["调度"][tid] = dict(编号="T-008", 来源会话=sid, 执行轮次=tid, 登记=STAMP, Codex委托=cjob)
        self.save()
        task, = self.service.get_tasks(scope="archived", q="T-008")["items"]
        self.assertEqual((task["current_request_id"], task["has_running_job"]), (tid, False))
        self.assertEqual(self.service.get_task_detail("T-008")["dispatches"][0]["Codex委托"],
                         dict(cjob, duration_sec=60, in_flight=False))
        self.assertEqual(self.service.get_analytics()["duration"]["by_channel"]["codex"]["total_active_sec"], 60)
