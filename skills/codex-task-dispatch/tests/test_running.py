"""Read the same board and partial CodeFuse JSONL over the CLI without dispatching."""
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import datetime as dt
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import refresh
import notify
import store
import observe
import worker_budget

def uid():
    return str(uuid.uuid4())

class RunningTests(unittest.TestCase):
    def setUp(self):
        temp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(temp.cleanup)
        self.home=Path(temp.name).resolve()
        self.root=self.home/"board"
        self.root.mkdir()
        (self.root/".lock").touch()
        self.cc=self.home/".codefuse/engine/cc"
        (self.cc/"projects"/"workspace").mkdir(parents=True)
        (self.cc/"settings.json").write_text(json.dumps(dict(env={"CLAUDE_CODE_EFFORT_LEVEL":"max"})))
        self.stamp="2026-12-22 09:01:01"
        self.data={"记录":[],"调度":{}}
        self.leader=uid()
        self.data["统筹"]={"T-001":{"threadId":self.leader,"子任务":["T-002"]}}
        self.cli_env=patch.dict(os.environ,{},clear=True)
        self.cli_env.start()
        self.addCleanup(self.cli_env.stop)
        for k,v in (("HOME",self.home),("now",lambda:self.stamp)):
            handle=patch.object(notify if k=="HOME" else refresh,k,v)
            handle.start()
            self.addCleanup(handle.stop)
        self.args=[]
        process=patch.object(observe.subprocess,"run",self.ps)
        process.start()
        self.addCleanup(process.stop)
        self.data["记录"].append(dict(编号="T-001",名称="负责人",状态="进行中",执行轮次=None,来源会话=self.leader))

    def ps(self,args,**kwargs):
        self.assertEqual(args[0],"/bin/ps")
        with (self.root/".lock").open("r") as f:
            fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)
        return subprocess.CompletedProcess(args,0,"\n".join(self.args),"")

    def add(self,key="T-002",role="worker",reuse=False):
        sid=uid()
        tid=uid()
        pid=len(self.data["记录"])+100
        req=uid() if role=="audit" else tid
        job=dict(会话=sid,请求=req,角色=role,进程=pid,复用=reuse,登记="2026-12-22 09:00:00")
        item=dict(编号=key,来源会话=sid,执行轮次=tid)
        if role=="audit":
            item.update(验收委托=[dict(job,结束=self.stamp,请求=uid()),job],来源会话=uid())
            item["执行委托"]=dict(job,角色="worker",请求=tid,结束=self.stamp)
        else:
            item["执行委托"]=job
        self.data["调度"][tid]=item
        self.data["记录"].append(dict(编号=key,名称="示例任务",状态="进行中",执行轮次=tid,来源会话=item["来源会话"]))
        self.args.append(f'{pid} Ss python -B /tmp/cfuse_worker.py {self.root}/cfuse/{req}')
        return job

    def write(self):
        (self.root/store.STATE).write_text(json.dumps(self.data))

    def cli(self,*args):
        stream=StringIO()
        with patch.object(sys,"argv",["taskboard",*args]),redirect_stdout(stream):
            refresh.main(self.root)
        return stream.getvalue().strip()

    def view(self,*args):
        return json.loads(self.cli("running",*args,"--json"))

    def event(self,j,ts="01",mid="response",n=11,**args):
        msg=dict(id=mid,model="abc/model",content=[dict(type="tool_use",input="private")],
                 usage=dict(input_tokens=n,output_tokens=3,cache_read_input_tokens=20,cache_creation_input_tokens=5))
        r=dict(type="assistant",sessionId=j["会话"],timestamp=f"2026-12-22T01:00:{ts}Z",message=msg)
        r.update(args)
        return r

    def log(self,job,*rows):
        path=self.cc/"projects"/"workspace"/(job["会话"]+".jsonl")
        with path.open("a") as f:
            for r in rows:
                print(json.dumps(r),file=f)
        return path

    def test_usage_and_time_deduplicate_blocks_and_ignore_others(self):
        job=self.add()
        self.write()
        a=self.event(job)
        a["message"]["usage"]=dict(input_tokens=0,output_tokens=0)
        end=self.event(job,ts="04",mid="second")
        end["message"]["reasoning_effort"]="high"
        self.log(job,a,self.event(job),self.event(job),end,self.event(job,sessionId=uid()),
                 self.event(job,isSidechain=True),self.event(job,ts="07",type="user",message=dict(content=[dict(type="tool_result")])))
        before=(self.root/store.STATE).read_bytes()
        row,=self.view()
        self.assertEqual(row["模型"],"abc/model")
        self.assertEqual(row["推理强度"],"high")
        self.assertEqual(row["强度来源"],"响应")
        self.assertEqual(row["用量"],dict(响应数=2,输入=22,输出=6,缓存读取=40,缓存写入=10,含缓存总量=78,部分统计=False))
        self.assertEqual(row["最近活动"],"2026-12-22 09:00:07")
        self.assertEqual(row["活动"],"工具返回")
        text=self.cli("running")
        self.assertIn("00:01:01",text)
        self.assertIn("78（含缓存）",text)
        self.assertNotIn("private",text)
        self.assertEqual(before,(self.root/store.STATE).read_bytes())

    def test_resume_in_same_second_and_partial_write(self):
        job=self.add(reuse=True)
        self.write()
        folder=self.root/"cfuse"/job["请求"]
        folder.mkdir(parents=True)
        (folder/"started").touch()
        stamp=dt.datetime(2026,12,22,9,0,0,500000,tzinfo=observe.TZ).timestamp()
        os.utime(folder/"started",(stamp,stamp))
        log=self.log(job,self.event(job,ts="00.340",mid="old",n=440),self.event(job,ts="00.650"))
        with log.open("ab") as f:
            f.write(b'{"message":')
        row,=self.view()
        self.assertEqual(row["用量"]["输入"],11)
        self.assertEqual(row["用量"]["响应数"],1)
        self.assertIsNone(row["推理强度"])
        self.assertEqual(row["当前默认强度"],"max")

    def test_only_unfinished_role_for_current_request_and_pid(self):
        audit=self.add(role="audit")
        audit["启动强度"]="high"
        waiting=self.add("T-003")
        wrong=self.add("T-004")
        self.args[-1]=self.args[-1].replace(wrong["请求"],uid())
        done=self.add("T-005")
        done["结束"]=self.stamp
        self.write()
        path=self.root/"cfuse"/waiting["请求"]
        path.mkdir(parents=True)
        (path/"result.json").write_text("{}")
        a,b=self.view()
        self.assertEqual((a["编号"],a["角色"],a["状态"]),("T-002","audit","运行中"))
        self.assertEqual((a["推理强度"],a["强度来源"]),("high","启动配置"))
        self.assertIsNone(a["用量"])
        self.assertEqual((b["编号"],b["状态"],b["运行秒数"]),("T-004","待核实",None))
        self.assertTrue((path/"result.json").is_file())

    def test_selection_and_scope(self):
        first=self.add()
        self.add("T-003")
        self.write()
        self.assertEqual(len(self.view()),2)
        self.assertEqual(self.view("T-001"),self.view("T-002"))
        with patch.dict(os.environ,CODEX_THREAD_ID=self.leader):
            self.assertEqual(len(self.view()),1)
            self.assertEqual(self.view("T-003"),[])
        with patch.dict(os.environ,TASKBOARD_CFUSE_SESSION=first["会话"]):
            self.assertEqual([r["编号"] for r in self.view()],["T-002"])
        with self.assertRaises(ValueError):
            self.view("T-999")

    def test_empty_state_bad_flags_and_pending_not_recovered(self):
        self.write()
        self.assertEqual(self.view(),[])
        self.assertIn("没有在途",self.cli("running"))
        for args in [("find","--json"),("running","--take"),("running","T-001","{}")]:
            with self.assertRaises(ValueError):
                self.cli(*args)
        pending=self.root/store.PENDING
        pending.write_text("in progress")
        with self.assertRaisesRegex(ValueError,"事务"):
            self.view()
        self.assertEqual(pending.read_text(),"in progress")

    def test_invalid_log_is_best_effort_and_process_check_failure_is_separate(self):
        job=self.add()
        self.write()
        log=self.log(job,self.event(job))
        with log.open("ab") as f:
            f.write(b'invalid\n')
        with patch.object(observe.subprocess,"run",side_effect=subprocess.TimeoutExpired("ps",3)):
            row,=self.view()
        self.assertEqual(row["状态"],"待核实")
        self.assertTrue(row["用量"]["部分统计"])
        self.assertEqual(row["用量"]["含缓存总量"],39)

    def test_resume_reads_only_the_recent_matching_main_request(self):
        job=self.add()
        job["结束"]=self.stamp
        prior=self.event(job,n=300000)
        recent=self.event(job,n=1200)
        foreign=self.event(job,n=400000,sessionId=uid())
        side=self.event(job,n=400000,isSidechain=True)
        path=self.log(job,prior,recent,foreign,side)
        self.assertEqual(worker_budget.last_context(self.home,job),1225)
        self.assertIsNone(worker_budget.last_context(self.home,dict(job,登记="2026-12-22 09:00:40")))
        zero=self.event(job)
        zero["message"]["usage"]=dict(input_tokens=0,output_tokens=0)
        self.log(job,zero)
        self.assertIsNone(worker_budget.last_context(self.home,job))
        with path.open("ab") as f:
            f.write(b"x"*(worker_budget.TAIL_BYTES+1))
        self.assertIsNone(worker_budget.last_context(self.home,job))

    def test_context_must_be_unambiguous_and_not_follow_symlinks(self):
        job=self.add()
        job["结束"]=self.stamp
        path=self.log(job,self.event(job))
        copy=path.parents[1]/"other"/path.name
        copy.parent.mkdir()
        copy.write_bytes(path.read_bytes())
        self.assertIsNone(worker_budget.last_context(self.home,job))
        target=copy.rename(self.home/"elsewhere")
        path.unlink()
        path.symlink_to(target)
        self.assertIsNone(worker_budget.last_context(self.home,job))

    def test_running_keeps_round_risk_effort_and_reuse_distinct(self):
        import worker_budget
        job=self.add()
        job.update(worker_budget.profile("L3",round_type="断点恢复"))
        job.update(本轮类型="断点恢复",强度依据="本轮类型",会话策略="上下文过长",上次上下文=200000)
        self.write()
        event=self.event(job)
        event["message"]["reasoning_effort"]="high"
        self.log(job,event)
        row,=self.view()
        self.assertEqual((row["推理强度"],row["强度来源"],row["指定强度"]),("high","响应","medium"))
        self.assertEqual((row["执行级别"],row["本轮类型"],row["最近输入上下文"]),("L3","断点恢复",36))
        display=self.cli("running")
        for value in ("风险 L3","断点恢复","上下文过长","200,000"):
            self.assertIn(value,display)
        self.assertNotIn("private",display)

    def test_per_request_dashboard_deduplicates_tools_and_flags_limits(self):
        import worker_budget
        self.stamp="2026-12-22 09:02:01"
        job=self.add()
        job.update(worker_budget.profile("L0","high"))
        self.write()
        first=self.event(job)
        first["message"]["content"]=[dict(type="tool_use",id=str(i)) for i in range(15)]
        first["message"]["usage"]["output_tokens"]=17000
        self.log(job,first,first)
        row,=self.view()
        self.assertEqual(row["工具次数"],15)
        self.assertEqual(row["预算提醒"],["秒数","工具次数","输出Token"])
        self.assertEqual(row["指定强度"],"high")
        self.assertEqual(row["当前默认强度"],"max")
        self.assertIn("已达预算",self.cli("running"))

    def test_running_shows_active_codex_delegations(self):
        sid,tid=uid(),uid()
        self.data["调度"][tid]=dict(编号="T-006",来源会话=sid,执行轮次=tid,登记="2026-12-22 09:00:00",
                                   Codex委托=dict(通道="codex",会话=sid,轮次=tid,登记="2026-12-22 09:00:00",
                                                  模型="gpt-6.3-astra",推理强度="xhigh",复用=True))
        self.data["记录"].append(dict(编号="T-006",名称="直接执行任务",状态="进行中",执行轮次=tid,来源会话=sid))
        self.write()
        with patch.object(notify,"activity",return_value=("busy","2026-12-22 09:00:45")):
            row,=self.view("T-006")
            text=self.cli("running","T-006")
        self.assertEqual((row["编号"],row["角色"],row["状态"],row["推理强度"],row["复用"]),
                         ("T-006","codex","运行中","xhigh",True))
        self.assertIn("续用旧会话",text)
        self.assertIn("xhigh",text)

    def test_codex_activity_tracks_exact_turn_id_on_inherited_session(self):
        import sqlite3
        sid,t1,t2,t3=uid(),uid(),uid(),uid()
        (self.home/".codex").mkdir(exist_ok=True)
        roll=self.home/"rollout.jsonl"
        db=sqlite3.connect(self.home/".codex/state_5.sqlite")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT, model TEXT, reasoning_effort TEXT)")
        db.execute("INSERT INTO threads VALUES(?,?,?,?)",(sid,str(roll),"gpt-6.3-astra","xhigh"))
        db.commit()
        def ev(ts,kind,tid):
            return json.dumps(dict(type="event_msg",timestamp=f"2026-12-22T01:00:{ts}+00:00",
                                   payload=dict(type=kind,turn_id=tid)))+"\n"
        # t1 finished, t2 currently running on same inherited thread
        roll.write_text(ev("01","task_started",t1)+ev("05","task_complete",t1)+ev("10","task_started",t2))
        self.data["调度"][t2]=dict(编号="T-007",来源会话=sid,执行轮次=t2,登记="2026-12-22 09:00:10",
                                  Codex委托=dict(通道="codex",会话=sid,轮次=t2,登记="2026-12-22 09:00:10",
                                                 模型="gpt-6.3-astra",推理强度="xhigh",复用=True))
        self.data["记录"].append(dict(编号="T-007",名称="继承会话任务",状态="进行中",执行轮次=t2,来源会话=sid))
        self.write()
        row,=self.view("T-007")
        self.assertEqual((row["状态"],row["最近活动"]),("运行中","2026-12-22 09:00:10"))
        # Now t2 completes AND a newer t3 starts on the same thread -> t2 must still show 待收件!
        with roll.open("a") as f:
            f.write(ev("20","task_complete",t2)+ev("25","task_started",t3))
        row2,=self.view("T-007")
        self.assertEqual((row2["状态"],row2["最近活动"]),("待收件","2026-12-22 09:00:20"))

    def test_codex_transcript_reports_turn_scoped_tokens_tools_and_live_activity(self):
        import sqlite3
        sid,t1,t2=uid(),uid(),uid()
        (self.home/".codex").mkdir(exist_ok=True)
        roll=self.home/"codex_usage.jsonl"
        db=sqlite3.connect(self.home/".codex/state_5.sqlite")
        self.addCleanup(db.close)
        db.execute("CREATE TABLE threads(id TEXT PRIMARY KEY, rollout_path TEXT, model TEXT, reasoning_effort TEXT)")
        db.execute("INSERT INTO threads VALUES(?,?,?,?)",(sid,str(roll),"gpt-6.3-astra","xhigh"))
        db.commit()
        lines=[
            dict(type="event_msg",timestamp="2026-12-22T01:00:01+00:00",payload=dict(type="task_started",turn_id=t1)),
            dict(type="response_item",timestamp="2026-12-22T01:00:02+00:00",payload=dict(type="custom_tool_call",call_id="old1",name="exec")),
            dict(type="token_usage_record",timestamp="2026-12-22T01:00:03+00:00",payload=dict(
                turn_id=t1,response_id="resp_old",model="gpt-6.3-astra",
                usage=dict(input_tokens=5000,cached_input_tokens=4000,cache_write_input_tokens=0,output_tokens=900,reasoning_output_tokens=100),
                turn_token_usage=dict(input_tokens=5000,cached_input_tokens=4000,cache_write_input_tokens=0,output_tokens=900,reasoning_output_tokens=100))),
            dict(type="event_msg",timestamp="2026-12-22T01:00:05+00:00",payload=dict(type="task_complete",turn_id=t1)),
            dict(type="event_msg",timestamp="2026-12-22T01:00:10+00:00",payload=dict(type="task_started",turn_id=t2)),
            dict(type="response_item",timestamp="2026-12-22T01:00:15+00:00",payload=dict(type="custom_tool_call",call_id="c1",name="exec")),
            dict(type="response_item",timestamp="2026-12-22T01:00:16+00:00",payload=dict(type="custom_tool_call",call_id="c1",name="exec")),
            dict(type="response_item",timestamp="2026-12-22T01:00:20+00:00",payload=dict(type="function_call",call_id="c2",name="read")),
            dict(type="response_item",timestamp="2026-12-22T01:00:25+00:00",payload=dict(type="custom_tool_call_output",call_id="c1")),
            dict(type="token_usage_record",timestamp="2026-12-22T01:00:26+00:00",payload=dict(
                turn_id=t2,response_id="resp_1",model="gpt-6.3-astra",
                usage=dict(input_tokens=1000,cached_input_tokens=800,cache_write_input_tokens=0,output_tokens=200,reasoning_output_tokens=50),
                turn_token_usage=dict(input_tokens=1000,cached_input_tokens=800,cache_write_input_tokens=0,output_tokens=200,reasoning_output_tokens=50))),
            dict(type="token_usage_record",timestamp="2026-12-22T01:00:30+00:00",payload=dict(
                turn_id=t2,response_id="resp_2",model="gpt-6.3-astra",
                usage=dict(input_tokens=1200,cached_input_tokens=1000,cache_write_input_tokens=0,output_tokens=300,reasoning_output_tokens=80),
                turn_token_usage=dict(input_tokens=2200,cached_input_tokens=1800,cache_write_input_tokens=0,output_tokens=500,reasoning_output_tokens=130))),
        ]
        roll.write_text("\n".join(json.dumps(x) for x in lines)+"\n")
        self.data["调度"][t2]=dict(编号="T-008",来源会话=sid,执行轮次=t2,登记="2026-12-22 09:00:10",
                                  Codex委托=dict(通道="codex",会话=sid,轮次=t2,登记="2026-12-22 09:00:10",
                                                 模型="gpt-6.3-astra",推理强度="xhigh",复用=True))
        self.data["记录"].append(dict(编号="T-008",名称="Codex遥测任务",状态="进行中",执行轮次=t2,来源会话=sid))
        self.write()
        row,=self.view("T-008")
        self.assertEqual(row["工具次数"],2)
        self.assertEqual(row["最近活动"],"2026-12-22 09:00:25")
        self.assertEqual(row["活动"],"工具返回")
        self.assertEqual(row["最近输入上下文"],1200)
        self.assertEqual(row["用量"],dict(响应数=2,输入=400,输出=500,思考输出=130,缓存写入=0,缓存读取=1800,含缓存总量=2700,部分统计=False))
        text=self.cli("running","T-008")
        self.assertIn("工具 2",text)
        self.assertIn("输出 500",text)
        self.assertIn("2,700（含缓存）",text)
