"""Exercise the board CLI in an isolated directory. The queue transport is always mocked."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import fcntl
from hashlib import sha256
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import board
import cfuse
import notify
import observe
import refresh
import store

def uid():
    return str(uuid.uuid4())

class DispatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name).resolve()
        self.root = self.home / "Library/Application Support/CodexTaskBoard"
        self.root.mkdir(parents=True)
        self.stamp = "2026-12-22 09:00:00"
        self.turns = {}
        self.receipt = uid()
        self.mock("notify.HOME", self.home)
        self.mock("board.LIVE", self.root)
        self.mock("refresh.now", lambda: self.stamp)
        self.mock("cfuse.binary",lambda:"fake-cfuse")
        self.launched=self.mock("cfuse.start")
        self.launched.return_value=os.getpid()
        self.queue = self.mock("notify.subprocess.run")
        self.queue.return_value = subprocess.CompletedProcess(
            [], 0, f"Queued message {self.receipt} for thread {board.HUB}.\n", "")
        p = patch.dict(os.environ, CODEX_THREAD_ID=board.HUB, HOME=str(self.home))
        p.start()
        self.addCleanup(p.stop)
        (self.home / ".codex").mkdir()
        db = sqlite3.connect(self.home / ".codex/state_5.sqlite")
        self.addCleanup(db.close)
        self.db = db
        db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT, model TEXT, reasoning_effort TEXT)")
        data = {"版本": 1, "看板": str(self.root / store.BOARD), "记录": [],
                "变更": [], "原始记录": {}, "刷新时间": self.stamp}
        (self.root / store.STATE).write_text(store.dump(data))
        (self.root / board.CONFIG).write_text(json.dumps({"worker_backend": "cfuse"}))
        for key in ("T-001", "T-002", "T-003"):
            self.cli("add", key, json.dumps(dict(名称=key, 来源="测试", 目标="统计", 下一步="派发")))

    def mock(self, *args):
        m = patch(*args)
        handle = m.start()
        self.addCleanup(m.stop)
        return handle

    def cli(self, *args, raw=""):
        output = StringIO()
        with patch.object(sys, "argv", ["refresh.py", *args]), patch.object(sys, "stdin", StringIO(raw)), redirect_stdout(output):
            refresh.main(self.root)
        return output.getvalue().strip()

    def query(self, *args, **kw):
        return json.loads(self.cli(*args,**kw))

    def take(self):
        return self.query("boot","--take")["new_taken"]

    def work(self,key="T-001",**kwargs):
        params=dict(工作区=str(self.home),标准="逐项对照",**kwargs)
        return self.query("worker",key,json.dumps(params))

    def deliver(self,key="T-001",**kwargs):
        job=self.work(key,**kwargs)
        self.finish_job(job,json.dumps(dict(状态="完成",结论="交付",证据=["记录 123"],风险=[])))
        return job["请求"]

    def finish_job(self, job, line, *, sid=None):
        folder=self.root/"cfuse"/job["请求"]
        folder.mkdir(parents=True)
        (folder/"result.json").write_text(json.dumps(dict(会话=sid or job["会话"],请求=job["请求"],末行=line)))
        self.cli("refresh")

    def context_log(self,job,inputs=3000,read=70000,write=0):
        path=self.home/".codefuse/engine/cc/projects/fixture"/(job["会话"]+".jsonl")
        path.parent.mkdir(parents=True,exist_ok=True)
        usage=dict(input_tokens=inputs,cache_read_input_tokens=read,cache_creation_input_tokens=write,output_tokens=800)
        event=dict(type="assistant",sessionId=job["会话"],timestamp="2026-12-22T01:00:00.123Z",
                   message=dict(id=uid(),content="never-copy-session-body",usage=usage))
        with path.open("a") as f:
            print(json.dumps(event),file=f)
        return path

    def show(self, key):
        return self.query("brief", key, "--full")

    def audited(self,key,decision="通过",**opts):
        turn=self.show(key)["执行轮次"]
        params=dict(轮次=turn,工作区=str(self.home),标准="逐项对照",**opts)
        job=self.query("audit",key,json.dumps(params))
        with patch.object(notify,"prepare",return_value=None):
            self.finish_job(job,json.dumps(dict(状态=decision,结论="逐项核实",证据="独立报告.md",风险=[])))
        receipt=next(r for r in self.take() if r["编号"]==key)
        self.assertEqual(receipt["独立验收"]["决定"],decision)
        return job["请求"]

    def event(self, key, msg="", kind="task_complete", tid=None):
        sid, turn = self.turns[key]
        row = dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                   payload=dict(type=kind, turn_id=tid or turn, last_agent_message=msg))
        with (self.root / sid).open("a") as f:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def independent(self, effort="xhigh", model="gpt-6.3-astra"):
        sid, tid = uid(), uid()
        self.db.execute("INSERT INTO threads VALUES (?,?,?,?)", (sid, str(self.root/sid), model, effort))
        self.db.commit()
        self.turns[sid] = sid, tid
        self.event(sid, kind="task_started")
        self.context(sid, model, effort)
        return sid, json.dumps(dict(threadId=sid, turnId=tid))

    def test_lead_checks_model_separately_from_effort(self):
        expected = {"model": "gpt-6.3-astra", "thinking": "xhigh"}
        self.assertEqual(self.query("boot")["lead_params"], expected)
        sid, receipt = self.independent(model="gpt-6.1-terra")
        with self.assertRaisesRegex(ValueError, "gpt-6.3-astra"):
            self.cli("lead", "T-001", receipt)
        self.db.execute("UPDATE threads SET model='gpt-6.3-astra' WHERE id=?", (sid,))
        self.db.commit()
        with self.assertRaisesRegex(ValueError, "首轮"):
            self.cli("lead", "T-001", receipt)
        self.assertFalse(self.query("boot")["projects"])
        sid, receipt = self.independent()
        self.cli("lead", "T-001", receipt)
        with patch.dict(os.environ, CODEX_THREAD_ID=sid):
            info = self.query("boot")
            self.assertEqual(info["lead_params"]["model"], expected["model"])
            self.assertEqual(info["worker_params"], board.worker_params(self.root))
            next_turn = uid()
            self.event(sid, kind="task_started", tid=next_turn)
            with self.assertRaisesRegex(ValueError, "gpt-6.3-astra"):
                self.cli("boot")
            self.context(sid, "gpt-6.1-terra", "xhigh", tid=next_turn)
            with self.assertRaisesRegex(ValueError, "gpt-6.3-astra"):
                self.take()
            with self.assertRaisesRegex(ValueError, "gpt-6.3-astra"):
                self.cli("update", "T-001", json.dumps({"进度": "不应写入"}))

    def next_lead_turn(self,sid):
        tid=uid()
        self.event(sid,kind="task_started",tid=tid)
        self.context(sid,"gpt-6.3-astra","xhigh",tid=tid)

    def project_child(self):
        sid,receipt=self.independent()
        self.cli("lead","T-001",receipt)
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            self.cli("add","T-004",json.dumps(dict(名称="子项",来源="T-001",目标="开发",下一步="执行")))
        return sid

    def linked_coordination(self):
        sid=self.project_child()
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            self.cli("submit","T-001",json.dumps(dict(类型="受阻",协调="跨项目资源",事项="设备",影响="整体",
                     结论="请调配设备",证据="设备清单",风险="待确认")))
        self.query("boot","--take")
        args=dict(来源="T-001",事项="设备",目标="确认设备",下一步="核对",名称="协调")
        self.cli("add","T-005",json.dumps(args))
        with self.assertRaisesRegex(ValueError,"T-005"):
            self.cli("add","T-006",json.dumps(args))
        w=self.query("worker","T-005",json.dumps(dict(工作区=str(self.home),标准="逐项对照")))
        self.finish_job(w,json.dumps(dict(状态="完成",结论="核对完毕",证据="设备清单记录",风险=[])))
        result,=self.query("boot","--take")["new_taken"]
        self.assertIn("协调结果",result["next_hint"])
        return sid,w["请求"]

    def test_coordination_resolve_releases_only_with_confirmation(self):
        sid,tid=self.linked_coordination()
        opts=dict(轮次=tid,决定="免验收",理由="已核对",协调结果="已落实")
        self.cli("resolve","T-005",json.dumps(opts))
        self.cli("resolve","T-005",json.dumps(opts))
        self.assertEqual(self.show("T-001")["状态"],"进行中")
        self.assertEqual(self.show("T-005")["状态"],"已完成")
        self.assertFalse(self.take())
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            msg,=self.query("boot","--resume")["new_taken"]
            self.assertEqual((msg["项目事件"],msg["协调单"]),("协调已落实","T-005"))
            self.assertFalse(self.take())

    def test_coordination_lookup_is_not_authorization(self):
        sid,tid=self.linked_coordination()
        opts=dict(轮次=tid,决定="免验收",理由="仅完成核对",协调结果="未落实")
        self.cli("batch","-",raw=json.dumps([["resolve","T-005",opts]]))
        self.assertEqual(self.show("T-001")["状态"],"受阻")
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            self.assertFalse(self.take())
        self.cli("update","T-001",json.dumps(dict(事项="设备",协调结果="已落实",进度="用户确认已调配")))
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            self.assertEqual(len(self.take()),1)

    def context(self, key, model="gpt-6.1-terra", effort="max", tid=None):
        sid, turn = self.turns[key]
        ctx = dict(type="turn_context", payload=dict(turn_id=tid or turn, model=model, effort=effort))
        with (self.root / sid).open("a") as output:
            print(json.dumps(ctx), file=output)

    def test_legacy_project_migrates_once_and_keeps_turn_history(self):
        root=self.home/"migration"
        root.mkdir()
        keys=["T-091","T-100","T-102","T-107","T-108"]
        data=dict(版本=1,看板=str(self.home/store.BOARD),记录=[],变更=[],原始记录={},刷新时间=self.stamp)
        for key in keys:
            board.mutate(data,"add",key,dict(名称=key,来源="测试",目标="核对",下一步="派发"),self.stamp)
        data["项目"]={keys[0]:dict(原计划=keys[1:],追加=[])}
        sid,first,second=uid(),uid(),uid()
        row=board.record(data,"T-100")
        row["补充"]=["长备注"*1000]
        row["产物"]=["材料"*1000]
        for fields in [dict(来源会话=sid,执行轮次=first,状态="进行中"),dict(验收="退回",状态="受阻"),
                       dict(执行轮次=second,状态="已派发"),dict(进度="新进度")]:
            before=dict(row)
            board.mutate(data,"update","T-100",fields,self.stamp)
            data["变更"][-1]["原记录"]=before
        self.assertEqual(board.rounds(data),{"T-100":2})
        self.assertEqual(board.rework(data)["T-100"]["累计退回"],1)
        (root/store.STATE).write_text(store.dump(data))
        with patch.object(self,"root",root):
            self.cli("update","T-102",json.dumps({"补充":"新备注"}))
            state=(root/store.STATE).read_bytes()
            self.assertEqual(state.count(b"\n"),1)
            self.assertEqual(json.loads(state)["变更"],[])
            log=root/store.CHANGELOG
            self.assertEqual(json.loads(state)["变更字节"],log.stat().st_size)
            self.assertNotIn("长备注",log.read_text())
            changes=self.query("history","T-100")["变更"]
            self.assertEqual(len(changes),5)
            self.assertIsNone(changes[0]["原记录"])
            self.assertEqual(changes[2]["原记录"]["执行轮次"],first)
            self.assertEqual(changes[2]["原记录"]["验收"],"待验收")
            self.assertEqual(self.query("brief","T-100")["累计退回"],1)
            self.assertEqual(self.query("brief","T-100")["累计派发"],2)
            self.assertFalse((root/store.PENDING).exists())
            self.cli("check")

    def test_uncommitted_log_tail_does_not_duplicate_history(self):
        state=self.root/store.STATE
        before=state.read_bytes()
        with patch.object(store,"atomic",side_effect=OSError("主文件写入失败")):
            with self.assertRaises(OSError):
                self.cli("update","T-001",json.dumps({"补充":"未提交"}))
        self.assertEqual(state.read_bytes(),before)
        self.assertEqual(len(self.query("history","T-001")["变更"]),1)
        self.cli("update","T-001",json.dumps({"补充":"已提交"}))
        changes=self.query("history","T-001")["变更"]
        self.assertEqual(len(changes),2)
        self.assertEqual(changes[-1]["变更内容"],dict(补充=["已提交"]))
        self.cli("check")

    def test_check_detects_malformed_or_unregistered_log_entries(self):
        log=self.root/store.CHANGELOG
        original=log.read_bytes()
        for extra,reason in [(b"{\n","JSON"),(store.compact(dict(编号="T-999")),"编号")]:
            log.write_bytes(original+extra)
            with self.assertRaisesRegex(ValueError,reason):
                self.cli("check")

    def test_no_markdown_export_and_cache_errors_do_not_undo_state(self):
        page,archive=self.root/store.BOARD,self.root/store.ARCHIVE
        self.cli("check")
        self.cli("update","T-001",json.dumps(dict(进度="已核实")))
        self.assertFalse(page.exists())
        self.assertFalse(archive.exists())
        self.cli("plan","T-001",json.dumps(dict(原计划=["T-002"])))
        self.assertTrue((self.root/"T-001.json").is_file())
        self.assertFalse(page.exists())
        self.assertFalse(archive.exists())
        errors=StringIO()
        with patch.object(board,"project",side_effect=OSError("摘要失败")), redirect_stderr(errors):
            self.cli("update","T-001",json.dumps({"补充":"摘要失败后仍可读"}))
        self.assertIn("摘要失败",errors.getvalue())
        self.assertEqual(self.show("T-001")["补充"],["摘要失败后仍可读"])

    def test_steady_service_and_running_job_only_write_heartbeat(self):
        self.cli("add","S-001",json.dumps(dict(名称="巡检",来源="测试",目标="连接",下一步="检查",检查方式="钉钉")))
        job=self.query("worker","T-001",json.dumps(dict(工作区=str(self.home),标准="核对")))
        with patch.object(notify,"ding",return_value=("在线","稳定")):
            self.stamp="2026-12-22 09:01:00"
            self.cli("refresh")
            self.assertEqual(self.show("T-001")["状态"],"进行中")
            self.stamp="2026-12-22 09:02:00"
            with patch.object(store,"atomic",wraps=store.atomic) as write:
                self.cli("refresh")
                refresh.main(self.root,finished_request=job["请求"])
                self.assertEqual([call.args for call in write.call_args_list],
                                 [(self.root/store.HEARTBEAT,(self.stamp+"\n").encode())]*2)
        self.assertEqual(self.show("S-001")["最近活动"],"2026-12-22 09:01:00")
        self.assertIn("最近检查 "+self.stamp,self.cli("check"))
        with patch.object(notify,"ding",return_value=("需检查","断开")):
            self.stamp="2026-12-22 09:03:00"
            self.cli("refresh")
        self.assertEqual(self.show("S-001")["最近活动"],self.stamp)
        (self.root/store.HEARTBEAT).write_text("2026-12-22 09:00:00\n")
        self.assertIn("最近检查 "+self.stamp,self.cli("check"))

    def test_background_refresh_and_local_maintenance_without_thread(self):
        with patch.dict(os.environ):
            del os.environ["CODEX_THREAD_ID"]
            self.cli("update", "T-003", json.dumps({"补充":"本机维护"}))
            self.stamp = "2026-12-22 09:05:00"
            self.cli(str(self.root/store.BOARD))
            self.assertEqual(self.show("T-003")["补充"], ["本机维护"])
            self.assertEqual(json.loads((self.root/store.STATE).read_bytes())["刷新时间"], "2026-12-22 09:00:00")
            self.assertIn("最近检查 " + self.stamp, self.cli("check"))
            self.assertEqual(self.query("boot","--take"),{"role":"worker"})

    def test_worker_does_not_commit_pending_transaction(self):
        before = (self.root / store.STATE).read_bytes()
        data = json.loads(before)
        heads = ["", ""]
        board.mutate(data, "update", "T-001", {"补充":"恢复备注"}, self.stamp)
        pending = self.root / store.PENDING
        pending.write_text(store.dump({"旧正文":heads, "新记录":data}))
        with patch.dict(os.environ, CODEX_THREAD_ID=uid()):
            with self.assertRaises(ValueError):
                self.cli("boot", "--resume", "--expect-project", "T-001")
        self.assertTrue(pending.exists())
        self.assertEqual((self.root / store.STATE).read_bytes(), before)
        self.assertEqual(self.show("T-001")["补充"], ["恢复备注"])
        self.assertFalse(pending.exists())

    def test_registration_can_finish_during_unlocked_boot_wait(self):
        self.cli("plan","T-001",json.dumps(dict(原计划=["T-002"])))
        self.deliver("T-002")
        sid, receipt = self.independent()

        def register_while_waiting(_):
            with (self.root/".lock").open("a") as probe:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with patch.dict(os.environ, CODEX_THREAD_ID=board.HUB):
                self.cli("lead", "T-001", receipt)

        with patch.dict(os.environ, CODEX_THREAD_ID=sid):
            with patch("refresh.time.sleep", side_effect=register_while_waiting):
                result = self.query("boot", "--resume", "--expect-project", "T-001")
            self.assertEqual(result["role"], "lead")
            self.assertEqual([r["编号"] for r in result["new_taken"]], ["T-002"])
            self.assertFalse(self.query("boot", "--take")["new_taken"])
        self.assertFalse(self.take())

    def test_wrong_expected_project_never_claims(self):
        self.cli("plan","T-001",json.dumps(dict(原计划=["T-002"])))
        sid, receipt = self.independent()
        self.cli("lead", "T-001", receipt)
        with patch.dict(os.environ, CODEX_THREAD_ID=sid):
            with self.assertRaises(ValueError):
                self.cli("plan", "T-001", json.dumps(dict(原计划=["T-002"],追加=["T-003"])))
            self.deliver("T-002")
            with self.assertRaises(ValueError):
                self.cli("boot", "--resume", "--expect-project", "T-003")
            self.assertEqual(len(self.query("boot","--take")["new_taken"]), 1)

    def outbound_job(self, key="T-001"):
        return self.query("worker",key,json.dumps(dict(工作区=str(self.home),外发="是",
            标准="按授权执行一次外发操作",范围="明确授权单次外发")))

    def outbound_line(self, evidence="msg-123"):
        return json.dumps(dict(状态="完成",结论="已发送",证据=evidence,风险=[]))

    def test_snapshot_binds_original_evidence_and_rejects_retired_delivery_field(self):
        with self.assertRaises(ValueError):
            self.query("worker","T-001",json.dumps(dict(工作区=str(self.home),交付="消息回执",标准="发消息",范围="单次")))
        worker=self.outbound_job()
        self.assertEqual(worker["执行级别"],"L1")
        self.finish_job(worker,self.outbound_line())
        self.take()
        state=self.root/store.STATE
        data=store.parse(state.read_bytes())
        tid=worker["请求"]
        item=data["调度"][tid]
        item["证据"]="msg-321"
        state.write_bytes(store.compact(data))
        with self.assertRaisesRegex(ValueError,"证据变化"):
            self.cli("audit","T-001",json.dumps(dict(轮次=tid)))
        with self.assertRaisesRegex(ValueError,"证据变化"):
            self.cli("resolve","T-001",json.dumps(dict(轮次=tid,决定="免验收",理由="已回读")))
        self.assertEqual(self.launched.call_count,1)

    def test_supplement_requires_latest_review_and_confirmed_session(self):
        tid=self.deliver()
        self.take()
        a=self.query("audit","T-001",json.dumps(dict(轮次=tid)))
        self.context_log(a)
        self.finish_job(a,json.dumps(dict(状态="受阻",结论="缺版本",证据="未核实")))
        self.take()
        for patch_data in ({},dict(上次验收=uid(),本轮="版本"),dict(上次验收=a["请求"])):
            with self.assertRaisesRegex(ValueError,"补验"):
                self.cli("audit","T-001",json.dumps(dict(轮次=tid,**patch_data)))
        aid=self.audited("T-001",上次验收=a["请求"],本轮="核对新版本",复用=True)
        self.assertEqual(self.launched.call_args.args[1]["会话"],a["会话"])
        with self.assertRaises(ValueError):
            self.cli("resolve","T-001",json.dumps(dict(轮次=tid,验收轮次=a["请求"])))
        result=self.query("resolve","T-001",json.dumps(dict(轮次=tid,验收轮次=aid)))
        self.assertEqual(result["状态"],"已完成")

    def test_reference_scope_and_removed_dispatch_fields(self):
        self.deliver()
        for args in (dict(清单=[]),dict(交付模式="测试"),dict(参考任务="T-002")):
            with self.assertRaises(ValueError):
                self.work("T-002",**args)
        self.work("T-002",参考任务="T-001")
        prompt=self.launched.call_args.args[-1]
        self.assertEqual(json.loads(prompt.splitlines()[-1])["参考证据"]["证据"],"记录 123")
        sid,receipt=self.independent()
        self.cli("lead","T-003",receipt)
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            self.cli("add","T-004",json.dumps(dict(名称="子项",来源="T-003",目标="调查",下一步="执行")))
            with self.assertRaisesRegex(ValueError,"同一责任范围"):
                self.work("T-004",参考任务="T-001")

    def test_general_outbound_uses_json_on_both_roles(self):
        w=self.query("worker","T-001",json.dumps(dict(工作区=str(self.home),标准="发送附件",外发="是")))
        self.assertEqual(w["回传协议"],"JSON")
        self.finish_job(w,json.dumps(dict(状态="完成",结论="已发",证据="附件ID")))
        self.take()
        a=self.query("audit","T-001",json.dumps(dict(轮次=w["请求"])))
        self.assertEqual(a["回传协议"],"JSON")
        self.assertIn("禁止发送或重发",self.launched.call_args.args[-1])
        self.finish_job(a,json.dumps(dict(状态="通过",结论="已核对",证据="原记录")))
        self.assertEqual(self.take()[0]["独立验收"]["决定"],"通过")

    def ready(self,job,**payload):
        folder=self.root/"cfuse"/job["请求"]
        folder.mkdir(parents=True)
        (folder/"result.json").write_text(json.dumps(dict(会话=job["会话"],请求=job["请求"],**payload)))

    def test_finished_callback_is_scoped_and_timer_cannot_duplicate(self):
        first,other=[self.query("worker",k,json.dumps(dict(工作区=str(self.home),标准="只读")))
                     for k in ("T-001","T-002")]
        self.ready(first,末行=json.dumps(dict(状态="完成",结论="交付",证据="定位",风险=[])))
        self.ready(other,末行=json.dumps(dict(状态="完成",结论="交付",证据="定位",风险=[])))
        with patch.object(notify,"ding",side_effect=AssertionError("unrelated check")):
            for req in [uid(),first["请求"],first["请求"]]:
                refresh.main(self.root,finished_request=req)
        self.queue.assert_called_once()
        self.assertEqual([r["编号"] for r in self.take()],["T-001"])
        self.cli("refresh")
        refresh.main(self.root,finished_request=other["请求"])
        self.assertEqual(self.queue.call_count,2)
        self.assertEqual([r["编号"] for r in self.take()],["T-002"])
        self.assertEqual(self.take(),[])

    def test_event_and_timer_race_delivers_at_most_once(self):
        import concurrent.futures
        import threading
        job=self.query("worker","T-001",json.dumps(dict(工作区=str(self.home),标准="只读")))
        self.ready(job,末行=json.dumps(dict(状态="完成",结论="交付",证据="定位",风险=[])))
        gate=threading.Barrier(3)
        def run(req):
            gate.wait(timeout=5)
            refresh.main(self.root,finished_request=req)
        with patch.object(sys,"argv",["refresh.py","refresh"]),concurrent.futures.ThreadPoolExecutor(3) as pool:
            list(pool.map(run,[job["请求"],None,job["请求"]]))
        self.queue.assert_called_once()
        self.assertEqual(len(self.take()),1)
        self.assertFalse(self.take())

    def test_budget_stop_preserves_valid_worker_receipts(self):
        for key,kind,risk in [("T-001","完成","无"),("T-002","阶段完成","需复核"),("T-003","完成","达到上限")]:
            w=self.query("worker",key,json.dumps(dict(工作区=str(self.home),标准="交付")))
            self.ready(w,末行=json.dumps(dict(状态=kind,结论="交付",证据="定位.md",风险=[] if risk=="无" else [risk])),预算统计=dict(收尾原因="达到上限"),
                       空正文补抽="已回传")
            self.cli("refresh")
            receipt,=self.take()
            self.assertEqual(receipt["类型"],kind)
            self.assertEqual(receipt["空正文补抽"],"已回传")
            self.assertEqual(receipt["风险"],"需复核。达到上限" if risk=="需复核" else "达到上限")
            self.assertEqual(self.show(key)["状态"],"待验收")
            job=self.query("history",key)["调度"][0]["执行委托"]
            self.assertTrue(job["格式已核实"])
            self.assertEqual(job["空正文补抽"],"已回传")

    def test_format_repair_propagates_to_receipt_and_history(self):
        w=self.query("worker","T-001",json.dumps(dict(工作区=str(self.home),标准="交付")))
        self.ready(w,末行=json.dumps(dict(状态="完成",结论="已修复格式",证据="定位.md",风险=[])),格式补抽="已回传")
        self.cli("refresh")
        receipt,=self.take()
        self.assertEqual(receipt["类型"],"完成")
        self.assertEqual(receipt["格式补抽"],"已回传")
        job=self.query("history","T-001")["调度"][0]["执行委托"]
        self.assertTrue(job["格式已核实"])
        self.assertEqual(job["格式补抽"],"已回传")

    def test_budget_stop_only_blocks_invalid_audit(self):
        for key,line,expected in [("T-001",json.dumps(dict(状态="通过",结论="已核对",证据="定位.md",风险=[])),"通过"),
                                  ("T-002",json.dumps(dict(状态="退回",结论="有遗漏",证据=["定位"],风险=["需补验"])),"退回"),
                                  ("T-003","无有效结论","受阻")]:
            args=dict(工作区=str(self.home),标准="交付")
            w=self.query("worker",key,json.dumps(args))
            self.finish_job(w,json.dumps(dict(状态="完成",结论="交付",证据="定位.md",风险=[])))
            self.take()
            audit=self.query("audit",key,json.dumps(dict(args,轮次=w["请求"])))
            self.ready(audit,末行=line,预算统计=dict(收尾原因="达到上限"))
            self.cli("refresh")
            report=self.take()[0]["独立验收"]
            self.assertEqual(report["决定"],expected)
            self.assertIn("达到上限",report["风险"])
            if expected=="通过":
                self.assertEqual(report["风险"],"达到上限")
            elif expected=="退回":
                self.assertIn("需补验",report["风险"])

    def cancel_request(self,key):
        return self.cli("cancel",key,json.dumps(dict(验收依据="用户撤销",结果="撤销")))

    def test_lead_prompt_and_registration_are_bound_to_first_turn(self):
        self.assertEqual(self.query("boot")["role"],"entry")
        args=json.dumps(dict(委托="负责人",输入="原需求",范围="本项目",本轮="规划",验收="核对版本"))
        prompt=self.query("prompt","T-001",args)
        self.assertEqual(board.pick(prompt,"model","thinking"),self.query("boot")["lead_params"])
        self.assertIn("boot --resume --expect-project T-001",prompt["prompt"])
        sid,receipt=self.independent()
        self.cli("lead","T-001",receipt)
        self.assertIn("无变化",self.cli("lead","T-001",receipt))
        with self.assertRaises(ValueError):
            self.cli("lead","T-001",json.dumps(dict(threadId=sid,turnId=uid())))
        with self.assertRaises(ValueError):
            self.cli("prompt","T-001",args)
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            self.assertEqual(self.query("boot","--resume","--expect-project","T-001")["project_id"],"T-001")

    def test_cancel_project_waits_for_child_and_reports_once(self):
        sid=self.project_child()
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            worker=self.work("T-004")
        self.cancel_request("T-001")
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            event,=self.take()
            self.assertEqual(event["项目事件"],"项目取消中")
            self.assertEqual(event["未结子任务"],["T-004"])
            self.cancel_request("T-004")
        self.cli("refresh")
        self.assertEqual(self.show("T-001")["状态"],"取消中")
        self.finish_job(worker,json.dumps(dict(状态="完成",结论="已执行",证据="记录")))
        for key in ("T-004","T-001"):
            self.assertEqual(self.show(key)["状态"],"已取消")
        self.assertEqual(self.take()[0]["项目事件"],"项目已取消")
        self.cli("refresh")
        self.assertEqual(self.take(),[])

    def test_cancel_waits_for_worker_then_reopen_only_reads_receipt(self):
        job=self.outbound_job()
        self.cancel_request("T-001")
        self.cancel_request("T-001")
        self.cli("refresh")
        row=self.show("T-001")
        self.assertEqual((row["状态"],row["执行轮次"]),("取消中",job["请求"]))
        reopen=dict(原因="用户要确认结果",下一步="核实原请求")
        with self.assertRaises(ValueError):
            self.outbound_job()
        with self.assertRaises(ValueError):
            self.cli("reopen","T-001",json.dumps(reopen))
        self.finish_job(job,self.outbound_line())
        self.assertEqual(self.show("T-001")["状态"],"已取消")
        item=self.query("brief","T-001","--full")["本轮"]
        self.assertIn("msg-123",item["证据"])
        self.assertIn("取消后收取",item)
        self.assertEqual(self.take(),[])
        with self.assertRaisesRegex(ValueError,"核对依据"):
            self.cli("reopen","T-001",json.dumps(reopen))
        self.cli("reopen","T-001",json.dumps(dict(reopen,核对依据="原请求已发送 msg-123")))
        self.outbound_job()
        prompt=self.launched.call_args.args[-1]
        self.assertIn("msg-123",prompt)
        self.assertIn("禁止重发",prompt)
        self.assertNotIn("外发一次",prompt)
        self.queue.assert_not_called()

    def test_required_audit_survives_worker_and_cannot_be_waived(self):
        self.cli("add","T-004",json.dumps(dict(名称="新任务",来源="用户",目标="交付",下一步="派发",验收策略="必须")))
        self.assertEqual(self.query("brief","T-004")["验收策略"],"必须")
        job=self.outbound_job()
        self.cli("update","T-001",json.dumps(dict(验收策略="必须")))
        self.finish_job(job,self.outbound_line())
        self.assertEqual(self.query("boot","--take")["new_taken"][0]["待办"],"audit")
        with self.assertRaises(ValueError):
            self.cli("update","T-001",json.dumps(dict(验收策略="按需")))
        with self.assertRaises(ValueError):
            self.cli("resolve","T-001",json.dumps(dict(轮次=job["请求"],决定="免验收",理由="已回读")))
        self.query("worker","T-002",json.dumps(dict(工作区=str(self.home),标准="交付",验收策略="必须")))
        self.assertEqual(self.query("brief","T-002")["验收策略"],"必须")
        self.assertEqual(self.query("brief","T-003")["验收策略"],"按需")

    def test_lead_waivers_close_children_but_do_not_replace_project_audit(self):
        sid=self.project_child()
        done=json.dumps(dict(类型="完成",结论="目标达成",证据="终验报告",风险="无"))
        params=dict(工作区=str(self.home),标准="逐项对照")
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            for key,level in (("T-004","L1"),("T-005","L2"),("T-006","L0")):
                if key!="T-004":
                    self.cli("add",key,json.dumps(dict(名称=level,来源="T-001",目标="核实",下一步="派发")))
                w=self.query("worker",key,json.dumps(dict(params,执行级别=level)))
                self.assertEqual(self.launched.call_args.args[1]["验收策略"],"按需")
                self.finish_job(w,json.dumps(dict(状态="完成",结论="已核实",证据="记录 123")))
                msg,=self.query("boot","--take")["new_taken"]
                self.assertEqual(msg["待办"],"负责人按需 audit 或 resolve 决定=免验收并填理由")
                waiver=json.dumps(dict(轮次=w["请求"],决定="免验收",理由="  中间结果可追溯  "))
                with patch.dict(os.environ,CODEX_THREAD_ID=board.HUB),self.assertRaises(ValueError):
                    self.cli("resolve",key,waiver)
                self.assertEqual(self.query("resolve",key,waiver)["状态"],"已完成")
                self.assertTrue(self.query("resolve",key,waiver)["重复"])
                self.assertEqual(self.show(key)["验收依据"],"项目负责人免验收。中间结果可追溯")
                info=self.query("brief",key,"--full")["本轮"]["验收证据"]
                self.assertEqual((info["决定人"],info["理由"]),(sid,"中间结果可追溯"))
                self.assertNotIn("验收轮次",info)
            self.cli("plan","T-001",json.dumps(dict(原计划=["T-004","T-005","T-006"])))
            with self.assertRaisesRegex(ValueError,"已确认的独立验收") as error:
                self.cli("submit","T-001",done)
            self.assertNotIn("缺独立验收",str(error.exception))
            self.cli("add","T-007",json.dumps(dict(名称="合版",来源="T-001",目标="整体确认",下一步="派发")))
            self.cli("plan","T-001",json.dumps(dict(追加=["T-007"],终验="T-007")))
            w=self.query("worker","T-007",json.dumps(params))
            self.finish_job(w,json.dumps(dict(状态="完成",结论="已合版",证据="合版记录")))
            self.take()
            a=self.audited("T-007")
            self.cli("resolve","T-007",json.dumps(dict(轮次=w["请求"],验收轮次=a,决定="通过")))
            data=store.parse((self.root/store.STATE).read_bytes())
            data["调度"][msg["执行轮次"]]["验收证据"]["决定人"]=board.HUB
            with self.assertRaisesRegex(ValueError,"免验收归档"):
                store.validate_all(data)
            with self.assertRaisesRegex(ValueError,"T-006.*缺独立验收"):
                board.check_project(data,"T-001")
            self.cli("submit","T-001",done)
        self.assertEqual(self.take()[0]["类型"],"完成")
        self.assertEqual(self.show("T-001")["状态"],"已完成")

    def test_final_context_is_stored_per_execution_and_audit_before_reuse(self):
        w=self.query("worker","T-001",json.dumps(dict(工作区=str(self.home),标准="核对输出")))
        self.context_log(w,inputs=71000,read=291000)
        log=self.context_log(w,inputs=2100,read=237000,write=545)
        self.finish_job(w,json.dumps(dict(状态="完成",结论="交付",证据="file.md",风险=[])))
        self.assertEqual(self.query("brief","T-001")["本轮"]["最终上下文"],239645)
        self.take()
        a=self.query("audit","T-001",json.dumps(dict(轮次=w["请求"])))
        self.assertNotEqual(w["会话"],a["会话"])
        self.context_log(a,inputs=1222,read=180000)
        self.finish_job(a,json.dumps(dict(状态="退回",结论="顺序错误",证据="a.md",风险=["未覆盖"])))
        self.take()
        self.cli("resolve","T-001",json.dumps(dict(轮次=w["请求"],验收轮次=a["请求"],下一步="修正",问题="排序")))
        follow=self.query("worker","T-001","{}")
        self.assertTrue(follow["复用"])
        self.assertEqual((follow["会话"],follow["上次上下文"]),(w["会话"],239645))
        self.stamp="2026-12-22 09:00:40"
        marker=self.root/"cfuse"/follow["请求"]/"started"
        self.ready(follow,末行=json.dumps(dict(状态="受阻",结论="缺依据",证据="未核实",风险=["未验证"])))
        marker.touch()
        tick=store.dt.datetime(2026,12,22,9,0,0,450000,tzinfo=store.TZ).timestamp()
        os.utime(marker,(tick,tick))
        self.cli("refresh")
        log.unlink()
        self.assertIsNone(self.query("brief","T-001")["本轮"]["最终上下文"])
        self.assertEqual(self.query("history","T-001")["调度"][0]["验收委托"][0]["最终上下文"],181222)

    def test_history_with_retired_extensions_is_read_only(self):
        state=self.root/store.STATE
        data=store.parse(state.read_bytes())
        for i in range(4,231):
            key=f"T-{i:03d}"
            data["记录"].append(board.new_record(key,dict(名称=key,目标="存量",来源="测试",下一步="等待"),self.stamp))
        sid,tid=uid(),uid()
        row=board.record(data,"T-092")
        row.update(状态="已完成",验收="通过",回传="已收到",结果="完成",检查方式="轮次",来源会话=sid,
                   执行轮次=tid,对照检查={"统计文件":"不存在","基线日期":"旧值"})
        board.record(data,"T-091").update(状态="受阻",进度="暂停")
        data["项目"]={"T-091":dict(原计划=["T-092","T-093"],追加=[],验收表="不存在.md")}
        data["统筹"]={"T-091":dict(threadId=uid(),turnId=uid(),子任务=["T-092","T-093"])}
        data["调度"]={tid:dict(编号="T-092",来源会话=sid,执行轮次=tid,收取=self.stamp,通知="已领取",
                       类型="完成",结论="存档",证据="历史",风险="无",决定="通过",
                       执行委托=dict(角色="worker",请求=tid,会话=sid,结束=self.stamp,回传协议="TB1",清单=["旧"],本地测试={}))}
        active=board.record(data,"T-093")
        sid,tid=uid(),uid()
        active.update(来源会话=sid,执行轮次=tid,状态="进行中",检查方式="轮次")
        data["调度"][tid]=dict(编号="T-093",来源会话=sid,执行轮次=tid,
                             执行委托=dict(角色="worker",请求=tid,会话=sid,登记=self.stamp,清单=["旧"],本地测试={"out":"旧"}))
        state.write_bytes(store.compact(data))
        before={p:p.read_bytes() for p in self.root.iterdir() if p.is_file()}
        store.validate(row)
        store.validate_all(data)
        self.assertEqual(board.brief(row,1)["状态"],"已完成")
        self.assertEqual(self.query("project","T-091")["原计划完成"],"1/2")
        self.assertNotIn("验收表",self.query("project","T-091"))
        self.assertEqual(self.query("brief","T-091")["进度"],"暂停")
        self.assertNotIn("清单",self.query("brief","T-092")["本轮"])
        self.assertIn("对照检查",self.query("history","T-092")["当前"])
        self.assertIn("230",self.cli("check"))
        self.assertEqual(self.query("running","T-091","--json")[0]["编号"],"T-093")
        self.assertEqual(before,{p:p.read_bytes() for p in self.root.iterdir() if p.is_file()})
        with self.assertRaises(ValueError):
            self.cli("update","T-001",json.dumps(dict(对照检查={})))

    def test_l1_waiver_and_batch_rollback(self):
        tid=self.deliver()
        waiver=dict(轮次=tid,决定="免验收",理由="来源齐全")
        with self.assertRaises(ValueError):
            self.cli("resolve","T-001",json.dumps(waiver))
        self.assertEqual(self.query("boot")["inbox_counts"]["未领取"],1)
        self.assertEqual(self.take()[0]["执行级别"],"L1")
        self.assertEqual(self.take(),[])
        self.assertEqual(len(self.query("boot","--resume")["pending_inbox"]),1)
        batch=[["resolve","T-001",waiver]]
        with self.assertRaises(ValueError):
            self.cli("batch","-",raw=json.dumps([["review","T-001",waiver]]))
        with self.assertRaises(ValueError):
            self.cli("batch","-",raw=json.dumps(batch+[["update","T-999",{"补充":"无效"}]]))
        self.assertEqual(self.show("T-001")["状态"],"待验收")
        self.cli("batch","-",raw=json.dumps(batch))
        self.assertEqual(self.show("T-001")["验收"],"免验收")
        self.assertTrue(self.query("resolve","T-001",json.dumps(waiver))["重复"])

    def test_required_l1_and_snapshot_integrity(self):
        for key,required in (("T-001",True),("T-002",False)):
            tid=self.deliver(key,验收策略="必须" if required else "按需")
            self.take()
            waiver=json.dumps(dict(轮次=tid,决定="免验收",理由="明确"))
            if required:
                with self.assertRaises(ValueError):
                    self.cli("resolve",key,waiver)
                audit=self.audited(key)
                with self.assertRaises(ValueError):
                    self.cli("resolve",key,waiver)
            state=self.root/store.STATE
            raw=state.read_bytes()
            data=store.parse(raw)
            item=data["调度"][tid]
            self.assertEqual(item["收件快照"],store.signature([item[k] for k in board.REPORT_FIELDS]))
            decision=json.dumps(dict(轮次=tid,验收轮次=audit)) if required else waiver
            for field in ("结论","证据","风险"):
                data=store.parse(raw)
                data["调度"][tid][field]="变化"
                state.write_bytes(store.compact(data))
                with self.assertRaisesRegex(ValueError,"证据变化"):
                    self.cli("resolve",key,decision)
            state.write_bytes(raw)
            self.assertEqual(self.query("resolve",key,decision)["状态"],"已完成")

    def test_required_worker_completion_can_be_returned_before_audit(self):
        sid=self.project_child()
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            for key in ("T-005","T-006"):
                self.cli("add",key,json.dumps(dict(名称=key,来源="T-001",目标="整合",下一步="执行")))
            self.cli("plan","T-001",json.dumps(dict(原计划=["T-004","T-005","T-006"],终验="T-006")))
            for key,args in (("T-004",dict(执行级别="L3")),("T-005",dict(验收策略="必须")),("T-006",{})):
                tid=self.deliver(key,**args)
                self.assertEqual(self.take()[0]["待办"],"audit")
                request=dict(轮次=tid,决定="退回",问题="遮挡",下一步="修复布局",理由="宿主实渲确认按钮被遮挡")
                for field in ("问题","下一步"):
                    incomplete=request.copy()
                    del incomplete[field]
                    with self.assertRaisesRegex(ValueError,field):
                        self.cli("resolve",key,json.dumps(incomplete))
                for invalid in (dict(轮次=tid,决定="通过"),dict(轮次=tid,决定="免验收",理由="跳过"),
                                dict(request,理由="<!--注释-->"),dict(request,理由="两行\n理由")):
                    with self.assertRaises(ValueError):
                        self.cli("resolve",key,json.dumps(invalid))
                self.assertEqual(self.query("resolve",key,json.dumps(request))["状态"],"待派发")
                view=self.query("brief",key)
                self.assertEqual(view["累计退回"],1)
                self.assertEqual(view["未解决问题"],{"遮挡":1})
                proof=store.parse((self.root/store.STATE).read_bytes())["调度"][tid]["验收证据"]
                self.assertTrue(proof["直退复核"])
                self.assertEqual((proof["决定人"],proof["理由"]),(sid,request["理由"]))

    def test_project_final_gate_and_scope(self):
        sid=self.project_child()
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            self.assertEqual(self.query("boot")["role"],"lead")
            with self.assertRaises(ValueError):
                self.work("T-003")
            for key in ("T-005","T-006","T-007"):
                self.cli("add",key,json.dumps(dict(名称=key,来源="T-001",目标="整合",下一步="执行")))
            plan=dict(原计划=["T-004","T-005","T-006","T-007"],终验="T-006")
            with self.assertRaises(ValueError):
                self.cli("plan","T-001",json.dumps(dict(plan,验收表="旧")))
            self.cli("plan","T-001",json.dumps(plan))
            done=json.dumps(dict(类型="完成",结论="达标",证据="复核",风险="无"))
            for key,args in (("T-004",dict(执行级别="L3")),("T-005",dict(验收策略="必须")),("T-006",{})):
                tid=self.deliver(key,**args)
                msg,=self.take()
                self.assertEqual(msg["待办"],"audit")
                if key=="T-006":
                    self.assertEqual(msg["执行级别"],"L3")
                    with self.assertRaisesRegex(ValueError,"未结案子任务.*T-007"):
                        self.audited(key)
                    self.cancel_request("T-007")
                with self.assertRaises(ValueError):
                    self.cli("resolve",key,json.dumps(dict(轮次=tid,决定="免验收",理由="跳过")))
                aid=self.audited(key)
                with self.assertRaises(ValueError):
                    self.cli("resolve",key,json.dumps(dict(轮次=tid,验收轮次=aid)))
                self.cli("resolve",key,json.dumps(dict(轮次=tid,验收轮次=aid,决定="通过")))
            self.cli("reopen","T-007",json.dumps(dict(原因="追加需求",下一步="补充")))
            with self.assertRaisesRegex(ValueError,"未结案"):
                self.cli("submit","T-001",done)
            self.stamp="2026-12-22 09:02:00"
            self.cancel_request("T-007")
            with self.assertRaisesRegex(ValueError,"终验后交付"):
                self.cli("submit","T-001",done)
            self.cli("reopen","T-006",json.dumps(dict(原因="后续变更",下一步="重验")))
            tid=self.deliver("T-006")
            self.take()
            aid=self.audited("T-006")
            self.cli("resolve","T-006",json.dumps(dict(轮次=tid,验收轮次=aid,决定="通过")))
            self.cli("submit","T-001",done)
        state=self.root/store.STATE
        data=store.parse(state.read_bytes())
        board.record(data,"T-007")["归档时间"]="2026-12-22 09:03:00"
        state.write_bytes(store.compact(data))
        self.assertEqual(self.take()[0]["类型"],"受阻")
        self.assertEqual(self.show("T-001")["状态"],"受阻")

    def test_budget_stopped_outbound_requires_basis_before_read_only_audit(self):
        w=self.outbound_job()
        self.ready(w,末行=self.outbound_line(),预算统计=dict(收尾原因="达到工具次数上限"))
        self.cli("refresh")
        msg,=self.take()
        self.assertEqual((msg["类型"],msg["风险"]),("完成","达到工具次数上限"))
        args=dict(轮次=w["请求"])
        with self.assertRaisesRegex(ValueError,"核对依据"):
            self.cli("audit","T-001",json.dumps(args))
        a=self.query("audit","T-001",json.dumps(dict(args,核对依据="原会话已回读 msg-123")))
        self.assertIn("禁止发送或重发",self.launched.call_args.args[-1])
        self.finish_job(a,json.dumps(dict(状态="通过",结论="核验一致",证据="msg-123")))
        self.take()
        result=self.query("resolve","T-001",json.dumps(dict(args,验收轮次=a["请求"])))
        self.assertEqual(result["状态"],"已完成")

    def test_retry_requires_outbound_basis_and_prohibits_resend(self):
        for key,params in (("T-001",dict(外发="是",范围="单次外发")),("T-002",dict(外发="是"))):
            w=self.work(key,**params)
            self.ready(w,异常="连接中断",异常类型="断流",预算统计=dict(收尾原因="达到上限"))
            self.cli("refresh")
            self.assertEqual(self.take()[0]["类型"],"受阻")
            self.cli("resolve",key,json.dumps(dict(轮次=w["请求"],决定="受阻",下一步="核实")))
            for opts in ({},dict(核对依据="未知")):
                with self.assertRaisesRegex(ValueError,"核对依据"):
                    self.work(key,**opts)
            self.work(key,核对依据="已查原记录")
            prompt=self.launched.call_args.args[-1]
            self.assertIn("禁止重发",prompt)
            self.assertIn(w["请求"],prompt)

    def test_return_count_and_fresh_auditor(self):
        audits=set()
        for count in (1,2):
            tid=self.deliver()
            self.take()
            aid=self.audited("T-001","退回")
            audits.add(self.launched.call_args.args[1]["会话"])
            patch_data=dict(轮次=tid,验收轮次=aid,下一步="订正")
            with self.assertRaisesRegex(ValueError,"问题"):
                self.cli("resolve","T-001",json.dumps(patch_data))
            self.cli("resolve","T-001",json.dumps(dict(patch_data,问题="排序")))
            view=self.query("brief","T-001")
            self.assertEqual(view["未解决问题"],{"排序":count})
            self.assertEqual(view["累计退回"],count)
        self.assertEqual(len(audits),2)

    def test_reminders_bounded_and_ambiguous_queue_never_retried(self):
        with patch.object(notify,"activity",return_value=("idle",None)) as activity:
            self.deliver()
            for minutes,calls in ((4,1),(5,1),(10,2),(11,2),(30,3),(40,3),(50,3)):
                self.stamp=f"2026-12-22 09:{minutes:02d}:00"
                self.cli("refresh")
                self.assertEqual(self.queue.call_count,calls)
                if minutes==4:
                    activity.assert_not_called()
            self.assertEqual(len(self.take()),1)
            self.queue.side_effect=subprocess.TimeoutExpired("queue",12)
            with redirect_stderr(StringIO()):
                self.deliver("T-002")
                self.cli("refresh")
            self.assertEqual(self.queue.call_count,4)
            self.assertTrue(self.take()[0]["领取前投递待核"])

    def test_legacy_evidence_scan_snapshot_upgrades_cleanly(self):
        tid=self.deliver()
        self.take()
        data=store.parse((self.root/store.STATE).read_bytes())
        data["调度"][tid]["证据扫描版本"]=3
        data["调度"][tid]["收件快照"]="0"*64
        store.atomic(self.root/store.STATE,store.compact(data))
        aid=self.audited("T-001","通过")
        upgraded=store.parse((self.root/store.STATE).read_bytes())["调度"][tid]
        self.assertNotIn("证据扫描版本",upgraded)
        self.assertNotEqual(upgraded["收件快照"],"0"*64)
        self.cli("resolve","T-001",json.dumps(dict(轮次=tid,验收轮次=aid)))
        self.assertEqual(self.show("T-001")["状态"],"已完成")

    def test_stage_complete_can_be_resolved_directly_without_closing_task(self):
        sid=self.project_child()
        with patch.dict(os.environ,CODEX_THREAD_ID=sid):
            w1=self.query("worker","T-004",json.dumps(dict(工作区=str(self.home),标准="逐项对照",执行级别="L3",验收策略="必须")))
            self.finish_job(w1,json.dumps(dict(状态="阶段完成",结论="已完成草稿",证据="draft.md",风险=["未实跑"])))
            msg,=self.take()
            self.assertIn("直接 resolve（阶段通过/退回/受阻）",msg["待办"])
            for bad in (dict(轮次=w1["请求"],决定="通过"),
                        dict(轮次=w1["请求"],决定="免验收",理由="跳过")):
                with self.assertRaises(ValueError):
                    self.cli("resolve","T-004",json.dumps(bad))
            res1=self.query("resolve","T-004",json.dumps(dict(轮次=w1["请求"],决定="阶段通过",下一步="继续补全测试")))
            self.assertEqual(res1["状态"],"待验收")
            w2=self.query("worker","T-004",json.dumps(dict(工作区=str(self.home),标准="逐项对照",执行级别="L3")))
            self.finish_job(w2,json.dumps(dict(状态="阶段完成",结论="缺边界覆盖",证据="patch.diff",风险=[])))
            self.take()
            res2=self.query("resolve","T-004",json.dumps(dict(轮次=w2["请求"],决定="退回",问题="边界遗漏",下一步="补边界")))
            self.assertEqual(res2["状态"],"待派发")
            w3=self.query("worker","T-004",json.dumps(dict(工作区=str(self.home),标准="逐项对照",执行级别="L3")))
            self.finish_job(w3,json.dumps(dict(状态="完成",结论="全部完成",证据="final.log",风险=[])))
            final_msg,=self.take()
            self.assertEqual(final_msg["待办"],"audit")
            with self.assertRaises(ValueError):
                self.cli("resolve","T-004",json.dumps(dict(轮次=w3["请求"],决定="免验收",理由="不可跳过")))
            aid=self.audited("T-004","通过")
            res3=self.query("resolve","T-004",json.dumps(dict(轮次=w3["请求"],验收轮次=aid,决定="通过")))
            self.assertEqual(res3["状态"],"已完成")

    def test_default_codex_delegation_effort_choice_inheritance_and_lifecycle(self):
        def add_thread(sid, effort="high", model="gpt-6.3-astra"):
            self.db.execute("INSERT OR REPLACE INTO threads VALUES(?,?,?,?)", (sid, str(self.root / sid), model, effort))
            self.db.commit()
        def start_turn(key, sid, tid, effort, model="gpt-6.3-astra"):
            self.turns[key] = (sid, tid)
            with (self.root / sid).open("a") as f:
                f.write(json.dumps(dict(type="turn_context", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                        payload=dict(turn_id=tid, model=model, effort=effort))) + "\n")
            self.event(key, kind="task_started", tid=tid)

        boot=self.query("boot")
        self.assertEqual(boot["codex_params"]["thinking_choices"],["low","medium","high","xhigh","max"])
        # Default prompt uses direct execution mode with default medium effort and efficiency guidance
        p_def=self.query("prompt","T-001",json.dumps(dict(本轮="核对配置")))
        self.assertEqual((p_def["model"],p_def["thinking"]),("gpt-6.3-astra","medium"))
        self.assertIn("直接执行 Codex 会话",p_def["prompt"])
        self.assertIn("执行效率：",p_def["prompt"])
        self.assertIn("远程长任务：",p_def["prompt"])
        p_low=self.query("prompt","T-001",json.dumps(dict(推理强度="low",本轮="快速查询")))
        self.assertEqual((p_low["model"],p_low["thinking"]),("gpt-6.3-astra","low"))
        with self.assertRaises(ValueError):
            self.cli("prompt","T-001",json.dumps(dict(推理强度="ultra")))
        # Register a new Codex session with medium effort and verify idempotency + effort check
        sid,t1=uid(),uid()
        add_thread(sid,"medium")
        start_turn("T-001",sid,t1,"medium")
        self.cli("codex","T-001",json.dumps(dict(threadId=sid,turnId=t1,推理强度="medium")))
        self.assertIn("无变化",self.cli("codex","T-001",json.dumps(dict(threadId=sid,turnId=t1,推理强度="medium"))))
        with self.assertRaises(ValueError):
            self.cli("codex","T-001",json.dumps(dict(threadId=sid,turnId=uid(),推理强度="high")))
        # Complete turn 1 -> refresh polls & notifies HUB urgently
        self.event("T-001",msg="已完成初版分析，详见 config.py:12",kind="task_complete",tid=t1)
        self.cli("refresh")
        self.queue.assert_called_once()
        msg,=self.take()
        self.assertEqual((msg["编号"],msg["通道"],msg["推理强度"],msg["复用"]),("T-001","codex","medium",False))
        # Return for rework on the SAME session with higher effort (high)
        self.cli("resolve","T-001",json.dumps(dict(轮次=t1,决定="退回",问题="补边界",下一步="补充空值处理")))
        t2=uid()
        start_turn("T-001",sid,t2,"high")
        self.cli("codex","T-001",json.dumps(dict(threadId=sid,turnId=t2)))
        self.event("T-001",msg="已补齐空值处理并验证通过",kind="task_complete",tid=t2)
        self.cli("refresh")
        msg2,=self.take()
        self.assertEqual((msg2["推理强度"],msg2["复用"]),("high",True))
        res=self.query("resolve","T-001",json.dumps(dict(轮次=t2,决定="通过",理由="空值处理已确认")))
        self.assertEqual(res["状态"],"已完成")
        # Cross-task session inheritance: T-002 inherits T-001's Codex thread with xhigh effort
        t3=uid()
        start_turn("T-002",sid,t3,"xhigh")
        self.cli("codex","T-002",json.dumps(dict(threadId=sid,turnId=t3,推理强度="xhigh")))
        self.event("T-002",msg="继承上下文完成关联修改",kind="task_complete",tid=t3)
        self.cli("refresh")
        msg3,=self.take()
        self.assertEqual((msg3["编号"],msg3["会话"],msg3["推理强度"],msg3["复用"]),("T-002",sid,"xhigh",True))
        self.assertEqual(self.query("resolve","T-002",json.dumps(dict(轮次=t3,决定="通过")))["状态"],"已完成")
        # Aborted Codex turn & cancellation lifecycle on T-003 (with max effort)
        sid2,t4=uid(),uid()
        add_thread(sid2,"max")
        start_turn("T-003",sid2,t4,"max")
        self.cli("codex","T-003",json.dumps(dict(threadId=sid2,turnId=t4,推理强度="max")))
        self.event("T-003",kind="turn_aborted",tid=t4)
        self.cli("refresh")
        aborted,=self.take()
        self.assertEqual(aborted["类型"],"异常")
        self.cli("resolve","T-003",json.dumps(dict(轮次=t4,决定="受阻",下一步="核对中断原因后继续")))
        t5=uid()
        start_turn("T-003",sid2,t5,"high")
        self.cli("codex","T-003",json.dumps(dict(threadId=sid2,turnId=t5)))
        self.cancel_request("T-003")
        self.assertEqual(self.show("T-003")["状态"],"取消中")
        self.event("T-003",msg="已停止",kind="task_complete",tid=t5)
        self.cli("refresh")
        self.assertEqual(self.show("T-003")["状态"],"已取消")

    def test_ding_idle_is_healthy_and_reopened_project_resumes_on_child_dispatch(self):
        def fake_run(argv, **kw):
            if argv[0] == "/bin/launchctl":
                return subprocess.CompletedProcess(argv, 0, b"state = running\n", b"")
            payload = {"bus": {"live": {"source_state": {"state": state}, "consumers": [
                {"event_types": ["user_im_message_receive_at", "user_im_message_receive_o2o_all"], "received": 3, "dropped": 0}]}}}
            return subprocess.CompletedProcess(argv, 0, json.dumps(payload).encode(), b"")
        for state, expected in (("connected", "在线"), ("idle", "在线"), ("disconnected", "需检查")):
            with patch.object(notify.subprocess, "run", side_effect=fake_run):
                health, note = notify.ding()
                self.assertEqual(health, expected)
                self.assertIn(state, note)
        sid = self.project_child()
        with patch.dict(os.environ, CODEX_THREAD_ID=sid):
            self.cli("plan", "T-001", json.dumps(dict(原计划=["T-004"])))
            tid = self.deliver("T-004")
            self.take()
            aid = self.audited("T-004", "通过")
            self.cli("resolve", "T-004", json.dumps(dict(轮次=tid, 验收轮次=aid, 决定="通过")))
            self.cli("submit", "T-001", json.dumps(dict(类型="完成", 结论="初版完成", 证据="终验通过", 风险="无")))
        self.take()
        self.assertEqual(self.show("T-001")["状态"], "已完成")
        self.cli("reopen", "T-001", json.dumps(dict(原因="补充复测", 下一步="原负责人继续")))
        self.assertEqual(self.show("T-001")["状态"], "待派发")
        with patch.dict(os.environ, CODEX_THREAD_ID=sid):
            self.cli("add", "T-005", json.dumps(dict(名称="复测", 来源="T-001", 目标="补测", 下一步="派发")))
            self.work("T-005")
        self.assertEqual(self.show("T-001")["状态"], "进行中")

    def test_streamlined_cli_find_brief_full_note_update_and_cancel(self):
        # brief requires a key; brief --full returns full record fields (replaces show)
        with self.assertRaises(ValueError):
            self.cli("brief")
        self.cli("update", "T-001", json.dumps({"补充": "首条备注"}))
        self.cli("update", "T-001", json.dumps({"补充": ["首条备注", "第二条"]}))
        full = self.query("brief", "T-001", "--full")
        self.assertEqual(full["补充"], ["首条备注", "第二条"])
        # cancel auto-fills 已取消/免验收 for T- and 已停用/免验收 for S-; archived allows 补充-only update
        self.cli("cancel", "T-001", json.dumps({"结果": "不再需要", "验收依据": "用户取消"}))
        self.assertEqual(self.show("T-001")["状态"], "已取消")
        self.cli("update", "T-001", json.dumps({"补充": "归档后补记"}))
        self.assertEqual(self.show("T-001")["补充"][-1], "归档后补记")
        with self.assertRaises(ValueError):
            self.cli("update", "T-001", json.dumps({"进度": "归档禁止改其他字段"}))
        self.cli("add", "S-001", json.dumps(dict(名称="监听", 来源="测试", 目标="健康", 下一步="监测", 检查方式="钉钉")))
        self.cli("cancel", "S-001", json.dumps({"结果": "已停用", "验收依据": "用户停用"}))
        self.assertEqual(self.show("S-001")["状态"], "已停用")
        # find lists active by default, --all lists everything including archived/closed, keyword searches all
        active_ids = [r[0] for r in self.query("find")]
        self.assertEqual(active_ids, ["T-002", "T-003"])
        all_ids = [r[0] for r in self.query("find", "--all")]
        self.assertEqual(all_ids, ["T-001", "T-002", "T-003", "S-001"])
        self.assertEqual([r[0] for r in self.query("find", "监听")], ["S-001"])

    def test_review_fixes_codex_validation_early_stop_waiver_and_ding_lock(self):
        # 1. poll_codex handles sqlite3.Error gracefully and early-breaks on task_started
        sid, t1, t2 = uid(), uid(), uid()
        self.db.execute("INSERT OR REPLACE INTO threads VALUES(?,?,?,?)", (sid, str(self.root / sid), "gpt-6.3-astra", "high"))
        self.db.commit()
        self.turns["T-001"] = (sid, t1)
        with (self.root / sid).open("a") as f:
            f.write(json.dumps(dict(type="turn_context", timestamp="2026-12-22T09:00:00+08:00",
                                    payload=dict(turn_id=t1, model="gpt-6.3-astra", effort="high"))) + "\n")
        self.event("T-001", kind="task_started", tid=t1)
        self.cli("codex", "T-001", json.dumps(dict(threadId=sid, turnId=t1, 推理强度="high")))
        def boom(_sid):
            raise sqlite3.OperationalError("database is locked")
        data = store.parse((self.root / store.STATE).read_bytes())
        self.assertFalse(board.poll_codex(data, board.record(data, "T-001"), self.stamp, boom))
        visited = []
        def tracked(_sid):
            visited.append("started")
            yield dict(type="task_started", turn_id=t1), None
            visited.append("past_started")
            yield dict(type="task_complete", turn_id=uid(), last_agent_message="old"), None
        self.assertFalse(board.poll_codex(data, board.record(data, "T-001"), self.stamp, tracked))
        self.assertEqual(visited, ["started"])

        # 2. Codex委托 respects 验收策略="必须" (blocks 免验收) and checks 调度 history for reused
        self.cli("update", "T-001", json.dumps(dict(验收策略="必须")))
        self.event("T-001", msg="完成", kind="task_complete", tid=t1)
        self.cli("refresh")
        self.take()
        with self.assertRaisesRegex(ValueError, "免验收"):
            self.cli("resolve", "T-001", json.dumps(dict(轮次=t1, 决定="免验收", 理由="试图跳过")))
        self.cli("resolve", "T-001", json.dumps(dict(轮次=t1, 决定="通过", 理由="入口核对")))
        # Re-bind T-002 to sid after T-001 archived (even if T-001 row later moved, 调度 has sid)
        self.turns["T-002"] = (sid, t2)
        with (self.root / sid).open("a") as f:
            f.write(json.dumps(dict(type="turn_context", timestamp="2026-12-22T09:00:05+08:00",
                                    payload=dict(turn_id=t2, model="gpt-6.3-astra", effort="medium"))) + "\n")
        self.event("T-002", kind="task_started", tid=t2)
        self.cli("codex", "T-002", json.dumps(dict(threadId=sid, turnId=t2)))
        self.assertTrue(self.show("T-002")["本轮"]["Codex委托"]["复用"])

        # 3. store.validate_all validates Codex委托 invariants
        bad = store.parse((self.root / store.STATE).read_bytes())
        bad["调度"][t2]["Codex委托"]["推理强度"] = "ultra"
        with self.assertRaisesRegex(ValueError, "Codex"):
            store.validate_all(bad)
        bad2 = store.parse((self.root / store.STATE).read_bytes())
        bad2["调度"][t2]["执行委托"] = dict(角色="worker", 请求=t2, 会话=sid)
        with self.assertRaisesRegex(ValueError, "并存"):
            store.validate_all(bad2)

        # 4. notify.ding() runs OUTSIDE exclusive .lock and throttles live healthy probes to 60s
        self.cli("add", "S-001", json.dumps(dict(名称="巡检", 来源="测试", 目标="连接", 下一步="检查", 检查方式="钉钉")))
        calls = []
        def unlocked_ding():
            with (self.root / ".lock").open("a+b") as lf:
                fcntl.flock(lf, fcntl.LOCK_EX | fcntl.LOCK_NB)
                fcntl.flock(lf, fcntl.LOCK_UN)
            calls.append(self.stamp)
            return ("在线", "稳定")
        with patch.object(notify, "ding", side_effect=unlocked_ding):
            self.stamp = "2026-12-22 09:01:00"
            self.cli("refresh")
            self.stamp = "2026-12-22 09:01:15"
            self.cli("refresh")  # Throttled (<60s while 在线)
            self.stamp = "2026-12-22 09:02:00"
            self.cli("refresh")  # >=60s -> probes again
        self.assertEqual(calls, ["2026-12-22 09:01:00", "2026-12-22 09:02:00"])

    def test_lead_codex_escalation_audit_waiver_downgrade_and_reassessment(self):
        import worker_budget as wb
        self.assertEqual([wb.PROFILES[k][2] for k in ("L0","L1","L2","L3")],[16000,32000,90000,180000])
        self.assertEqual((wb.ROUND_EFFORTS["常规执行"],wb.ROUND_EFFORTS["独立验收"],wb.ROUND_EFFORTS["定向修复"]),("medium","medium","high"))
        def add_thread(sid, effort="high", model="gpt-6.3-astra"):
            self.db.execute("INSERT OR REPLACE INTO threads VALUES(?,?,?,?)", (sid, str(self.root / sid), model, effort))
            self.db.commit()
        def start_turn(key, sid, tid, effort, model="gpt-6.3-astra"):
            self.turns[key] = (sid, tid)
            with (self.root / sid).open("a") as f:
                f.write(json.dumps(dict(type="turn_context", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                        payload=dict(turn_id=tid, model=model, effort=effort))) + "\n")
            self.event(key, kind="task_started", tid=tid)

        # local_config priority: env > config.json > default
        cfg_file = self.root / board.CONFIG
        cfg_file.write_text(json.dumps(dict(hub_thread_id="cfg-hub", ding_service="cfg-ding", worker_backend="cfuse")))
        with patch.object(board, "LIVE", self.root), patch.dict(os.environ, {}, clear=False):
            os.environ.pop("TASKBOARD_HUB_THREAD_ID", None)
            self.assertEqual(board.local_config("hub_thread_id", "TASKBOARD_HUB_THREAD_ID", "def"), "cfg-hub")
            os.environ["TASKBOARD_HUB_THREAD_ID"] = "env-hub"
            self.assertEqual(board.local_config("hub_thread_id", "TASKBOARD_HUB_THREAD_ID", "def"), "env-hub")

        lead_sid = self.project_child()
        with patch.dict(os.environ, CODEX_THREAD_ID=lead_sid):
            lb = self.query("boot")
            self.assertEqual(lb["codex_params"]["thinking_choices"],["low","medium","high","xhigh","max"])
            self.cli("add","T-005",json.dumps(dict(名称="次项",来源="T-001",目标="核验",下一步="派工")))
            self.cli("plan","T-001",json.dumps(dict(原计划=["T-004","T-005"],终验="T-004")))
            # brief on pending non-terminal subtask must report 按需 (not 必须!)
            self.assertEqual(self.query("brief","T-005")["验收策略"],"按需")
            self.assertEqual(self.query("brief","T-004")["验收策略"],"必须")
            # Hard gate: Lead CANNOT prompt or codex before >=2 unresolved cfuse rounds
            codex_sid, t1 = uid(), uid()
            add_thread(codex_sid,"xhigh")
            start_turn("T-005",codex_sid,t1,"xhigh")
            with self.assertRaisesRegex(ValueError,"至少 2 轮 cfuse"):
                self.cli("prompt","T-005",json.dumps(dict(推理强度="xhigh",本轮="定位根因")))
            with self.assertRaisesRegex(ValueError,"至少 2 轮 cfuse"):
                self.cli("codex","T-005",json.dumps(dict(threadId=codex_sid,turnId=t1,推理强度="xhigh")))
            # Non-terminal subtask misclassified as L3 can be downgraded to L2 on next worker round
            w_l3 = self.query("worker","T-005",json.dumps(dict(工作区=str(self.home),标准="核验",执行级别="L3")))
            self.finish_job(w_l3,json.dumps(dict(状态="阶段完成",结论="先定位",证据="a.py",风险=[])))
            self.take()
            self.cli("resolve","T-005",json.dumps(dict(轮次=w_l3["请求"],决定="阶段通过",下一步="降级常规完成")))
            # Still only 1 cfuse round -> hard gate still rejects
            with self.assertRaisesRegex(ValueError,"至少 2 轮 cfuse"):
                self.cli("codex","T-005",json.dumps(dict(threadId=codex_sid,turnId=t1,推理强度="xhigh")))
            w_l2 = self.query("worker","T-005",json.dumps(dict(工作区=str(self.home),标准="核验",执行级别="L2")))
            self.assertEqual(w_l2["执行级别"],"L2")
            self.finish_job(w_l2,json.dumps(dict(状态="阶段完成",结论="仍卡壳",证据="a.py",风险=[])))
            self.take()
            self.cli("resolve","T-005",json.dumps(dict(轮次=w_l2["请求"],决定="阶段通过",下一步="升 Codex 破局")))
            # Now >=2 cfuse stalls -> Lead can prompt & codex (still cannot create sub-lead or bind itself)
            p = self.query("prompt","T-005",json.dumps(dict(推理强度="xhigh",本轮="定位根因")))
            self.assertEqual(p["thinking"],"xhigh")
            with self.assertRaises(ValueError):
                self.cli("prompt","T-005",json.dumps(dict(委托="负责人")))
            with self.assertRaises(ValueError):
                self.cli("codex","T-005",json.dumps(dict(threadId=lead_sid,turnId=t1,推理强度="xhigh")))
            self.cli("codex","T-005",json.dumps(dict(threadId=codex_sid,turnId=t1,推理强度="xhigh")))
            self.assertEqual(self.query("brief","T-005")["验收策略"],"按需")
            self.event("T-005",msg="已修复并发竞态",kind="task_complete",tid=t1)
            self.cli("refresh")
            msg,=self.take()
            self.assertEqual((msg["编号"],msg["通道"]),("T-005","codex"))
            # Lead cannot close unaudited Codex turn as 通过, but CAN waive non-terminal optional subtask
            with self.assertRaises(ValueError):
                self.cli("resolve","T-005",json.dumps(dict(轮次=t1,决定="通过",理由="不得自验")))
            # Escalate T-004 (终验) after 2 cfuse stalls: cannot waive, MUST audit via cfuse audit directly on Codex turn
            for step in ("初测受阻","复测受阻"):
                w4 = self.query("worker","T-004",json.dumps(dict(工作区=str(self.home),标准="全量终验通过")))
                self.finish_job(w4,json.dumps(dict(状态="受阻",结论=step,证据="log",风险=[])))
                self.take()
                self.cli("resolve","T-004",json.dumps(dict(轮次=w4["请求"],决定="受阻",下一步="继续")))
            t2 = uid()
            start_turn("T-004",codex_sid,t2,"xhigh")
            self.cli("codex","T-004",json.dumps(dict(threadId=codex_sid,turnId=t2,推理强度="xhigh")))
            self.event("T-004",msg="终验修复完成并自测通过",kind="task_complete",tid=t2)
            self.cli("refresh")
            m4,=self.take()
            self.assertEqual(m4["验收策略"],"必须")
            with self.assertRaises(ValueError):
                self.cli("resolve","T-004",json.dumps(dict(轮次=t2,决定="免验收",理由="终验不可免")))
            # First close T-005 via waiver before T-004 final audit registration
            self.cli("resolve","T-005",json.dumps(dict(轮次=t1,决定="免验收",理由="由 T-004 终验统一覆盖")))
            # Audit T-004 Codex turn directly via cfuse audit!
            aud = self.query("audit","T-004",json.dumps(dict(轮次=t2,工作区=str(self.home),标准="全量终验通过")))
            self.assertEqual(aud["执行级别"],"L3")
            self.finish_job(aud,json.dumps(dict(状态="通过",结论="独立复核通过",证据="tests.log",风险=[])))
            self.take()
            r4 = self.query("resolve","T-004",json.dumps(dict(轮次=t2,验收轮次=aud["请求"],决定="通过")))
            self.assertEqual(r4["状态"],"已完成")
            proj = self.query("project","T-001")
            self.assertIn("T-004",proj["独验通过"])
            self.assertIn("T-005",proj["免验收"])
            # Project submit succeeds cleanly!
            self.cli("submit","T-001",json.dumps(dict(类型="完成",结论="项目交付",证据="T-004 独验通过",风险="无")))
        self.take()
        self.assertEqual(self.show("T-001")["状态"],"已完成")
        # Historical execution session in 调度 cannot be registered as a new Project Lead
        t_lead = uid()
        add_thread(codex_sid,"xhigh")
        start_turn("T-003",codex_sid,t_lead,"xhigh")
        with self.assertRaisesRegex(ValueError,"独立项目会话"):
            self.cli("lead","T-003",json.dumps(dict(threadId=codex_sid,turnId=t_lead)))
        # Verify Lead notification timing: immediate when sole subtask finishes, 30s batching when sibling in-flight
        self.assertEqual(notify.WINDOW,30)
        lead2, receipt2 = self.independent()
        self.cli("lead","T-003",receipt2)
        with patch.dict(os.environ, CODEX_THREAD_ID=lead2):
            self.cli("add","T-006",json.dumps(dict(名称="并一",来源="T-003",目标="a",下一步="派")))
            self.cli("add","T-007",json.dumps(dict(名称="并二",来源="T-003",目标="b",下一步="派")))
            w6 = self.query("worker","T-006",json.dumps(dict(工作区=str(self.home),标准="a")))
            w7 = self.query("worker","T-007",json.dumps(dict(工作区=str(self.home),标准="b")))
            # w6 finishes while w7 is still running -> held for 30s merge window
            self.stamp = "2026-12-22 09:05:00"
            self.ready(w6,末行=json.dumps(dict(状态="阶段完成",结论="a完",证据="a.txt",风险=[])))
            self.queue.reset_mock()
            self.cli("refresh")
            self.queue.assert_not_called()
            # At +30s -> delivered!
            self.stamp = "2026-12-22 09:05:30"
            self.cli("refresh")
            self.queue.assert_called_once()
            self.take()
            # Now w7 finishes alone (no parallel work left) -> immediate wakeup at +0s!
            self.stamp = "2026-12-22 09:06:00"
            self.ready(w7,末行=json.dumps(dict(状态="阶段完成",结论="b完",证据="b.txt",风险=[])))
            self.queue.reset_mock()
            self.cli("refresh")
            self.queue.assert_called_once()
            self.take()
            # Codex turn finishing while a sibling cfuse worker is running -> ALSO immediate wakeup at +0s!
            self.cli("resolve","T-006",json.dumps(dict(轮次=w6["请求"],决定="阶段通过",下一步="再查")))
            w6_2 = self.query("worker","T-006",json.dumps(dict(工作区=str(self.home),标准="a")))
            self.finish_job(w6_2,json.dumps(dict(状态="受阻",结论="卡壳2",证据="log",风险=[])))
            self.take()
            self.cli("resolve","T-006",json.dumps(dict(轮次=w6_2["请求"],决定="受阻",下一步="升Codex")))
            self.cli("resolve","T-007",json.dumps(dict(轮次=w7["请求"],决定="阶段通过",下一步="继续")))
            w7_2 = self.query("worker","T-007",json.dumps(dict(工作区=str(self.home),标准="b")))
            cs2, tc2 = uid(), uid()
            add_thread(cs2,"xhigh")
            start_turn("T-006",cs2,tc2,"xhigh")
            self.cli("codex","T-006",json.dumps(dict(threadId=cs2,turnId=tc2,推理强度="xhigh")))
            self.stamp = "2026-12-22 09:07:00"
            self.event("T-006",msg="Codex破局完成",kind="task_complete",tid=tc2)
            self.queue.reset_mock()
            self.cli("refresh")
            self.queue.assert_called_once()
            self.take()
            self.finish_job(w7_2,json.dumps(dict(状态="完成",结论="b终",证据="b.txt",风险=[])))
            self.take()
        # Verify 3+ round open Codex task emits form-reassessment next_hint (not effort downgrade or cfuse)
        cs, r1, r2, r3 = uid(), uid(), uid(), uid()
        add_thread(cs,"xhigh")
        for idx, tid in enumerate((r1, r2, r3), 1):
            start_turn("T-002",cs,tid,"xhigh")
            self.cli("codex","T-002",json.dumps(dict(threadId=cs,turnId=tid,推理强度="xhigh")))
            self.event("T-002",msg=f"第{idx}轮进展",kind="task_complete",tid=tid)
            self.cli("refresh")
            self.take()
            res = self.query("resolve","T-002",json.dumps(dict(轮次=tid,决定="阶段通过",下一步="继续")))
        self.assertIn("请复判根因、拆分目标或与用户对齐范围和标准",res["next_hint"])
        self.assertNotIn("cfuse",res["next_hint"])
        self.assertNotIn("降低推理强度",res["next_hint"])

    def test_check_project_accepts_legacy_passed_archives_without_weakening_modern_audit(self):
        sid = self.project_child()
        done = json.dumps(dict(类型="完成",结论="项目交付",证据="终验报告",风险="无"))
        with patch.dict(os.environ, CODEX_THREAD_ID=sid):
            self.cli("add","T-005",json.dumps(dict(名称="旧档一",来源="T-001",目标="历史",下一步="完成")))
            self.cli("add","T-006",json.dumps(dict(名称="旧档二",来源="T-001",目标="历史",下一步="完成")))
            self.cli("plan","T-001",json.dumps(dict(原计划=["T-004","T-005","T-006"],终验="T-004")))
        # Simulate 2 historical pre-v2 passed archives: T-005 not in 调度, T-006 in 调度 without 执行委托/验收证据
        state = self.root / store.STATE
        data = store.parse(state.read_bytes())
        t5_turn, t6_turn, old_sid = uid(), uid(), uid()
        for key, turn in (("T-005", t5_turn), ("T-006", t6_turn)):
            row = board.record(data, key)
            row.update(状态="已完成",验收="通过",验收依据="历史复核通过",结果="旧版已完成",
                       来源会话=old_sid,执行轮次=turn,回传="已收到",下一步=None,
                       结束时间="2026-12-21 22:00:00",归档时间="2026-12-21 22:00:00")
        data.setdefault("调度",{})[t6_turn] = dict(编号="T-006",来源会话=old_sid,执行轮次=t6_turn,
                                                登记="2026-12-21 21:00:00",收取="2026-12-21 21:30:00",
                                                通知="已领取",类型="完成",结论="旧版完成",证据="旧报告.md",
                                                风险="无",决定="通过",复核=dict(轮次=t6_turn,决定="通过",依据="历史复核通过"))
        state.write_bytes(store.compact(data))
        with patch.dict(os.environ, CODEX_THREAD_ID=sid):
            # Legacy archives alone must NOT satisfy confirmed/终验!
            with self.assertRaisesRegex(ValueError, "未结案"):
                self.cli("submit","T-001",done)
            # Modern cfuse subtask T-004 passes real independent audit
            self.stamp = "2026-12-22 09:05:00"
            tid = self.deliver("T-004")
            self.take()
            aid = self.audited("T-004")
            self.cli("resolve","T-004",json.dumps(dict(轮次=tid,验收轮次=aid,决定="通过")))
            proj = self.query("project","T-001")
            self.assertEqual(proj["独验通过"], ["T-004"])
            self.assertEqual(proj["历史已验数"], 2)
            # Tampering a modern cfuse subtask to drop 验收轮次 must STILL fail check_project
            tampered = store.parse(state.read_bytes())
            tampered["调度"][tid]["验收证据"].pop("验收轮次", None)
            with self.assertRaisesRegex(ValueError, "T-004 缺独立验收"):
                board.check_project(tampered, "T-001")
            # Untampered project submits cleanly with legacy archives preserved!
            self.cli("submit","T-001",done)
        self.assertEqual(self.take()[0]["类型"], "完成")
        self.assertEqual(self.show("T-001")["状态"], "已完成")

    def test_reliability_hardening_codex_replay_missing_pid_and_reverse_lines(self):
        # 1. Historical Codex turn A cannot be replayed after turn B on the same session/task
        sid, t1, t2 = uid(), uid(), uid()
        self.db.execute("INSERT INTO threads VALUES(?,?,?,?)", (sid, str(self.root / sid), "gpt-6.3-astra", "high"))
        self.db.commit()
        for tid in (t1, t2):
            self.turns["T-001"] = (sid, tid)
            with (self.root / sid).open("a") as f:
                f.write(json.dumps(dict(type="turn_context", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                        payload=dict(turn_id=tid, model="gpt-6.3-astra", effort="high"))) + "\n")
            self.event("T-001", kind="task_started", tid=tid)
            self.cli("codex", "T-001", json.dumps(dict(threadId=sid, turnId=tid, 推理强度="high")))
            self.event("T-001", msg=f"结果-{tid[:6]}", kind="task_complete", tid=tid)
            self.cli("refresh")
            self.take()
            self.cli("resolve", "T-001", json.dumps(dict(轮次=tid, 决定="阶段通过", 下一步="继续")))
        # Idempotent re-register of current turn t2 still returns 无变化
        self.assertIn("无变化", self.cli("codex", "T-001", json.dumps(dict(threadId=sid, turnId=t2, 推理强度="high"))))
        # Replaying historical turn t1 MUST be rejected and must NOT overwrite t1's history or t2's binding
        with self.assertRaisesRegex(ValueError, "历史轮次不可重复登记"):
            self.cli("codex", "T-001", json.dumps(dict(threadId=sid, turnId=t1, 推理强度="high")))
        self.assertEqual(self.show("T-001")["执行轮次"], t2)
        state = self.root / store.STATE
        self.assertEqual(store.parse(state.read_bytes())["调度"][t1]["决定"], "阶段通过")

        # 2. cfuse missing PID after start: startup grace & `started` PID recovery preserve late result.json
        w = self.query("worker", "T-002", json.dumps(dict(工作区=str(self.home), 标准="交付")))
        folder = self.root / "cfuse" / w["请求"]
        folder.mkdir(parents=True)
        (folder / "request.json").write_text("{}")
        data = store.parse(state.read_bytes())
        data["调度"][w["请求"]]["执行委托"].pop("进程", None)
        state.write_bytes(store.compact(data))
        # Within 30s startup grace with request.json present -> stays in-flight (not prematurely ended)
        self.stamp = "2026-12-22 09:00:10"
        self.cli("refresh")
        self.assertEqual(self.show("T-002")["状态"], "进行中")
        self.assertNotIn("结束", self.show("T-002")["本轮"]["执行委托"])
        # Runner writes `started` with its PID -> poll recovers job["进程"] and stays in-flight while alive
        (folder / "started").write_text("424242\n")
        with patch.object(cfuse, "_runner_alive", return_value=True):
            self.stamp = "2026-12-22 09:01:00"
            self.cli("refresh")
        self.assertEqual(self.show("T-002")["本轮"]["执行委托"]["进程"], 424242)
        self.assertEqual(self.show("T-002")["状态"], "进行中")
        # Late result.json arrives and is collected cleanly once
        (folder / "result.json").write_text(json.dumps(dict(
            会话=w["会话"], 请求=w["请求"], 末行=json.dumps(dict(状态="完成", 结论="迟到交付", 证据="ok.md", 风险=[])))))
        self.cli("refresh")
        receipt, = self.take()
        self.assertEqual((receipt["编号"], receipt["类型"], receipt["结论"]), ("T-002", "完成", "迟到交付"))

        # 3. PID reuse detection, live child pgrp hold, and oversized result.json guard
        w3 = self.query("worker", "T-003", json.dumps(dict(工作区=str(self.home), 标准="交付")))
        f3 = self.root / "cfuse" / w3["请求"]
        f3.mkdir(parents=True)
        # Current test process PID != cfuse_worker.py <f3> -> PID reuse detected as NOT alive
        self.assertFalse(cfuse._runner_alive(os.getpid(), f3))
        # While child.pid points to a live process group, read_result holds in-flight (returns None)
        (f3 / "started").write_text("999999\n")
        (f3 / "child.pid").write_text("888888\n")
        with patch.object(cfuse, "_runner_alive", return_value=False), patch.object(cfuse, "_group_alive", return_value=True):
            self.assertIsNone(cfuse.read_result(self.root, w3, stamp=self.stamp))
        # Once child pgrp exits, read_result reports unknown exit
        with patch.object(cfuse, "_runner_alive", return_value=False), patch.object(cfuse, "_group_alive", return_value=False):
            err = cfuse.read_result(self.root, w3, stamp=self.stamp)
            self.assertIn("进程结束", err["异常"])
        # Oversized result.json (> MAX_RESULT_BYTES) is rejected cleanly before loading
        with patch.object(cfuse, "MAX_RESULT_BYTES", 64):
            (f3 / "result.json").write_text("x" * 128)
            self.assertIn("回执过大", cfuse.read_result(self.root, w3)["异常"])

        # 4. notify.reverse_lines skips single oversized line without unbounded memory and preserves neighbors
        big = self.home / "rollout.jsonl"
        with patch.object(notify, "MAX_LINE_BYTES", 2048):
            big.write_bytes(b'{"a":1}\n' + (b"x" * 80000) + b'\n{"b":2}\n')
            lines = [ln for ln in notify.reverse_lines(big) if ln]
            self.assertEqual(lines, [b'{"b":2}', b'{"a":1}'])

    def test_codex_prompt_session_advisor_handoff_and_concurrency_guard(self):
        # 1. Brand-new task defaults to create_new (1 task = 1 thread)
        p0 = self.query("prompt", "T-001", json.dumps(dict(推理强度="high", 本轮="初始排查")))
        self.assertEqual(p0["session_action"], "create_new")
        self.assertNotIn("threadId", p0)
        self.assertNotIn("上轮交接", p0["prompt"])

        # Start T-001 on sid1
        sid1, t1 = uid(), uid()
        self.db.execute("INSERT INTO threads VALUES(?,?,?,?)", (sid1, str(self.root / sid1), "gpt-6.3-astra", "high"))
        self.db.commit()
        self.turns["T-001"] = (sid1, t1)
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="turn_context", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(turn_id=t1, model="gpt-6.3-astra", effort="high"))) + "\n")
        self.event("T-001", kind="task_started", tid=t1)
        self.cli("codex", "T-001", json.dumps(dict(threadId=sid1, turnId=t1, 推理强度="high")))

        # 2. Concurrency hard guard: T-002 CANNOT bind sid1 while T-001 is still active on sid1
        t2_bad = uid()
        self.turns["T-002"] = (sid1, t2_bad)
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="turn_context", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(turn_id=t2_bad, model="gpt-6.3-astra", effort="high"))) + "\n")
        self.event("T-002", kind="task_started", tid=t2_bad)
        with self.assertRaisesRegex(ValueError, "正被在途任务 T-001 占用"):
            self.cli("codex", "T-002", json.dumps(dict(threadId=sid1, turnId=t2_bad, 推理强度="high")))
        # Pre-flight prompt with 继承="T-001" while T-001 is active advises create_new
        p_busy = self.query("prompt", "T-002", json.dumps(dict(继承="T-001", 推理强度="medium", 本轮="发通知")))
        self.assertEqual(p_busy["session_action"], "create_new")
        self.assertIn("T-001", p_busy["session_reason"])

        # 3. Complete T-001 with healthy low context (50k) -> prompt for T-001 rework & T-002 inherit advise resume!
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(type="token_count", info=dict(last_token_usage=dict(input_tokens=50000))))) + "\n")
        self.event("T-001", msg="已确认 PR #14668 三个风险点，报告在 outputs/cr.md", kind="task_complete", tid=t1)
        self.cli("refresh")
        self.take()
        self.cli("resolve", "T-001", json.dumps(dict(轮次=t1, 决定="阶段通过", 下一步="继续核对")))
        p_resume = self.query("prompt", "T-001", json.dumps(dict(推理强度="high", 本轮="复核风险点")))
        self.assertEqual((p_resume["session_action"], p_resume["threadId"]), ("resume", sid1))
        self.assertIn("50,000", p_resume["session_reason"])
        p_inh = self.query("prompt", "T-002", json.dumps(dict(继承="T-001", 推理强度="medium", 本轮="同步结论给作者")))
        self.assertEqual((p_inh["session_action"], p_inh["threadId"]), ("resume", sid1))

        # 4. Separate thresholds for same-task continuation (80% of window, fallback 210k) vs cross-task 继承 (160k)
        #    and literal "compacted" text inside normal message content must NOT false-positive!
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="response_item", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(role="assistant", text='discussion of {"type":"compacted"} format'))) + "\n")
            f.write(json.dumps(dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(type="token_count", info=dict(
                                        model_context_window=258400,
                                        last_token_usage=dict(input_tokens=164000))))) + "\n")
        # Same-task at 164k/258.4k (63%, 0 compactions) MUST resume; cross-task 继承 (>=160k) MUST rotate with handoff
        p_same_mid = self.query("prompt", "T-001", json.dumps(dict(推理强度="high", 本轮="继续深挖")))
        self.assertEqual((p_same_mid["session_action"], p_same_mid["threadId"]), ("resume", sid1))
        self.assertIn("164,000/258,400", p_same_mid["session_reason"])
        p_inh_mid = self.query("prompt", "T-002", json.dumps(dict(继承="T-001", 推理强度="medium", 本轮="顺手外发")))
        self.assertEqual((p_inh_mid["session_action"], p_inh_mid["previous_threadId"]), ("create_new", sid1))
        self.assertIn("164,000/258,400", p_inh_mid["session_reason"])
        self.assertIn("outputs/cr.md", p_inh_mid["prompt"])

        # Same-task at 208k/258.4k (80%, >=206,720) rotates to create_new with automatic structured handoff!
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(type="token_count", info=dict(
                                        model_context_window=258400,
                                        last_token_usage=dict(input_tokens=208000))))) + "\n")
        p_rot = self.query("prompt", "T-001", json.dumps(dict(推理强度="high", 本轮="继续收尾")))
        self.assertEqual((p_rot["session_action"], p_rot["previous_threadId"]), ("create_new", sid1))
        self.assertIn("208,000/258,400", p_rot["session_reason"])
        self.assertIn("上轮交接", p_rot["prompt"])
        self.assertIn("outputs/cr.md", p_rot["prompt"])

        # Larger context window (475k) scales dynamically: 210k/475k (44%) resumes for same-task
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(type="token_count", info=dict(
                                        model_context_window=475000,
                                        last_token_usage=dict(input_tokens=210000))))) + "\n")
        p_large_win = self.query("prompt", "T-001", json.dumps(dict(推理强度="high", 本轮="大窗续办")))
        self.assertEqual((p_large_win["session_action"], p_large_win["threadId"]), ("resume", sid1))

        # Unknown context window falls back to 210k for same-task (185k resumes, 215k rotates)
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(type="token_count", info=dict(last_token_usage=dict(input_tokens=185000))))) + "\n")
        self.assertEqual(self.query("prompt", "T-001", json.dumps(dict(推理强度="high", 本轮="缺省窗续办")))["session_action"], "resume")
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(type="token_count", info=dict(last_token_usage=dict(input_tokens=215000))))) + "\n")
        self.assertEqual(self.query("prompt", "T-001", json.dumps(dict(推理强度="high", 本轮="缺省窗超限")))["session_action"], "create_new")

        # 5. Once sid1 has already spanned 2 tasks (T-001 + T-002), T-003 inheriting T-002 rotates to create_new!
        t2_ok = uid()
        self.turns["T-002"] = (sid1, t2_ok)
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="turn_context", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(turn_id=t2_ok, model="gpt-6.3-astra", effort="medium"))) + "\n")
            f.write(json.dumps(dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(type="token_count", info=dict(
                                        model_context_window=258400,
                                        last_token_usage=dict(input_tokens=60000))))) + "\n")
        self.event("T-002", kind="task_started", tid=t2_ok)
        self.cli("codex", "T-002", json.dumps(dict(threadId=sid1, turnId=t2_ok, 推理强度="medium")))
        self.event("T-002", msg="已发送私聊 msg-99", kind="task_complete", tid=t2_ok)
        self.cli("refresh")
        self.take()
        self.cli("resolve", "T-002", json.dumps(dict(轮次=t2_ok, 决定="通过", 理由="已确认")))
        p_stack = self.query("prompt", "T-003", json.dumps(dict(继承="T-002", 推理强度="medium", 本轮="第三项")))
        self.assertEqual(p_stack["session_action"], "create_new")
        self.assertIn("已跨 2 个任务", p_stack["session_reason"])
        self.assertIn("msg-99", p_stack["prompt"])

        # 6. A real Codex compaction record rotates even when post-compaction recent_context looks small (60k)
        with (self.root / sid1).open("a") as f:
            f.write(json.dumps(dict(type="compacted", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(message=""))) + "\n")
            f.write(json.dumps(dict(type="event_msg", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(type="token_count", info=dict(
                                        model_context_window=258400,
                                        last_token_usage=dict(input_tokens=60000))))) + "\n")
        p_cmp = self.query("prompt", "T-001", json.dumps(dict(推理强度="high", 本轮="压缩后继续")))
        self.assertEqual((p_cmp["session_action"], p_cmp["previous_threadId"]), ("create_new", sid1))
        self.assertIn("已发生 1 次上下文压缩", p_cmp["session_reason"])
        self.assertIn("上轮交接", p_cmp["prompt"])

    def test_codex_prompt_default_medium_low_effort_and_efficiency_guidance(self):
        # 1. Omitting 推理强度 defaults to medium and embeds concise batching + remote long-job guidance
        p_def = self.query("prompt", "T-001", json.dumps(dict(本轮="单文件修复", 范围="scripts/board.py")))
        self.assertEqual((p_def["model"], p_def["thinking"]), ("gpt-6.3-astra", "medium"))
        self.assertIn("Promise.all", p_def["prompt"])
        self.assertIn("sed -n", p_def["prompt"])
        self.assertIn("5 分钟", p_def["prompt"])
        self.assertIn("异步", p_def["prompt"])

        # 2. Lead delegation prompt keeps xhigh LEAD settings and does not emit direct-execution boilerplate
        p_lead = self.query("prompt", "T-002", json.dumps(dict(委托="负责人", 本轮="拆分复杂项目", 输入="需求文档")))
        self.assertEqual((p_lead["model"], p_lead["thinking"]), ("gpt-6.3-astra", "xhigh"))
        self.assertNotIn("执行效率：", p_lead["prompt"])

        # 3. End-to-end registration & store validation work with low effort, while unsupported values fail
        sid, t_low = uid(), uid()
        self.db.execute("INSERT OR REPLACE INTO threads VALUES(?,?,?,?)", (sid, str(self.root / sid), "gpt-6.3-astra", "low"))
        self.db.commit()
        self.turns["T-001"] = (sid, t_low)
        with (self.root / sid).open("a") as f:
            f.write(json.dumps(dict(type="turn_context", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(turn_id=t_low, model="gpt-6.3-astra", effort="low"))) + "\n")
        self.event("T-001", kind="task_started", tid=t_low)
        self.cli("codex", "T-001", json.dumps(dict(threadId=sid, turnId=t_low, 推理强度="low")))
        data = store.parse((self.root / store.STATE).read_bytes())
        store.validate_all(data)
        self.assertEqual(data["调度"][t_low]["Codex委托"]["推理强度"], "low")
        with self.assertRaisesRegex(ValueError, "low、medium、high、xhigh 或 max"):
            self.cli("prompt", "T-003", json.dumps(dict(推理强度="bogus")))
        sid_bad, t_bad = uid(), uid()
        self.db.execute("INSERT OR REPLACE INTO threads VALUES(?,?,?,?)", (sid_bad, str(self.root / sid_bad), "gpt-6.3-astra", "ultra"))
        self.db.commit()
        self.turns["T-003"] = (sid_bad, t_bad)
        with (self.root / sid_bad).open("a") as f:
            f.write(json.dumps(dict(type="turn_context", timestamp=self.stamp.replace(" ", "T") + "+08:00",
                                    payload=dict(turn_id=t_bad, model="gpt-6.3-astra", effort="ultra"))) + "\n")
        self.event("T-003", kind="task_started", tid=t_bad)
        with self.assertRaisesRegex(ValueError, "low、medium、high、xhigh 或 max"):
            self.cli("codex", "T-003", json.dumps(dict(threadId=sid_bad, turnId=t_bad)))
