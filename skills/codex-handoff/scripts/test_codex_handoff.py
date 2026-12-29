#!/usr/bin/env python3
"""Unit tests for the unified codex_handoff.py launcher (phased + single-turn)."""

from __future__ import annotations

import contextlib
import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest import mock

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import codex_handoff as ch  # noqa: E402


MOCK_SERVER_CODE = textwrap.dedent(
    """
    import json, os, sqlite3, sys, time
    from pathlib import Path

    mode = os.environ.get("MOCK_MODE", "normal")
    state_db = os.environ.get("MOCK_STATE_DB", "")
    meta_file = os.environ.get("MOCK_OBSERVE_META_FILE", "")
    record_file = os.environ.get("MOCK_RECORD_FILE", "")
    child_pid_file = os.environ.get("MOCK_CHILD_PID_FILE", "")
    expect_title = os.environ.get("MOCK_WAIT_FOR_TITLE", "0") == "1"

    records = []
    counter = 0
    last_tid = None
    last_turn_id = None
    last_effort = None
    last_cwd = None
    turn_done_sent = False

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    def write_thread(tid, source, cwd, effort):
        if not state_db:
            return
        con = sqlite3.connect(state_db)
        con.execute(
            "CREATE TABLE IF NOT EXISTS threads ("
            "id TEXT PRIMARY KEY, source TEXT, cwd TEXT, reasoning_effort TEXT)"
        )
        raw_cwd = f"\\\\\\\\?\\\\{cwd}" if (os.name == "nt" and not str(cwd).startswith("\\\\\\\\?\\\\")) else cwd
        con.execute(
            "INSERT OR REPLACE INTO threads (id, source, cwd, reasoning_effort) VALUES (?, ?, ?, ?)",
            (tid, source, raw_cwd, effort),
        )
        con.commit()
        con.close()

    def flush_records():
        if record_file:
            Path(record_file).write_text(json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8")

    def observe_meta():
        if not meta_file:
            return
        mf = Path(meta_file)
        snap = None
        for _ in range(80):
            if mf.is_file():
                try:
                    snap = json.loads(mf.read_text(encoding="utf-8"))
                    break
                except Exception:
                    pass
            time.sleep(0.02)
        records.append({"method": "_observed_initial_meta", "meta": snap})
        flush_records()

    def complete_turn(tid):
        global turn_done_sent
        if turn_done_sent:
            return
        turn_done_sent = True
        turn_id = last_turn_id or "turn-done"
        observe_meta()
        if mode == "partial_sqlite":
            write_thread(tid, "vscode", last_cwd, last_effort)
        if mode == "approval":
            send({"jsonrpc": "2.0", "id": 999, "method": "item/commandExecution/requestApproval", "params": {"command": "rm -rf /"}})
            return
        if mode == "delta_only":
            send({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "itemId": "d1", "delta": "流式"}})
            send({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": turn_id, "itemId": "d1", "delta": "结果"}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "error": None, "durationMs": 55}}})
            return
        if mode == "filter_noise":
            # Emit mismatched threadId / turnId notifications before the real completion.
            send({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": "wrong-thread", "turnId": turn_id, "itemId": "x1", "delta": "NOISE1"}})
            send({"jsonrpc": "2.0", "method": "item/agentMessage/delta", "params": {"threadId": tid, "turnId": "wrong-turn", "itemId": "x2", "delta": "NOISE2"}})
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": "wrong-thread", "turnId": turn_id, "item": {"type": "agentMessage", "text": "WRONG_THREAD_MSG"}}})
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": tid, "turnId": "wrong-turn", "item": {"type": "agentMessage", "text": "WRONG_TURN_MSG"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": "wrong-thread", "turn": {"id": turn_id, "status": "completed", "items": [{"type": "agentMessage", "text": "WRONG_DONE_1"}]}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": "wrong-turn", "status": "completed", "items": [{"type": "agentMessage", "text": "WRONG_DONE_2"}]}}})
            send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"type": "agentMessage", "text": f"REAL:{tid}:{turn_id}"}}})
            send({"jsonrpc": "2.0", "method": "turn/completed", "params": {"threadId": tid, "turn": {"id": turn_id, "status": "completed", "error": None, "durationMs": 88}}})
            return
        send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"type": "commandExecution", "command": "echo ok", "exitCode": 0}}})
        send({"jsonrpc": "2.0", "method": "item/completed", "params": {"threadId": tid, "turnId": turn_id, "item": {"type": "fileChange", "changes": [{"path": "demo.py"}]}}})
        send({
            "jsonrpc": "2.0",
            "method": "turn/completed",
            "params": {
                "threadId": tid,
                "turn": {
                    "id": turn_id,
                    "status": "completed",
                    "error": None,
                    "durationMs": 123,
                    "items": [{"type": "agentMessage", "text": f"完成:{tid}"}],
                }
            },
        })

    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")

    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        msg = json.loads(line)
        if "id" in msg and "method" not in msg:
            records.append({"method": "_client_reply", "id": msg.get("id"), "result": msg.get("result")})
            flush_records()
            if msg.get("id") == 999:
                send({
                    "jsonrpc": "2.0",
                    "method": "turn/completed",
                    "params": {
                        "threadId": last_tid,
                        "turn": {
                            "id": last_turn_id or "t-approval",
                            "status": "completed",
                            "error": None,
                            "durationMs": 77,
                            "items": [{"type": "agentMessage", "text": "审批已拒绝"}],
                        }
                    },
                })
            continue

        method = msg.get("method")
        rid = msg.get("id")
        params = msg.get("params") or {}
        records.append({"method": method, "params": params})
        flush_records()

        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"serverInfo": {"name": "mock"}}})
        elif method == "initialized":
            continue
        elif method == "thread/start":
            counter += 1
            tid = f"thread-fresh-{counter}"
            last_tid = tid
            write_thread(tid, "vscode", params.get("cwd"), None)
            send({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": tid, "source": "vscode", "cwd": params.get("cwd")}}})
        elif method == "thread/resume":
            if mode == "busy_on_resume":
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "Thread ALREADY HAS AN ACTIVE WRITER"}})
            else:
                tid = params.get("threadId")
                last_tid = tid
                write_thread(tid, "vscode", params.get("cwd"), None)
                send({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": tid, "source": "vscode", "cwd": params.get("cwd")}}})
        elif method == "turn/start":
            tid = params.get("threadId")
            if mode == "busy_on_turn" and tid == "locked-123":
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "already has an active writer"}})
                continue
            if mode == "rpc_err_stderr":
                sys.stderr.write("MOCK_STDERR_MARKER: disk full simulation\\n")
                sys.stderr.flush()
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32000, "message": "simulated turn failure"}})
                continue
            effort = params.get("effort")
            turn_id = f"turn-{tid}-1"
            last_tid = tid
            last_turn_id = turn_id
            last_effort = effort
            last_cwd = params.get("cwd")
            if mode == "partial_sqlite":
                write_thread(tid, "vscode", last_cwd, None)
            else:
                write_thread(tid, "vscode", last_cwd, effort)
            send({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": turn_id, "effort": effort}}})
            if mode == "timeout":
                if child_pid_file:
                    import subprocess as _sp
                    child = _sp.Popen(
                        [sys.executable, "-c", "import time; time.sleep(30)"],
                        stdin=_sp.DEVNULL, stdout=_sp.DEVNULL, stderr=_sp.DEVNULL,
                    )
                    Path(child_pid_file).write_text(str(child.pid), encoding="utf-8")
                time.sleep(10.0)
                continue
            if not expect_title:
                complete_turn(tid)
        elif method == "thread/name/set":
            send({"jsonrpc": "2.0", "id": rid, "result": {"ok": True}})
            if expect_title and last_tid is not None:
                complete_turn(last_tid)
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"unknown: {method}"}})
    """
)


def _create_state_db(db_path: Path, projects: list[tuple[str, str, str]]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE projects (id TEXT PRIMARY KEY, name TEXT)")
    con.execute("CREATE TABLE project_roots (project_id TEXT, position INTEGER, path TEXT)")
    con.execute("CREATE TABLE threads (id TEXT PRIMARY KEY, source TEXT, cwd TEXT, reasoning_effort TEXT)")
    for pid, name, root in projects:
        con.execute("INSERT INTO projects (id, name) VALUES (?, ?)", (pid, name))
        con.execute("INSERT INTO project_roots (project_id, position, path) VALUES (?, 0, ?)", (pid, root))
    con.commit()
    con.close()


def _create_global_sqlite(db_path: Path, entries: dict[str, object]) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db_path)
    con.execute("CREATE TABLE settings (scope TEXT, key TEXT, value TEXT)")
    for k, v in entries.items():
        con.execute("INSERT INTO settings (scope, key, value) VALUES ('atom', ?, ?)", (k, json.dumps(v)))
    con.commit()
    con.close()


class FindCodexTests(unittest.TestCase):
    def test_default_codex_bin_matches_platform(self) -> None:
        if os.name == "nt":
            self.assertTrue(ch.DEFAULT_CODEX_BIN.lower().endswith(r"\programs\codexcli\bin\codex.cmd"))
        else:
            self.assertEqual(
                ch.DEFAULT_CODEX_BIN,
                "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
            )

    def test_find_codex_prefers_which_and_falls_back(self) -> None:
        with mock.patch.object(ch.shutil, "which", return_value=r"C:\fake\codex.cmd"):
            self.assertEqual(ch.find_codex(), r"C:\fake\codex.cmd")
        with tempfile.TemporaryDirectory() as td:
            fake = Path(td) / "codex.cmd"
            fake.write_text("@echo off\n", encoding="utf-8")
            with mock.patch.object(ch.shutil, "which", return_value=None), mock.patch.object(
                ch, "DEFAULT_CODEX_BIN", str(fake)
            ):
                self.assertEqual(ch.find_codex(), str(fake))
        with mock.patch.object(ch.shutil, "which", return_value=None), mock.patch.object(
            ch, "DEFAULT_CODEX_BIN", str(Path(tempfile.gettempdir()) / "missing-codex.cmd")
        ):
            with self.assertRaises(FileNotFoundError):
                ch.find_codex()


class RootsAndVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name) / "home"
        self.codex_dir = self.home / ".codex"
        self.codex_dir.mkdir(parents=True)
        self.root_sqlite = Path(self._tmp.name) / "proj_sqlite"
        self.root_json = Path(self._tmp.name) / "proj_json"
        self.root_gsql = Path(self._tmp.name) / "proj_gsql"
        self.staging = Path(self._tmp.name) / "staging"
        for d in (self.root_sqlite, self.root_json, self.root_gsql, self.staging):
            d.mkdir()
        (self.root_sqlite / "sub").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_registered_roots_three_sources_and_project_metadata(self) -> None:
        raw_sqlite = f"\\\\?\\{self.root_sqlite}" if os.name == "nt" else str(self.root_sqlite)
        _create_state_db(
            self.codex_dir / "state_5.sqlite",
            [("p-sql", "SQLite 名称", raw_sqlite)],
        )
        (self.codex_dir / ".codex-global-state.json").write_text(
            json.dumps(
                {
                    "local-projects": {"p-json": {"name": "JSON 名称", "rootPaths": [str(self.root_json)]}},
                    "electron-saved-workspace-roots": [str(self.root_json)],
                }
            ),
            encoding="utf-8",
        )
        _create_global_sqlite(
            self.codex_dir / ".codex-global-state.sqlite",
            {"local-projects": {"p-gsql": {"name": "GSQL 名称", "rootPaths": [str(self.root_gsql)]}}},
        )

        with mock.patch.object(ch.Path, "home", return_value=self.home):
            roots = ch.registered_roots()
            self.assertEqual(len(roots), 3)
            self.assertEqual(
                {os.path.normcase(str(r)) for r in roots},
                {
                    os.path.normcase(str(self.root_sqlite.resolve())),
                    os.path.normcase(str(self.root_json.resolve())),
                    os.path.normcase(str(self.root_gsql.resolve())),
                },
            )
            sub_variant = Path(str(self.root_sqlite / "sub").upper()) if os.name == "nt" else (self.root_sqlite / "sub")
            pid, pname, proot, matched_reg = ch.match_project(sub_variant, None)
            self.assertEqual((pid, pname, matched_reg), ("p-sql", "SQLite 名称", True))
            self.assertEqual(os.path.normcase(str(proot)), os.path.normcase(str(self.root_sqlite.resolve())))
            self.assertEqual(
                os.path.normcase(str(ch.match_project_root(self.staging, self.root_json))),
                os.path.normcase(str(self.root_json.resolve())),
            )

    def test_cross_drive_and_extended_prefix_and_title_derivation(self) -> None:
        if os.name == "nt":
            self.assertFalse(ch._is_same_or_child(Path(r"C:\Temp"), Path(r"E:\测试目录")))
            self.assertTrue(ch._is_same_or_child(Path(r"e:\测试目录\sub"), Path(r"E:\测试目录")))
        self.assertEqual(ch._strip_extended_prefix(r"\\?\E:\测试目录"), r"E:\测试目录")
        self.assertEqual(ch._strip_extended_prefix(r"\\?\UNC\host\share\x"), r"\\host\share\x")
        self.assertEqual(
            ch.derive_thread_title("[Workspace Scope] noise\n\n## 你正在执行【修复登录】任务。\nmore"),
            "修复登录",
        )

    def test_verify_thread_row_strips_extended_prefix(self) -> None:
        db = self.codex_dir / "state_5.sqlite"
        _create_state_db(db, [("p1", "Demo", str(self.root_sqlite))])
        con = sqlite3.connect(db)
        con.execute(
            "INSERT INTO threads (id, source, cwd, reasoning_effort) VALUES (?, ?, ?, ?)",
            ("t-1", "vscode", r"\\?\E:\测试目录", "xhigh"),
        )
        con.commit()
        con.close()

        with mock.patch.object(ch.Path, "home", return_value=self.home):
            info = ch.verify_thread_row("t-1")
        self.assertEqual(info, {"verifiedSource": "vscode", "verifiedCwd": r"E:\测试目录", "verifiedEffort": "xhigh"})


class UnifiedMainTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.home = self.root / "home"
        self.codex_dir = self.home / ".codex"
        self.codex_dir.mkdir(parents=True)
        self.project_root = self.root / "repo"
        self.staging = self.root / "staging"
        self.project_root.mkdir()
        self.staging.mkdir()
        self.state_db = self.codex_dir / "state_5.sqlite"
        _create_state_db(self.state_db, [("p1", "主项目", str(self.project_root))])
        self.mock_server = self.root / "mock_app_server.py"
        self.mock_server.write_text(MOCK_SERVER_CODE, encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_main(
        self,
        cli_args: list[str],
        *,
        mode: str = "normal",
        meta_file: Path | None = None,
        record_file: Path | None = None,
        child_pid_file: Path | None = None,
        expected_cwd: Path | None = None,
        wait_for_title: bool = False,
        stdin_text: str | None = None,
    ) -> tuple[int, str, str]:
        orig_popen = subprocess.Popen

        def fake_popen(cmd, *args, **kwargs):
            if cmd != ["mock-codex", "app-server", "--stdio"]:
                return orig_popen(cmd, *args, **kwargs)
            check_cwd = expected_cwd if expected_cwd is not None else self.project_root
            self.assertEqual(
                os.path.normcase(str(kwargs.get("cwd"))),
                os.path.normcase(str(check_cwd.resolve())),
            )
            return orig_popen([sys.executable, str(self.mock_server)], *args, **kwargs)

        env_patch = {
            "MOCK_MODE": mode,
            "MOCK_STATE_DB": str(self.state_db),
            "MOCK_OBSERVE_META_FILE": str(meta_file) if meta_file else "",
            "MOCK_RECORD_FILE": str(record_file) if record_file else "",
            "MOCK_CHILD_PID_FILE": str(child_pid_file) if child_pid_file else "",
            "MOCK_WAIT_FOR_TITLE": "1" if wait_for_title else "0",
        }
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        patches = [
            mock.patch.dict("os.environ", env_patch, clear=False),
            mock.patch.object(ch.Path, "home", return_value=self.home),
            mock.patch.object(ch, "find_codex", return_value="mock-codex"),
            mock.patch.object(ch.subprocess, "Popen", side_effect=fake_popen),
            mock.patch.object(sys, "argv", ["codex_handoff.py", *cli_args]),
        ]
        if stdin_text is not None:
            patches.append(mock.patch.object(sys, "stdin", io.StringIO(stdin_text)))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(contextlib.redirect_stdout(out_buf))
            stack.enter_context(contextlib.redirect_stderr(err_buf))
            rc = ch.main()
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def test_phased_delivery_mode(self) -> None:
        prompt_file = self.root / "prompt.md"
        output_file = self.root / "out" / "reply.md"
        meta_file = self.root / "out" / "meta.json"
        record_file = self.root / "records.json"
        prompt_file.write_text("请完成第一阶段中文任务。", encoding="utf-8")

        rc, stdout_text, stderr_text = self._run_main(
            [
                "--workdir", str(self.staging),
                "--project-fallback", str(self.project_root),
                "--title", "阶段1A：中文标题",
                "--model", "gpt-6.3-astra",
                "--effort", "xhigh",
                "--network",
                "--prompt-file", str(prompt_file),
                "--output-file", str(output_file),
                "--meta-file", str(meta_file),
            ],
            meta_file=meta_file,
            record_file=record_file,
            wait_for_title=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(output_file.read_text(encoding="utf-8"), "完成:thread-fresh-1")
        self.assertIn("[cmd rc=0] echo ok", stderr_text)
        self.assertIn("[fileChange] demo.py", stderr_text)

        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["threadId"], "thread-fresh-1")
        self.assertEqual(meta["projectId"], "p1")
        self.assertEqual(meta["projectName"], "主项目")
        self.assertEqual(meta["projectRoot"], str(self.project_root.resolve()))
        self.assertEqual(meta["workdir"], str(self.staging.resolve()))
        self.assertEqual(meta["effort"], "xhigh")
        self.assertEqual(meta["verifiedSource"], "vscode")
        self.assertEqual(meta["verifiedCwd"], str(self.project_root.resolve()))
        self.assertEqual(meta["verifiedEffort"], "xhigh")
        self.assertEqual(meta["status"], "completed")
        self.assertEqual(meta["durationMs"], 123)
        # Phased mode prints single-line meta JSON to stdout.
        self.assertEqual(len(stdout_text.strip().splitlines()), 1)
        self.assertEqual(json.loads(stdout_text)["threadId"], "thread-fresh-1")

        records = json.loads(record_file.read_text(encoding="utf-8"))
        init_req = next(r["params"] for r in records if r["method"] == "initialize")
        self.assertEqual(init_req["capabilities"], {"experimentalApi": False})
        th_req = next(r["params"] for r in records if r["method"] == "thread/start")
        self.assertIn("[Workspace Scope]", th_req["developerInstructions"])
        self.assertNotIn("工作目录定位", th_req["developerInstructions"])
        turn_req = next(r["params"] for r in records if r["method"] == "turn/start")
        self.assertEqual(turn_req["cwd"], str(self.project_root.resolve()))
        self.assertEqual(turn_req["sandboxPolicy"]["writableRoots"], [str(self.staging.resolve())])
        self.assertTrue(turn_req["sandboxPolicy"]["networkAccess"])
        self.assertIn("do not modify any other files under", turn_req["input"][0]["text"])
        renames = [r["params"]["name"] for r in records if r["method"] == "thread/name/set"]
        self.assertEqual(renames, ["阶段1A：中文标题", "阶段1A：中文标题"])
        initial_meta = next(r["meta"] for r in records if r["method"] == "_observed_initial_meta")
        self.assertEqual(initial_meta["verifiedSource"], "vscode")

    def test_single_turn_legacy_flags_and_dry_run(self) -> None:
        rc, dry_out, _ = self._run_main(
            [
                "--cwd", str(self.project_root),
                "--prompt", "只读检查",
                "--sandbox", "read-only",
                "--approval", "never",
                "--timeout", "30",
                "--dry-run",
            ]
        )
        self.assertEqual(rc, 0)
        payload = json.loads(dry_out)
        self.assertEqual(payload["projectName"], "主项目")
        self.assertIsNone(payload["model"])
        self.assertNotIn("model", payload["threadParams"])
        self.assertNotIn("developerInstructions", payload["threadParams"])
        self.assertNotIn("model", payload["turnParamsPreview"])
        self.assertEqual(payload["turnParamsPreview"]["inputPreview"], ["只读检查"])
        self.assertEqual(payload["turnParamsPreview"]["sandboxPolicy"], {"type": "readOnly", "networkAccess": False})

        out_path = self.root / "single_reply.md"
        record_file = self.root / "single_rec.json"
        stdin_payload = "[Workspace Scope] ignored\n## 自动标题测试\n正文"
        rc2, stdout2, _ = self._run_main(
            [
                "--cwd", str(self.project_root),
                "--stdin",
                "-o", str(out_path),
            ],
            record_file=record_file,
            wait_for_title=True,
            stdin_text=stdin_payload,
        )
        self.assertEqual(rc2, 0)
        self.assertEqual(stdout2.strip(), "完成:thread-fresh-1")
        self.assertEqual(out_path.read_text(encoding="utf-8"), "完成:thread-fresh-1")
        records = json.loads(record_file.read_text(encoding="utf-8"))
        th_req2 = next(r["params"] for r in records if r["method"] == "thread/start")
        self.assertNotIn("developerInstructions", th_req2)
        turn_req2 = next(r["params"] for r in records if r["method"] == "turn/start")
        self.assertEqual(turn_req2["input"][0]["text"], stdin_payload)
        renames = [r["params"]["name"] for r in records if r["method"] == "thread/name/set"]
        self.assertEqual(renames[0], "自动标题测试")

    def test_rename_only(self) -> None:
        record_file = self.root / "rename_rec.json"
        rc, stdout_text, _ = self._run_main(
            ["--cwd", str(self.project_root), "--rename-only", "--thread-id", "t-99", "--title", "新标题", "--json"],
            record_file=record_file,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(stdout_text)["status"], "renamed")
        records = json.loads(record_file.read_text(encoding="utf-8"))
        rename_req = next(r["params"] for r in records if r["method"] == "thread/name/set")
        self.assertEqual(rename_req, {"threadId": "t-99", "name": "新标题"})

    def test_delta_only_with_show_stream(self) -> None:
        rc, stdout_text, stderr_text = self._run_main(
            ["--cwd", str(self.project_root), "--prompt", "流式测试", "--show-stream"],
            mode="delta_only",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stdout_text.strip(), "流式结果")
        self.assertIn("流式结果", stderr_text)

    def test_approval_callback_declines_cleanly(self) -> None:
        record_file = self.root / "approval_rec.json"
        rc, stdout_text, stderr_text = self._run_main(
            ["--cwd", str(self.project_root), "--prompt", "审批测试"],
            mode="approval",
            record_file=record_file,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stdout_text.strip(), "审批已拒绝")
        self.assertIn("-> decline", stderr_text)
        records = json.loads(record_file.read_text(encoding="utf-8"))
        reply = next(r for r in records if r["method"] == "_client_reply")
        self.assertEqual(reply["result"], {"decision": "decline"})

    def test_timeout_kills_process_tree_and_writes_error_meta(self) -> None:
        meta_file = self.root / "timeout_meta.json"
        child_pid_file = self.root / "child.pid"
        started = time.monotonic()
        rc, _, stderr_text = self._run_main(
            [
                "--cwd", str(self.project_root),
                "--prompt", "慢任务",
                "--timeout", "0.3",
                "--meta-file", str(meta_file),
            ],
            mode="timeout",
            child_pid_file=child_pid_file,
        )
        elapsed = time.monotonic() - started
        self.assertEqual(rc, 1)
        self.assertLess(elapsed, 4.5)
        self.assertIn("timed out", stderr_text.lower())
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "error")
        self.assertEqual(meta["error"]["type"], "TimeoutError")
        self.assertTrue(child_pid_file.is_file(), "mock server should have spawned child process")
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        # Give OS a brief moment to finalize process termination.
        time.sleep(0.2)
        if os.name == "nt":
            probe = subprocess.run(
                ["tasklist", "/FI", f"PID eq {child_pid}", "/NH"],
                capture_output=True, text=True, timeout=5,
            )
            self.assertNotIn(str(child_pid), probe.stdout)
        else:
            with self.assertRaises(ProcessLookupError):
                os.kill(child_pid, 0)

    def test_event_filtering_ignores_mismatched_thread_and_turn(self) -> None:
        rc, stdout_text, _ = self._run_main(
            ["--cwd", str(self.project_root), "--prompt", "隔离测试"],
            mode="filter_noise",
        )
        self.assertEqual(rc, 0)
        self.assertEqual(stdout_text.strip(), "REAL:thread-fresh-1:turn-thread-fresh-1-1")

    def test_initial_meta_running_and_partial_sqlite_merge(self) -> None:
        meta_file = self.root / "partial_meta.json"
        record_file = self.root / "partial_rec.json"
        out_file = self.root / "partial_out.md"
        rc, _, _ = self._run_main(
            [
                "--workdir", str(self.staging),
                "--project-fallback", str(self.project_root),
                "--title", "部分合并测试",
                "--effort", "max",
                "--prompt", "hi",
                "--meta-file", str(meta_file),
                "--output-file", str(out_file),
            ],
            mode="partial_sqlite",
            meta_file=meta_file,
            record_file=record_file,
            wait_for_title=True,
        )
        self.assertEqual(rc, 0)
        records = json.loads(record_file.read_text(encoding="utf-8"))
        initial_meta = next(r["meta"] for r in records if r["method"] == "_observed_initial_meta")
        self.assertEqual(initial_meta["status"], "running")
        self.assertEqual(initial_meta["verifiedSource"], "vscode")
        self.assertEqual(initial_meta["verifiedCwd"], str(self.project_root.resolve()))
        # Backfilled from RPC turn/start even though SQLite reasoning_effort was NULL initially.
        self.assertEqual(initial_meta["verifiedEffort"], "max")
        final_meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(final_meta["status"], "completed")
        self.assertEqual(final_meta["verifiedEffort"], "max")

    def test_rpc_error_captures_stderr_tail(self) -> None:
        meta_file = self.root / "rpc_err_meta.json"
        rc, _, stderr_text = self._run_main(
            ["--cwd", str(self.project_root), "--prompt", "hi", "--meta-file", str(meta_file)],
            mode="rpc_err_stderr",
        )
        self.assertEqual(rc, 1)
        self.assertIn("MOCK_STDERR_MARKER", stderr_text)
        meta = json.loads(meta_file.read_text(encoding="utf-8"))
        self.assertEqual(meta["status"], "error")
        self.assertIn("MOCK_STDERR_MARKER", meta["error"].get("stderrTail", ""))

    def test_unregistered_project_fallback_groups_and_warns(self) -> None:
        empty_home = self.root / "empty_codex_home"
        empty_home.mkdir()
        unreg_fb = self.root / "unreg_repo"
        unreg_fb.mkdir()
        rc, dry_out, stderr_text = self._run_main(
            [
                "--workdir", str(self.staging),
                "--project-fallback", str(unreg_fb),
                "--codex-home", str(empty_home),
                "--prompt", "hi",
                "--dry-run",
            ],
            expected_cwd=unreg_fb,
        )
        self.assertEqual(rc, 0)
        self.assertIn("[warn] no registered Codex project matched", stderr_text)
        payload = json.loads(dry_out)
        self.assertFalse(payload["matchedRegistered"])
        self.assertEqual(payload["projectRoot"], str(unreg_fb.resolve()))

    def test_fallback_new_thread_on_resume_and_turn_start(self) -> None:
        for mode in ("busy_on_resume", "busy_on_turn"):
            meta_file = self.root / f"fb_{mode}.json"
            rc, _, stderr_text = self._run_main(
                [
                    "--workdir", str(self.staging),
                    "--project-fallback", str(self.project_root),
                    "--thread-id", "locked-123",
                    "--fallback-new-thread",
                    "--effort", "max",
                    "--prompt", "hi",
                    "--meta-file", str(meta_file),
                ],
                mode=mode,
            )
            self.assertEqual(rc, 0)
            self.assertIn("locked by active writer", stderr_text)
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
            self.assertEqual(meta["fallbackFrom"], "locked-123")
            self.assertEqual(meta["threadId"], "thread-fresh-1")
            self.assertEqual(meta["verifiedEffort"], "max")

        fail_meta = self.root / "fb_fail.json"
        rc_fail, _, err_fail = self._run_main(
            [
                "--workdir", str(self.staging),
                "--project-fallback", str(self.project_root),
                "--thread-id", "locked-123",
                "--prompt", "hi",
                "--meta-file", str(fail_meta),
            ],
            mode="busy_on_resume",
        )
        self.assertEqual(rc_fail, 1)
        self.assertIn("active writer", err_fail.lower())
        self.assertEqual(json.loads(fail_meta.read_text(encoding="utf-8"))["status"], "error")

    def test_disallowed_effort_exits_2(self) -> None:
        with mock.patch.object(sys, "argv", ["codex_handoff.py", "--cwd", str(self.project_root), "--effort", "low", "--prompt", "hi"]), contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as ctx:
                ch.main()
        self.assertEqual(ctx.exception.code, 2)

    def test_posix_terminate_process_tree_uses_killpg(self) -> None:
        fake_proc = mock.Mock()
        fake_proc.pid = 4321
        fake_proc.poll.return_value = None
        fake_proc.wait.return_value = 0

        kill_calls: list[tuple[int, int]] = []
        with mock.patch.object(ch.os, "name", "posix"), mock.patch.object(
            ch.os, "killpg", side_effect=lambda pid, sig: kill_calls.append((pid, sig)), create=True
        ), mock.patch.object(ch.signal, "SIGKILL", 9, create=True):
            ch._terminate_process_tree(fake_proc)
        self.assertEqual(kill_calls, [(4321, ch.signal.SIGTERM)])

        # Timeout on wait escalates to SIGKILL on the process group.
        fake_proc2 = mock.Mock()
        fake_proc2.pid = 9876
        fake_proc2.poll.return_value = None
        fake_proc2.wait.side_effect = [subprocess.TimeoutExpired(cmd="codex", timeout=5), -9]

        kill_calls2: list[tuple[int, int]] = []
        with mock.patch.object(ch.os, "name", "posix"), mock.patch.object(
            ch.os, "killpg", side_effect=lambda pid, sig: kill_calls2.append((pid, sig)), create=True
        ), mock.patch.object(ch.signal, "SIGKILL", 9, create=True):
            ch._terminate_process_tree(fake_proc2)
        self.assertEqual(kill_calls2, [(9876, ch.signal.SIGTERM), (9876, 9)])


if __name__ == "__main__":
    unittest.main()
