#!/usr/bin/env python3
"""Hand off a phase turn to Codex via official `codex app-server --stdio` JSON-RPC v2.

- Honest clientInfo (`agent-handoffs`) -> persisted as `source='vscode'` so the thread appears live in Codex Desktop.
- Read-only matches `~/.codex/.codex-global-state.json` (and `.sqlite`) registered project roots for sidebar grouping.
- Keeps `cwd` anchored to the matched Desktop project root, prepends `[Working Directory Scope]`, and grants `workspaceWrite` to `--workdir`.
"""
import argparse
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile

DEFAULT_CODEX_BIN = "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex"
ALLOWED_EFFORTS = ("medium", "high", "xhigh", "max")


def find_codex() -> str:
    found = shutil.which("codex")
    if found:
        return found
    if Path(DEFAULT_CODEX_BIN).is_file():
        return DEFAULT_CODEX_BIN
    raise FileNotFoundError("Cannot locate `codex` CLI binary")


def registered_roots() -> list[Path]:
    roots: list[Path] = []
    seen: set[str] = set()

    def add(p: str) -> None:
        if not isinstance(p, str) or not p.startswith("/"):
            return
        try:
            rp = str(Path(p).resolve())
        except OSError:
            return
        if rp not in seen and Path(rp).is_dir():
            seen.add(rp)
            roots.append(Path(rp))

    json_path = Path.home() / ".codex/.codex-global-state.json"
    if json_path.is_file():
        try:
            data = json.loads(json_path.read_bytes())
            for proj in (data.get("local-projects") or {}).values():
                if isinstance(proj, dict):
                    for rp in (proj.get("rootPaths") or []):
                        add(rp)
            for k, v in data.items():
                if "saved-workspace-roots" in k and isinstance(v, list):
                    for rp in v:
                        add(rp)
        except Exception:
            pass

    db_path = Path.home() / ".codex/.codex-global-state.sqlite"
    if db_path.is_file():
        try:
            con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=3)
            try:
                for (val,) in con.execute(
                    "SELECT value FROM settings WHERE key='local-projects' OR key LIKE '%saved-workspace-roots%'"
                ):
                    parsed = json.loads(val)
                    if isinstance(parsed, dict):
                        for proj in parsed.values():
                            if isinstance(proj, dict):
                                for rp in (proj.get("rootPaths") or []):
                                    add(rp)
                    elif isinstance(parsed, list):
                        for rp in parsed:
                            add(rp)
            finally:
                con.close()
        except Exception:
            pass

    return roots


def match_project_root(target_dir: Path, fallback_root: Path | None) -> Path:
    target = target_dir.resolve()
    candidates = registered_roots()
    matches = [r for r in candidates if target == r or target.is_relative_to(r)]
    if matches:
        return max(matches, key=lambda p: len(p.parts))
    if fallback_root is not None:
        fb = fallback_root.resolve()
        fb_matches = [r for r in candidates if fb == r or fb.is_relative_to(r)]
        if fb_matches:
            return max(fb_matches, key=lambda p: len(p.parts))
    return target


def verify_thread_row(thread_id: str) -> dict:
    db_path = Path.home() / ".codex/state_5.sqlite"
    if not db_path.is_file():
        return {}
    try:
        con = sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            row = con.execute(
                "SELECT source, cwd, reasoning_effort FROM threads WHERE id=?",
                (thread_id,),
            ).fetchone()
            if row:
                info = {"verifiedSource": row[0], "verifiedCwd": row[1]}
                if row[2]:
                    info["verifiedEffort"] = row[2]
                return info
        finally:
            con.close()
    except Exception:
        pass
    return {}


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


class RpcClient:
    def __init__(self, proc: subprocess.Popen):
        self.proc = proc
        self._next_id = 1
        self.last_agent_message = ""
        self.turn_result = None

    def send(self, obj: dict) -> None:
        line = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
        assert self.proc.stdin is not None
        self.proc.stdin.write(line)
        self.proc.stdin.flush()

    def request(self, method: str, params: dict) -> dict:
        rid = self._next_id
        self._next_id += 1
        self.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        while True:
            msg = self._read_msg()
            if msg.get("id") == rid:
                if "error" in msg:
                    raise RuntimeError(f"RPC {method} error: {msg['error']}")
                return msg.get("result") or {}
            self._handle_event(msg)

    def notify(self, method: str, params: dict | None = None) -> None:
        payload: dict = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            payload["params"] = params
        self.send(payload)

    def _read_msg(self) -> dict:
        assert self.proc.stdout is not None
        while True:
            raw = self.proc.stdout.readline()
            if not raw:
                rc = self.proc.poll()
                raise EOFError(f"codex app-server closed stdout (rc={rc})")
            raw = raw.strip()
            if not raw:
                continue
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                sys.stderr.write(f"[non-json] {raw}\n")

    def _handle_event(self, msg: dict) -> None:
        if "id" in msg and "method" in msg:
            method = msg["method"]
            sys.stderr.write(f"[server-request] {method}\n")
            self.send({
                "jsonrpc": "2.0",
                "id": msg["id"],
                "error": {"code": -32601, "message": f"Unsupported server request: {method}"},
            })
            return

        method = msg.get("method", "")
        params = msg.get("params") or {}
        if method == "item/completed":
            item = params.get("item") or {}
            if item.get("type") == "agentMessage":
                text = item.get("text")
                if isinstance(text, str) and text.strip():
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
            self.turn_result = params
            turn = params.get("turn") or {}
            for item in turn.get("items") or []:
                if isinstance(item, dict) and item.get("type") == "agentMessage":
                    text = item.get("text")
                    if isinstance(text, str) and text.strip():
                        self.last_agent_message = text
        elif method == "error":
            sys.stderr.write(f"[error] {json.dumps(params, ensure_ascii=False)}\n")
            sys.stderr.flush()

    def wait_turn_complete(self) -> dict:
        while self.turn_result is None:
            msg = self._read_msg()
            self._handle_event(msg)
        return self.turn_result


def main() -> int:
    ap = argparse.ArgumentParser(description="Delegate one phase turn to Codex via `codex app-server --stdio`.")
    ap.add_argument("--workdir", required=True, help="Actual target or staging working directory")
    ap.add_argument("--project-fallback", default=None, help="Fallback path for matching a registered Desktop project root")
    ap.add_argument("--thread-id", default=None, help="Optional existing threadId to resume")
    ap.add_argument("--fallback-new-thread", action="store_true",
                    help="Start a fresh thread if resuming --thread-id fails due to an active writer lock")
    ap.add_argument("--title", default=None, help="Sidebar title for Codex Desktop")
    ap.add_argument("--model", default="gpt-6.3-astra")
    ap.add_argument(
        "--effort",
        choices=ALLOWED_EFFORTS,
        default="medium",
        help="Reasoning effort for this turn (allowed: medium, high, xhigh, max; default: medium)",
    )
    ap.add_argument("--network", action="store_true", help="Enable networkAccess inside workspaceWrite sandbox")
    ap.add_argument("--prompt-file", required=True)
    ap.add_argument("--output-file", required=True)
    ap.add_argument("--meta-file", required=True)
    args = ap.parse_args()

    codex_bin = find_codex()
    workdir = Path(args.workdir).resolve()
    project_root = match_project_root(workdir, Path(args.project_fallback) if args.project_fallback else None)
    raw_prompt = Path(args.prompt_file).read_text(encoding="utf-8")

    guard_note = (
        f", and do NOT modify any unrelated files under `{project_root}`" if workdir != project_root else ""
    )
    loc_header = (
        f"[Working Directory Scope] The actual working directory for this task is `{workdir}` "
        f"(grouped under Desktop project `{project_root}`). "
        f"Run all commands inside `{workdir}`, and keep all file edits and tests strictly within `{workdir}`{guard_note}.\n\n"
    )
    full_prompt = loc_header + raw_prompt

    proc = subprocess.Popen(
        [codex_bin, "app-server", "--stdio"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=sys.stderr,
        text=True,
        bufsize=1,
    )
    client = RpcClient(proc)
    try:
        client.request("initialize", {
            "clientInfo": {
                "name": "agent-handoffs",
                "title": "Antigravity Phased Handoff",
                "version": "1.0.0",
            },
            "capabilities": {"experimentalApi": False},
        })
        client.notify("initialized")

        resumed_from = None
        if args.thread_id:
            try:
                res = client.request("thread/resume", {
                    "threadId": args.thread_id,
                    "cwd": str(project_root),
                    "model": args.model,
                    "approvalPolicy": "never",
                    "sandbox": "workspace-write",
                })
                thread_id = (res.get("thread") or {}).get("id") or args.thread_id
            except RuntimeError as exc:
                if not args.fallback_new_thread or "active writer" not in str(exc):
                    raise
                sys.stderr.write(f"[warn] thread {args.thread_id} locked by active writer; starting fresh thread\n")
                resumed_from = args.thread_id
                res = client.request("thread/start", {
                    "cwd": str(project_root),
                    "model": args.model,
                    "approvalPolicy": "never",
                    "sandbox": "workspace-write",
                })
                thread_id = (res.get("thread") or {})["id"]
        else:
            res = client.request("thread/start", {
                "cwd": str(project_root),
                "model": args.model,
                "approvalPolicy": "never",
                "sandbox": "workspace-write",
            })
            thread_id = (res.get("thread") or {})["id"]

        sys.stderr.write(
            f"[handoff] threadId={thread_id} model={args.model} effort={args.effort} "
            f"projectRoot={project_root} workdir={workdir}\n"
        )
        sys.stderr.flush()

        writable_roots = [str(workdir)]
        turn_start = client.request("turn/start", {
            "threadId": thread_id,
            "cwd": str(project_root),
            "model": args.model,
            "effort": args.effort,
            "approvalPolicy": "never",
            "sandboxPolicy": {
                "type": "workspaceWrite",
                "writableRoots": writable_roots,
                "networkAccess": bool(args.network),
            },
            "input": [{"type": "text", "text": full_prompt}],
        })
        if args.title:
            try:
                client.request("thread/name/set", {"threadId": thread_id, "name": args.title})
            except Exception as exc:
                sys.stderr.write(f"[warn] thread/name/set failed: {exc}\n")

        turn_id = (turn_start.get("turn") or {}).get("id")
        meta = {
            "threadId": thread_id,
            "turnId": turn_id,
            "projectRoot": str(project_root),
            "workdir": str(workdir),
            "model": args.model,
            "effort": args.effort,
            **({"fallbackFrom": resumed_from} if resumed_from else {}),
            **verify_thread_row(thread_id),
        }
        meta_path = Path(args.meta_file)
        output_path = Path(args.output_file)
        write_text_atomic(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")

        completed = client.wait_turn_complete()
        turn = completed.get("turn") or {}
        meta.update(verify_thread_row(thread_id))
        meta["status"] = turn.get("status")
        meta["error"] = turn.get("error")
        meta["durationMs"] = turn.get("durationMs")
        write_text_atomic(meta_path, json.dumps(meta, ensure_ascii=False, indent=2) + "\n")
        write_text_atomic(output_path, client.last_agent_message)
        print(json.dumps(meta, ensure_ascii=False))
        return 0 if turn.get("status") == "completed" else 1
    finally:
        try:
            if proc.stdin:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
