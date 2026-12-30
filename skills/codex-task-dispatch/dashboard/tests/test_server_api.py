"""Use TCP on loopback, or connected socket pairs if sandbox policy denies bind."""
from contextlib import closing
from http.client import HTTPConnection
import json
import re
import select
import signal
import socket
import subprocess
import sys
from threading import Thread
import time
from unittest.mock import patch
from urllib.parse import urlencode
import warnings

from dashboard.server import CSP, Handler, MonitorServer, create_server
from dashboard.tests.test_data_service import BASE, Fixture, uid


class HTTPTests(Fixture):
    def setUp(self):
        super().setUp()
        self.access_log = patch.object(Handler, "log_message")
        self.access_log.start()
        self.addCleanup(self.access_log.stop)
        self.paired = False
        try:
            server = create_server("127.0.0.1", 0, self.root, self.home)
        except PermissionError as exc:
            warnings.warn(f"Loopback bind denied ({exc}), exercising HTTP over socketpair", stacklevel=1)
            self.paired = True
            server = MonitorServer(("127.0.0.1", 0), self.service, BASE / "dashboard/static",
                                   bind_and_activate=False)
        self.server = server
        self.addCleanup(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": .02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 1)
        self.addCleanup(server.shutdown)

    def connect(self):
        client = HTTPConnection(*self.server.server_address, timeout=5)
        if self.paired:
            client.sock, peer = socket.socketpair()
            client.sock.settimeout(5)
            self.server.process_request(peer, ("127.0.0.1", 0))
        self.addCleanup(client.close)
        return client

    def request(self, path, method="GET", expected=200):
        client = self.connect()
        client.request(method, path, headers={"Connection": "close"})
        with client.getresponse() as response:
            body = response.read()
            self.assertEqual(response.status, expected, (path, body[:200]))
            self.assertEqual(response.getheader("Content-Security-Policy"), CSP)
            self.assertEqual(response.getheader("Referrer-Policy"), "no-referrer")
            self.assertEqual(response.getheader("X-Content-Type-Options"), "nosniff")
            if path.startswith("/api/"):
                self.assertEqual(response.getheader("Cache-Control"), "no-store")
            if method == "HEAD":
                self.assertEqual(body, b"")
            if expected >= 400:
                self.assertIn("error", json.loads(body))
            return response.headers, body

    def test_every_rest_view(self):
        before = self.tree()
        queries = [
            ("/api/overview", lambda r: r["counts"]["total"], 7),
            ("/api/running?fresh=1", lambda r: r[0]["请求"], uid(2)),
            ("/api/tasks?" + urlencode(dict(project="T-001", status="进行中", page_size=1)), lambda r: r["total"], 1),
            ("/api/tasks?scope=all&sort=active_duration&order=desc", lambda r: "active_duration_sec" in r["items"][0], True),
            ("/api/tasks?scope=all&sort=total_span&order=desc", lambda r: "total_span_sec" in r["items"][0], True),
            ("/api/tasks?include_services=1", lambda r: r["total"], 5),
            ("/api/tasks/T-002", lambda r: r["record"]["名称"], "Render"),
            ("/api/tasks/T-002/changelog?limit=1", lambda r: r["has_more"], True),
            ("/api/projects", lambda r: r[0]["final_audit"]["warning"], "终验后交付"),
            (f"/api/cfuse/{uid(2)}/logs?filename=limits.json", lambda r: r["parsed_json"]["calls"], 5),
            ("/api/analytics", lambda r: r["token_totals"]["total_rounds"], 4),
            ("/api/changelog?key=T-005&action=add", lambda r: r["total"], 1),
        ]
        for path, field, expected in queries:
            with self.subTest(path=path):
                headers, body = self.request(path)
                self.assertEqual(headers["Content-Type"], "application/json; charset=utf-8")
                self.assertEqual(field(json.loads(body)), expected)
        self.assertEqual(before, self.tree())

    def test_method_errors_head_and_no_traceback(self):
        for path in ("/api/tasks?scope=unknown", "/api/tasks/T-1", "/api/tasks?page=bad",
                     "/api/running?fresh=no", "/api/cfuse/test/logs", "/api/changelog?key=T-1"):
            self.request(path, expected=400)
        for path in ("/api/tasks/T-999", "/api/tasks/T-999/changelog", "/api/unknown",
                     f"/api/cfuse/{uid(1)}/logs"):
            self.request(path, expected=404)
        for method in ("POST", "PATCH", "PUT", "DELETE", "OPTIONS", "TRACE", "BOGUS"):
            headers, _ = self.request("/api/tasks", method, 405)
            self.assertEqual(headers["Allow"], "GET, HEAD")
        for path in ("/", "/api/events", "/api/overview"):
            self.request(path, "HEAD")
        with patch.object(self.server.service, "get_overview", side_effect=RuntimeError("sensitive")):
            _, body = self.request("/api/overview", expected=500)
            self.assertNotIn(b"sensitive", body)
            self.assertNotIn(b"Traceback", body)

    def test_static_types_traversal_and_log_permissions(self):
        headers, body = self.request("/")
        self.assertIn(b"TaskBoard", body)
        module = b'<script type="module" src="/js/app.js"></script>'
        self.assertIn(module, body)
        self.assertNotRegex(body.replace(module, b"", 1), rb"(?i)<script\b")
        self.assertIn(b'<link rel="stylesheet" href="/styles.css">', body)
        modules = ("app", "api", "format", "views/header", "views/workers", "views/board", "views/projects",
                   "views/drawer", "views/analytics")
        assets = {"/styles.css": "text/css", **{f"/js/{name}.js": "text/javascript" for name in modules}}
        for path, mime in assets.items():
            with self.subTest(path=path):
                asset_headers, content = self.request(path)
                self.assertEqual(asset_headers["Content-Type"], mime + "; charset=utf-8")
                self.assertTrue(content.strip())
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.server.static_dir = self.export
        for name, mime in (("a.js", "text/javascript"), ("a.css", "text/css"),
                           ("a.svg", "image/svg+xml"), ("a.json", "application/json")):
            (self.export / name).write_text("ok")
            self.assertEqual(self.request("/" + name)[0]["Content-Type"], mime + "; charset=utf-8")
        (self.export / "link").symlink_to(self.root)
        (self.export / "file").symlink_to(self.root / "records.json")
        for path in ("/%2e%2e/state/records.json", "/../state/records.json", "/file", "/link/records.json",
                     "/..%2fstate/records.json", "/%5c..", f"/api/cfuse/{uid(2)}/logs?filename=request.json",
                     f"/api/cfuse/{uid(2)}/logs?filename=..%2frunner.log"):
            self.request(path, expected=403)
        self.request("/missing", expected=404)

    def test_events_initial_change_and_shutdown(self):
        client = self.connect()
        client.request("GET", "/api/events")
        with client.getresponse() as response:
            self.assertEqual(response.getheader("Content-Type"), "text/event-stream; charset=utf-8")
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            self.assertEqual(response.getheader("X-Accel-Buffering"), "no")
            self.assertEqual(response.getheader("Connection"), "keep-alive")

            def event():
                self.assertEqual(response.readline(), b"event: state\n")
                line = response.readline()
                self.assertTrue(line.startswith(b"data: "))
                self.assertEqual(response.readline(), b"\n")
                return json.loads(line[6:])

            first = event()
            self.assertEqual(first["running_count"], 1)
            self.assertTrue({"refresh_time", "heartbeat", "generated_at"} <= first.keys())
            self.assertFalse(first["transaction_pending"])
            (self.root / "pending.json").write_text("pending")
            second = event()
            self.assertNotEqual(first["version"], second["version"])
            self.assertTrue(second["transaction_pending"])
            start = time.monotonic()
            self.server.shutdown()
            self.assertEqual(response.readline(), b"")
            self.assertLess(time.monotonic() - start, 1)

    def test_keepalive_without_duplicate_state(self):
        # Accelerate only the stream clock. The first unchanged poll must not send a state.
        with patch("dashboard.server.time") as clock, patch.object(
                self.server.shutdown_event, "wait", side_effect=[False, False, True]) as wait:
            clock.monotonic.side_effect = [0, 2.5, 15, 15]
            client = self.connect()
            client.request("GET", "/api/events")
            with client.getresponse() as response:
                self.assertEqual(response.readline(), b"event: state\n")
                self.assertTrue(response.readline().startswith(b"data: "))
                self.assertEqual(response.readline(), b"\n")
                self.assertEqual(response.readline(), b": keepalive\n")
                self.assertEqual(response.readline(), b"\n")
                self.assertEqual(wait.call_args_list[0].kwargs, {"timeout": 2.5})

    def test_cli_signal_while_streaming(self):
        # Exercise the actual signal handlers in a child. In restricted sandboxes,
        # pass the connected socket to the same request handler without binding.
        for sig in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=sig):
                self._interrupt_cli(sig)

    def _interrupt_cli(self, sig):
        command = [str(BASE / "dashboard/cli.py")]
        inherited = ()
        if self.paired:
            local, peer = socket.socketpair()
            self.addCleanup(local.close)
            self.addCleanup(peer.close)
            local.settimeout(3)
            inherited = (peer.fileno(),)
            command = [sys.executable, "-B", "-c", """
import socket, sys
from dashboard import cli, server
def connected(host, port, root, home):
    monitor = server.MonitorServer((host, port), server.TaskBoardDataService(root, home), None,
                                   bind_and_activate=False)
    monitor.process_request(socket.socket(fileno=int(sys.argv.pop(1))), (host, 0))
    return monitor
cli.create_server = connected
cli.main(sys.argv[2:])
""", str(peer.fileno())]
        command += ["--no-open", "--port", "0", "--root", str(self.root), "--home", str(self.home)]
        process = subprocess.Popen(command, cwd=BASE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   pass_fds=inherited, text=True)
        try:
            if self.paired:
                peer.close()
            self.assertTrue(select.select([process.stdout], [], [], 5)[0])
            line = process.stdout.readline()
            match = re.search(r"listening on http://127\.0\.0\.1:(\d+) \(read-only, root=", line)
            self.assertIsNotNone(match, line)
            with closing(HTTPConnection("127.0.0.1", int(match[1]), timeout=4)) as client:
                if self.paired:
                    client.sock = local
                client.request("GET", "/api/events")
                with client.getresponse() as response:
                    self.assertEqual(response.readline(), b"event: state\n")
                    self.assertTrue(response.readline().startswith(b"data: "))
                    self.assertEqual(response.readline(), b"\n")
                    start = time.monotonic()
                    process.send_signal(sig)
                    self.assertEqual(process.wait(timeout=1), 0)
                    self.assertEqual(response.readline(), b"")
                    self.assertLess(time.monotonic() - start, 1)
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=3)


class CLITests(Fixture):
    def test_link_and_argument_validation(self):
        link = self.home / "taskboard-ui"
        link.symlink_to(BASE / "dashboard/cli.py")
        self.assertEqual(link.stat().st_mode & 0o777, 0o755)
        for flag, value in (("--host", "0.0.0.0"), ("--host", "example.com"), ("--host", "::"),
                            ("--port", "-1"), ("--port", "65536"), ("--port", "abc")):
            with self.subTest(flag=flag, value=value):
                proc = subprocess.run([link, flag, value, "--no-open"], cwd=self.home, capture_output=True,
                                      timeout=5, text=True)
                self.assertEqual(proc.returncode, 2, proc.stderr)
                self.assertIn("argument " + flag, proc.stderr)
                self.assertNotIn("Traceback", proc.stderr)
