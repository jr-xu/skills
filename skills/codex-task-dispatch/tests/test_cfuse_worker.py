"""Transport contract tests. Use a local fake executable, never a model or live queue."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import cfuse as jobs
import cfuse_worker as runner

class RunnerTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1])
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.root)))
        self.executable=self.root/"fake-cfuse"
        self.executable.write_text(f"#!{sys.executable}\n"+'''
import json,os,sys
from pathlib import Path
argv=sys.argv[1:]
sid=os.environ["TASKBOARD_CFUSE_SESSION"]
prompt=sys.stdin.read()
assert "CODEX_THREAD_ID" not in os.environ
assert os.environ["TASKBOARD_CFUSE_JOB"]
assert argv[2]==sid and argv[-3:]==["--output-format","json","-p"]
assert argv[1] in ("--session-id","--resume")
assert "--yolo" not in argv and "--model" not in argv
Path("received").write_text(json.dumps([argv,prompt]))
print("cfuse startup")
print(json.dumps({"type":"result","subtype":"success","is_error":False,"session_id":sid,
                 "result":json.dumps(dict(状态="完成",结论="交付",证据="文件")),"usage":{"input_tokens":111}}))
''')
        self.executable.chmod(0o700)

    def test_async_process_preserves_workspace_but_drops_scheduler_identity(self):
        sid=str(uuid.uuid4())
        for resume in (False,True):
            job=dict(工作区=str(self.root),请求=str(uuid.uuid4()),会话=sid,复用=resume,
                     角色="worker",预算版本=3,**runner.budget.profile("L1"))
            prompt="测试目标\n"
            workers=[]
            original=subprocess.Popen
            def launch(*args,**opts):
                proc=original(*args,**opts)
                workers.append(proc)
                return proc
            with patch.dict(os.environ,CODEX_THREAD_ID="scheduler"),patch.object(jobs.subprocess,"Popen",launch):
                pid=jobs.start(self.root,job,str(self.executable),prompt)
            self.assertEqual(workers[0].pid,pid)
            self.assertEqual(workers[0].wait(timeout=12),0)
            result=jobs.read_result(self.root,job)
            self.assertEqual(result["会话"],sid)
            self.assertEqual(result["用量"],{"input_tokens":111})
            self.assertNotIn("private content",str(result))
            args,body=json.loads((self.root/"received").read_bytes())
            self.assertEqual(args[1],"--resume" if resume else "--session-id")
            self.assertEqual(body,prompt)
            with self.assertRaises(FileExistsError):
                jobs.start(self.root,job,str(self.executable),prompt)

    def test_transport_keeps_whole_json_and_limits_size(self):
        job=dict(角色="audit",请求="req",会话="sid")
        line=json.dumps(dict(状态="通过",结论="按项核验",证据="证据"*2400),indent=2)
        def read(value):
            raw=json.dumps(dict(type="result",session_id="sid",subtype="success",is_error=False,result=value))
            return runner.decode(raw,job)
        self.assertEqual(read(line)["末行"],line)
        for invalid in (None,"x"*65537):
            self.assertIn("异常",read(invalid))

    def test_typed_errors_require_exact_session_and_result(self):
        job=dict(会话="sid",请求="req",预算版本=3)
        payload=dict(session_id="sid",subtype="success",type="result",is_error=True,
                     result="API Error: Connection closed mid-response.",usage=dict(input_tokens=123,output_tokens=45))
        for value,kind in [(payload,"断流"),(dict(payload,result="Permission denied"),"权限受限"),
                           (dict(payload,result="API Error: Claude's response exceeded the 32000 output token maximum."),"思考超限"),
                           (dict(payload,result="other"),"运行异常")]:
            verdict=runner.decode(json.dumps(value),job)
            self.assertEqual(verdict["异常类型"],kind)
            self.assertEqual(verdict["用量"],payload["usage"])
            if kind=="思考超限":
                self.assertTrue(verdict["预算停止"])
        with self.assertRaises(ValueError):
            runner.decode(json.dumps(dict(payload,session_id="wrong")),job)

    def empty_result(self,reply,*,summary=False):
        job=dict(请求=str(uuid.uuid4()),会话=str(uuid.uuid4()),工作区=str(self.root),
                 委托="private",程序="fake",复用=summary,仅回传=summary,角色="worker")
        job.update(预算版本=3,回传协议="JSON",**runner.budget.profile("L0","low"))
        folder=self.root/"cfuse"/job["请求"]
        folder.mkdir(parents=True)
        (folder/"request.json").write_text(json.dumps(job))
        calls=[]
        def invoke(argv,**kwargs):
            calls.append(argv)
            if len(calls)==1:
                body,usage=" \n\t",dict(input_tokens=12,output_tokens=5,cache_read_input_tokens=3)
            else:
                self.assertEqual(len(calls),2)
                self.assertEqual(argv[1:4],["--skip-update","--resume",job["会话"]])
                self.assertEqual(argv[argv.index("--tools"):][:4],["--tools","","--max-turns","1"])
                self.assertIn("禁止调用工具、重做操作或另发消息",kwargs["input"].decode())
                self.assertNotIn(b"private",kwargs["input"])
                for name in ("stdout","stderr"):
                    self.assertTrue((folder/f"{name}.empty.log").is_file())
                self.assertTrue(json.loads((folder/"limits.json").read_bytes())["summary_only"])
                body,usage=reply,dict(input_tokens=4,output_tokens=2) if reply else dict(input_tokens=4)
            obj=dict(type="result",subtype="success",is_error=False,session_id=job["会话"],result=body,usage=usage)
            kwargs["stdout"].write(json.dumps(obj).encode())
            return 0,None,0
        old=os.umask(0o077)
        try:
            with patch.object(runner,"execute",side_effect=invoke):
                runner.run(folder)
        finally:
            os.umask(old)
        self.assertEqual(len(calls),1 if summary else 2)
        self.assertNotIn("_empty_result",json.loads((folder/"result.json").read_bytes()))
        return jobs.read_result(self.root,job)

    def test_empty_success_resumes_without_tools_or_grants(self):
        line=json.dumps(dict(状态="完成",结论="交付",证据=["文件"]))
        result=self.empty_result(line)
        self.assertEqual(result["末行"],line)
        self.assertEqual(result["空正文补抽"],"已回传")
        self.assertEqual(result["首次用量"]["input_tokens"],12)
        self.assertEqual(result["用量"],dict(input_tokens=16,output_tokens=7,cache_read_input_tokens=3))

    def test_empty_success_only_retries_once(self):
        result=self.empty_result("",)
        self.assertEqual(result["空正文补抽"],"未完成")
        self.assertEqual(result["异常类型"],"回执待核")
        self.assertEqual(result["异常"],"cfuse 成功结束但未输出最终回执")
        self.assertTrue(result["用量不全"])
        self.assertEqual(result["用量"]["input_tokens"],16)
        self.assertNotIn("空正文补抽",self.empty_result("",summary=True))

    def run_interruption(self,tool="Read",again=False,active=True,*,pending=False,hidden_write=False,
                         output_tokens=100,**extras):
        job=dict(会话=str(uuid.uuid4()),请求=str(uuid.uuid4()),预算版本=3,工作区=str(self.root),
                 委托="private request",程序="fake",复用=False,角色="worker",本轮类型="简单查询",
                 **runner.budget.profile("L0","low"))
        job.update(extras)
        folder=self.root/"cfuse"/job["请求"]
        folder.mkdir(parents=True)
        (folder/"request.json").write_text(json.dumps(job))
        sid=job["会话"]
        log=self.root/".codefuse/engine/cc/projects/demo"/(sid+".jsonl")
        log.parent.mkdir(parents=True,exist_ok=True)
        calls=[]
        def invoke(argv,**kwargs):
            calls.append(argv)
            if len(calls)==1:
                self.assertIn("--session-id",argv)
                def event(uid,block,inp=0,out=0):
                    return json.dumps(dict(type="assistant",sessionId=sid,timestamp="2030-01-01T00:00:00Z",
                        message=dict(id=uid,usage=dict(input_tokens=inp,output_tokens=out),content=[block])))+"\n"
                log.write_text(event("resp",dict(type="thinking"))+event("resp",dict(type="text"))+
                               event("resp",dict(type="tool_use",id="one",name=tool),2000,output_tokens)+
                               (event("other",dict(type="tool_use",id="two",name="Write"),3,0) if hidden_write else "")+
                               event("incomplete",dict(type=extras.get("last_block","thinking"))))
                path=folder/"limits.json"
                state=json.loads(path.read_bytes())
                for kind in (("PreToolUse",) if pending else ("PreToolUse","PostToolUse")):
                    runner.budget.evaluate(state,dict(hook_event_name=kind,tool_name=tool,tool_use_id="one",
                                           tool_input=dict(command="echo private",path="src")),state["start"]+2)
                path.write_text(json.dumps(state))
            else:
                self.assertIn("--resume",argv)
                self.assertEqual(argv[argv.index("--tools")+1],"")
                self.assertEqual(argv[argv.index("--max-turns")+1],"1")
                self.assertNotIn(b"private",kwargs["input"])
                self.assertTrue(json.loads((folder/"limits.json").read_bytes())["summary_only"])
            error=again or len(calls)==1
            obj=dict(session_id=sid,type="result",subtype="success",is_error=error,permission_denials=[],num_turns=2,
                     result="API Error: Connection closed mid-response." if error else json.dumps(dict(状态="完成",结论="答复",证据="位置")),
                     usage=dict(input_tokens=2000,output_tokens=output_tokens))
            kwargs["stdout"].write(json.dumps(obj).encode())
            return int(error),None,0
        old=os.umask(0o077)
        try:
            with patch.object(Path,"home",return_value=self.root),patch.object(runner,"still_active",return_value=active),\
                    patch.object(runner,"execute",side_effect=invoke):
                runner.run(folder)
                with self.assertRaises(FileExistsError):
                    runner.run(folder)
        finally:
            os.umask(old)
        self.assertNotIn("private",(folder/"result.json").read_text())
        return jobs.read_result(self.root,job),len(calls)

    def test_only_confirmed_reads_can_resume_and_never_more_than_once(self):
        verdict,count=self.run_interruption()
        self.assertEqual(count,2)
        self.assertEqual(verdict["用量"],dict(input_tokens=4000,output_tokens=200))
        self.assertEqual(verdict["首次用量"]["output_tokens"],100)
        self.assertEqual(json.loads(verdict["末行"])["状态"],"完成")
        failed,count=self.run_interruption(again=True)
        self.assertEqual(count,2)
        self.assertEqual(failed["断流次数"],2)
        self.assertEqual(failed["用量"]["output_tokens"],200)
        self.assertNotIn("末行",failed)

    def test_interrupted_audit_checks_both_hook_and_transcript(self):
        params=dict(角色="audit",本轮类型="独立验收")
        for tool in ("Read","Glob","Grep","Write","Edit","Bash"):
            with self.subTest(tool=tool):
                result,count=self.run_interruption(tool=tool,**params)
                safe=tool in ("Read","Glob","Grep")
                self.assertEqual(count,2 if safe else 1)
                self.assertEqual(result["断点"]["只读已核实"],safe)
        for field in (dict(外发="是"),dict(pending=True),
                      dict(hidden_write=True),dict(output_tokens=16000)):
            with self.subTest(field=field):
                result,count=self.run_interruption(**params,**field)
                self.assertEqual(count,1)
                self.assertNotIn("自动恢复",result)
        self.assertEqual(self.run_interruption(**params,output_tokens=15900)[1],2)

    def test_no_auto_replay_for_uncertainty_or_effects(self):
        for params in [dict(tool="Bash"),dict(tool="Write"),dict(外发="是"),
                       dict(前序断流=1),dict(active=False),dict(本轮类型="常规执行"),dict(last_block="text")]:
            with self.subTest(params=params):
                result,count=self.run_interruption(**params)
                self.assertEqual(count,1)
                self.assertEqual(result["异常类型"],"断流")
                self.assertEqual(result["预算统计"]["工具次数"],1)

    def test_result_bound_to_session_not_plain_output(self):
        data=dict(type="result",subtype="success",is_error=False,session_id="sid",result="ok")
        for bad in [dict(data,session_id="other"),dict(data,subtype="failure"),{}]:
            with self.assertRaises(ValueError):
                runner.decode(json.dumps(bad),{"会话":"sid","请求":"req"})

    def test_watchdog_terminates_runaway_max_tokens_process_group(self):
        sid,rid=str(uuid.uuid4()),str(uuid.uuid4())
        log=self.root/".codefuse/engine/cc/projects/demo"/(sid+".jsonl")
        log.parent.mkdir(parents=True,exist_ok=True)
        child_pid_file=self.root/"grandchild.pid"
        runaway=self.root/"runaway-cfuse"
        runaway.write_text(f"#!{sys.executable}\n"+f'''
import json,subprocess,sys,time
from pathlib import Path
sub=subprocess.Popen([sys.executable,"-c","import time; time.sleep(60)"])
Path({str(child_pid_file)!r}).write_text(str(sub.pid))
def ev(mid):
    return json.dumps({{"type":"assistant","sessionId":{sid!r},"timestamp":"2030-01-01T00:00:00Z",
        "message":{{"id":mid,"stop_reason":"max_tokens","usage":{{"input_tokens":100,"output_tokens":32000}},
        "content":[{{"type":"thinking","thinking":"long..."}}]}}}}) + "\\n"
Path({str(log)!r}).write_text(ev("m1")+ev("m2"))
time.sleep(60)
''')
        runaway.chmod(0o700)
        job=dict(请求=rid,会话=sid,工作区=str(self.root),委托="任务",程序=str(runaway),复用=False,
                 角色="worker",预算版本=3,回传协议="JSON",**runner.budget.profile("L3","high"))
        folder=self.root/"cfuse"/rid
        folder.mkdir(parents=True)
        (folder/"request.json").write_text(json.dumps(job))
        old=os.umask(0o077)
        try:
            with patch.object(Path,"home",return_value=self.root),patch.object(runner,"WATCH_INTERVAL",0.05):
                runner.run(folder)
        finally:
            os.umask(old)
        result=jobs.read_result(self.root,job)
        raw_result=json.loads((folder/"result.json").read_bytes())
        self.assertEqual(result["异常类型"],"思考超限")
        self.assertTrue(raw_result["预算停止"])
        self.assertEqual(result["用量"]["output_tokens"],64000)
        self.assertIn("中止空转",result["预算统计"]["收尾原因"])
        self.assertNotIn("轮次上限",result["预算提醒"])
        self.assertIn("请缩小本轮范围或分步落盘",result["异常"])
        gpid=int(child_pid_file.read_text())
        for _ in range(40):
            try:
                os.kill(gpid,0)
            except ProcessLookupError:
                break
            time.sleep(0.025)
        else:
            self.fail(f"grandchild pid {gpid} still alive")

    def test_watchdog_catches_up_past_2mb_delta(self):
        sid,rid=str(uuid.uuid4()),str(uuid.uuid4())
        log=self.root/".codefuse/engine/cc/projects/demo"/(sid+".jsonl")
        log.parent.mkdir(parents=True,exist_ok=True)
        folder=self.root/"cfuse"/rid
        folder.mkdir(parents=True)
        job=dict(请求=rid,会话=sid,角色="worker",**runner.budget.profile("L3","high"))
        runner.budget.install(folder,job)
        # Write > 2.2 MB of filler entries before two consecutive max_tokens events
        filler=json.dumps({"type":"user","sessionId":sid,"timestamp":"2030-01-01T00:00:00Z","text":"x"*50000})+"\n"
        def mt(mid):
            return json.dumps({"type":"assistant","sessionId":sid,"timestamp":"2030-01-01T00:00:01Z",
                "message":{"id":mid,"stop_reason":"max_tokens","usage":{"input_tokens":10,"output_tokens":32000},
                "content":[{"type":"thinking","thinking":"..."}]}})+"\n"
        log.write_text(filler*46+mt("m1")+mt("m2"))
        reason,out=runner.budget.runaway_reason(self.root,folder,job)
        self.assertIsNotNone(reason)
        self.assertEqual(out,64000)

    def format_retry(self,first_reply,second_reply,*,role="worker",summary=False,**extras):
        job=dict(请求=str(uuid.uuid4()),会话=str(uuid.uuid4()),工作区=str(self.root),
                 委托="private",程序="fake",复用=summary,仅回传=summary,角色=role)
        job.update(预算版本=3,回传协议="JSON",**runner.budget.profile("L0","low"),**extras)
        folder=self.root/"cfuse"/job["请求"]
        folder.mkdir(parents=True)
        (folder/"request.json").write_text(json.dumps(job))
        calls=[]
        prompts=[]
        def invoke(argv,**kwargs):
            calls.append(argv)
            prompts.append(kwargs["input"].decode())
            if len(calls)==1:
                body,usage=first_reply,dict(input_tokens=30,output_tokens=15,cache_read_input_tokens=5)
            else:
                self.assertEqual(len(calls),2)
                self.assertEqual(argv[1:4],["--skip-update","--resume",job["会话"]])
                self.assertEqual(argv[argv.index("--tools"):][:4],["--tools","","--max-turns","1"])
                self.assertIn("未通过 JSON 协议校验",prompts[-1])
                self.assertIn("禁止调用工具、重做操作或另发消息",prompts[-1])
                self.assertNotIn("private",prompts[-1])
                for name in ("stdout","stderr"):
                    self.assertTrue((folder/f"{name}.format.log").is_file())
                self.assertTrue(json.loads((folder/"limits.json").read_bytes())["summary_only"])
                body,usage=second_reply,dict(input_tokens=10,output_tokens=6)
            obj=dict(type="result",subtype="success",is_error=False,session_id=job["会话"],result=body,usage=usage)
            kwargs["stdout"].write(json.dumps(obj).encode())
            return 0,None,0
        old=os.umask(0o077)
        try:
            with patch.object(runner,"execute",side_effect=invoke):
                runner.run(folder)
        finally:
            os.umask(old)
        self.assertEqual(len(calls),1 if summary else 2)
        raw=json.loads((folder/"result.json").read_bytes())
        self.assertNotIn("_format_error",raw)
        return jobs.read_result(self.root,job),prompts

    def test_invalid_json_resumes_once_without_tools_and_recovers(self):
        good=json.dumps(dict(状态="完成",结论="已交付",证据=["report.md"],风险=[]),ensure_ascii=False)
        result,prompts=self.format_retry("结果如下：\n"+good,good)
        self.assertEqual(result["末行"],good)
        self.assertEqual(result["格式补抽"],"已回传")
        self.assertEqual(result["首次用量"]["output_tokens"],15)
        self.assertEqual(result["用量"],dict(input_tokens=40,output_tokens=21,cache_read_input_tokens=5))
        self.assertIn("仅返回一个 JSON 对象",prompts[1])
        # Also verify audit role with wrong risk type recovers cleanly
        bad_audit=json.dumps(dict(状态="通过",结论="核验通过",证据=["a.py"],风险="无"),ensure_ascii=False)
        good_audit=json.dumps(dict(状态="通过",结论="核验通过",证据=["a.py"],风险=[]),ensure_ascii=False)
        audit_res,audit_prompts=self.format_retry(bad_audit,good_audit,role="audit")
        self.assertEqual(audit_res["末行"],good_audit)
        self.assertEqual(audit_res["格式补抽"],"已回传")
        self.assertIn("风险须为字符串数组",audit_prompts[1])

    def test_invalid_json_only_retries_once_and_marks_incomplete(self):
        bad='{"状态":"完成","结论":"缺证据","风险":[]}'
        res,_=self.format_retry(bad,bad)
        self.assertEqual(res["格式补抽"],"未完成")
        self.assertEqual(res["末行"],bad)
        with self.assertRaises(ValueError):
            jobs.decode(dict(角色="worker",回传协议="JSON"),res["末行"])
        # summary/only-reply mode never retries
        res_once,_=self.format_retry(bad,bad,summary=True)
        self.assertNotIn("格式补抽",res_once)

    def test_runner_sigterm_cleans_up_child_process_group_and_child_pid(self):
        import signal
        import time
        script = self.root / "sleeper_cfuse"
        pidfile = self.root / "grandchild.pid"
        script.write_text(f"#!{sys.executable}\n"
                          f"import os, subprocess, sys, time\n"
                          f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
                          f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
                          f"time.sleep(30)\n")
        script.chmod(0o700)
        job = dict(会话=str(uuid.uuid4()), 请求=str(uuid.uuid4()), 角色="worker", 工作区=str(self.root),
                   复用=False, 程序=str(script), 委托="run", 预算版本=3, **runner.budget.profile("L2", "medium"))
        folder = self.root / "cfuse" / job["请求"]
        folder.mkdir(parents=True)
        (folder / "request.json").write_text(json.dumps(job, ensure_ascii=False))
        proc = subprocess.Popen([sys.executable, "-B", runner.__file__, str(folder)],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and not (pidfile.is_file() and (folder / "child.pid").is_file()):
                time.sleep(0.05)
            self.assertTrue(pidfile.is_file() and (folder / "child.pid").is_file())
            gpid = int(pidfile.read_text().strip())
            proc.send_signal(signal.SIGTERM)
            proc.wait(timeout=8)
            deadline = time.monotonic() + 3
            alive = True
            while time.monotonic() < deadline:
                try:
                    os.kill(gpid, 0)
                    time.sleep(0.05)
                except ProcessLookupError:
                    alive = False
                    break
            self.assertFalse(alive, "grandchild process should exit when runner receives SIGTERM")
            self.assertFalse((folder / "child.pid").exists())
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
