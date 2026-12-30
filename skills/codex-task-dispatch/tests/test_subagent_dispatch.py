"""Exercise the configurable gemini-subagent worker/audit backend and dual-backend coexistence."""
from contextlib import redirect_stdout
from io import StringIO
from datetime import datetime, timedelta
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

ROOT_DIR = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT_DIR / "scripts"))
sys.path.insert(0, str(ROOT_DIR))

import board
import cfuse
import notify
import observe
import refresh
import store
import subagent
from dashboard.data_service import TaskBoardDataService


def uid():
    return str(uuid.uuid4())


class SubagentDispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT_DIR)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "Library/Application Support/CodexTaskBoard"
        self.root.mkdir(parents=True)
        self.mount_root = self.home / "vm_mount"
        self.workspace = self.mount_root / "repo"
        self.workspace.mkdir(parents=True)
        self.outside_dir = self.home / "outside"
        self.outside_dir.mkdir(parents=True)
        self.vm_cfg = self.home / ".config/gemini-subagent/vm.json"
        self.vm_cfg.parent.mkdir(parents=True)
        self.vm_cfg.write_text(json.dumps({
            "vm_name": "test-vm",
            "ssh_user": "admin",
            "ssh_key": str(self.home / "id_ed25519"),
            "mounts": [{"name": "m", "host_path": str(self.mount_root), "guest_path": "/Volumes/My Shared Files/m"}],
        }))
        self.stamp = "2026-12-30 10:00:00"
        self.receipt = uid()
        self.mock("notify.HOME", self.home)
        self.mock("board.LIVE", self.root)
        self.mock("refresh.now", lambda: self.stamp)
        self.mock("subagent.binary", lambda cfg=None: "/usr/local/bin/gemini-subagent")
        self.queue = self.mock("notify.subprocess.run")
        self.queue.return_value = subprocess.CompletedProcess(
            [], 0, f"Queued message {self.receipt} for thread {board.HUB}.\n", "")
        env = patch.dict(os.environ, CODEX_THREAD_ID=board.HUB, HOME=str(self.home),
                         SUBAGENT_VM_CONFIG=str(self.vm_cfg))
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop("TASKBOARD_WORKER_BACKEND", None)
        (self.home / ".codex").mkdir()
        self.db = sqlite3.connect(self.home / ".codex/state_5.sqlite")
        self.addCleanup(self.db.close)
        self.db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT, model TEXT, reasoning_effort TEXT)")
        data = {"版本": 1, "看板": str(self.root / store.BOARD), "记录": [],
                "变更": [], "原始记录": {}, "刷新时间": self.stamp}
        (self.root / store.STATE).write_text(store.dump(data))
        self.cli("add", "T-001", json.dumps(dict(名称="主任务", 来源="测试", 目标="验证子代理", 下一步="派发")))
        self.cli("add", "T-002", json.dumps(dict(名称="并存任务", 来源="测试", 目标="双通道并存", 下一步="派发")))

    def mock(self, *args, **kwargs):
        m = patch(*args, **kwargs)
        handle = m.start()
        self.addCleanup(m.stop)
        return handle

    def cli(self, *args, raw=""):
        output = StringIO()
        with patch.object(sys, "argv", ["taskboard", *args]), patch.object(sys, "stdin", StringIO(raw)), redirect_stdout(output):
            refresh.main(self.root)
        return output.getvalue().strip()

    def query(self, *args, **kw):
        return json.loads(self.cli(*args, **kw))

    def write_result(self, task_id, text, workspace=None):
        ws = workspace or self.workspace
        path = ws / ".gemini-task" / task_id / "result.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def assert_unlocked(self):
        with (self.root / ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def dispatch(self, kind="worker", key="T-001", **fields):
        if kind == "worker":
            fields.update(工作区=str(self.workspace), 标准="覆盖核验")
        task = "sub_123_" + uid()[:8]
        with patch.object(subagent, "dispatch", return_value=dict(
                task_id=task, status="pending", result_path=str(self.workspace / ".gemini-task" / task / "result.md"),
                conv_id="previous")) as send:
            reply = self.query(kind, key, json.dumps(fields))
            return reply, send.call_args.args[2]

    def refresh_job(self, job, status):
        task = job["子代理任务"]
        if status == "done":
            self.write_result(task, '```json\n{"状态":"完成","结论":"完成","证据":["报告"],"风险":[]}\n```\nDONE\n')
        with patch.object(subagent, "probe_status", return_value={task: dict(status=status)}), \
                patch.object(notify, "prepare", return_value=None), patch.object(notify, "prepare_reminder", return_value=None):
            self.cli("refresh")

    def test_abort_worker_and_audit_then_redispatch(self):
        worker, _ = self.dispatch()
        for role in ("worker", "audit"):
            if role == "worker":
                active = worker
            else:
                self.refresh_job(worker, "done")
                self.query("boot", "--take")
                active, _ = self.dispatch("audit", 轮次=worker["请求"])
            tid = active["请求"]
            request = dict(轮次=tid, 原因=" 停止本轮 ")
            def cancel(argv, **kw):
                self.assert_unlocked()
                self.assertEqual((argv[1], argv[-1]), ("cancel", active["子代理任务"]))
                state = store.parse((self.root / store.STATE).read_bytes())
                self.assertNotIn("T-001", state.get("取消请求", {}))
                job = cfuse.job_for(state["调度"][worker["请求"]])
                self.assertIn("单轮中止", job)
                self.assertFalse(job.get("结束"))
                return subprocess.CompletedProcess(argv, 0, "", "")
            with patch.object(subagent.subprocess, "run", side_effect=cancel) as send:
                first = self.query("abort-round", "T-001", "-", raw=json.dumps(request))
                self.assertNotIn("重复", first)
                self.assertTrue(first["中止已发送"])
                self.assertEqual(first["状态"], "进行中")
                self.assertEqual(first["单轮中止"], dict(时间=self.stamp, 操作人=board.HUB, 轮次=tid, 原因="停止本轮", 角色=role))
                self.stamp = (datetime.fromisoformat(self.stamp) + timedelta(seconds=1)).isoformat(" ")
                retry = self.query("abort-round", "T-001", json.dumps(dict(request, 原因="重试")))
                self.assertTrue(retry["重复"])
                self.assertEqual(retry["单轮中止"], dict(first["单轮中止"], 最近重试时间=self.stamp))
                self.assertEqual(send.call_count, 2)
            self.refresh_job(active, "needs_attention")
            self.assertIn("单轮中止中", self.query("running", "T-001", "--json")[0]["活动"])
            self.assertIn("单轮中止中", self.query("brief", "T-001")["进度"])
            with self.assertRaisesRegex(ValueError, "在途"):
                fields = dict(轮次=worker["请求"]) if role == "audit" else {}
                self.dispatch(role, **fields)
            self.write_result(active["子代理任务"], "partial")
            self.refresh_job(active, "cancelled")
            data = store.parse((self.root / store.STATE).read_bytes())
            item = data["调度"][worker["请求"]]
            job = cfuse.job_for(item)
            self.assertEqual(item["通知"], "待合并")
            self.assertEqual(board.record(data, "T-001")["状态"], "已中断" if role == "worker" else "待验收")
            self.assertEqual(job["异常类型"], "单轮中止")
            self.assertFalse(job["会话已核实"])
            for word in ("单轮中止", "停止本轮", "7 字节"):
                self.assertIn(word, job.get("结果", item)["结论"])
            with self.assertRaisesRegex(ValueError, "已结束"):
                self.cli("abort-round", "T-001", json.dumps(request))
            taken = self.query("boot", "--take")["new_taken"][0]
            self.assertEqual(taken["单轮中止"], retry["单轮中止"])
            if role == "worker":
                self.cli("resolve", "T-001", json.dumps(dict(轮次=tid, 决定="受阻", 下一步="重派")))
                worker, _ = self.dispatch()
                new = worker
            else:
                new, _ = self.dispatch("audit", 轮次=worker["请求"], 上次验收=tid, 本轮="补验")
            self.assertFalse(new["复用"])
            self.assertNotEqual(new["会话"], active["会话"])

    def test_abort_waits_for_terminal_and_honors_done(self):
        worker, _ = self.dispatch()
        with patch.object(subagent, "cancel", return_value=False):
            reply = self.query("abort-round", "T-001", json.dumps(dict(轮次=worker["请求"], 原因="超时")))
        self.assertFalse(reply["中止已发送"])
        self.assertIn("重试 abort-round", reply["next_hint"])
        self.stamp = "2026-12-30 10:02:00"
        # Transient probe error or still-running VM status must keep task waiting without premature closure
        with patch.object(subagent, "probe_status", return_value={"_error": "vm timeout"}):
            self.cli("refresh")
        self.refresh_job(worker, "running")
        current = self.query("brief", "T-001")
        self.assertEqual(current["状态"], "进行中")
        self.assertEqual(current["本轮"]["单轮中止"], reply["单轮中止"])
        self.refresh_job(worker, "done")
        taken = self.query("boot", "--take")["new_taken"][0]
        self.assertEqual(taken["类型"], "完成")
        self.assertNotIn("异常类型", taken)

    def test_abort_rejections(self):
        active, _ = self.dispatch()
        path = self.root / store.STATE
        original = path.read_bytes()
        tid = active["请求"]
        good = dict(轮次=tid, 原因="停止")
        for bad in ([], {}, dict(good, 多余="字段"), dict(good, 轮次="bad"),
                    *(dict(good, 原因=r) for r in (" ", "a\nb", "<!--", 1))):
            with self.assertRaises(ValueError):
                self.cli("abort-round", "T-001", json.dumps(bad))
        with self.assertRaisesRegex(ValueError, tid):
            self.cli("abort-round", "T-001", json.dumps(dict(good, 轮次=uid())))
        with self.assertRaises(ValueError):
            self.cli("batch", "-", raw=json.dumps([["abort-round", "T-001", good]]))
        self.assertEqual(original, path.read_bytes())
        for channel in ("codex", "agy", "cfuse"):
            data = store.parse(original)
            item = data["调度"][tid]
            job = item["执行委托"]
            if channel == "cfuse":
                job.pop("通道")
            else:
                del item["执行委托"]
                item["Codex委托" if channel == "codex" else "AGY委托"] = dict(
                    通道=channel, 轮次=tid, 会话=job["会话"], 推理强度="high")
            path.write_text(store.dump(data))
            before = path.read_bytes()
            with self.assertRaisesRegex(ValueError, f"通道 {channel} 暂不支持"):
                self.cli("abort-round", "T-001", json.dumps(good))
            self.assertEqual(before, path.read_bytes())
        data = store.parse(original)
        row = board.record(data, "T-001")
        def reject(actor=board.HUB, error=""):
            before = store.dump(data)
            with patch.object(board, "identity", return_value=actor), self.assertRaisesRegex(ValueError, error):
                board.abort_round(data, row, good, self.stamp, root=self.root)
            self.assertEqual(before, store.dump(data))
        reject(None)
        reject(uid())
        with patch.dict(os.environ, TASKBOARD_AGY_HUB_ID=uid()):
            data["归属"] = {"T-001": board.agy_hub(self.root)}
            reject(error="所属入口")
            del data["归属"]
        for state in ("已取消", "取消中"):
            row["状态"] = state
            reject(error="已归档|取消中")
        row["状态"] = "已派发"
        data["项目"] = {"T-001": {}}
        reject()
        del data["项目"]
        lead = uid()
        data["统筹"] = {"T-002": dict(threadId=lead, 子任务=[])}
        reject(lead)
        data["统筹"]["T-002"]["子任务"].append("T-001")
        reject()
        job = data["调度"][tid]["执行委托"]
        job.pop("子代理任务")
        job["启动状态"] = "待核"
        reject(lead, "子代理任务")

    def test_host_info_cache_and_prompts(self):
        path = self.root / subagent.HOST_INFO_CACHE
        def doctor(argv, **kwargs):
            self.assert_unlocked()
            self.assertEqual(argv[1:], ["vm-doctor", "--json"])
            self.assertEqual(kwargs["timeout"], 5)
            host = dict(tools={tool: "/bin/tool", "npm": None, "bad\nname": "x"}, worker_alive=False)
            return subprocess.CompletedProcess(argv, 0, json.dumps(dict(guest_doctor=dict(southbound_host=host))))
        tool = "node"
        self.queue.side_effect = doctor
        worker, prompt = self.dispatch()
        self.assertIn("已安装=node；缺失=npm；状态=worker 离线", prompt)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("/bin/tool", path.read_text())
        self.refresh_job(worker, "done")
        self.query("boot", "--take")
        _, prompt = self.dispatch("audit", 轮次=worker["请求"])
        self.assertIn("已安装=node；缺失=npm", prompt)
        self.assertEqual(self.queue.call_count, 1)
        cache = json.loads(path.read_text())
        cache["fetched_at"] -= subagent.HOST_INFO_CACHE_TTL + 1
        path.write_text(json.dumps(cache))
        tool = "python3"
        _, prompt = self.dispatch(key="T-002")
        self.assertIn("已安装=python3", prompt)
        self.assertEqual(self.queue.call_count, 2)
        self.queue.side_effect = None
        self.queue.return_value = subprocess.CompletedProcess([], 0, '{"southbound_host":{"tools":{"git":""}}}')
        info = subagent.probe_host_info(self.root, cfg=dict(subagent.DEFAULT_CONFIG, use_vm=False))
        self.assertEqual(info["missing"], ["git"])
        self.assertEqual(self.queue.call_args.args[0][1:], ["doctor", "--read-only", "--role", "host", "--json"])

    def test_host_info_failures_and_unsafe_cache(self):
        path = self.root / subagent.HOST_INFO_CACHE
        state = self.root / store.STATE
        saved = state.read_bytes()
        for failure in (subprocess.TimeoutExpired([], 5), OSError(), subprocess.CompletedProcess([], 1, "{}"),
                        subprocess.CompletedProcess([], 0, "{"), subprocess.CompletedProcess([], 0, '{"tools":{}}')):
            self.queue.side_effect = [failure]
            _, prompt = self.dispatch()
            self.assertIn("先用单条 command -v 或 get_host_info", prompt)
            self.assertFalse(path.exists())
            state.write_bytes(saved)
        self.queue.side_effect = None
        self.queue.return_value = subprocess.CompletedProcess([], 0, '{"tools":{"git":"git"}}')
        subagent.probe_host_info(self.root)
        target = self.home / "cache"
        path.rename(target)
        path.symlink_to(target)
        self.queue.return_value = subprocess.CompletedProcess([], 0, '{"tools":{"npm":"npm"}}')
        self.assertEqual(subagent.probe_host_info(self.root)["available"], ["npm"])
        self.assertFalse(path.is_symlink())
        self.assertIn("git", target.read_text())
        path.write_bytes(target.read_bytes() + b" " * subagent.MAX_HOST_INFO_CACHE_BYTES)
        self.assertEqual(subagent.probe_host_info(self.root)["available"], ["npm"])

    def test_host_info_config_and_write_failure(self):
        cfg = dict(subagent.DEFAULT_CONFIG, vm_config=str(self.vm_cfg))
        host = dict(tools={f"tool{i}": "path" for i in range(40)}, worker_alive=True,
                    allow_host_commands=False, env_degraded=True, worker_degraded="false")
        self.queue.return_value = subprocess.CompletedProcess([], 0, json.dumps(host))
        with patch.object(os, "replace", side_effect=OSError()):
            info = subagent.probe_host_info(self.root, cfg=cfg)
        self.assertEqual(self.queue.call_args.args[0][1:], ["vm-doctor", "--config", str(self.vm_cfg), "--json"])
        self.assertEqual(info["available"], sorted(host["tools"])[:32])
        self.assertFalse(info["worker_degraded"])
        self.assertIn("命令禁用、环境降级", subagent.format_host_info_hint(info))
        self.assertFalse((self.root / subagent.HOST_INFO_CACHE).exists())

    def test_read_only_inferred_and_resumed(self):
        with patch.object(subagent, "probe_host_info") as probe:
            worker, prompt = self.dispatch(本轮类型="简单查询")
            self.dispatch(key="T-002", 执行级别="L0")
            self.refresh_job(worker, "failed")
            self.query("boot", "--take")
            self.cli("resolve", "T-001", json.dumps(dict(轮次=worker["请求"], 决定="受阻", 下一步="重派")))
            resumed, prompt = self.dispatch()
            self.assertFalse(resumed["允许命令"])
            probe.assert_not_called()
        self.assertFalse((self.root / subagent.HOST_INFO_CACHE).exists())
        data = store.parse((self.root / store.STATE).read_bytes())
        job = data["调度"][resumed["请求"]]["执行委托"]
        prompt = subagent.make_prompt(board.record(data, "T-001"), job, None, host_info=dict(available=["git"], missing=[]))
        self.assertNotIn("get_host_info", prompt)
        self.assertNotIn("command -v", prompt)

    def test_default_backend_config_validation_and_level_overrides(self):
        self.assertEqual(board.worker_backend(self.root), "gemini-subagent")
        self.assertEqual(self.query("boot")["worker_params"]["channel"], "gemini-subagent")

        with patch.dict(os.environ, TASKBOARD_WORKER_BACKEND="cfuse"):
            self.assertEqual(board.worker_backend(self.root), "cfuse")
            self.assertEqual(self.query("boot")["worker_params"]["channel"], "cfuse")

        (self.root / board.CONFIG).write_text(json.dumps({
            "worker_backend": "gemini-subagent",
            "gemini_subagent": {
                "model": "Gemini 3 Pro",
                "levels": {
                    "L1": {"timeout_minutes": 20, "host_commands": False, "tool_approval_mode": "deny"},
                },
            },
        }))
        cfg = subagent.load_config(self.root)
        self.assertEqual(cfg["model"], "Gemini 3 Pro")
        self.assertEqual(cfg["levels"]["L1"], {"timeout_minutes": 20, "host_commands": False, "tool_approval_mode": "deny"})
        self.assertEqual(cfg["levels"]["L2"]["timeout_minutes"], 25)

        for bad in (
            {"worker_backend": "unknown"},
            {"gemini_subagent": {"unknown_key": 1}},
            {"gemini_subagent": {"levels": {"L2": {"timeout_minutes": 999}}}},
            {"gemini_subagent": {"levels": {"L2": {"tool_approval_mode": "bogus"}}}},
            {"gemini_subagent": {"use_vm": "yes"}},
        ):
            (self.root / board.CONFIG).write_text(json.dumps(bad))
            with self.assertRaises(ValueError):
                board.worker_backend(self.root)
                subagent.load_config(self.root)

    def test_workspace_outside_vm_mount_rejected_before_saving(self):
        before_state = (self.root / store.STATE).read_bytes()
        with self.assertRaisesRegex(ValueError, "不在 VM 挂载目录内"):
            self.cli("worker", "T-001", json.dumps(dict(工作区=str(self.outside_dir), 标准="达标")))
        self.assertEqual((self.root / store.STATE).read_bytes(), before_state)

        # Rejection from gemini-subagent CLI also leaves records.json clean.
        with patch.object(subagent.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 1, json.dumps({"error": "not_ready", "message": "VM daemon offline"}), "")):
            with self.assertRaisesRegex(ValueError, "VM daemon offline"):
                self.cli("worker", "T-001", json.dumps(dict(工作区=str(self.workspace), 标准="达标")))
        self.assertEqual((self.root / store.STATE).read_bytes(), before_state)

    def test_final_audit_waits_for_other_project_tasks(self):
        data = store.parse((self.root / store.STATE).read_bytes())
        data["项目"] = {"T-003": dict(原计划=["T-001", "T-002"], 终验="T-001")}
        row = board.record(data, "T-001")
        job, _ = subagent.reserve(data, row, "worker", dict(工作区=str(self.workspace), 标准="合版"), self.stamp, root=self.root)
        job["结束"] = self.stamp
        row.update(状态="待验收", 回传="已收到")
        item = board.current(data, row)
        item.update(类型="完成", 结论="已合版", 证据="报告", 风险="无", 通知="已领取")
        item["收件快照"] = board.compare(item)
        params = dict(轮次=job["请求"])
        with self.assertRaisesRegex(ValueError, "未结案子任务.*T-002"):
            subagent.reserve(data, row, "audit", params, self.stamp, root=self.root)
        self.assertNotIn("验收委托", item)
        board.record(data, "T-002")["状态"] = "已完成"
        audit, _ = subagent.reserve(data, row, "audit", params, self.stamp, root=self.root)
        self.assertEqual(audit["执行轮次"], job["请求"])

    def test_full_worker_audit_session_reuse_and_dashboard_logs(self):
        calls = []

        def fake_run(argv, **kwargs):
            calls.append((argv, kwargs.get("input")))
            cmd = argv[1]
            if cmd == "vm-doctor":
                return subprocess.CompletedProcess(argv, 0, '{"tools":{"node":"node"}}', "")
            if cmd == "dispatch":
                idx = sum(1 for a, _ in calls if a[1] == "dispatch")
                tid = f"sub_179859900{idx}_{idx:08x}"
                return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": tid, "status": "pending", "cwd": str(self.workspace)}), "")
            raise AssertionError(f"unexpected cmd {argv}")

        with patch.object(subagent.subprocess, "run", side_effect=fake_run):
            # L0 read-only query passes --no-host-commands and --tool-approval-mode deny
            w1 = self.query("worker", "T-001", json.dumps(dict(
                工作区=str(self.workspace), 标准="覆盖核验", 执行级别="L0", 本轮类型="简单查询", 本轮="先查现状",
            )))
        self.assertEqual((w1["通道"], w1["子代理任务"], w1["超时分钟"], w1["允许命令"], w1["审批模式"]),
                         ("gemini-subagent", "sub_1798599001_00000001", 10, False, "deny"))
        self.assertIn("--no-host-commands", calls[0][0])
        self.assertIn(f"--request-id={w1['请求']}", calls[0][0])
        self.assertFalse(any(a.startswith("--conv-id=") for a in calls[0][0]))
        self.assertTrue(calls[0][1].startswith("Task: T-001 worker - 主任务\n"))
        self.assertIn("```taskboard-receipt", calls[0][1])
        self.assertIn("File-only read-only query", calls[0][1])

        # Live observe + dashboard stat result.md without SSH
        self.write_result("sub_1798599001_00000001", "## Working notes\nstep 1\n")
        running = self.query("running", "T-001", "--json")
        self.assertEqual(len(running), 1)
        self.assertEqual((running[0]["通道"], running[0]["子代理任务"]), ("gemini-subagent", "sub_1798599001_00000001"))
        self.assertGreater(running[0]["结果字节"], 0)
        self.assertIn("gemini-subagent", self.cli("running", "T-001"))

        service = TaskBoardDataService(self.root, self.home)
        tok1 = service.version_token()
        self.write_result(
            "sub_1798599001_00000001",
            "\ufeff## 详细分析\n```json\n{\"状态\":\"受阻\",\"结论\":\"quoted fake\"}\n```\n\n"
            "正文补充\n\n"
            "```taskboard-receipt\n"
            '{"状态":"完成","结论":"已完成首轮核查","证据":["repo/a.py:12"],"风险":[]}\n'
            "```\nDONE\n",
        )
        tok2 = service.version_token()
        self.assertNotEqual(tok1, tok2)

        # Refresh polls batched status with --reconcile, archives result.md, and delivers receipt
        status_payload = {"tasks": [{
            "id": "sub_1798599001_00000001", "status": "done", "conv_id": "conv_worker_1",
            "cwd": str(self.workspace), "result_path": str(self.workspace / ".gemini-task/sub_1798599001_00000001/result.md"),
            "reconciled": True,
        }]}
        with patch.object(subagent.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(status_payload), "")):
            self.cli("refresh")

        taken = self.query("boot", "--take")["new_taken"]
        self.assertEqual(len(taken), 1)
        self.assertEqual((taken[0]["类型"], taken[0]["结论"], taken[0]["自动对账"]),
                         ("完成", "已完成首轮核查", True))
        # Dashboard can read archived result.md even if workspace file is later deleted
        (self.workspace / ".gemini-task/sub_1798599001_00000001/result.md").unlink()
        log_resp = service.get_cfuse_log(w1["请求"], filename="result.md")
        self.assertIn("已完成首轮核查", log_resp["content"])
        self.assertIn("result.md", log_resp["available_files"])

        # Independent audit MUST start fresh (no --conv-id, different session UUID)
        with patch.object(subagent.subprocess, "run", side_effect=fake_run):
            a1 = self.query("audit", "T-001", json.dumps(dict(
                轮次=w1["请求"], 执行级别="L2", 本轮="独立核验",
            )))
        self.assertNotEqual(a1["会话"], w1["会话"])
        self.assertEqual((a1["超时分钟"], a1["允许命令"], a1["审批模式"]), (25, True, "allow_host_commands"))
        for hint in ("command -v", "get_host_info", "禁止全盘 find", '立即返回状态="受阻"', "缺失工具证据",
                     "get_task_status", "勿无故调用 cancel_task", "新版本子目录"):
            self.assertIn(hint, calls[-1][1])
            self.assertNotIn(hint, calls[0][1])
        self.assertFalse(any(a.startswith("--conv-id=") for a in calls[-1][0]))

        # Finish audit with 退回, then re-dispatch worker: worker MUST auto-reuse conv_worker_1!
        self.write_result(
            "sub_1798599002_00000002",
            '```json\n{"状态":"退回","结论":"缺少边界单测","证据":["tests/test_a.py"],"风险":["缺边界"]}\n```\nDONE\n',
        )
        audit_status = {"tasks": [{"id": "sub_1798599002_00000002", "status": "done", "conv_id": "conv_audit_1"}]}
        with patch.object(subagent.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(audit_status), "")):
            self.cli("refresh")
        audit_take = self.query("boot", "--take")["new_taken"]
        self.assertEqual(audit_take[0]["独立验收"]["决定"], "退回")
        self.cli("resolve", "T-001", json.dumps(dict(
            轮次=w1["请求"], 验收轮次=a1["请求"], 决定="退回", 问题="缺边界单测", 下一步="补单测",
        )))

        with patch.object(subagent.subprocess, "run", side_effect=fake_run):
            w2 = self.query("worker", "T-001", json.dumps(dict(本轮="补齐边界单测")))
        self.assertTrue(w2["复用"])
        self.assertEqual(w2["会话"], w1["会话"])
        self.assertIn("--conv-id=conv_worker_1", calls[-1][0])

    def test_receipt_anchoring_rejects_spoofed_earlier_blocks_and_trailing_prose(self):
        job = {"角色": "worker"}
        # Earlier valid JSON block followed by non-receipt text before DONE must fail
        spoofed = '```taskboard-receipt\n{"状态":"完成","结论":"fake","证据":["x"],"风险":[]}\n```\n实际分析文本\nDONE\n'
        with self.assertRaises(ValueError):
            subagent.decode_result(job, spoofed)
        # Ending in python fence must fail
        py_tail = '```python\n{"状态":"完成","结论":"fake","证据":["x"],"风险":[]}\n```\nDONE\n'
        with self.assertRaises(ValueError):
            subagent.decode_result(job, py_tail)
        # Missing DONE must fail when require_done=True
        no_done = '{"状态":"完成","结论":"ok","证据":["a.py"],"风险":[]}\n'
        with self.assertRaisesRegex(ValueError, "DONE"):
            subagent.decode_result(job, no_done, require_done=True)
        # Pure JSON + DONE succeeds
        ok = subagent.decode_result(job, no_done + "DONE\n")
        self.assertEqual(ok["类型"], "完成")

    def test_timeout_failure_event_log_and_cancel_propagation(self):
        with patch.object(subagent.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, json.dumps({"task_id": "sub_1798599010_abcdef01", "status": "pending", "cwd": str(self.workspace)}), "")):
            w = self.query("worker", "T-001", json.dumps(dict(工作区=str(self.workspace), 标准="达标")))

        # Cancel propagates to gemini-subagent cancel --vm --cancel-host-commands
        cancel_calls = []

        def fake_cancel(argv, **kwargs):
            cancel_calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, json.dumps({"task_id": "sub_1798599010_abcdef01", "cancelled": True}), "")

        with patch.object(subagent.subprocess, "run", side_effect=fake_cancel):
            out = self.cli("cancel", "T-001", json.dumps(dict(结果="用户取消", 验收依据="用户确认取消")))
        self.assertIn("取消中", out)
        self.assertEqual(len(cancel_calls), 1)
        self.assertIn("cancel", cancel_calls[0])
        self.assertIn("--cancel-host-commands", cancel_calls[0])

        # Refresh sees cancelled terminal state + fetches event log, archives, and finishes cancellation
        self.write_result("sub_1798599010_abcdef01", "partial work")

        def fake_poll(argv, **kwargs):
            if argv[1] == "status":
                return subprocess.CompletedProcess(argv, 0, json.dumps({"tasks": [{
                    "id": "sub_1798599010_abcdef01", "status": "cancelled", "error": "Cancelled by user",
                    "result_bytes": 12, "result_has_done": False,
                }]}), "")
            if argv[1] == "logs":
                return subprocess.CompletedProcess(argv, 0, "event: cancelled\n", "")
            raise AssertionError(argv)

        with patch.object(subagent.subprocess, "run", side_effect=fake_poll):
            self.cli("refresh")
        detail = self.query("brief", "T-001", "--full")
        self.assertEqual(detail["状态"], "已取消")
        service = TaskBoardDataService(self.root, self.home)
        self.assertIn("event: cancelled", service.get_cfuse_log(w["请求"], filename="task.log")["content"])

    def test_dual_backend_coexistence_when_config_flips_midflight(self):
        # Dispatch T-001 on gemini-subagent
        with patch.object(subagent.subprocess, "run", return_value=subprocess.CompletedProcess(
            [], 0, json.dumps({"task_id": "sub_1798599020_11112222", "status": "pending", "cwd": str(self.workspace)}), "")):
            w_sub = self.query("worker", "T-001", json.dumps(dict(工作区=str(self.workspace), 标准="达标")))

        # Flip config.json to cfuse and dispatch T-002 on cfuse
        (self.root / board.CONFIG).write_text(json.dumps({"worker_backend": "cfuse"}))
        with patch.object(cfuse, "binary", return_value="fake-cfuse"), patch.object(cfuse, "start", return_value=os.getpid()):
            w_cf = self.query("worker", "T-002", json.dumps(dict(工作区=str(self.workspace), 标准="达标")))

        # Both finish on their respective backends during a single refresh!
        self.write_result("sub_1798599020_11112222", '{"状态":"完成","结论":"VM完成","证据":["a.py"],"风险":[]}\nDONE\n')
        cf_dir = self.root / "cfuse" / w_cf["请求"]
        cf_dir.mkdir(parents=True)
        (cf_dir / "result.json").write_text(json.dumps(dict(
            会话=w_cf["会话"], 请求=w_cf["请求"],
            末行=json.dumps(dict(状态="完成", 结论="cfuse完成", 证据=["b.py"], 风险=[])),
        )))
        status_payload = {"tasks": [{"id": "sub_1798599020_11112222", "status": "done", "conv_id": "c_dual"}]}
        with patch.object(subagent.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, json.dumps(status_payload), "")):
            self.cli("refresh")

        taken = {r["编号"]: r for r in self.query("boot", "--take")["new_taken"]}
        self.assertEqual(taken["T-001"]["结论"], "VM完成")
        self.assertEqual(taken["T-002"]["结论"], "cfuse完成")

    def test_uncertain_dispatch_timeout_retains_reservation_and_expires_after_grace(self):
        with patch.object(subagent.subprocess, "run", side_effect=subprocess.TimeoutExpired(["gemini-subagent"], 30)):
            with self.assertRaisesRegex(ValueError, "禁止盲重派"):
                self.cli("worker", "T-001", json.dumps(dict(工作区=str(self.workspace), 标准="达标")))
        detail = self.query("brief", "T-001", "--full")
        self.assertEqual(detail["本轮"]["执行委托"]["启动状态"], "待核")
        # Cannot double-dispatch while pending
        with self.assertRaisesRegex(ValueError, "已有在途委托"):
            self.cli("worker", "T-001", json.dumps(dict(工作区=str(self.workspace), 标准="达标")))
        # After grace period, refresh marks terminal exception cleanly
        self.stamp = "2026-12-30 10:01:00"
        self.cli("refresh")
        detail2 = self.query("brief", "T-001", "--full")
        self.assertEqual(detail2["状态"], "已中断")
        self.assertEqual(detail2["本轮"]["执行委托"]["异常类型"], "启动待核")


if __name__ == "__main__":
    unittest.main()
