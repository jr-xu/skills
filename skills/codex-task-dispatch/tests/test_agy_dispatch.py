"""Exercise dual-host dispatch against private boards, transcripts and fake transports."""
from contextlib import redirect_stdout
import copy
import datetime as dt
import fcntl
from io import BytesIO, StringIO
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
import uuid

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import agy
import board
import notify
import observe
import refresh
import store
import subagent


def uid():
    return str(uuid.uuid4())


class DualHostTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir=ROOT)))
        self.app = self.root / "app"
        self.workspace = self.root / "a repo" / "nested"
        self.workspace.mkdir(parents=True)
        self.codex, self.hub = uid(), uid()
        self.config = dict(hosts=dict(codex=dict(hub_id=self.codex),
                                      agy=dict(hub_id=self.hub, app_data_dir=str(self.app),
                                               config_dir=str(self.root / "config"))))
        self.write_config()
        self.enterContext(patch.dict(os.environ, {"HOME":str(self.root)}, clear=True))
        self.enterContext(patch.object(board, "LIVE", self.root))
        self.enterContext(patch.object(board, "HUB", self.codex))
        self.enterContext(patch.object(board, "AGY_HUB", None))
        self.enterContext(patch.object(notify, "HOME", self.root))
        self.clock = dt.datetime.now(store.TZ).replace(microsecond=0)
        self.enterContext(patch.object(refresh, "now", lambda: self.stamp))
        self.enterContext(patch.object(store, "now", lambda: self.stamp))
        self.ls = self.enterContext(patch.object(agy, "ls_request", side_effect=self.service))
        self.sent = self.enterContext(patch.object(agy, "deliver_agy_message", return_value=uid()))
        self.queue = self.enterContext(patch.object(notify, "enqueue", return_value=uid()))
        self.enterContext(patch.object(notify, "ding", side_effect=AssertionError("live probe")))
        self.enterContext(patch.object(subprocess, "run", side_effect=AssertionError("live command")))
        self.states = {}
        data = dict(版本=1, 记录=[], 变更=[], 原始记录={}, 刷新时间=self.stamp, 看板=str(self.root/store.BOARD))
        (self.root / store.STATE).write_text(store.dump(data))
        (self.root / ".lock").touch()
        self.actor(self.hub)

    @property
    def stamp(self):
        return self.clock.strftime(store.FMT)

    def advance(self, seconds):
        self.clock += dt.timedelta(seconds=seconds)

    def service(self, method, body):
        if method == "CreateConversation":
            sid = uid()
            self.states[sid] = "RUN_STATE_IDLE"
            return dict(conversation=dict(id=sid))
        self.assertEqual(method, "GetConversation")
        self.assertEqual(set(body), {"conversationId"})
        sid = body["conversationId"]
        return dict(id=sid, state=dict(runState=self.states[sid], updateTime=self.clock.isoformat()))

    def write_config(self):
        (self.root / board.CONFIG).write_text(json.dumps(self.config))

    def actor(self, sid):
        os.environ.pop("CODEX_THREAD_ID", None)
        os.environ.pop("ANTIGRAVITY_CONVERSATION_ID", None)
        os.environ["CODEX_THREAD_ID" if sid == self.codex else "ANTIGRAVITY_CONVERSATION_ID"] = sid

    def cli(self, *args):
        output = StringIO()
        args = [json.dumps(a) if isinstance(a,dict) else a for a in args]
        with patch.object(sys, "argv", ["taskboard", *args]), redirect_stdout(output):
            refresh.main(self.root)
        return output.getvalue().strip()

    def query(self, *args):
        return json.loads(self.cli(*args))

    def data(self):
        return store.parse((self.root / store.STATE).read_bytes())

    def add(self, key="T-001", source="测试", **kw):
        self.cli("add", key, dict(名称="核验 " + key, 来源=source, 目标="核对结果", 下一步="派发", **kw))

    def refresh(self, host="agy"):
        self.cli("refresh", "--host", host)

    def take(self):
        return self.query("boot", "--take")["new_taken"]

    def log(self, sid, *steps, full=False):
        path = agy.transcript_paths(sid, agy.load_config())[int(full)]
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as stream:
            for step in steps:
                stream.write(store.compact(dict({"created_at":self.clock.isoformat()}, **step)))
        return path

    def reply(self, sid, text="完成", start=0, **kw):
        return self.log(sid, dict(type="USER_INPUT", step_index=start),
                        dict(type="GENERIC", step_index=start+1),
                        dict(type="PLANNER_RESPONSE", step_index=start+2, content=text, model="test-model",
                             input_tokens=120, cache_read_tokens=30, output_tokens=20, **kw))

    def returned(self):
        self.add()
        result = self.query("agy", "T-001", {})
        self.reply(result["会话"], "第一轮证据")
        self.refresh()
        self.take()
        self.cli("resolve", "T-001", dict(轮次=result["轮次"], 决定="退回", 问题="边界", 下一步="补证"))
        return result["会话"]

    def test_legacy_fallback_dynamic_config_and_identity_order(self):
        legacy = uid()
        self.config = dict(hub_thread_id=legacy, agy_hub_conversation_id=self.hub)
        self.write_config()
        self.assertEqual(board.hub_ids(), {legacy,self.codex,self.hub})
        self.assertEqual(board.codex_hub(), legacy)
        self.assertEqual(board.enabled_hosts(), ("codex","agy"))
        self.config = {}
        self.write_config()
        self.assertEqual(board.codex_hub(), self.codex)
        self.assertEqual(board.enabled_hosts(), ("codex",))
        self.assertIsNone(board.agy_hub())
        self.assertEqual(board.identity(), self.hub)
        with patch.dict(os.environ, CODEX_THREAD_ID=legacy, TASKBOARD_AGY_HUB_ID=legacy,
                        TASKBOARD_HUB_THREAD_ID=self.hub, TASKBOARD_AGY_ENABLED="yes", TASKBOARD_CODEX_ENABLED="0"):
            self.assertEqual(board.identity(), legacy)
            self.assertEqual((board.agy_hub(),board.codex_hub()),(legacy,self.hub))
            self.assertEqual(board.enabled_hosts(), ("agy",))
            os.environ["TASKBOARD_CFUSE_SESSION"] = self.codex
            self.assertEqual(board.identity(), self.codex)
        with self.assertRaises(ValueError):
            board.host_config("other")

    def test_host_settings_drive_codex_prompt_registration_and_cli(self):
        cfg = self.config["hosts"]["codex"]
        cfg.update(model="custom", cli="/mock/cli", default_effort="high", lead_effort="max",
                   thinking_choices=["high","max"], reuse=dict(max_rounds=1))
        self.write_config()
        self.actor(self.codex)
        self.add()
        boot = self.query("boot")
        self.assertEqual(boot["lead_params"],dict(model="custom", thinking="max"))
        self.assertEqual(boot["codex_params"]["thinking_choices"], ["high","max"])
        self.assertEqual(notify.codex_cli(self.root), "/mock/cli")
        prompt = self.query("prompt", "T-001")
        self.assertEqual((prompt["thinking"],prompt["model"]), ("high","custom"))
        with self.assertRaises(ValueError):
            self.cli("prompt","T-001",dict(推理强度="low"))
        sid, tid = uid(), uid()
        with patch.object(notify, "events", return_value=[(dict(type="task_started",turn_id=tid),None)]), \
             patch.object(notify, "turn_settings", return_value=None):
            self.cli("codex","T-001",dict(threadId=sid,turnId=tid))
        job = self.data()["调度"][tid]["Codex委托"]
        self.assertEqual((job["模型"], job["推理强度"]), ("custom","high"))
        with patch.object(notify,"events",return_value=[(dict(type="task_complete",turn_id=tid,last_agent_message="result"),None)]):
            self.refresh("codex")
        self.take()
        self.cli("resolve","T-001",dict(轮次=tid,决定="阶段通过",下一步="核实"))
        self.assertEqual(self.query("prompt","T-001")["session_action"], "create_new")
        with patch.object(notify,"thread",return_value=("path","custom","max")):
            board.check_settings(self.root, sid, lambda *_:boot["lead_params"], tid)
        cfg.update(model="changed")
        self.write_config()
        self.assertEqual(self.query("boot")["codex_params"]["model"],"changed")

    def test_agy_models_paths_and_validation(self):
        cfg = self.config["hosts"]["agy"]
        cfg.update(app_data_dir="~/app", config_dir="~/config", models=dict(max="custom"), reuse=dict(max_tasks=4))
        self.write_config()
        loaded = agy.load_config()
        self.assertEqual(loaded["app_data_dir"],str(self.app))
        self.assertEqual(loaded["config_dir"],str(self.root/"config"))
        self.assertEqual(loaded["models"]["max"], "custom")
        self.assertEqual(loaded["models"]["low"],"gemini-4-neon-low")
        self.assertEqual(loaded["default_effort"],"high")
        self.assertEqual(loaded["lead_effort"],"high")
        self.assertEqual(loaded["models"][loaded["default_effort"]],"gemini-4-neon-high")
        self.assertEqual(loaded["models"][loaded["lead_effort"]],"gemini-4-neon-high")
        self.assertEqual(board.host_config("codex")["default_effort"],"medium")
        self.assertEqual(board.host_config("codex")["lead_effort"],"xhigh")
        self.assertEqual(loaded["reuse"]["max_context"],280000)
        self.assertEqual(loaded["hub_model"], "")
        cfg["hub_model"] = "gemini-helium-xhigh"
        self.write_config()
        self.assertEqual(agy.load_config()["hub_model"], "gemini-helium-xhigh")
        cfg["hub_model"] = ""
        self.write_config()
        for invalid in (dict(models={"other":"bad"}),dict(models={"high":"a\nb"}),dict(models={"low":""}),
                        dict(hub_model=" "),dict(hub_model="a\nb"),dict(hub_model=None),
                        dict(enabled="false"),dict(code_delegate="other"),dict(lead_effort="unknown"),dict(reuse={"max_tasks":-1})):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.config["hosts"]["agy"] = cfg | invalid
                self.write_config()
                agy.load_config()

    def test_disabled_hosts_reject_mutations_but_read_and_refresh_is_noop(self):
        for host, sid, other in (("codex",self.codex,"agy"),("agy",self.hub,"codex")):
            self.actor(sid)
            self.config["hosts"][host]["enabled"] = False
            self.write_config()
            self.assertEqual(board.enabled_hosts(),(other,))
            self.assertEqual(self.query("boot")["role"],"entry")
            self.assertEqual(self.query("find","--all"),[])
            self.assertEqual(self.query("running","--json"),[])
            self.assertIn("校验通过",self.cli("check"))
            with self.assertRaisesRegex(ValueError,"禁用"):
                self.add()
            with self.assertRaisesRegex(ValueError,"禁用"):
                self.take()
            with patch.object(refresh,"probe_subagent_unlocked", side_effect=AssertionError):
                self.refresh(host)
                with self.assertRaisesRegex(ValueError,"禁用"):
                    self.refresh(other)
            for name in (store.HEARTBEAT,store.AGY_HEARTBEAT,store.CHANGELOG):
                self.assertFalse((self.root/name).exists())
            self.config["hosts"][host]["enabled"] = True
        with self.assertRaisesRegex(ValueError,"refresh"):
            self.cli("boot","--host","codex")

    def test_two_hubs_share_ids_and_reads_only(self):
        self.add()
        job = self.query("agy","T-001",{})
        self.actor(self.codex)
        self.assertEqual(self.query("boot")["next_id"],"T-002")
        self.add("T-002")
        self.assertEqual(self.data()["归属"], {"T-001":self.hub})
        self.assertEqual([t["编号"] for t in self.query("boot")["tasks"]],["T-002"])
        self.assertEqual(self.query("running","--json")[0]["会话"],job["会话"])
        self.assertEqual(len(self.query("find","--all")),2)
        self.assertEqual(self.query("brief","T-001")["本轮"]["通道"],"agy")
        with self.assertRaises(ValueError):
            self.cli("update","T-001",dict(补充="越权"))
        self.actor(self.hub)
        boot = self.query("boot")
        self.assertEqual((boot["host"],boot["enabled_hosts"]),("agy",["codex","agy"]))
        self.assertEqual(boot["agy_params"]["thinking_choices"],list(agy.EFFORTS))
        self.assertEqual(boot["agy_params"]["default_effort"],"high")
        self.assertEqual(boot["agy_params"]["lead_effort"],"high")
        self.assertEqual((job["推理强度"],job["模型"]),("high","gemini-4-neon-high"))
        self.assertEqual([t["编号"] for t in boot["tasks"]],["T-001"])
        with self.assertRaises(ValueError):
            self.cli("agy","T-002",{})
        with self.assertRaises(ValueError):
            self.cli("plan","T-001",dict(原计划=["T-002"]))
        self.assertEqual(len(store.FIELDS),22)
        self.assertEqual(set(self.data()["记录"][0]),set(store.FIELDS))
        self.assertEqual(len(list(store.all_changes(self.data(),self.root,check=True))),3)

    def test_refresh_partitions_queues_and_probes_outside_lock(self):
        self.add()
        first = self.query("agy","T-001",{})
        self.actor(self.codex)
        self.add("T-002")
        second = self.query("agy","T-002",{})
        for job in (first,second):
            self.reply(job["会话"])
        def unlocked(method,body):
            with (self.root/".lock").open() as lock:
                fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.service(method,body)
        self.ls.side_effect = unlocked
        self.ls.reset_mock()
        self.refresh("codex")
        self.ls.assert_not_called()
        self.assertFalse((self.root/store.AGY_HEARTBEAT).exists())
        self.assertTrue((self.root/store.HEARTBEAT).exists())
        with patch.object(refresh,"probe_ding_unlocked",side_effect=AssertionError):
            self.refresh()
        self.assertTrue((self.root/store.AGY_HEARTBEAT).exists())
        self.assertEqual(self.ls.call_count,2)
        self.queue.assert_not_called()
        self.assertEqual(self.sent.call_args.args[0], self.hub)
        self.assertIn("【AGY统一入口任务看板", self.sent.call_args.args[1])
        self.assertTrue(self.sent.call_args.args[1].endswith("T-001 有新结果"))
        self.assertNotIn("taskboard boot", self.sent.call_args.args[1])
        self.assertNotIn("T-002",self.sent.call_args.args[1])
        self.refresh("codex")
        self.assertEqual(self.queue.call_args.args[0],self.codex)
        self.assertNotIn("T-001",self.queue.call_args.args[1])
        self.sent.assert_called_once()
        self.assertEqual(self.take()[0]["编号"],"T-002")

    def test_dispatch_tags_identify_task_round_and_project_lead(self):
        self.add()
        job = self.query("agy", "T-001", {})
        self.assertEqual(self.ls.call_args.args[1]["tags"],
                         ["taskboard", "task:T-001", "round:" + job["轮次"][:8]])
        self.add("T-002")
        self.cli("lead", "T-002", {})
        self.assertEqual(self.ls.call_args.args[1]["tags"], ["taskboard", "project:T-002", "role:lead"])

    def test_project_matching_delegation_and_explicit_new_session(self):
        projects = self.root / "config/projects"
        projects.mkdir(parents=True)
        for index, path in enumerate([self.root, self.workspace.parent, self.workspace]):
            resource = dict(gitFolder=dict(folderUri=path.as_uri()))
            (projects / f"{index}.json").write_text(json.dumps(dict(id=f"p{index}",projectResources=dict(resources=[resource]))))
        self.add(验收依据="核验依据")
        self.query("agy","T-001",dict(工作区=str(self.workspace),本轮="查证",推理强度="max"))
        body = self.ls.call_args.args[1]
        self.assertEqual((body["projectId"],body["model"]),("p2","gemini-4-carbon-high"))
        text = body["prompt"][0]["text"]
        for part in ("T-001","核验依据","查证","codex_handoff.py","codex app-server --stdio","默认推理强度为 medium","gemini-subagent","git clone --no-hardlinks","effective_dispatch_roots","agentapi"):
            self.assertIn(part,text)
        self.config["hosts"]["agy"]["code_delegate"]="self"
        self.write_config()
        self.add("T-002")
        self.query("agy","T-002",dict(工作区=str(ROOT)))
        body = self.ls.call_args.args[1]
        self.assertNotIn("projectId",body)
        self.assertNotIn("codex_handoff",body["prompt"][0]["text"])
        self.assertIn("禁止委托给 Codex",body["prompt"][0]["text"])
        self.assertIn("gemini-subagent",body["prompt"][0]["text"])
        with self.assertRaises(ValueError):
            self.cli("agy","T-002",{})
        self.assertEqual(self.ls.call_count,2)

    def test_schema_rejects_bad_ownership_leads_and_bindings(self):
        self.add()
        result = self.query("agy","T-001",{})
        tid = result["轮次"]
        for owners in ([], {"T-009":self.hub}, {"T-001":"invalid"}):
            with self.assertRaises(ValueError):
                store.validate_all(dict(self.data(),归属=owners))
        for field,value in (("推理强度","bogus"),("通道","codex"),("轮次",uid()),("会话",uid())):
            data = self.data()
            data["调度"][tid]["AGY委托"][field] = value
            with self.assertRaises(ValueError):
                store.validate_all(data)
        for field in ("Codex委托","执行委托"):
            data = self.data()
            data["调度"][tid][field] = {}
            with self.assertRaisesRegex(ValueError,"并存"):
                store.validate_all(data)
        for sid,host in ((self.hub,"agy"),(self.codex,"agy"),(uid(),"invalid")):
            data = self.data()
            data["统筹"] = {"T-001":dict(host=host,threadId=sid,turnId=uid(),子任务=[])}
            with self.assertRaises(ValueError):
                store.validate_all(data)

    def test_resume_anchor_heartbeat_and_outbox_commit(self):
        sid = self.returned()
        self.advance(46)
        with self.assertRaisesRegex(ValueError,"Sidecar"):
            self.cli("agy","T-001",dict(复用=True))
        self.assertFalse((self.root/"agy_outbox").exists())
        self.refresh()
        result = self.query("agy","T-001",dict(复用=True,本轮="继续"))
        self.assertEqual(result["session_action"],"resume")
        tid = result["轮次"]
        job = self.data()["调度"][tid]["AGY委托"]
        self.assertEqual((job["anchor_step"], job["投递状态"]),(2,"待Sidecar投递"))
        path, = (self.root/"agy_outbox").glob("*.json")
        self.assertEqual(stat.S_IMODE(path.stat().st_mode),0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode),0o700)
        deliver = Mock(return_value=uid())
        agy.drain_outbox(self.root,deliver_fn=deliver)
        self.assertFalse(path.exists())
        self.assertEqual(deliver.call_args.args[0], sid)
        self.assertIn("继续", deliver.call_args.args[1])
        self.assertEqual(deliver.call_args.kwargs,dict(as_user=True,model="gemini-4-neon-high"))
        job = self.data()["调度"][tid]["AGY委托"]
        self.assertEqual((job["投递状态"],job["实际投递时间"]),("已派发",self.stamp))
        self.log(sid,dict(type="PLANNER_RESPONSE",step_index=3,content="延迟旧回复"))
        self.refresh()
        self.assertEqual(self.take(),[])
        self.reply(sid,"第二轮结果",start=4)
        self.refresh()
        msg, = self.take()
        self.assertEqual((msg["结论"],msg["通道"],msg["复用"]),("第二轮结果","agy",True))
        self.assertEqual(self.data()["调度"][tid]["AGY委托"]["用量"]["输入"],120)
        self.cli("resolve","T-001",dict(轮次=tid,决定="通过"))
        self.assertEqual(self.query("brief","T-001")["状态"],"已完成")

    def test_resume_fails_closed_if_transcript_disappears_or_rolls_back(self):
        sid = self.returned()
        path, _ = agy.transcript_paths(sid,agy.load_config())
        path.unlink()
        with self.assertRaisesRegex(ValueError,"续用起点"):
            self.cli("agy","T-001",dict(复用=True))
        self.log(sid,dict(type="USER_INPUT",step_index=0))
        with self.assertRaisesRegex(ValueError,"续用起点"):
            self.cli("agy","T-001",dict(复用=True))
        self.assertFalse((self.root/"agy_outbox").exists())
        self.assertEqual(len(self.data()["调度"]),1)

    def test_resume_retries_and_delivery_failure(self):
        self.returned()
        job = self.query("agy","T-001",{})
        deliver = Mock(side_effect=ValueError("offline"))
        path, = (self.root/"agy_outbox").glob("*.json")
        for attempt in (1,2):
            agy.drain_outbox(self.root,deliver_fn=deliver)
            self.assertEqual(json.loads(path.read_text())["attempts"],attempt)
        agy.drain_outbox(self.root,deliver_fn=deliver)
        self.assertFalse(path.exists())
        self.assertEqual(self.data()["调度"][job["轮次"]]["AGY委托"]["投递状态"],"投递失败")
        self.refresh()
        self.assertEqual(self.take()[0]["类型"],"异常")
        self.assertEqual(self.query("brief","T-001")["状态"],"已中断")

    def test_outbox_recovers_after_success_before_board_commit_no_resend(self):
        self.returned()
        job = self.query("agy","T-001",{})
        deliver = Mock(return_value=uid())
        with patch.object(store,"save",side_effect=OSError("interrupted")), patch.object(sys,"stderr",StringIO()):
            agy.drain_outbox(self.root,deliver_fn=deliver)
        self.assertEqual(self.data()["调度"][job["轮次"]]["AGY委托"]["投递状态"],"待Sidecar投递")
        agy.drain_outbox(self.root,deliver_fn=deliver)
        deliver.assert_called_once()
        self.assertEqual(self.data()["调度"][job["轮次"]]["AGY委托"]["投递状态"],"已派发")

    def test_ding_message_alias_and_terminal_failure_ack(self):
        item = agy.enqueue_outbox(self.root, "ding_message", dict(recipient_id=self.hub, message="提醒"))
        folder = self.root / "agy_outbox"
        path = folder / f"ding_message_{item}.json"
        ack = folder / "ack" / f"{item}.json"
        send = Mock(side_effect=ValueError("offline"))
        for attempt in (1, 2):
            agy.drain_outbox(self.root, deliver_fn=send)
            self.assertEqual(json.loads(path.read_bytes())["attempts"], attempt)
            self.assertFalse(ack.exists())
        agy.drain_outbox(self.root, deliver_fn=send)
        send.assert_called_with(self.hub, "提醒", as_user=True)
        self.assertFalse(path.exists())
        self.assertEqual(json.loads(ack.read_bytes()), dict(id=item, ok=False, failed_at=self.stamp))
        self.assertEqual(stat.S_IMODE(ack.stat().st_mode), 0o600)
        agy.drain_outbox(self.root, deliver_fn=send)
        self.assertEqual(send.call_count, 3)

    def test_refresh_drains_only_live_agy_outbox_directories(self):
        folder = self.root / "agy_outbox"
        folder.touch()
        self.refresh()
        folder.unlink()
        item = agy.enqueue_outbox(self.root, "ding_message", dict(recipient_id=self.hub, message="提醒"))
        path = folder / f"ding_message_{item}.json"
        with patch.object(board, "LIVE", self.root / "elsewhere"), patch.dict(os.environ, ANTIGRAVITY_LS_ADDRESS="mock"):
            self.refresh()
        self.refresh("codex")
        self.sent.assert_not_called()
        self.assertTrue(path.exists())
        self.refresh()
        self.sent.assert_called_once()
        self.assertEqual(self.sent.call_args.args, (self.hub, "提醒"))
        self.assertFalse(path.exists())
        self.assertTrue(json.loads((folder / "ack" / f"{item}.json").read_bytes())["ok"])

    def test_ding_ack_permissions_order_expiry_and_symlink_rejection(self):
        folder = self.root/"agy_outbox"
        deliver = Mock(return_value=uid())
        ids = []
        for index in (1,2):
            item = agy.enqueue_outbox(self.root,"ding_message",dict(recipient_id=self.hub,content=f"msg{index}"))
            ids.append(item)
            os.utime(folder/f"ding_message_{item}.json",(index,index))
        (folder/"bad.json").symlink_to(self.root/store.STATE)
        (folder/".skip.json").write_text("not json")
        agy.drain_outbox(self.root,deliver_fn=deliver)
        self.assertEqual([call.args[1] for call in deliver.call_args_list],["msg1","msg2"])
        self.assertEqual(deliver.call_args.kwargs,{"as_user":True})
        ack = folder/"ack"/f"{ids[0]}.json"
        self.assertEqual(json.loads(ack.read_text()),dict(id=ids[0],ok=True,delivered_at=self.stamp))
        self.assertEqual(stat.S_IMODE(ack.stat().st_mode),0o600)
        old = time.time()-3601
        os.utime(ack,(old,old))
        agy.drain_outbox(self.root,deliver_fn=deliver)
        self.assertFalse(ack.exists())
        self.assertTrue((folder/"bad.json").is_symlink())
        self.assertTrue((folder/".skip.json").exists())
        other = self.root/"other"
        other.mkdir()
        (other/"agy_outbox").symlink_to(folder)
        with self.assertRaises((OSError,ValueError)):
            agy.enqueue_outbox(other,"ding_message",{})

    def test_session_limits_busy_and_automatic_handoff(self):
        sid = self.returned()
        self.add("T-002")
        cfg = agy.load_config()
        original = self.data()
        first = next(iter(original["调度"].values()))
        def advice(data,key="T-001",**options):
            return agy.session_advice(data,board.record(data,key),options,self.hub,cfg,ls_fn=self.service)
        self.assertEqual(advice(original,复用=True)["session_action"],"resume")
        self.assertEqual(advice(original,"T-002",继承="T-001")["session_action"],"resume")
        self.states[sid]="RUN_STATE_RUNNING"
        self.assertEqual(advice(original)["session_action"],"create_new")
        self.states[sid]="RUN_STATE_IDLE"
        many = copy.deepcopy(original)
        for _ in range(11):
            many["调度"][uid()] = first
        self.assertIn("12 轮",advice(many)["session_reason"])
        many = copy.deepcopy(original)
        many["调度"][uid()] = dict(first,编号="T-003")
        self.assertIn("2 个任务",advice(many,"T-002",继承="T-001")["session_reason"])
        busy = copy.deepcopy(original)
        board.record(busy,"T-001")["状态"] = "进行中"
        next(iter(busy["调度"].values()))["AGY委托"].pop("结束")
        self.assertIn("占用",advice(busy,"T-002",继承="T-001")["session_reason"])
        with patch.object(agy,"parse_transcript",return_value=dict(last_context=180000,age_hours=0)):
            self.assertEqual(advice(original)["session_action"],"resume")
            self.assertIn("180,000",advice(original,"T-002",继承="T-001")["session_reason"])
        with patch.object(agy,"parse_transcript",return_value=dict(last_context=0,age_hours=24)):
            self.assertIn("24.0 小时",advice(original)["session_reason"])
        self.log(sid,dict(type="PLANNER_RESPONSE",step_index=3,input_tokens=270000,cache_read_tokens=10000,output_tokens=1))
        rotated = self.query("agy","T-001",dict(复用=True))
        self.assertNotEqual(rotated["会话"],sid)
        self.assertIn("280,000",rotated["session_reason"])
        prompt = self.ls.call_args.args[1]["prompt"][0]["text"]
        self.assertIn("上轮交接",prompt)
        self.assertIn("第一轮证据",prompt)

    def test_forced_new_and_cross_hub_inherit_block(self):
        sid = self.returned()
        self.actor(self.codex)
        self.add("T-002")
        with self.assertRaisesRegex(ValueError,"同责任范围"):
            self.cli("agy","T-002",dict(继承="T-001"))
        self.actor(self.hub)
        self.assertNotEqual(self.query("agy","T-001",dict(复用=False))["会话"],sid)

    def test_poll_limits_persisted_reply_after_full_transcript_recovery(self):
        for index, size in enumerate((1200, 4096), 1):
            key = f"T-{index:03d}"
            self.add(key)
            job = self.query("agy", key, {})
            sid = job["会话"]
            self.reply(sid, "partial", truncated_fields=["content"])
            text = "证" * size
            self.log(sid, dict(step_index=2, content=text), full=True)
            self.refresh()
            item = self.data()["调度"][job["轮次"]]
            self.assertEqual(item["结论"], text if size == 1200 else text[:1200] + "…")
            self.assertEqual(item["收件快照"], board.compare(item))
            self.assertEqual(agy.parse_transcript(sid, agy.load_config())["last_reply"], text)
            self.take()

    def test_transcript_full_recovery_usage_observe_and_receipt(self):
        self.add()
        job = self.query("agy","T-001",{})
        sid = job["会话"]
        self.reply(sid,"partial",truncated_fields=["content"])
        self.log(sid,dict(step_index=1,content="other"),dict(step_index=2,content="完整内容"),full=True)
        info = agy.parse_transcript(sid,agy.load_config())
        self.assertEqual((info["last_reply"],info["end_step_index"],info["last_activity"]),("完整内容",2,self.stamp))
        self.assertEqual((info["responses"],info["tool_calls"],info["last_context"]),(1,1,150))
        active, = self.query("running","--json")
        self.assertEqual((active["角色"],active["通道"],active["模型"]),("agy","agy","test-model"))
        self.assertEqual(active["最近输入上下文"],150)
        self.assertEqual(active["用量"],dict(响应数=1,输入=120,输出=20,缓存写入=0,缓存读取=30,含缓存总量=170,部分统计=False))
        self.assertIn("Token 170",observe.display([active]))
        self.assertIn("agy",self.cli("running"))
        self.refresh()
        item = self.data()["调度"][job["轮次"]]
        self.assertEqual(item["收件快照"],board.compare(item))
        self.assertEqual(item["AGY委托"]["用量"],active["用量"])
        self.assertEqual(item["AGY委托"]["工具次数"],1)
        self.assertEqual(self.query("running","--json"),[])
        message, = self.take()
        self.assertEqual(message["结论"],"完整内容")
        self.assertIn("read_file",message["待办"])
        self.cli("resolve","T-001",dict(轮次=job["轮次"],决定="免验收",理由="核验已足够"))
        self.assertIn("校验通过",self.cli("check"))

    def test_transcript_skips_unsafe_missing_and_oversized_files(self):
        cfg = agy.load_config()
        sid = uid()
        self.assertFalse(agy.parse_transcript(sid,cfg)["exists"])
        path = self.reply(sid)
        with path.open("ab") as stream:
            stream.write(b"x"*2048+b"\n{invalid}\n")
        self.log(sid,dict(type="GENERIC",step_index=3))
        with patch.object(agy,"MAX_TRANSCRIPT_LINE_BYTES",512):
            info = agy.parse_transcript(sid,cfg)
        self.assertTrue(info["incomplete"])
        self.assertEqual((info["last_step_index"],info["last_action"]),(3,"工具调用"))
        fake = uid()
        (self.app/"brain"/fake).symlink_to(self.app/"brain"/sid)
        self.assertFalse(agy.parse_transcript(fake,cfg)["exists"])
        other = self.root/"other.jsonl"
        path.rename(other)
        path.symlink_to(other)
        self.assertFalse(agy.parse_transcript(sid,cfg)["exists"])
        with self.assertRaises(ValueError):
            agy.transcript_paths("../bad",cfg)

    def test_idle_grace_no_user_input_running_and_empty_reply(self):
        self.add()
        sid = self.query("agy","T-001",{})["会话"]
        self.add("T-002")
        other = self.query("agy","T-002",{})["会话"]
        self.states[other] = "RUN_STATE_RUNNING"
        self.reply(other," ")
        self.refresh()
        self.assertEqual(self.take(),[])
        self.advance(31)
        self.refresh()
        self.assertEqual(self.query("brief","T-001")["状态"],"已中断")
        self.assertEqual(self.query("brief","T-002")["状态"],"进行中")
        self.assertIn("USER_INPUT",self.take()[0]["结论"])
        self.states[other]="RUN_STATE_IDLE"
        self.refresh()
        self.assertEqual(self.take()[0]["类型"],"受阻")
        self.assertEqual(self.query("brief","T-002")["状态"],"受阻")
        self.assertNotEqual(sid,other)

    def test_outbox_grace_and_cancel_inflight(self):
        sid = self.returned()
        self.query("agy","T-001",{})
        data = self.data()
        row = board.record(data,"T-001")
        self.advance(59)
        self.assertFalse(agy.poll_agy(data,row,self.stamp,self.states))
        self.advance(1)
        self.assertTrue(agy.poll_agy(data,row,self.stamp,self.states))
        self.assertEqual(row["状态"],"已中断")
        self.cli("cancel","T-001",dict(结果="停止",验收依据="撤销"))
        self.assertEqual(self.query("brief","T-001")["状态"],"取消中")
        self.sent.reset_mock()
        self.refresh()
        self.sent.assert_not_called()
        self.assertEqual(self.query("brief","T-001")["状态"],"已取消")
        self.assertEqual(self.data()["记录"][0]["来源会话"],sid)

    def test_reference_in_another_hub_does_not_assign_a_project_child(self):
        self.add()
        self.actor(self.codex)
        self.add("T-002","参考 T-001")
        self.actor(self.hub)
        self.cli("lead","T-001",{})
        self.assertEqual(self.data()["统筹"]["T-001"]["子任务"],[])
        self.assertEqual(board.recipient(self.data(),"T-002"),self.codex)

    def test_idle_with_only_user_input_honors_startup_grace(self):
        self.add()
        result = self.query("agy","T-001",{})
        self.log(result["会话"],dict(type="USER_INPUT",step_index=0))
        self.refresh()
        self.assertEqual(self.take(),[])
        self.advance(30)
        self.refresh()
        self.assertEqual(self.take()[0]["类型"],"受阻")

    def test_poll_waits_for_background_tasks_and_collects_final_reply(self):
        self.add()
        job = self.query("agy", "T-001", {})
        sid = job["会话"]
        task_id = f"{sid}/task-93"
        self.log(
            sid,
            dict(type="USER_INPUT", step_index=0),
            dict(type="GENERIC", step_index=1, status="RUNNING",
                 content=f"Created At: 2026-12-30T17:30:11+08:00\nTool is running as a background task with task id: {task_id}\nTask Description: codex_handoff.py"),
            dict(type="PLANNER_RESPONSE", step_index=2, content="正在等待后台 codex_handoff 完成", model="test-model",
                 input_tokens=100, cache_read_tokens=20, output_tokens=15),
        )
        self.advance(60)
        self.refresh()
        self.assertEqual(self.take(), [])
        self.assertEqual(self.query("brief", "T-001")["状态"], "进行中")
        active, = self.query("running", "--json")
        self.assertEqual(active["活动"], "等待后台任务（1）")
        with patch.dict(os.environ, ANTIGRAVITY_LS_ADDRESS="mock"):
            self.assertEqual(notify.agy_activity(None, sid, root=self.root)[0], "busy")

        # Periodic still-running ping keeps waiting.
        self.log(sid, dict(type="SYSTEM_MESSAGE", step_index=3,
                           content=f"[Message] sender={task_id} content=Background command is still running after 60s"))
        self.advance(60)
        self.refresh()
        self.assertEqual(self.take(), [])

        # Completion SYSTEM_MESSAGE clears pending_tasks, but honors wake-up grace before next PLANNER_RESPONSE.
        self.log(sid, dict(type="SYSTEM_MESSAGE", step_index=4,
                           content=f'[Message] sender={task_id} content=Task id "{task_id}" finished with result:\nCommand exited with code 0.'))
        self.refresh()
        self.assertEqual(self.take(), [])

        # Final PLANNER_RESPONSE after wake-up is collected cleanly.
        self.log(sid, dict(type="PLANNER_RESPONSE", step_index=5, content="全部完成，140 项测试通过", model="test-model",
                           input_tokens=120, cache_read_tokens=30, output_tokens=25))
        self.refresh()
        msg, = self.take()
        self.assertEqual((msg["类型"], msg["结论"]), ("完成", "全部完成，140 项测试通过"))

        # Killed background tasks also clear pending_tasks cleanly.
        self.add("T-002")
        job2 = self.query("agy", "T-002", {})
        sid2 = job2["会话"]
        task2 = f"{sid2}/task-12"
        self.log(
            sid2,
            dict(type="USER_INPUT", step_index=0),
            dict(type="GENERIC", step_index=1, status="RUNNING",
                 content=f"Tool is running as a background task with task id: {task2}\nTask Description: long cmd"),
            dict(type="GENERIC", step_index=2, content=f'Task "{task2}" cancelled.'),
            dict(type="PLANNER_RESPONSE", step_index=3, content="已取消后台命令并结束", model="test-model",
                 input_tokens=80, cache_read_tokens=10, output_tokens=10),
        )
        self.refresh()
        self.assertEqual(self.take()[0]["结论"], "已取消后台命令并结束")

    def test_agy_project_worker_stall_escape_audit_and_submit(self):
        self.config["hosts"]["codex"]["enabled"] = False
        self.config["hosts"]["agy"]["code_delegate"] = "self"
        self.write_config()
        self.add()
        lead = self.query("lead","T-001",dict(工作区=str(self.workspace)))
        sid = lead["threadId"]
        body = self.ls.call_args.args[1]
        self.assertEqual(body["model"],"gemini-4-neon-high")
        self.assertIn("taskboard boot --resume --expect-project T-001",body["prompt"][0]["text"])
        self.assertEqual(self.data()["统筹"]["T-001"]["host"],"agy")
        self.assertEqual(self.query("boot")["projects"][0]["负责人"],sid)
        with self.assertRaises(ValueError):
            self.cli("lead","T-001",{})
        self.ls.assert_called_once()
        self.actor(sid)
        boot = self.query("boot","--resume","--expect-project","T-001")
        self.assertEqual((boot["role"],boot["host"],boot["worker_params"]["channel"]),("lead","agy","gemini-subagent"))
        self.assertIn("project_brief",boot)
        self.add("T-002","T-001")
        self.cli("plan","T-001",dict(原计划=["T-002"],终验="T-002"))
        self.assertNotIn("T-002",self.data()["归属"])
        self.assertEqual(board.recipient_host(self.data(),"T-002"),"agy")
        self.enterContext(patch.object(subagent,"binary",return_value="mock"))
        self.enterContext(patch.object(subagent,"probe_host_info",return_value=None))
        self.enterContext(patch.object(subagent,"validate_workspace",return_value=str(self.workspace)))
        def dispatch(root,job,prompt,**kwargs):
            task = "sub_1798599001_" + job["请求"][:8]
            return dict(task_id=task,status="pending",result_path=str(self.workspace/".gemini-task"/task/"result.md"))
        self.enterContext(patch.object(subagent,"dispatch",side_effect=dispatch))

        def finish(job, decision):
            tid = job["子代理任务"]
            dest = Path(job["结果文件"])
            dest.parent.mkdir(parents=True)
            receipt = dict(状态=decision,结论="核实结果",证据=["report.md"],风险=[])
            dest.write_text("```taskboard-receipt\n"+json.dumps(receipt)+"\n```\nDONE\n")
            with patch.object(subagent,"probe_status",return_value={tid:{"status":"done"}}) as probe:
                self.assertIsNone(refresh.probe_subagent_unlocked(self.root,host="codex"))
                probe.assert_not_called()
                self.refresh()
                probe.assert_called_once_with(self.root,[tid])
            self.assertEqual(self.sent.call_args.args[0],sid)
            self.assertIn("AGY项目负责人",self.sent.call_args.args[1])
            self.assertIn("taskboard boot --take",self.sent.call_args.args[1])
            return self.take()[0]

        fields = dict(工作区=str(self.workspace),标准="核对边界")
        for _ in range(2):
            with self.assertRaisesRegex(ValueError,"2 轮"):
                self.cli("agy","T-002",{})
            worker = self.query("worker","T-002",fields)
            msg = finish(worker,"受阻")
            self.assertEqual(msg["类型"],"受阻")
            self.cli("resolve","T-002",dict(轮次=worker["请求"],决定="受阻",下一步="核实"))
        job = self.query("agy","T-002",{})
        self.reply(job["会话"])
        self.refresh()
        self.assertEqual(self.take()[0]["验收策略"],"必须")
        for decision in ("通过","免验收"):
            with self.assertRaises(ValueError):
                self.cli("resolve","T-002",dict(轮次=job["轮次"],决定=decision,理由="直接确认"))
        audit = self.query("audit","T-002",dict(fields,轮次=job["轮次"]))
        self.assertNotEqual(audit["会话"],job["会话"])
        msg = finish(audit,"通过")
        self.assertEqual(msg["独立验收"]["决定"],"通过")
        self.cli("resolve","T-002",dict(轮次=job["轮次"],验收轮次=audit["请求"],决定="通过"))
        item = self.data()["调度"][job["轮次"]]
        self.assertNotIn("Codex委托",item)
        self.assertEqual(item["验收证据"]["通道"],"agy")
        delivery = dict(类型="完成",结论="项目已完成",证据="独立核验",风险="无")
        with patch.object(notify,"events",side_effect=AssertionError):
            self.cli("submit","T-001",delivery)
            self.assertIn("无变化",self.cli("submit","T-001",delivery))
        submissions = [i for i in self.data()["调度"].values() if i.get("负责人交付")]
        self.assertEqual(len(submissions),1)
        self.assertRegex(submissions[0]["执行轮次"],store.UUID)
        self.refresh()
        self.assertEqual(self.sent.call_args.args[0],self.hub)
        self.actor(self.hub)
        self.assertEqual(self.take()[0]["结论"],"项目已完成")
        self.assertEqual(self.query("brief","T-001")["状态"],"已完成")
        self.queue.assert_not_called()

    def test_direct_lead_registration_coordination_ownership_and_project_cancel(self):
        self.add()
        lead = dict(threadId=uid(),turnId=uid())
        self.cli("lead","T-001",lead)
        self.assertTrue(self.query("lead","T-001",lead)["重复"])
        self.ls.assert_not_called()
        self.actor(lead["threadId"])
        self.add("T-002","T-001")
        issue = dict(类型="受阻",结论="需要审批",证据="申请单",风险="待批",事项="评审",协调="用户决策")
        self.cli("submit","T-001",issue)
        self.actor(self.hub)
        self.assertEqual(self.take()[0]["事项"],"评审")
        self.actor(self.codex)
        with self.assertRaises(ValueError):
            self.add("T-003","T-001",事项="评审")
        self.actor(self.hub)
        self.add("T-003","T-001",事项="评审")
        self.assertEqual(self.data()["归属"]["T-003"],self.hub)
        cancel = dict(结果="终止",验收依据="已确认")
        self.cli("cancel","T-003",cancel)
        self.cli("update","T-001",dict(事项="评审",协调结果="已落实",进度="已批准"))
        self.actor(lead["threadId"])
        self.assertEqual(self.take()[0]["项目事件"],"协调已落实")
        self.actor(self.hub)
        self.cli("cancel","T-001",cancel)
        self.actor(lead["threadId"])
        self.assertEqual(self.take()[0]["项目事件"],"项目取消中")
        self.cli("cancel","T-002",cancel)
        self.refresh("codex")
        self.assertEqual(self.query("brief","T-001")["状态"],"取消中")
        self.refresh()
        self.actor(self.codex)
        self.assertFalse(self.take())
        self.actor(self.hub)
        self.assertEqual(self.take()[0]["项目事件"],"项目已取消")

    def test_activity_prefers_live_state_and_converts_update_time(self):
        self.reply(self.hub)
        with patch.dict(os.environ, ANTIGRAVITY_LS_ADDRESS="mock"):
            self.ls.side_effect = None
            for state, expected in (("RUN_STATE_RUNNING", "busy"), ("RUN_STATE_CANCELLING", "busy"),
                                    ("RUN_STATE_IDLE", "idle")):
                self.ls.return_value = dict(id=self.hub, state=dict(runState=state, updateTime="2026-01-01T00:03:00Z"))
                self.assertEqual(notify.agy_activity(None, self.hub, root=self.root), (expected, "2026-01-01 08:03:00"))
            self.ls.return_value = dict(state=dict(run_state="RUN_STATE_RUNNING"))
            self.assertEqual(notify.agy_activity(None, self.hub, root=self.root), ("busy", self.stamp))

    def test_activity_falls_back_to_latest_planner_tool_calls(self):
        self.reply(self.hub, tool_calls=[dict(name="read_file")])
        self.assertEqual(notify.agy_activity(None, self.hub), ("busy", self.stamp))
        self.ls.assert_not_called()
        with patch.dict(os.environ, ANTIGRAVITY_LS_ADDRESS="mock"):
            self.ls.side_effect = TimeoutError()
            self.assertEqual(notify.agy_activity(None, self.hub), ("busy", self.stamp))
            self.ls.assert_called_once_with("GetConversation", {"conversationId": self.hub})
            self.log(self.hub, dict(type="PLANNER_RESPONSE", step_index=3, tool_calls=[], content="done"))
            self.assertEqual(notify.agy_activity(None, self.hub), ("idle", self.stamp))

    def test_refresh_probes_reminder_activity_outside_lock(self):
        self.add()
        sid = self.query("agy", "T-001", {})["会话"]
        self.reply(sid)
        self.reply(self.hub)
        self.refresh()
        self.advance(601)
        def live(method, body):
            with (self.root / ".lock").open() as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return self.service(method, body)
        self.states[self.hub] = "RUN_STATE_RUNNING"
        self.ls.side_effect = live
        with patch.dict(os.environ, ANTIGRAVITY_LS_ADDRESS="mock"):
            self.refresh()
        self.ls.assert_called_with("GetConversation", {"conversationId": self.hub})
        self.sent.assert_called_once()

    def test_agy_reminders_and_delivery_marker_time(self):
        self.add()
        sid = self.query("agy","T-001",{})["会话"]
        self.reply(sid)
        self.refresh()
        item = next(iter(self.data()["调度"].values()))
        marker = self.sent.call_args.args[1]
        self.log(self.hub,dict(type="USER_INPUT",step_index=0,content=marker,
                               created_at=(self.clock-dt.timedelta(seconds=3)).isoformat()))
        self.assertIn("未确认", notify.agy_delivery(None,self.hub,item))
        self.log(self.hub,dict(type="USER_INPUT",step_index=1,content=marker),
                 dict(type="PLANNER_RESPONSE",step_index=2,content="核对"))
        self.assertIn("已见批次", notify.agy_delivery(None,self.hub,item))
        for elapsed in (601,1200):
            self.advance(elapsed)
            self.refresh()
            text = self.sent.call_args.args[1]
            self.assertIn("agy-task-dispatch",text)
            self.assertIn("read_file",text)
            self.assertIn("transcript.jsonl",text)
            self.assertNotIn("read_thread",text)
            self.assertNotIn("$codex",text)
        self.assertEqual(self.sent.call_count,3)

    def test_wake_and_ding_preserve_latest_transcript_or_hub_model(self):
        lead = uid()
        self.log(self.hub,
                 dict(type="PLANNER_RESPONSE", step_index=1, content="a", model="gemini-4-neon-xhigh"),
                 dict(type="GENERIC", step_index=2, model="ignored-helper"),
                 dict(type="PLANNER_RESPONSE", step_index=3, content="b", model="gemini-helium-xhigh"))
        self.log(lead,
                 dict(type="PLANNER_RESPONSE", step_index=1, content="l", model="gemini-4-neon-high"))
        notify.agy_enqueue(self.hub, "wake-hub", root=self.root)
        self.assertEqual(self.sent.call_args.kwargs["model"], "gemini-helium-xhigh")
        notify.agy_enqueue(lead, "wake-lead", root=self.root)
        self.assertEqual(self.sent.call_args.kwargs["model"], "gemini-4-neon-high")
        deliver = Mock(return_value=uid())
        agy.enqueue_outbox(self.root, "ding_message", dict(recipient_id=self.hub, message="hi"))
        agy.drain_outbox(self.root, deliver_fn=deliver)
        self.assertEqual(deliver.call_args.kwargs, dict(as_user=True, model="gemini-helium-xhigh"))

        self.config["hosts"]["agy"]["hub_model"] = "gemini-4-carbon-high"
        self.write_config()
        notify.agy_enqueue(self.hub, "wake-pinned", root=self.root)
        self.assertEqual(self.sent.call_args.kwargs["model"], "gemini-4-carbon-high")
        notify.agy_enqueue(lead, "wake-lead-unpinned", root=self.root)
        self.assertEqual(self.sent.call_args.kwargs["model"], "gemini-4-neon-high")
        agy.enqueue_outbox(self.root, "ding_message", dict(recipient_id=self.hub, message="pinned"))
        agy.drain_outbox(self.root, deliver_fn=deliver)
        self.assertEqual(deliver.call_args.kwargs, dict(as_user=True, model="gemini-4-carbon-high"))
        agy.enqueue_outbox(self.root, "ding_message", dict(recipient_id=self.hub, message="explicit", model="gemini-4-neon-medium"))
        agy.drain_outbox(self.root, deliver_fn=deliver)
        self.assertEqual(deliver.call_args.kwargs, dict(as_user=True, model="gemini-4-neon-medium"))

    def test_agy_guard_invalid_fields_uncertain_creation_and_no_mutation(self):
        self.add()
        before = self.data()
        for bad in (dict(推理强度="invalid"),dict(复用="false"),dict(本轮="a\nb"),dict(extra=1)):
            with self.assertRaises(ValueError):
                self.cli("agy","T-001",bad)
        self.ls.assert_not_called()
        self.ls.side_effect = [dict(conversation=dict(id="invalid")), TimeoutError()]
        for _ in range(2):
            with self.assertRaises(agy.DispatchUncertainError) as error:
                self.cli("agy","T-001",{})
            for tag in self.ls.call_args.args[1]["tags"]:
                self.assertIn(tag, str(error.exception))
        self.assertEqual(self.data(),before)


class TransportTests(unittest.TestCase):
    def test_get_conversation_wire_contract_and_state_variants(self):
        sid = uid()
        idle = "RUN_STATE_IDLE"
        real = dict(id=sid, state=dict(runState=idle, updateTime="2026-12-30T00:00:00Z"))
        service = Mock(return_value=real)
        self.assertEqual(agy.get_conversation(sid, ls_fn=service), real)
        service.assert_called_once_with("GetConversation", {"conversationId": sid})
        for body in (real, dict(conversation=real), dict(state=dict(run_state=idle)),
                     dict(runState=idle), dict(run_state=idle), dict(state=idle), idle):
            self.assertEqual(agy._run_state(body), idle)
        self.assertIsNone(agy._run_state(dict(state=dict(summary="unknown"))))

    def test_agy_enqueue_uses_config_from_custom_root(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            root = Path(tmp)
            app = root / "custom-app"
            (root / board.CONFIG).write_text(json.dumps(dict(hosts=dict(agy=dict(app_data_dir=str(app))))))
            with patch.object(board, "LIVE", root / "elsewhere"), patch.object(agy.shutil, "which", return_value=None), \
                 patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "sent", "")) as run:
                self.assertEqual(notify.agy_enqueue(uid(), "hello", root=root), "sent")
                self.assertEqual(run.call_args.args[0][0], str(app / "bin/agentapi"))

    def test_ls_request_headers_body_and_conversation_validation(self):
        sid = uid()
        opener = Mock()
        opener.open.return_value = BytesIO(store.compact({"conversation":{"id":sid}}))
        with patch.dict(os.environ,ANTIGRAVITY_LS_ADDRESS="localhost:1234",ANTIGRAVITY_CSRF_TOKEN="fake"), \
             patch.object(agy.urllib.request,"build_opener",return_value=opener) as build:
            self.assertEqual(agy.create_conversation("hello",model="m",title="task",project_id="p",tags=["t"]),sid)
        self.assertEqual(build.call_args.args[0].proxies,{})
        req = opener.open.call_args.args[0]
        self.assertEqual(req.get_method(),"POST")
        self.assertEqual(req.full_url,"http://localhost:1234/product.v1.ConversationService/CreateConversation")
        headers = {k.lower():v for k,v in req.header_items()}
        self.assertEqual(headers["x-antigravity-csrf-token"],"fake")
        self.assertEqual(headers["connect-protocol-version"],"1")
        self.assertEqual(headers["content-type"],"application/json")
        self.assertEqual(json.loads(req.data),dict(prompt=[dict(text="hello")],model="m",title="task",projectId="p",tags=["t"]))

    def test_agentapi_argv_receipt_and_failures(self):
        sid = uid()
        with patch.object(agy.subprocess,"run",return_value=subprocess.CompletedProcess([],0,"sent\n","")) as run:
            self.assertEqual(agy.deliver_agy_message(sid,"hello",bin_path="fake",title="t",model="m"),"sent")
            self.assertEqual(run.call_args.args[0],["fake","send-message","--title","t","--as-user","--model=m",sid,"hello"])
            self.assertEqual(run.call_args.kwargs["timeout"],20)
            run.return_value = subprocess.CompletedProcess([],0,"","")
            self.assertRegex(agy.deliver_agy_message(sid,"hello",bin_path="fake",as_user=False,model="m"),store.UUID)
            self.assertEqual(run.call_args.args[0],["fake","send-message",sid,"hello"])
            run.return_value = subprocess.CompletedProcess([],1,"","failed")
            with self.assertRaises(ValueError):
                agy.deliver_agy_message(sid,"hello",bin_path="fake")
