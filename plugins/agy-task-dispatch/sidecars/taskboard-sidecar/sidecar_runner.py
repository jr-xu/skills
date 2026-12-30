#!/usr/bin/env python3
"""Run AGY delivery and refresh on independent monotonic schedules."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
import logging
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time


def interval(value):
    seconds = float(value)
    if not math.isfinite(seconds) or seconds <= 0:
        raise argparse.ArgumentTypeError("expected a finite positive interval")
    return seconds


def refresh_once(scripts_dir, board_root):
    import board

    env = os.environ.copy()
    for key in ("CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID", "TASKBOARD_CFUSE_SESSION"):
        env.pop(key, None)
    env["TASKBOARD_ROOT"] = str(board_root)
    command = [sys.executable, "-B"]
    if board_root == board.LIVE:
        command.append(str(scripts_dir / "refresh.py"))
    else:
        command.extend(["-c", (
            "import os, sys; from pathlib import Path; "
            "sys.path.insert(0, sys.argv.pop(1)); import refresh; "
            "sys.exit(refresh.main(root=Path(os.environ['TASKBOARD_ROOT'])))"
        ), str(scripts_dir)])
    subprocess.run(command + ["refresh", "--host", "agy"], env=env, timeout=60, check=True)


def attempt(operation, *args):
    try:
        operation(*args)
    except Exception as exc:
        logging.error("%s failed (%s): %s", operation.__name__, type(exc).__name__, exc)


def run(args, stop):
    import board
    import agy

    root = args.board_root
    next_drain = next_refresh = time.monotonic()
    refresh = None
    with ThreadPoolExecutor(max_workers=1) as pool:
        while not stop.is_set():
            now = time.monotonic()
            drain_due = now >= next_drain
            refresh_due = now >= next_refresh
            if drain_due:
                next_drain = now + args.outbox_interval
            if refresh_due:
                next_refresh = now + args.refresh_interval
            try:
                enabled = board.host_config("agy", root)["enabled"]
            except Exception as exc:
                logging.error("AGY configuration unavailable: %s", exc)
                enabled = False
            if enabled:
                if drain_due:
                    attempt(agy.drain_outbox, root)
                if refresh_due and not stop.is_set() and (refresh is None or refresh.done()):
                    refresh = pool.submit(attempt, refresh_once, args.scripts_dir, root)
            elif drain_due:
                # Recheck immediately on re-enable, without waiting a full refresh period.
                next_refresh = min(next_refresh, next_drain)
            if args.once:
                return
            stop.wait(max(0, min(next_drain, next_refresh) - time.monotonic()))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scripts-dir", type=Path, default=os.environ.get(
        "TASKBOARD_SCRIPTS_DIR", Path.home() / ".codex/skills/codex-task-dispatch/scripts"))
    parser.add_argument("--board-root", type=Path, default=os.environ.get(
        "TASKBOARD_ROOT", Path.home() / "Library/Application Support/CodexTaskBoard"))
    parser.add_argument("--outbox-interval", type=interval, default=1.0)
    parser.add_argument("--refresh-interval", type=interval, default=15.0)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    args.board_root = args.board_root.expanduser().resolve()
    args.scripts_dir = args.scripts_dir.expanduser().resolve()
    logging.basicConfig(format="%(asctime)s %(levelname)s %(message)s", level=logging.INFO)
    stop = threading.Event()
    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, lambda *_: stop.set())
    args.board_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = args.board_root / ".agy_sidecar.lock"
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            logging.info("AGY sidecar already running")
            return
        os.fchmod(lock.fileno(), 0o600)
        sys.path.insert(0, str(args.scripts_dir))
        logging.info("AGY sidecar started")
        run(args, stop)
        logging.info("AGY sidecar stopped")


if __name__ == "__main__":
    main()
