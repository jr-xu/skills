"""Use the actual launcher against an isolated fake CLI, never an external model."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import cfuse
import cfuse_worker
import worker_budget as budget

class BudgetTests(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parents[1],prefix="board budget ")
        self.addCleanup(tmp.cleanup)
        self.home=Path(tmp.name).resolve()
        self.enterContext(patch.dict(os.environ, HOME=str(self.home)))
        self.state=dict(session="s",start=100,level="L0",limits=budget.profile("L0")["预算"],
                        calls=0,denied=0,failed={},warnings=[])

    def event(self,kind="PreToolUse",tool="Bash",command="ls sub",at=103):
        payload=dict(hook_event_name=kind,tool_name=tool,tool_input=dict(command=command),cwd=str(self.home))
        return (budget.evaluate(self.state,payload,at) or {}).get("hookSpecificOutput",{})

    def test_meter_resumed_session_duplicates_partial_tail_and_budget(self):
        sid=str(uuid.uuid4())
        job=dict(会话=sid,角色="worker",预算版本=3,**budget.profile("L0"))
        log=self.home/".codefuse/engine/cc/projects/fixture"/(sid+".jsonl")
        log.parent.mkdir(parents=True)
        def row(uid,n,**kw):
            entry=dict(type="assistant",sessionId=sid,timestamp="2030-01-01T00:00:00Z",
                       message=dict(id=uid,usage=dict(input_tokens=1,output_tokens=n),content=[]))
            entry.update(kw)
            return json.dumps(entry)+"\n"
        log.write_text(row("previous",16000))
        with patch.object(Path,"home",return_value=self.home):
            budget.install(self.home,job)
            self.state=json.loads((self.home/"limits.json").read_bytes())
            self.state["start"]=100
            with log.open("a") as stream:
                stream.write(row("old",4888,timestamp="1970-01-01T00:00:01Z")+row("alien",5000,sessionId="x"))
                stream.write(row("side",4088,isSidechain=True)+row("one",10500)+row("one",11500)+row("two",3200)[:-1])
            self.assertIn("70%",self.event()["additionalContext"])
            self.assertFalse(self.event())
            with log.open("a") as stream:
                stream.write("\n")
            self.assertIn("90%",self.event()["additionalContext"])
            with log.open("a") as stream:
                stream.write(row("three",1300))
            self.assertIn("输出Token已达预算",self.event()["additionalContext"])
            self.assertNotIn("stop",self.state)
            self.assertEqual(sum(self.state["meter"]["outputs"].values()),16000)
            self.assertNotIn("previous",json.dumps(self.state))

    def test_old_limits_ignore_retired_state(self):
        self.state.update(calls=13,guard={"mode":"旧值"},checkpoint=True,budget_version=3)
        budget.start_meter(self.home,self.state)
        self.assertIn("工具次数已达预算",self.event()["additionalContext"])
        self.assertNotIn("stop",self.state)
        self.assertNotIn("permissionDecision",self.event())
        (self.home/"limits.json").write_text(json.dumps(self.state))
        self.assertEqual(budget.read_counts(self.home)["工具次数"],15)

    def test_hook_ignores_old_guard_and_reports_soft_stop_without_denying(self):
        self.state.update(guard={"history":None},calls=13)
        budget.start_meter(self.home,self.state)
        path=self.home/"limits.json"
        path.write_text(json.dumps(self.state))
        event=dict(session_id="s",hook_event_name="PreToolUse",tool_name="Read",tool_input={})
        result=subprocess.run([sys.executable,"-I","-B",budget.__file__,str(self.home)],
                              env=dict(os.environ,TASKBOARD_CFUSE_JOB=self.home.name),input=json.dumps(event),
                              capture_output=True,text=True,check=True,timeout=10)
        output=json.loads(result.stdout)["hookSpecificOutput"]
        self.assertNotIn("permissionDecision",output)
        self.assertIn("100%",output["additionalContext"])
        self.assertNotIn("stop",json.loads(path.read_bytes()))
        self.assertEqual(budget.read_counts(self.home)["收尾原因"],"达到工具次数上限")

    def test_write_limits_and_summary_only(self):
        for level,audit,path,deny in (("L0",False,"file.py",True),("L1",False,"report.md",True),
                                      ("L1",False,"file.py",False),("L3",True,"file.py",True),
                                      ("L0",True,"/tmp/audit-probe.py",True)):
            self.state.update(level=level,audit=audit)
            event=dict(hook_event_name="PreToolUse",tool_name="Write",tool_input=dict(file_path=path),cwd=str(self.home))
            reply=budget.evaluate(self.state,event,100) or {}
            self.assertEqual(reply.get("hookSpecificOutput",{}).get("permissionDecision")=="deny",deny,(level,audit,path))
        # Audit at L3 may write /tmp temp files and NEW/self-created files under outputs/ or work/, but not product code or existing deliverables
        self.state.update(level="L3",audit=True,audit_created=[])
        existing=self.home/"outputs"/"worker-report.md"
        existing.parent.mkdir(parents=True,exist_ok=True)
        existing.write_text("existing worker evidence")
        def write_reply(tool,path,cwd=None):
            event=dict(hook_event_name="PreToolUse",tool_name=tool,tool_input=dict(file_path=path),cwd=cwd or str(self.home))
            return (budget.evaluate(self.state,event,100) or {}).get("hookSpecificOutput",{})
        self.assertNotEqual(write_reply("Write","/tmp/t102-audit/probe.py").get("permissionDecision"),"deny")
        self.assertNotEqual(write_reply("Write","outputs/audit/report.md").get("permissionDecision"),"deny")
        self.assertNotEqual(write_reply("Write","work/audit/probe.py").get("permissionDecision"),"deny")
        # Editing a file created by this audit round is allowed
        created_report=self.home/"outputs"/"audit"/"report.md"
        created_report.parent.mkdir(parents=True,exist_ok=True)
        created_report.write_text("draft")
        self.assertNotEqual(write_reply("Edit","outputs/audit/report.md").get("permissionDecision"),"deny")
        # Modifying pre-existing deliverable, product code, traversal, or workspace-inside-/tmp source is denied
        for tool,bad_path,cwd in (("Write","outputs/worker-report.md",None),
                                  ("Edit","outputs/worker-report.md",None),
                                  ("Write","outputs/../../src/app.py",None),
                                  ("Write","src/app.py","/tmp/fake-repo-ws")):
            self.assertEqual(write_reply(tool,bad_path,cwd).get("permissionDecision"),"deny",(tool,bad_path,cwd))
        self.state["summary_only"]=True
        self.assertEqual(self.event(tool="Read")["permissionDecision"],"deny")

    def test_new_guard_only_stops_on_matching_consecutive_permission_errors(self):
        self.state.update(level="L2",budget_version=3)
        budget.start_meter(self.home,self.state)
        def attempt(name,error=None):
            event=dict(tool_name=name,tool_input=dict(command="echo ==="),tool_use_id=str(uuid.uuid4()))
            reply=budget.evaluate(self.state,dict(event,hook_event_name="PreToolUse"),105) or {}
            self.assertNotIn("permissionDecision",reply.get("hookSpecificOutput",{}))
            kind="PostToolUseFailure" if error else "PostToolUse"
            budget.evaluate(self.state,dict(event,hook_event_name=kind,error=error,tool_response="same"),105)

        for _ in range(4):
            attempt("Read")
        for _ in range(7):
            attempt("Bash","Not found")
        attempt("Write","Permission denied")
        attempt("Read")
        attempt("Write","Permission denied")
        self.assertNotIn("stop",self.state)
        attempt("Write","Permission denied")
        self.assertIn("权限",self.state["stop"])
        self.assertEqual(self.event()["permissionDecision"],"deny")

    def test_meter_survives_rotation_without_charging_same_response_twice(self):
        sid=str(uuid.uuid4())
        self.state["session"]=sid
        usage=budget
        usage.start_meter(self.home,self.state)
        log=self.home/".codefuse/engine/cc/projects/demo"/(sid+".jsonl")
        log.parent.mkdir(parents=True)
        line=json.dumps(dict(type="assistant",sessionId=sid,timestamp="2030-01-01T00:00:00Z",
                        message=dict(id="foo",usage=dict(input_tokens=20,output_tokens=100))))+"\n"
        log.write_text(line)
        usage.sample(self.home,self.state)
        log.rename(log.with_suffix(".old"))
        log.write_text(line+line.replace("foo","second"))
        usage.sample(self.home,self.state)
        self.assertEqual(sum(self.state["meter"]["outputs"].values()),200)
        self.assertFalse(self.state["meter"]["complete"])

    def test_recognizes_large_search_and_allows_known_sources(self):
        for cmd in ('grep -rli "robot|name" . | head','grep -Rn x work/ 2>/dev/null',
                    'find . -type f','rg -n foo','rg --files','rg -g "*.md" query','rg -n foo ~/',
                    'cd work && grep -rn x .','cd ~ && find . -maxdepth 2','cd .. && rg -n foo .',
                    'find .. -maxdepth 3 -type d','find . -maxdepth 3 -type d'):
            self.assertTrue(budget.classify("Bash",dict(command=cmd),str(self.home),True)[1],cmd)
        for cmd in ("grep -n key logs/status.log","rg -n foo src/sub","find src/module -name test.py",
                    'grep -rli "a|b" work/T-086/','cat AGENTS.md',
                    'find -L revision -maxdepth 4 -name foo.py',
                    'cd src/sub && grep -rn foo .',
                    'Z=work/T-091/entry; cd "$Z"; grep -rn repeat .'):
            self.assertFalse(budget.classify("Bash",dict(command=cmd),str(self.home),True)[1],cmd)
        # L2/L3 (light=False) allows bounded <=3 maxdepth on non-home cwd, cd into subdirs, and find -L, while still blocking home/parent/>3/unbounded
        ws = str(self.home / "proj")
        for cmd in ('find . -maxdepth 3 -type d','find . -maxdepth 2 -name versions.json',
                    'cd work && find . -maxdepth 4 -iname "*p9c*"',
                    'D=outputs; cd $D/T-091/T-102; find . -maxdepth 2 -type f'):
            self.assertFalse(budget.classify("Bash",dict(command=cmd),ws,False)[1],cmd)
        for cmd in ('find . -type f','find . -maxdepth 4 -type d','find .. -maxdepth 2 -type d',
                    'find ~ -maxdepth 2 -type d','cd .. && find . -maxdepth 2'):
            self.assertTrue(budget.classify("Bash",dict(command=cmd),ws,False)[1],cmd)
        self.assertTrue(budget.classify("Bash",dict(command='find ~ -maxdepth 2 -type d'),str(self.home),False)[1])
        self.assertTrue(budget.classify("Glob",dict(pattern="**/*.md"),str(self.home),True)[1])
        self.assertFalse(budget.classify("Grep",dict(path="outputs/T-001"),str(self.home),True)[1])

    def guarded(self):
        self.state.update(level="L3",limits=budget.profile("L3")["预算"],policy=2)
        def send(kind="PreToolUse",name="Read",**values):
            payload=dict(hook_event_name=kind,tool_name=name,tool_input=dict(file_path="sensitive-name"),**values)
            return budget.evaluate(self.state,payload,112) or {}
        return send

    def test_permission_denied_without_failure_hook_uses_only_matching_calls(self):
        send=self.guarded()
        projects=self.home/".codefuse/engine/cc/projects/demo"
        projects.mkdir(parents=True)
        log=projects/"s.jsonl"
        def denial(uid,sid="s"):
            entry=dict(type="user",sessionId=sid,message=dict(content=[dict(type="tool_result",
                tool_use_id=uid,is_error=True,content="Claude requested permissions to write to a, but you haven't granted it yet.")]))
            with log.open("a") as f:
                print(json.dumps(entry),file=f)
        with patch("worker_budget.Path.home",return_value=self.home):
            denial("old")
            for uid in ["a","b"]:
                self.assertFalse(send(name="Write",tool_use_id=uid,transcript_path=str(log)))
                denial(uid,"other")
                denial(uid)
            self.assertEqual(send(name="Edit",tool_use_id="c",transcript_path=str(log))
                             ["hookSpecificOutput"]["permissionDecision"],"deny")
        self.assertIn("权限",self.state["stop"])
        self.assertNotIn("sensitive-name",str(self.state))
        self.assertNotIn("Claude",str(self.state))
        self.assertEqual(send()["hookSpecificOutput"]["permissionDecision"],"deny")
        self.assertIs(send()["continue"],False)

    def test_distinct_scoped_commands_do_not_share_a_permission_failure(self):
        self.guarded()
        for cmd in ("ls logs","ls src"):
            budget.evaluate(self.state,dict(hook_event_name="PostToolUseFailure",tool_name="Bash",
                            tool_input=dict(command=cmd),error="This command requires approval"),120)
        self.assertNotIn("stop",self.state)

    def test_tool_failure_ignores_unrelated_logged_permission_warning(self):
        send=self.guarded()
        self.state["strict_errors"]=True
        failing="Exit code 1\nERROR|config write|Operation not permitted\n"
        send("PostToolUseFailure",error=failing+"PermissionError: [Errno 1] Operation not permitted")
        send("PostToolUseFailure",error=failing+"INTERNALERROR> AttributeError: missing isatty")
        self.assertNotIn("stop",self.state)
        for _ in range(2):
            send("PostToolUseFailure",error=failing+"PermissionError: [Errno 1] Operation not permitted")
        self.assertIn("权限",self.state["stop"])

    def test_permission_count_resets_on_success(self):
        send=self.guarded()
        for kind in ("PostToolUseFailure","PostToolUse","PostToolUseFailure"):
            send(kind,name="Write",error="Permission denied")
        self.assertFalse(send())
        send("PostToolUseFailure",name="Write",error="Permission denied")
        self.assertIn("权限",self.state["stop"])

    def test_each_round_has_the_same_effort_at_every_risk_level(self):
        for level in ("L0","L1","L2","L3"):
            limits=budget.profile(level)["预算"]
            for action,expected in budget.ROUND_EFFORTS.items():
                profile=budget.profile(level,round_type=action)
                self.assertEqual(profile["预算"],limits)
                self.assertEqual(profile["启动强度"],expected)
                explicit=budget.profile(level,"xhigh",round_type=action)
                self.assertEqual((explicit["启动强度"],explicit["预算"]),("xhigh",limits))

    def test_new_request_guard_is_local_and_bound_to_job_and_session(self):
        for level,effort in (("L0","low"),("L1","xhigh"),("L3","max"),("L3","medium")):
            job=self.run_fake(level,effort)
            reply=cfuse.read_result(self.home,job)
            self.assertEqual(reply["预算统计"]["工具次数"],2)
            self.assertEqual(reply["预算统计"]["拦截次数"],1)
            self.assertEqual(reply["预算提醒"],["输出Token"] if level=="L0" else [])
            self.assertEqual(reply["用量"]["output_tokens"],16000)
            self.assertNotIn("private",str(reply))

    def test_turn_limit_error_preserves_failure_not_a_synthetic_completion(self):
        job=self.run_fake("L0","medium",failure=True)
        reply=cfuse.read_result(self.home,job)
        self.assertIn("轮次上限",reply["预算提醒"])
        self.assertIn("禁止自动续派",reply["异常"])
        self.assertNotIn("末行",reply)
        self.assertEqual(reply["用量"]["output_tokens"],16000)

    def test_isolated_plugin_loads_request_meter_without_pythonpath(self):
        job=self.run_fake("L0","low")
        reply=cfuse.read_result(self.home,job)
        self.assertEqual(reply["预算统计"]["工具前输出"],0)
        self.assertEqual(reply["预算统计"]["工具次数"],2)
        self.assertEqual(reply["预算提醒"],["输出Token"])

    def run_fake(self,level,effort,failure=False):
        executable=self.home/"fake cfuse"
        executable.write_text(f"#!{sys.executable}\n"+r'''
import json,os,sys,shlex,subprocess
from pathlib import Path
args=sys.argv[1:]
sid=os.environ["TASKBOARD_CFUSE_SESSION"]
assert args[2]==sid and args[-3:]==["--output-format","json","-p"]
assert args[1]==("--resume" if os.environ["LEVEL"]=="L1" else "--session-id")
assert "--model" not in args and "--yolo" not in args and "--settings" not in args
assert not any(k.startswith("CODEX_") for k in os.environ)
assert args[args.index("--effort")+1]==os.environ["EXPECT"]==os.environ["CLAUDE_CODE_EFFORT_LEVEL"]
assert ("--max-turns" in args)==(os.environ["LEVEL"] in ("L0","L1"))
plugin=Path(args[args.index("--plugin-dir")+1])
events=json.loads((plugin/"hooks/hooks.json").read_bytes())["hooks"]
def call(command,session):
    payload=dict(session_id=session,hook_event_name="PreToolUse",tool_name="Bash",
                 tool_input=dict(command=command),cwd=os.getcwd())
    cmd=events["PreToolUse"][0]["hooks"][0]["command"]
    result=subprocess.run(shlex.split(cmd),input=json.dumps(payload),text=True,capture_output=True,check=True)
    return json.loads(result.stdout or "{}")
assert not call("rg private .","other")
assert not call("rg private logs",sid)
reply=call("grep -r private .",sid)
assert reply["hookSpecificOutput"]["permissionDecision"]=="deny"
failed=sys.stdin.read()=="limit"
print(json.dumps(dict(type="result",session_id=sid,subtype="error_max_turns" if failed else "success",
                      is_error=failed,usage=dict(output_tokens=16000),
                      result=json.dumps(dict(状态="完成",结论="查询",证据="定位")))))
sys.exit(1 if failed else 0)
''')
        executable.chmod(0o700)
        job=dict(会话=str(uuid.uuid4()),请求=str(uuid.uuid4()),角色="worker",工作区=str(self.home),
                 复用=level=="L1",**budget.profile(level,effort))
        job["预算版本"]=3
        folder=self.home/"cfuse"/job["请求"]
        folder.mkdir(parents=True)
        (folder/"request.json").write_text(json.dumps(dict(job,程序=str(executable),委托="limit" if failure else "read")))
        env=dict(CLAUDE_CODE_EFFORT_LEVEL="max",CODEX_THREAD_ID="entry",EXPECT=effort,LEVEL=level)
        with patch.dict(os.environ,env):
            subprocess.run([sys.executable,"-B",cfuse_worker.__file__,str(folder)],check=True,timeout=15)
            self.assertEqual(os.environ["CLAUDE_CODE_EFFORT_LEVEL"],"max")
        self.assertEqual((folder/"stderr.log").read_text(),"")
        return job
