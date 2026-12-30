"""Check the shipped module graph and exercise its routes against a private board."""
from contextlib import closing
from html.parser import HTMLParser
from http.client import HTTPConnection
import json
from pathlib import Path
import re
import shutil
import socket
import subprocess
import unittest
from unittest.mock import patch

from dashboard.server import CSP, Handler, MonitorServer
from dashboard.tests.test_data_service import BASE, Fixture, uid


STATIC = BASE / "dashboard/static"
MODULES = sorted((STATIC / "js").rglob("*.js"))
IMPORT = re.compile(r"""\b(?:import|export)\s*(?:[^'";]*?\bfrom\s*)?['"]([^'"]+)['"]""")
API = re.compile(r"""['"`](/api/[^'"`?\s]+)""")
EXTERNAL = re.compile(r"""https?://|(?:url\(\s*|['"`])//[\w.-]""", re.I)
UNSAFE = re.compile(r"""innerHTML|outerHTML|insertAdjacentHTML|\beval\s*\(|\bnew\s+Function\b|"""
                    r"""document\s*\.\s*write|\.on\w+\s*=|setAttribute\(\s*['"]on""", re.I)


class EntryPage(HTMLParser):
    def __init__(self):
        super().__init__()
        self.scripts = []
        self.inline = []
        self.resources = []
        self.ids = []

    def handle_starttag(self, tag, attrs):
        if tag == "script":
            self.scripts.append(sorted(attrs))
        for name, value in attrs:
            if name.startswith("on") or name == "style":
                self.inline.append(name)
            if name == "id":
                self.ids.append(value)
            if name in {"href", "src"} and not (value or "").startswith("#"):
                self.resources.append(value)

    def handle_data(self, data):
        if self.lasttag == "script" and data.strip():
            self.inline.append(data)


class FrontendContractTests(unittest.TestCase):
    def node_path(self):
        node = Path("/Applications/Codex.app/Contents/Resources/node")
        if not node.is_file():
            node = shutil.which("node")
        if not node:
            self.skipTest("Node.js unavailable")
        return node

    def test_syntax(self):
        node = self.node_path()
        for path in MODULES:
            with self.subTest(module=path.name):
                result = subprocess.run([node, "--check", path], cwd=BASE, capture_output=True, text=True, timeout=15)
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_host_heartbeat_and_agy_worker_rendering(self):
        script = """
import assert from 'node:assert/strict';
class Element {
  children = [];
  dataset = {};
  append(...items) { this.children.push(...items); }
  replaceChildren(...items) { this.children = items; }
  addEventListener() {}
  setAttribute() {}
  toString() { return this.children.join(' '); }
}
const nodes = new Map();
function find(selector) {
  if (!nodes.has(selector)) nodes.set(selector, new Element());
  return nodes.get(selector);
}
globalThis.document = {querySelector: find, createElement: () => new Element(), createElementNS: () => new Element()};
const {setHeartbeat, actorRow} = await import('./dashboard/static/js/views/header.js');
const {renderWorkers} = await import('./dashboard/static/js/views/workers.js');
Date.now = () => 0;
const agy = {heartbeat: '11:03:50', heartbeat_age_sec: 10, heartbeat_stale: false};
const codex = {heartbeat: '11:00:00', heartbeat_age_sec: 240, heartbeat_stale: true};
const hosts_status = {agy, codex};
setHeartbeat({...codex, hosts_status, enabled_hosts: ['codex', 'agy']});
assert.match(find('#heartbeat-time').textContent, /Codex.*11:00:00.*AGY.*11:03:50/);
assert.equal(find('#pulse-state').textContent, '心跳陈旧');
setHeartbeat({...agy, hosts_status: {codex: agy, agy: codex}, enabled_hosts: ['codex', 'agy'], heartbeat_stale: true});
assert.equal(find('#age').textContent, '240s');
setHeartbeat({...agy, hosts_status, enabled_hosts: ['agy']});
assert.doesNotMatch(find('#heartbeat-time').textContent, /Codex/);
assert.equal(find('#pulse-state').textContent, '运行正常');
assert.equal(find('#age').textContent, '10s');
assert.match(String(actorRow({host:'agy', state:'idle'}, '项目负责人')), /AGY 项目负责人/);

renderWorkers([{编号:'T-007', 角色:'agy', 状态:'运行中', 投递状态:'已派发', 工作区:'sample-dir',
                会话:'session-id', 工具次数:3, 用量:{输出:421, 含缓存总量:700}}]);
const panel = find('#workers');
for (const label of ['AGY 委托', '已派发', 'sample-dir', '3 次', '输出 Token', '421', '含缓存 700']) {
  assert.ok(String(panel).includes(label), label);
}
assert.doesNotMatch(String(panel), /PID|拦截/);
function findCopy(node) {
  return node.dataset?.copy === 'session-id' || node.children?.some(findCopy);
}
assert.ok(findCopy(panel));
"""
        result = subprocess.run([self.node_path(), "--input-type=module"], input=script, cwd=BASE,
                                capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_module_graph(self):
        graph = {}
        for path in MODULES:
            graph[path] = []
            for target in IMPORT.findall(path.read_text()):
                self.assertTrue(target.startswith(("./", "../")), (path, target))
                dependency = (path.parent / target).resolve()
                self.assertIn(dependency, MODULES, (path, target))
                graph[path].append(dependency)
        visited = set()

        def visit(path, trail):
            self.assertNotIn(path, trail, " -> ".join(p.name for p in (*trail, path)))
            if path in visited:
                return
            for child in graph[path]:
                visit(child, (*trail, path))
            visited.add(path)

        entry = STATIC / "js/app.js"
        self.assertIn(entry, graph)
        visit(entry, ())
        self.assertEqual(visited, set(MODULES), "Unreachable modules")

    def test_entry_and_asset_safety(self):
        markup = (STATIC / "index.html").read_text()
        self.assertNotRegex(markup, EXTERNAL)
        page = EntryPage()
        page.feed(markup)
        page.close()
        self.assertEqual(page.scripts, [[("src", "/js/app.js"), ("type", "module")]])
        self.assertEqual(page.inline, [])
        self.assertCountEqual(page.resources, ["/styles.css", "/js/app.js"])
        self.assertEqual(len(page.ids), len(set(page.ids)))
        self.assertTrue({"task-drawer", "analytics", "duration-gaps", "duration-channels"} <= set(page.ids))
        for path in [*MODULES, *STATIC.rglob("*.css")]:
            with self.subTest(asset=path.name):
                source = path.read_text()
                self.assertNotRegex(source, EXTERNAL)
                self.assertNotRegex(source, UNSAFE)


class FrontendHTTPTests(Fixture):
    def setUp(self):
        super().setUp()
        # Send real HTTP requests without requiring permission to bind a port.
        self.server = MonitorServer(("127.0.0.1", 0), self.service, STATIC, bind_and_activate=False)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown_event.set)
        self.enterContext(patch.object(Handler, "log_message"))

    def get(self, path):
        with closing(HTTPConnection("127.0.0.1")) as client:
            client.sock, peer = socket.socketpair()
            client.sock.settimeout(5)
            self.server.process_request(peer, ("127.0.0.1", 0))
            client.request("GET", path, headers={"Connection": "close"})
            with client.getresponse() as response:
                self.assertEqual(response.status, 200, path)
                self.assertEqual(response.getheader("Content-Security-Policy"), CSP)
                if path == "/api/events":
                    self.assertEqual(response.headers.get_content_type(), "text/event-stream")
                    self.assertEqual(response.readline(), b"event: state\n")
                    line = response.readline()
                    self.assertTrue(line.startswith(b"data: "))
                    return json.loads(line[6:])
                body = response.read()
                if path.startswith("/api/"):
                    self.assertEqual(response.headers.get_content_type(), "application/json")
                    self.assertEqual(response.getheader("Cache-Control"), "no-store")
                    return json.loads(body)
                return body

    def test_static_files_and_csp(self):
        directives = {key: values for key, *values in (part.split() for part in CSP.split(";"))}
        for key in ("default-src", "script-src", "style-src", "connect-src"):
            self.assertEqual(directives[key], ["'self'"])
        for key in ("object-src", "base-uri", "frame-ancestors"):
            self.assertEqual(directives[key], ["'none'"])
        self.assertEqual(self.get("/"), (STATIC / "index.html").read_bytes())
        for path in STATIC.rglob("*"):
            if path.is_file():
                with self.subTest(asset=path.name):
                    served = self.get("/" + path.relative_to(STATIC).as_posix())
                    self.assertTrue(served.strip())
                    self.assertEqual(served, path.read_bytes())

    def test_api_routes_and_payloads(self):
        routes = set()
        for module in MODULES:
            for path in API.findall(module.read_text()):
                routes.add(re.sub(r"\$\{[^}]+\}", "{}", path))
        cases = {
            "/api/overview": ("", {"counts", "alerts", "actors", "enabled_hosts", "hosts_status"}),
            "/api/running": ("?fresh=1", {"请求", "日志文件", "预算使用率"}),
            "/api/projects": ("", {"project_id", "open_issues", "plan_tasks"}),
            "/api/tasks": ("?scope=all", {"items", "total", "facets"}),
            "/api/tasks/{}": ("", {"record", "dispatches", "artifacts", "cli_commands", "rework",
                                   "active_duration_sec", "total_span_sec", "wait_gap_sec", "duration_summary"}),
            "/api/tasks/{}/changelog": ("?limit=30&offset=0", {"items", "total", "has_more"}),
            "/api/changelog": ("?key=T-002&action=update&limit=20&offset=0", {"items", "total", "has_more"}),
            "/api/cfuse/{}/logs": ("?filename=limits.json&tail_bytes=16384",
                                   {"parsed_json", "content", "total_bytes", "truncated", "mtime"}),
            "/api/analytics": ("", {"token_totals", "rework", "anomalies", "timeline",
                                    "by_role", "by_level", "by_round_type", "duration"}),
            "/api/events": ("", {"version", "transaction_pending", "running_count", "enabled_hosts", "hosts_status"}),
        }
        self.assertEqual(routes, set(cases))
        before = self.tree()
        for route, (query, fields) in cases.items():
            with self.subTest(route=route):
                path = route.format(uid(2) if "/cfuse/" in route else "T-002")
                data = self.get(path + query)
                row = data[0] if isinstance(data, list) else data
                self.assertTrue(fields <= row.keys(), fields - row.keys())
                if path.endswith("/changelog"):
                    self.assertEqual(set(row["items"][0]["diffs"][0]), {"field", "before", "after"})
                if route == "/api/tasks":
                    t2 = next(item for item in row["items"] if item["编号"] == "T-002")
                    self.assertTrue({"active_duration_sec", "total_span_sec", "wait_gap_sec"} <= t2.keys())
                if route == "/api/tasks/{}":
                    worker = row["dispatches"][0]["执行委托"]
                    self.assertIn("runner.log", worker["available_logs"])
                    self.assertIn("usage_summary", worker)
                    self.assertIn("duration_sec", worker)
                    self.assertIn("in_flight", worker)
                    self.assertIn("active_duration_sec", row["dispatches"][0])
                if route == "/api/analytics":
                    self.assertTrue({"measured_tasks", "total_active_sec", "total_span_sec",
                                     "by_channel", "top_wait_gaps"} <= row["duration"].keys())
        self.assertEqual(before, self.tree())
