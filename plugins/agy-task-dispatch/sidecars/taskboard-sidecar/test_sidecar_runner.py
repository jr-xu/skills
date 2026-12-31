import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
import unittest
import uuid


HERE = Path(__file__).resolve().parent
PLUGIN = HERE.parents[1]
RUNNER = HERE / "sidecar_runner.py"


class PackageTests(unittest.TestCase):
    def test_manifests(self):
        self.assertEqual(json.loads((PLUGIN / "plugin.json").read_text()),
                         {"name": "agy-task-dispatch", "disabled": True})
        spec = json.loads((HERE / "sidecar.json").read_text())
        self.assertEqual(set(spec), {"display_name", "description", "command", "args", "restart_policy"})
        self.assertEqual(spec["display_name"], "AGY TaskBoard Refresh & Wake Sidecar")
        self.assertIn("agentapi --as-user", spec["description"])
        self.assertEqual(spec["command"], "/usr/local/bin/python3")
        self.assertEqual(spec["args"], ["-B", RUNNER.name])
        self.assertEqual(spec["restart_policy"], "always")
        self.assertTrue(os.access(RUNNER, os.X_OK))

    def test_docs(self):
        rule = (PLUGIN / "rules/AGENTS.md").read_bytes()
        self.assertLess(len(rule), 900)
        self.assertIn(len(rule.splitlines()), range(5, 9))
        hooks = json.loads((PLUGIN / "hooks.json").read_text())
        self.assertIn("agy-hub-identity", hooks)
        pre = hooks["agy-hub-identity"]["PreInvocation"]
        self.assertEqual(len(pre), 1)
        self.assertEqual(pre[0]["type"], "command")
        self.assertTrue(os.access(PLUGIN / "hooks/identity_hook.py", os.X_OK))
        skill = PLUGIN / "skills/agy-task-dispatch"
        self.assertRegex((skill / "SKILL.md").read_text(),
                         r"\A---\nname: agy-task-dispatch\ndescription: .+\n---\n")
        for name in ("entry-router", "project-lead", "agy-dispatch"):
            self.assertTrue((skill / "references" / (name + ".md")).is_file())
        for doc in skill.rglob("*.md"):
            for dest in re.findall(r"\]\(([^)]*)\)", doc.read_text()):
                if "://" in dest:
                    continue
                filename, _, anchor = dest.partition("#")
                target = (doc.parent / filename).resolve() if filename else doc
                self.assertIn(skill, target.parents)
                self.assertTrue(target.is_file(), dest)
                if anchor:
                    titles = re.findall(r"^#+\s+(.+)$", target.read_text(), re.M)
                    self.assertIn(anchor, [re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
                                           for title in titles], dest)

    def test_no_personal_paths_or_ids(self):
        for path in PLUGIN.rglob("*"):
            if ".git" in path.parts or path.suffix not in (".py", ".md", ".json"):
                continue
            content = path.read_text().lower()
            username = Path.home().name.lower()
            if username and username not in ("root", "user", "test"):
                self.assertNotRegex(content, rf"\b{re.escape(username)}\b")
            self.assertNotRegex(content, r"/(?:users|home)/[^/\s]+/")
            self.assertNotRegex(content, r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")


BOARD = """
from pathlib import Path
import os
LIVE = Path(os.environ['FAKE_LIVE'])
def host_config(host, root):
    assert host == 'agy'
    return {'enabled': not (root / 'disabled').exists()}
"""
AGY = """
def drain_outbox(root):
    with (root / 'drains').open('a') as f:
        f.write('d')
    if (root / 'fail').exists():
        raise RuntimeError('drain error')
"""
REFRESH = """
import json, os, sys, time
import board
def main(root=board.LIVE):
    keys = ['CODEX_THREAD_ID', 'ANTIGRAVITY_CONVERSATION_ID', 'TASKBOARD_CFUSE_SESSION',
            'PATH', 'ANTIGRAVITY_LS_ADDRESS', 'ANTIGRAVITY_CSRF_TOKEN', 'TASKBOARD_ROOT']
    with (root / 'calls').open('a') as f:
        print(json.dumps([sys.argv, {k: os.environ[k] for k in keys if k in os.environ}]), file=f)
    if (root / 'fail').exists():
        sys.exit(3)
    if (root / 'slow').exists():
        time.sleep(.5)
    (root / 'agy_heartbeat.txt').touch()
if __name__ == '__main__':
    main()
"""


class RunnerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=HERE)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        self.root = base / "test board"
        self.root.mkdir()
        self.scripts = base / "scripts"
        self.scripts.mkdir()
        for name, source in (("board", BOARD), ("agy", AGY), ("refresh", REFRESH)):
            (self.scripts / (name + ".py")).write_text(source)
        self.env = dict(os.environ, TASKBOARD_ROOT=str(self.root),
                        TASKBOARD_SCRIPTS_DIR=str(self.scripts), FAKE_LIVE=str(self.root),
                        ANTIGRAVITY_LS_ADDRESS="test-address", ANTIGRAVITY_CSRF_TOKEN="test-token",
                        CODEX_THREAD_ID="actor", ANTIGRAVITY_CONVERSATION_ID="actor",
                        TASKBOARD_CFUSE_SESSION="actor")
        self.cmd = [sys.executable, "-B", str(RUNNER)]
        self.lock = self.root / ".agy_sidecar.lock"
        self.calls = self.root / "calls"
        self.drains = self.root / "drains"
        self.heartbeat = self.root / "agy_heartbeat.txt"

    def once(self, *args, check=True):
        return subprocess.run(self.cmd + ["--once", *args], env=self.env, check=check,
                              capture_output=True, text=True, timeout=6)

    def test_once_live(self):
        self.once()
        self.assertEqual(self.drains.read_text(), "d")
        argv, env = json.loads(self.calls.read_text())
        self.assertEqual(argv, [str(self.scripts / "refresh.py"), "refresh", "--host", "agy"])
        self.assertEqual(env, {key: self.env[key] for key in (
            "PATH", "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN", "TASKBOARD_ROOT")})
        self.assertTrue(self.heartbeat.exists())
        self.assertEqual(self.lock.stat().st_mode & 0o777, 0o600)

    def test_custom_root_and_cli_precedence(self):
        other = self.root / "other"
        self.env["TASKBOARD_SCRIPTS_DIR"] = str(other)
        self.once("--scripts-dir", str(self.scripts), "--board-root", str(other))
        argv, env = json.loads((other / "calls").read_text())
        self.assertEqual(argv[1:], ["refresh", "--host", "agy"])
        self.assertEqual(env["TASKBOARD_ROOT"], str(other))
        self.assertNotIn("CODEX_THREAD_ID", env)
        self.assertEqual((other / "drains").read_text(), "d")
        self.assertFalse(self.calls.exists())

    def assert_idle(self):
        for path in (self.drains, self.calls, self.heartbeat):
            self.assertFalse(path.exists(), path)

    def test_disabled(self):
        (self.root / "disabled").touch()
        self.once()
        self.assert_idle()

    def test_duplicate(self):
        with self.lock.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.assertIn("already running", self.once().stderr)
            self.assert_idle()

    def test_lock_symlink_rejected(self):
        self.lock.symlink_to(self.scripts / "agy.py")
        self.assertNotEqual(self.once(check=False).returncode, 0)
        self.assert_idle()

    def start(self, drain=".03", refresh=".1"):
        proc = subprocess.Popen(self.cmd + ["--outbox-interval", drain, "--refresh-interval", refresh],
                                env=self.env, stderr=subprocess.PIPE, text=True)
        def cleanup():
            if proc.poll() is None:
                proc.kill()
            proc.communicate(timeout=3)
        self.addCleanup(cleanup)
        return proc

    def wait_for(self, condition):
        deadline = time.monotonic() + 5
        while not condition():
            if time.monotonic() > deadline:
                self.fail("sidecar condition timed out")
            time.sleep(.01)

    def test_loop_survives_both_errors(self):
        fail = self.root / "fail"
        fail.touch()
        proc = self.start()
        self.wait_for(lambda: self.calls.exists() and len(self.calls.read_text().splitlines()) >= 2)
        fail.unlink()
        self.wait_for(self.heartbeat.exists)
        proc.terminate()
        errors = proc.communicate(timeout=3)[1]
        self.assertEqual(proc.returncode, 0, errors)
        self.assertIn("drain error", errors)
        self.assertIn("CalledProcessError", errors)
        self.assertGreater(len(self.drains.read_text()), 1)

    def test_reenable_and_slow_refresh(self):
        disabled = self.root / "disabled"
        disabled.touch()
        (self.root / "slow").touch()
        proc = self.start(refresh="30")
        self.wait_for(self.lock.exists)
        time.sleep(.1)
        self.assert_idle()
        disabled.unlink()
        self.wait_for(self.calls.exists)
        before = self.drains.stat().st_size
        self.wait_for(lambda: self.drains.stat().st_size > before + 1)
        self.assertFalse(self.heartbeat.exists())
        self.wait_for(self.heartbeat.exists)
        proc.send_signal(signal.SIGINT)
        self.assertEqual(proc.wait(timeout=2), 0)

    def test_term_interrupts_long_sleep(self):
        proc = self.start("30", "30")
        self.wait_for(self.heartbeat.exists)
        proc.terminate()
        self.assertEqual(proc.wait(timeout=2), 0)


class IdentityHookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.hub = str(uuid.uuid4())
        self.lead = str(uuid.uuid4())
        self.other = str(uuid.uuid4())
        (self.root / "config.json").write_text(json.dumps({
            "hosts": {"agy": {"enabled": True, "hub_id": self.hub}}
        }))
        (self.root / "records.json").write_text(json.dumps({
            "统筹": {"T-099": {"threadId": self.lead, "host": "agy"}}
        }))

    def run_hook(self, payload):
        env = {k: v for k, v in os.environ.items()
               if k not in ("TASKBOARD_AGY_HUB_ID", "TASKBOARD_AGY_ENABLED")}
        env["TASKBOARD_ROOT"] = str(self.root)
        proc = subprocess.run(
            ["/usr/local/bin/python3", "-B", "./hooks/identity_hook.py"],
            cwd=PLUGIN,
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            env=env,
            timeout=5,
            check=True,
        )
        return json.loads(proc.stdout)

    def test_hub_injected_only_on_first_invocation(self):
        out = self.run_hook({"conversationId": self.hub, "invocationNum": 0, "lastUserInput": "帮我改一下配置"})
        self.assertEqual(set(out), {"injectSteps"})
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("你是统一入口（role=entry）", msg)
        self.assertNotIn("AGY 统一入口", msg)
        self.assertIn("taskboard agy", msg)
        for wakeup in (
            "【AGY统一入口任务看板 abcd1234】T-403 有新结果",
            "【看板恢复】T-403 有未决回传。",
            "【看板阻塞】T-403 回传已积压至少30分钟。",
        ):
            wout = self.run_hook({
                "conversationId": self.hub,
                "invocationNum": 0,
                "lastUserInput": wakeup,
            })
            wmsg = wout["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("异步收件回合", wmsg)
            self.assertIn("> [!TIP]", wmsg)
            self.assertNotIn("taskboard agy", wmsg)
        self.assertEqual(self.run_hook({"conversationId": self.hub, "invocationNum": 1}), {})

    def test_lead_injected_and_ordinary_session_is_noop(self):
        out = self.run_hook({"conversationId": self.lead, "invocationNum": 0})
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("T-099", msg)
        self.assertIn("role=lead", msg)
        self.assertEqual(self.run_hook({"conversationId": self.other, "invocationNum": 0}), {})

    def test_disabled_agy_host_is_noop(self):
        (self.root / "config.json").write_text(json.dumps({
            "hosts": {"agy": {"enabled": False, "hub_id": self.hub}}
        }))
        self.assertEqual(self.run_hook({"conversationId": self.hub, "invocationNum": 0}), {})

    def test_dingtalk_readonly_guards_override_hub_dispatch(self):
        for prefix, expected in (
            ("【钉钉来信】\n{}", "钉钉来信 · 只读展示安全边界"),
            ("【钉钉来信】仅在本对话展示。\n{}", "钉钉来信 · 只读展示安全边界"),
            ("【钉钉表情回应】\n[]", "钉钉表情回应 · 只读展示安全边界"),
            ("【钉钉表情回应】只在本对话展示\n[]", "钉钉表情回应 · 只读展示安全边界"),
        ):
            out = self.run_hook({"conversationId": self.other, "invocationNum": 0, "lastUserInput": prefix})
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn(expected, msg)
            self.assertNotIn("taskboard agy", msg)
        for alert_in in ("【钉钉需关注】\n{}", "【钉钉需关注】只读展示，原文纯文本照录。\n{}"):
            alert = self.run_hook({
                "conversationId": self.hub,
                "invocationNum": 0,
                "lastUserInput": alert_in,
            })
            amsg = alert["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("钉钉需关注只读提醒", amsg)
            self.assertIn("严禁运行 taskboard", amsg)
            self.assertNotIn("taskboard agy", amsg)
        health = self.run_hook({
            "conversationId": self.hub,
            "invocationNum": 0,
            "lastUserInput": "【钉钉监听异常】连接异常",
        })
        hmsg = health["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("钉钉监听状态告知", hmsg)
        self.assertNotIn("taskboard agy", hmsg)
        for user_text in ("帮我调整一下【钉钉需关注】的排版", "【钉钉需关注】格式太长了，帮我调一下"):
            user_mention = self.run_hook({
                "conversationId": self.hub,
                "invocationNum": 0,
                "lastUserInput": user_text,
            })
            umsg = user_mention["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("taskboard agy", umsg)

    def test_stale_last_user_input_after_answered_turn_is_ignored(self):
        transcript = self.root / "transcript.jsonl"
        # Fresh USER_INPUT at tail still injects the exact guard/role prompt.
        transcript.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "【钉钉需关注】\n{}"}) + "\n",
            encoding="utf-8",
        )
        fresh = self.run_hook({
            "conversationId": self.hub,
            "invocationNum": 0,
            "lastUserInput": "【钉钉需关注】\n{}",
            "transcriptPath": str(transcript),
        })
        self.assertIn("钉钉需关注只读提醒", fresh["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Once the turn is answered (tail is PLANNER_RESPONSE), a subsequent inter-agent
        # SYSTEM_MESSAGE or queued turn must not replay the stale lastUserInput guard.
        with transcript.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "已展示"}) + "\n")
        for conv_id, stale_input in (
            (self.hub, "【钉钉需关注】\n{}"),
            (self.hub, "【AGY统一入口任务看板 abcd1234】T-403 有新结果"),
            (self.hub, "普通用户输入"),
            (self.other, "【钉钉来信】\n{}"),
            (self.lead, "继续推进"),
        ):
            self.assertEqual(
                self.run_hook({
                    "conversationId": conv_id,
                    "invocationNum": 0,
                    "lastUserInput": stale_input,
                    "transcriptPath": str(transcript),
                }),
                {},
            )

        # Tail lines larger than the initial 64 KiB read chunk still parse accurately.
        big_transcript = self.root / "big_transcript.jsonl"
        big_transcript.write_text(
            json.dumps({"step_index": 0, "type": "USER_INPUT", "content": "x"}) + "\n"
            + json.dumps({"step_index": 1, "type": "PLANNER_RESPONSE", "content": "a" * 90000}) + "\n",
            encoding="utf-8",
        )
        self.assertEqual(
            self.run_hook({
                "conversationId": self.hub,
                "invocationNum": 0,
                "lastUserInput": "【钉钉需关注】\n{}",
                "transcriptPath": str(big_transcript),
            }),
            {},
        )

        # Symlink transcriptPath is ignored safely (fail-closed for security guards).
        sym = self.root / "link.jsonl"
        sym.symlink_to(transcript)
        sym_out = self.run_hook({
            "conversationId": self.hub,
            "invocationNum": 0,
            "lastUserInput": "【钉钉需关注】\n{}",
            "transcriptPath": str(sym),
        })
        self.assertIn("钉钉需关注只读提醒", sym_out["injectSteps"][0]["systemMessage"]["systemMessage"])
