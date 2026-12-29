#!/usr/bin/env python3
"""Unified handoff client for `codex app-server --stdio` (JSON-RPC 2.0).

Supports BOTH:
- Phased multi-task delivery (`--workdir`, `--project-fallback`, `--prompt-file`,
  `--output-file`, `--meta-file`, `--fallback-new-thread`, `--network`).
- Daily single-turn delegation (`--cwd`, `--prompt`/`--stdin`, `-o`,
  `--sandbox`, `--approval`, `--timeout`, `--dry-run`, `--rename-only`,
  `--show-stream`, `--json`).

Guarantees:
- Honest clientInfo (`agent-handoffs`) -> persisted as `source='vscode'` so
  threads appear live in Codex Desktop.
- Read-only matching across `~/.codex/state_5.sqlite`,
  `~/.codex/.codex-global-state.json`, and `~/.codex/.codex-global-state.sqlite`
  (strips Windows `\\\\?\\` extended-length prefixes).
- Anchors `cwd` on both `thread/start` (`thread/resume`) and `turn/start` to
  the matched Desktop project root, injects `[Workspace Scope]` into both
  `developerInstructions` and prompt input when `workdir != project_root`, and
  restricts `workspaceWrite` `writableRoots` to `[--workdir]`.
- Threaded stdio pumping with strict `--timeout`, proper `approval` callback
  decline handling, delta fallback, atomic file writes, and read-only
  `state_5.sqlite` verification.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from typing import Any

if os.name == "nt":
    DEFAULT_CODEX_BIN = str(
        Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        / "Programs"
        / "CodexCLI"
        / "bin"
        / "codex.cmd"
    )
else:
    DEFAULT_CODEX_BIN = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"

ALLOWED_EFFORTS = ("medium", "high", "xhigh", "max")
LOCATION_PREFIX = "[Workspace Scope]"


def _strip_extended_prefix(p: str) -> str:
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def _norm_path(p: Path) -> str:
    return os.path.normcase(os.path.abspath(_strip_extended_prefix(str(p))))


def _is_same_or_child(child: Path, parent: Path) -> bool:
    norm_child = _norm_path(child)
    norm_parent = _norm_path(parent)
    try:
        return os.path.commonpath([norm_child, norm_parent]) == norm_parent
    except ValueError:
        return False


def _configure_utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def find_codex() -> str:
    found = shutil.which("codex")
    if found:
        return found
    if Path(DEFAULT_CODEX_BIN).is_file():
        return DEFAULT_CODEX_BIN
    raise FileNotFoundError("Cannot locate `codex` CLI binary")


def _load_registered_projects(
    state_file: Path | None = None,
    codex_home: Path | None = None,
) -> list[dict[str, Any]]:
    home_dir = codex_home if codex_home is not None else (Path.home() / ".codex")
    records: list[dict[str, Any]] = []
    by_norm: dict[str, int] = {}

    def add(raw_path: Any, project_id: str | None, project_name: str | None, source_priority: int) -> None:
        if not isinstance(raw_path, str):
            return
        cleaned = _strip_extended_prefix(raw_path.strip())
        if not cleaned or not os.path.isabs(cleaned):
            return
        try:
            rp = str(Path(cleaned).resolve())
        except OSError:
            return
        if not Path(rp).is_dir():
            return
        key = os.path.normcase(rp)
        entry = {
            "project_id": project_id,
            "project_name": project_name,
            "root_path": Path(rp),
            "priority": (1 if project_name else 0, source_priority),
        }
        if key not in by_norm:
            by_norm[key] = len(records)
            records.append(entry)
        else:
            idx = by_norm[key]
            if entry["priority"] > records[idx]["priority"]:
                records[idx] = entry

    state_db_path = home_dir / "state_5.sqlite"
    if state_db_path.is_file():
        try:
            con = sqlite3.connect(state_db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
            try:
                tables = {
                    row[0]
                    for row in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
                }
                if "project_roots" in tables and "projects" in tables:
                    for rp, pid, pname in con.execute(
                        "SELECT r.path, r.project_id, p.name "
                        "FROM project_roots r LEFT JOIN projects p ON p.id = r.project_id"
                    ):
                        add(
                            rp,
                            str(pid) if pid is not None else None,
                            str(pname) if pname is not None else None,
                            30,
                        )
                elif "project_roots" in tables:
                    for (rp,) in con.execute("SELECT path FROM project_roots"):
                        add(rp, None, None, 30)
            finally:
                con.close()
        except Exception:
            pass

    json_path = state_file if state_file is not None else (home_dir / ".codex-global-state.json")
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_bytes())
            if isinstance(data, dict):
                for pid, proj in (data.get("local-projects") or {}).items():
                    if isinstance(proj, dict):
                        pname = str(proj.get("name") or pid)
                        for rp in (proj.get("rootPaths") or []):
                            add(rp, str(pid), pname, 20)
                for k, v in data.items():
                    if "saved-workspace-roots" in k and isinstance(v, list):
                        for rp in v:
                            add(rp, None, None, 15)
        except Exception:
            pass

    db_path = home_dir / ".codex-global-state.sqlite"
    if db_path.is_file():
        try:
            con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=3)
            try:
                for (val,) in con.execute(
                    "SELECT value FROM settings WHERE key='local-projects' OR key LIKE '%saved-workspace-roots%'"
                ):
                    parsed = json.loads(val)
                    if isinstance(parsed, dict):
                        for pid, proj in parsed.items():
                            if isinstance(proj, dict):
                                pname = str(proj.get("name") or pid)
                                for rp in (proj.get("rootPaths") or []):
                                    add(rp, str(pid), pname, 10)
                    elif isinstance(parsed, list):
                        for rp in parsed:
                            add(rp, None, None, 5)
            finally:
                con.close()
        except Exception:
            pass

    return records


def registered_roots(
    state_file: Path | None = None,
    codex_home: Path | None = None,
) -> list[Path]:
    return [rec["root_path"] for rec in _load_registered_projects(state_file=state_file, codex_home=codex_home)]


def match_project(
    target_dir: Path,
    fallback_root: Path | None,
    *,
    state_file: Path | None = None,
    codex_home: Path | None = None,
) -> tuple[str | None, str | None, Path, bool]:
    target = target_dir.resolve()
    candidates = _load_registered_projects(state_file=state_file, codex_home=codex_home)

    def pick(probe: Path) -> dict[str, Any] | None:
        matches = [c for c in candidates if _is_same_or_child(probe, c["root_path"])]
        if not matches:
            return None
        return max(matches, key=lambda c: (len(c["root_path"].parts), *c["priority"]))

    hit = pick(target)
    if hit is not None:
        return hit["project_id"], hit["project_name"], hit["root_path"], True

    if fallback_root is not None:
        fb = fallback_root.resolve()
        fb_hit = pick(fb)
        if fb_hit is not None:
            return fb_hit["project_id"], fb_hit["project_name"], fb_hit["root_path"], True
        if fb.is_dir():
            return None, None, fb, False

    return None, None, target, False


def match_project_root(
    target_dir: Path,
    fallback_root: Path | None,
    *,
    state_file: Path | None = None,
    codex_home: Path | None = None,
) -> Path:
    return match_project(target_dir, fallback_root, state_file=state_file, codex_home=codex_home)[2]


def derive_thread_title(prompt: str, explicit_title: str | None = None, max_len: int = 36) -> str:
    """Return a concise single-line thread title without `[Workspace Scope]` noise."""
    if explicit_title and explicit_title.strip():
        clean = re.sub(r"\s+", " ", explicit_title.strip())
        return clean if len(clean) <= max_len else clean[: max_len - 1].rstrip() + "…"
    for raw_line in prompt.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(LOCATION_PREFIX):
            continue
        line = re.sub(r"^[#>*`\-\d\.\s]+", "", line)
        line = re.sub(r"^你正在执行[【\[]?", "", line)
        line = re.sub(r"[】\]]?任务[。．.]?$", "", line)
        line = re.sub(r"[*`]+", "", line)
        line = re.sub(r"\s+", " ", line).strip(" ：:。；;")
        if line:
            return line if len(line) <= max_len else line[: max_len - 1].rstrip() + "…"
    return "Codex Handoff"


def sandbox_policy(sandbox: str, workdir: Path, network: bool) -> dict[str, Any]:
    if sandbox == "read-only":
        return {"type": "readOnly", "networkAccess": bool(network)}
    if sandbox == "danger-full-access":
        return {"type": "dangerFullAccess"}
    return {
        "type": "workspaceWrite",
        "writableRoots": [str(workdir)],
        "networkAccess": bool(network),
    }


def verify_thread_row(
    thread_id: str,
    *,
    wait_seconds: float = 0.0,
    require_effort: bool = False,
    codex_home: Path | None = None,
) -> dict[str, Any]:
    home_dir = codex_home if codex_home is not None else (Path.home() / ".codex")
    db_path = home_dir / "state_5.sqlite"
    if not db_path.is_file():
        return {}
    deadline = time.monotonic() + max(wait_seconds, 0.0)
    last_info: dict[str, Any] = {}
    while True:
        try:
            con = sqlite3.connect(db_path.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)
            try:
                row = con.execute(
                    "SELECT source, cwd, reasoning_effort FROM threads WHERE id=?",
                    (thread_id,),
                ).fetchone()
                if row:
                    verified_cwd = _strip_extended_prefix(row[1]) if isinstance(row[1], str) else row[1]
                    info: dict[str, Any] = {"verifiedSource": row[0], "verifiedCwd": verified_cwd}
                    if row[2]:
                        info["verifiedEffort"] = row[2]
                    last_info = info
                    if not require_effort or row[2]:
                        return last_info
            finally:
                con.close()
        except Exception:
            pass
        if time.monotonic() >= deadline:
            return last_info
        time.sleep(0.05)


def write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _load_prompt(args: argparse.Namespace) -> str:
    sources = sum(bool(x) for x in (args.prompt is not None, args.prompt_file is not None, args.stdin))
    if sources != 1:
        raise ValueError("Specify exactly one of --prompt, --prompt-file, or --stdin.")
    if args.prompt is not None:
        return args.prompt
    if args.prompt_file is not None:
        return Path(args.prompt_file).read_text(encoding="utf-8")
    return sys.stdin.read()


class RpcClient:
    def __init__(self, proc: subprocess.Popen[str], *, show_stream: bool = False):
        self.proc = proc
        self.show_stream = show_stream
        self._next_id = 1
        self._events: queue.Queue[tuple[str, str | None]] = queue.Queue()
        self._stderr_tail: list[str] = []
        self._deltas: dict[str, list[str]] = {}
        self._last_item_id: str | None = None
        self._completed_messages: list[str] = []
        self.last_agent_message = ""
        self.turn_result: dict[str, Any] | None = None
        self._streamed_any = False
        self._active_thread_id: str | None = None
        self._active_turn_id: str | None = None
        self._threads: list[threading.Thread] = []

        if self.proc.stdout is not None:
            t_out = threading.Thread(target=self._pump_stream, args=(self.proc.stdout, "stdout"), daemon=True)
            t_out.start()
            self._threads.append(t_out)
        if self.proc.stderr is not None:
            t_err = threading.Thread(target=self._pump_stream, args=(self.proc.stderr, "stderr"), daemon=True)
            t_err.start()
            self._threads.append(t_err)

    def _pump_stream(self, stream: Any, tag: str) -> None:
        try:
            for line in stream:
                if tag == "stdout":
                    self._events.put(("stdout", line))
                else:
                    stripped = line.rstrip("\r\n")
                    if stripped:
                        self._stderr_tail.append(stripped)
                        if len(self._stderr_tail) > 50:
                            self._stderr_tail.pop(0)
        finally:
            if tag == "stdout":
                self._events.put(("eof", None))

    def _tail_text(self) -> str:
        return "\n".join(self._stderr_tail[-10:])

    def stderr_tail_text(self) -> str:
        return self._tail_text()

    def reset_turn_state(self) -> None:
        self._deltas.clear()
        self._last_item_id = None
        self._completed_messages.clear()
        self.last_agent_message = ""
        self.turn_result = None
        self._streamed_any = False
        self._active_thread_id = None
        self._active_turn_id = None

    def set_active_turn(self, thread_id: str, turn_id: str | None) -> None:
        self._active_thread_id = thread_id
        self._active_turn_id = turn_id

    def _matches_active_turn(self, params: dict[str, Any], *, turn_id_value: Any = None, is_turn_completed: bool = False) -> bool:
        if self._active_thread_id is None:
            return False
        evt_tid = params.get("threadId")
        if evt_tid is not None and str(evt_tid) != self._active_thread_id:
            return False
        if self._active_turn_id is not None:
            evt_turn_id = turn_id_value if is_turn_completed else params.get("turnId")
            if evt_turn_id is not None and str(evt_turn_id) != self._active_turn_id:
                return False
        return True

    def join_threads(self, timeout: float = 0.5) -> None:
        for t in self._threads:
            t.join(timeout=timeout)

    def send(self, obj: dict[str, Any]) -> None:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
        assert self.proc.stdin is not None
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def request(self, method: str, params: dict[str, Any], deadline: float | None = None) -> dict[str, Any]:
        rid = self._next_id
        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            msg = self._read_msg(deadline)
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"RPC {method} error: {msg['error']}")
                result = msg.get("result")
                if result is None:
                    return {}
                if not isinstance(result, dict):
                    raise RuntimeError(f"Unexpected RPC result for {method}: {msg}")
                return result
            self._handle_event(msg)

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        payload: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)

    def _read_msg(self, deadline: float | None = None) -> dict[str, Any]:
        while True:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    tail = self._tail_text()
                    raise TimeoutError(f"Timed out waiting for codex app-server response.\n{tail}".rstrip())
                wait_s = min(remaining, 0.5)
            else:
                wait_s = 0.5

            try:
                kind, raw = self._events.get(timeout=wait_s)
            except queue.Empty:
                if self.proc.poll() is not None:
                    tail = self._tail_text()
                    raise EOFError(
                        f"codex app-server exited early (rc={self.proc.returncode}).\n{tail}".rstrip()
                    )
                continue

            if kind == "eof":
                tail = self._tail_text()
                raise EOFError(f"codex app-server closed stdout (rc={self.proc.poll()}).\n{tail}".rstrip())

            assert raw is not None
            text = raw.strip()
            if not text:
                continue
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                sys.stderr.write(f"[non-json] {text}\n")
                sys.stderr.flush()

    def _handle_event(self, msg: dict[str, Any]) -> None:
        if "id" in msg and "method" in msg:
            method = str(msg["method"])
            if "approval" in method.lower():
                sys.stderr.write(f"[server-request] {method} -> decline\n")
                sys.stderr.flush()
                self.send({"jsonrpc": "2.0", "id": msg["id"], "result": {"decision": "decline"}})
            else:
                sys.stderr.write(f"[server-request] {method}\n")
                sys.stderr.flush()
                self.send({
                    "jsonrpc": "2.0",
                    "id": msg["id"],
                    "error": {"code": -32601, "message": f"Unsupported server request: {method}"},
                })
            return

        method = msg.get("method", "")
        params = msg.get("params") or {}
        if method == "item/agentMessage/delta":
            if not self._matches_active_turn(params):
                return
            item_id = str(params.get("itemId") or "")
            delta = str(params.get("delta") or "")
            self._deltas.setdefault(item_id, []).append(delta)
            self._last_item_id = item_id
            if self.show_stream and delta:
                self._streamed_any = True
                sys.stderr.write(delta)
                sys.stderr.flush()
        elif method == "item/completed":
            if not self._matches_active_turn(params):
                return
            item = params.get("item") or {}
            if item.get("type") == "agentMessage":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    self._completed_messages.append(text)
                    self.last_agent_message = text
            elif item.get("type") == "commandExecution":
                cmd = item.get("command") or ""
                exit_code = item.get("exitCode")
                sys.stderr.write(f"[cmd rc={exit_code}] {str(cmd)[:160]}\n")
                sys.stderr.flush()
            elif item.get("type") == "fileChange":
                changes = item.get("changes") or []
                paths = [c.get("path", "") for c in changes if isinstance(c, dict)]
                sys.stderr.write(f"[fileChange] {', '.join(paths[:8])}\n")
                sys.stderr.flush()
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if not self._matches_active_turn(params, turn_id_value=turn.get("id"), is_turn_completed=True):
                return
            self.turn_result = params
            for item in turn.get("items") or []:
                if isinstance(item, dict) and item.get("type") == "agentMessage":
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        self._completed_messages.append(text)
                        self.last_agent_message = text
            if self.show_stream and self._streamed_any:
                sys.stderr.write("\n")
                sys.stderr.flush()
        elif method == "error":
            sys.stderr.write(f"[error] {json.dumps(params, ensure_ascii=False)}\n")
            sys.stderr.flush()

    def final_message(self) -> str:
        if self._completed_messages:
            return self._completed_messages[-1]
        if self.last_agent_message:
            return self.last_agent_message
        if self._last_item_id is not None:
            return "".join(self._deltas.get(self._last_item_id, []))
        return ""

    def wait_turn_complete(self, deadline: float | None = None) -> dict[str, Any]:
        while self.turn_result is None:
            msg = self._read_msg(deadline)
            self._handle_event(msg)
        return self.turn_result


def _set_thread_title(client: RpcClient, thread_id: str, title: str | None, deadline: float | None, *, warn: bool = True) -> None:
    if not title:
        return
    try:
        client.request("thread/name/set", {"threadId": thread_id, "name": title}, deadline=deadline)
    except Exception as exc:
        if warn:
            sys.stderr.write(f"[warn] thread/name/set failed: {exc}\n")
            sys.stderr.flush()


def _terminate_process_tree(proc: subprocess.Popen[Any]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
            )
        except Exception:
            pass
        try:
            proc.wait(timeout=3)
            return
        except Exception:
            pass
        try:
            proc.kill()
            proc.wait(timeout=2)
        except Exception:
            pass
        return
    killpg = getattr(os, "killpg", None)
    sigkill = getattr(signal, "SIGKILL", signal.SIGTERM)
    try:
        if killpg is not None:
            killpg(proc.pid, signal.SIGTERM)
        else:
            proc.terminate()
    except Exception:
        try:
            proc.terminate()
        except Exception:
            pass
    try:
        proc.wait(timeout=5)
        return
    except Exception:
        pass
    try:
        if killpg is not None:
            killpg(proc.pid, sigkill)
        else:
            proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def _rpc_fallback_verification(rpc_thread: dict[str, Any], rpc_turn: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    if rpc_thread.get("source") is not None:
        out["verifiedSource"] = rpc_thread["source"]
    if isinstance(rpc_thread.get("cwd"), str):
        out["verifiedCwd"] = _strip_extended_prefix(rpc_thread["cwd"])
    eff = rpc_turn.get("effort") or rpc_thread.get("effort") or rpc_thread.get("reasoningEffort")
    if eff is not None:
        out["verifiedEffort"] = eff
    return out


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        description="Unified Codex handoff via `codex app-server --stdio` (supports phased delivery and single-turn delegation)."
    )
    ap.add_argument(
        "--workdir",
        "--cwd",
        dest="workdir",
        default=str(Path.cwd()),
        help="Actual target or staging working directory (default: current directory).",
    )
    ap.add_argument(
        "--project-fallback",
        default=None,
        help="Fallback path for matching a registered Desktop project root.",
    )
    ap.add_argument("--thread-id", default=None, help="Optional existing threadId to resume.")
    ap.add_argument(
        "--fallback-new-thread",
        action="store_true",
        help="Start a fresh thread if resuming --thread-id fails due to an active writer lock.",
    )
    ap.add_argument("--title", default=None, help="Sidebar title for Codex Desktop.")
    ap.add_argument(
        "--model",
        default=None,
        help="Optional model override (defaults to ~/.codex/config.toml when omitted).",
    )
    ap.add_argument(
        "--effort",
        choices=ALLOWED_EFFORTS,
        default="high",
        help="Reasoning effort for this turn (allowed: medium, high, xhigh, max; default: high).",
    )
    ap.add_argument(
        "--sandbox",
        choices=("read-only", "workspace-write", "danger-full-access"),
        default="workspace-write",
        help="Sandbox mode (default: workspace-write).",
    )
    ap.add_argument(
        "--approval",
        choices=("never", "on-request", "untrusted"),
        default="never",
        help="Approval policy (default: never).",
    )
    ap.add_argument("--network", action="store_true", help="Enable networkAccess inside workspaceWrite/readOnly sandbox.")
    ap.add_argument(
        "--timeout",
        type=float,
        default=1800.0,
        help="Overall timeout in seconds (<= 0 disables timeout; default: 1800).",
    )
    ap.add_argument("--prompt", default=None, help="Inline UTF-8 task prompt.")
    ap.add_argument("--prompt-file", default=None, help="UTF-8 file containing task prompt.")
    ap.add_argument("--stdin", action="store_true", help="Read UTF-8 task prompt from stdin.")
    ap.add_argument(
        "--output-file",
        "--output-last-message",
        "-o",
        dest="output_file",
        default=None,
        help="Optional file to atomically write the final agent message.",
    )
    ap.add_argument(
        "--meta-file",
        default=None,
        help="Optional file to atomically write run metadata JSON.",
    )
    ap.add_argument(
        "--codex-home",
        default=None,
        help="Optional Codex state directory override (default: ~/.codex; for isolated testing).",
    )
    ap.add_argument(
        "--state-file",
        default=None,
        help="Optional override path for .codex-global-state.json (testing).",
    )
    ap.add_argument("--client-name", default="agent-handoffs", help="Honest clientInfo.name for initialize.")
    ap.add_argument("--client-title", default="Antigravity Phased Handoff", help="Honest clientInfo.title for initialize.")
    ap.add_argument("--client-version", default="1.0.0", help="clientInfo.version for initialize.")
    ap.add_argument("--show-stream", action="store_true", help="Stream agentMessage deltas to stderr.")
    ap.add_argument("--json", action="store_true", help="Print structured JSON summary (with finalMessage) to stdout.")
    ap.add_argument("--rename-only", action="store_true", help="Only call thread/name/set on --thread-id and exit.")
    ap.add_argument("--dry-run", action="store_true", help="Print resolved project and RPC payload preview and exit.")
    return ap


def main() -> int:
    _configure_utf8_stdio()
    args = build_parser().parse_args()

    workdir = Path(_strip_extended_prefix(str(args.workdir))).resolve()
    if not workdir.is_dir():
        sys.stderr.write(f"[error] workdir does not exist: {workdir}\n")
        return 2

    if args.rename_only:
        if not args.thread_id or not args.title:
            sys.stderr.write("[error] --rename-only requires both --thread-id and --title.\n")
            return 2
        raw_prompt = ""
    else:
        try:
            raw_prompt = _load_prompt(args)
        except ValueError as exc:
            sys.stderr.write(f"[error] {exc}\n")
            return 2

    codex_home = Path(args.codex_home) if args.codex_home else None
    state_file = Path(args.state_file) if args.state_file else None
    fallback_path = Path(args.project_fallback) if args.project_fallback else None
    project_id, project_name, project_root, matched_registered = match_project(
        workdir,
        fallback_path,
        state_file=state_file,
        codex_home=codex_home,
    )
    if not matched_registered and not args.rename_only:
        sys.stderr.write(f"[warn] no registered Codex project matched; grouping under {project_root}\n")
        sys.stderr.flush()
    model_override = args.model.strip() if args.model else None

    if args.rename_only:
        loc_header = ""
        full_prompt = ""
        planned_title: str | None = derive_thread_title("", args.title)
    else:
        if _norm_path(workdir) != _norm_path(project_root):
            label = f", project: {project_name}" if project_name else ""
            loc_header = (
                f"{LOCATION_PREFIX} Actual working directory for this task is `{workdir}` "
                f"(grouped under Desktop project `{project_root}`{label}). "
                f"Run all commands inside `{workdir}`, keep all edits and tests strictly within `{workdir}`, "
                f"and do not modify any other files under `{project_root}`."
            )
            stripped = raw_prompt.strip()
            if stripped.startswith(LOCATION_PREFIX):
                full_prompt = stripped
            else:
                full_prompt = f"{loc_header}\n\n{raw_prompt}"
        else:
            loc_header = ""
            full_prompt = raw_prompt
        planned_title = derive_thread_title(raw_prompt, args.title) if (args.title or not args.thread_id) else None

    base_thread_params: dict[str, Any] = {
        "cwd": str(project_root),
        "approvalPolicy": args.approval,
        "sandbox": args.sandbox,
    }
    if loc_header:
        base_thread_params["developerInstructions"] = loc_header
    if model_override:
        base_thread_params["model"] = model_override

    sb_policy = sandbox_policy(args.sandbox, workdir, bool(args.network))
    base_turn_params: dict[str, Any] = {
        "cwd": str(project_root),
        "effort": args.effort,
        "approvalPolicy": args.approval,
        "sandboxPolicy": sb_policy,
        "input": [{"type": "text", "text": full_prompt}],
    }
    if model_override:
        base_turn_params["model"] = model_override

    if args.dry_run:
        preview = {
            "projectId": project_id,
            "projectName": project_name,
            "projectRoot": str(project_root),
            "matchedRegistered": matched_registered,
            "workdir": str(workdir),
            "title": planned_title,
            "model": model_override,
            "effort": args.effort,
            "sandbox": args.sandbox,
            "approval": args.approval,
            "network": bool(args.network),
            "timeout": args.timeout,
            "clientInfo": {
                "name": args.client_name,
                "title": args.client_title,
                "version": args.client_version,
            },
            "method": "thread/name/set" if args.rename_only else ("thread/resume" if args.thread_id else "thread/start"),
            "threadParams": {**base_thread_params, **({"threadId": args.thread_id} if args.thread_id else {})},
            "turnParamsPreview": {
                k: v for k, v in base_turn_params.items() if k != "input"
            } | {"inputPreview": full_prompt.splitlines()[:3]},
        }
        print(json.dumps(preview, ensure_ascii=False, indent=2))
        return 0

    meta_path = Path(args.meta_file) if args.meta_file else None
    output_path = Path(args.output_file) if args.output_file else None
    meta: dict[str, Any] = {
        "threadId": args.thread_id,
        "turnId": None,
        "title": planned_title,
        "projectId": project_id,
        "projectName": project_name,
        "projectRoot": str(project_root),
        "workdir": str(workdir),
        "model": model_override,
        "effort": args.effort,
    }

    codex_bin = find_codex()
    deadline = (time.monotonic() + args.timeout) if args.timeout > 0 else None
    popen_kwargs: dict[str, Any] = {
        "cwd": str(project_root),
        "stdin": subprocess.PIPE,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "bufsize": 1,
    }
    if os.name != "nt":
        popen_kwargs["start_new_session"] = True
    proc = subprocess.Popen(
        [codex_bin, "app-server", "--stdio"],
        **popen_kwargs,
    )
    client = RpcClient(proc, show_stream=args.show_stream)
    timed_out = False
    try:
        client.request(
            "initialize",
            {
                "clientInfo": {
                    "name": args.client_name,
                    "title": args.client_title,
                    "version": args.client_version,
                },
                "capabilities": {"experimentalApi": False},
            },
            deadline=deadline,
        )
        client.notify("initialized")

        if args.rename_only:
            client.request(
                "thread/name/set",
                {"threadId": args.thread_id, "name": planned_title},
                deadline=deadline,
            )
            summary = {"threadId": args.thread_id, "title": planned_title, "status": "renamed"}
            print(json.dumps(summary, ensure_ascii=False) if args.json else f"Renamed {args.thread_id} -> {planned_title}")
            return 0

        resumed_from: str | None = None

        def start_thread_and_turn(use_resume_id: str | None) -> tuple[str, str | None, str | None, dict[str, Any], dict[str, Any]]:
            client.reset_turn_state()
            if use_resume_id:
                res = client.request(
                    "thread/resume",
                    {**base_thread_params, "threadId": use_resume_id},
                    deadline=deadline,
                )
                rpc_thread = res.get("thread") or {}
                tid = str(rpc_thread.get("id") or use_resume_id)
                active_title = derive_thread_title(raw_prompt, args.title) if args.title else None
            else:
                res = client.request("thread/start", dict(base_thread_params), deadline=deadline)
                rpc_thread = res.get("thread") or {}
                tid = str(rpc_thread.get("id") or "")
                if not tid:
                    raise RuntimeError(f"Missing thread.id in thread/start response: {res}")
                active_title = derive_thread_title(raw_prompt, args.title)

            turn_res = client.request(
                "turn/start",
                {**base_turn_params, "threadId": tid},
                deadline=deadline,
            )
            rpc_turn = turn_res.get("turn") or {}
            turn_id = rpc_turn.get("id")
            client.set_active_turn(tid, str(turn_id) if turn_id is not None else None)
            return tid, turn_id, active_title, rpc_thread, rpc_turn

        try:
            thread_id, turn_id, active_title, rpc_thread, rpc_turn = start_thread_and_turn(args.thread_id)
        except RuntimeError as exc:
            if not (args.thread_id and args.fallback_new_thread and "active writer" in str(exc).lower()):
                raise
            sys.stderr.write(f"[warn] thread {args.thread_id} locked by active writer; starting fresh thread\n")
            sys.stderr.flush()
            resumed_from = args.thread_id
            thread_id, turn_id, active_title, rpc_thread, rpc_turn = start_thread_and_turn(None)

        _set_thread_title(client, thread_id, active_title, deadline=deadline, warn=True)

        sys.stderr.write(
            f"[handoff] threadId={thread_id} model={model_override} effort={args.effort} "
            f"projectRoot={project_root} workdir={workdir}\n"
        )
        sys.stderr.flush()

        ver_info = {
            **_rpc_fallback_verification(rpc_thread, rpc_turn),
            **verify_thread_row(thread_id, wait_seconds=0.3, codex_home=codex_home),
        }
        meta.update({
            "threadId": thread_id,
            "turnId": turn_id,
            "title": active_title,
            "status": "running",
            **({"fallbackFrom": resumed_from} if resumed_from else {}),
            **ver_info,
        })
        if meta_path is not None:
            write_text_atomic(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

        completed = client.wait_turn_complete(deadline=deadline)
        turn = completed.get("turn") or {}
        final_text = client.final_message()

        # Re-apply title after Turn 1 in case the server auto-titles over it.
        _set_thread_title(client, thread_id, active_title, deadline=deadline, warn=False)

        ver_final = verify_thread_row(thread_id, wait_seconds=0.5, require_effort=True, codex_home=codex_home)
        if ver_final:
            meta.update(ver_final)
        elif not any(k in meta for k in ("verifiedSource", "verifiedCwd", "verifiedEffort")):
            meta.update(_rpc_fallback_verification(rpc_thread, rpc_turn))

        meta["status"] = turn.get("status")
        meta["error"] = turn.get("error")
        meta["durationMs"] = turn.get("durationMs")

        if meta_path is not None:
            write_text_atomic(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        if output_path is not None:
            write_text_atomic(output_path, final_text)

        if args.json:
            print(json.dumps({**meta, "finalMessage": final_text}, ensure_ascii=False, indent=2))
        elif meta_path is not None and output_path is not None:
            print(json.dumps(meta, ensure_ascii=False))
        else:
            print(final_text)

        return 0 if turn.get("status") == "completed" else 1
    except Exception as exc:
        if isinstance(exc, TimeoutError):
            timed_out = True
        tail = client.stderr_tail_text()
        err_msg = str(exc)
        err_payload: dict[str, Any] = {"type": type(exc).__name__, "message": err_msg}
        if tail and tail not in err_msg:
            err_payload["stderrTail"] = tail
        meta["status"] = "error"
        meta["error"] = err_payload
        if meta_path is not None:
            try:
                write_text_atomic(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
            except OSError:
                pass
        sys.stderr.write(f"[error] {err_msg}\n")
        if tail and tail not in err_msg:
            sys.stderr.write(f"[stderr-tail]\n{tail}\n")
        sys.stderr.flush()
        return 1
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        if proc.poll() is None:
            try:
                proc.wait(timeout=0.5 if timed_out else 3)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(proc)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass
        client.join_threads(timeout=0.5)


if __name__ == "__main__":
    raise SystemExit(main())
