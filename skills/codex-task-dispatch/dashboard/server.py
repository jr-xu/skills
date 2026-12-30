"""Loopback HTTP interface for the read-only board."""
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import socket
import threading
import time
from urllib.parse import parse_qsl, unquote

from .data_service import TaskBoardDataService, open_regular


HOSTS = ("127.0.0.1", "localhost", "::1")
CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
TYPES = {".html": "text/html", ".css": "text/css", ".js": "text/javascript",
         ".svg": "image/svg+xml", ".json": "application/json"}


def _params(query, allowed):
    result = {}
    for name, value in parse_qsl(query, keep_blank_values=True, errors="strict", max_num_fields=32):
        if name not in allowed or name in result:
            raise ValueError("无效或重复的查询参数")
        if name in ("fresh", "include_services"):
            if value not in ("0", "1"):
                raise ValueError("布尔参数仅支持 0 或 1")
            value = value == "1"
        elif name in ("page", "page_size", "offset", "limit", "tail_bytes"):
            value = int(value)
        result[name] = value
    return result


def _json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8", "backslashreplace")


class MonitorServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, service, static_dir, *, bind_and_activate=True):
        self.service = service
        self.static_dir = static_dir
        self.shutdown_event = threading.Event()
        if address[0] == "::1":
            self.address_family = socket.AF_INET6
        super().__init__(address, Handler, bind_and_activate=bind_and_activate)

    def shutdown(self):
        self.shutdown_event.set()
        super().shutdown()

    def server_close(self):
        self.shutdown_event.set()
        super().server_close()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TaskBoard"

    def end_headers(self):
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP)
        if getattr(self, "_api", False) or getattr(self, "path", "").startswith("/api/"):
            self.send_header("Cache-Control", "no-store")
        super().end_headers()

    def _send(self, status, body, content_type="application/json; charset=utf-8"):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if status == 405:
            self.send_header("Allow", "GET, HEAD")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code, message=None, explain=None):
        # BaseHTTPRequestHandler routes every unsupported method through 501.
        self.close_connection = True
        code = 405 if code == 501 else code
        self._send(code, _json({"error": HTTPStatus(code).phrase}))

    def do_GET(self):
        self._api = False
        try:
            path, _, query = self.path.partition("?")
            parts = [unquote(p, errors="strict") for p in path.split("/")[1:]]
            self._api = parts[:1] == ["api"]
            if not path.startswith("/") or any(
                    p in (".", "..") or "/" in p or "\\" in p or "\0" in p for p in parts):
                raise PermissionError
            if self._api:
                if parts == ["api", "events"]:
                    return self._events()
                self._send(200, _json(self._route(parts[1:], query)))
            else:
                if parts == [""]:
                    parts = ["index.html"]
                with open_regular(self.server.static_dir, *parts) as stream:
                    body = stream.read()
                mime = TYPES.get(Path(parts[-1]).suffix.lower())
                self._send(200, body, mime + "; charset=utf-8" if mime else "application/octet-stream")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            self.close_connection = True
        except PermissionError:
            self.send_error(403)
        except KeyError:
            self.send_error(404)
        except ValueError:
            self.send_error(400)
        except Exception:
            self.send_error(500)

    do_HEAD = do_GET

    def _route(self, parts, query):
        service = self.server.service
        match parts:
            case ["overview"]:
                return service.get_overview()
            case ["running"]:
                return service.get_running(**_params(query, {"fresh"}))
            case ["tasks"]:
                fields = {"scope", "status", "acceptance", "receipt", "project", "policy", "q",
                          "sort", "order", "page", "page_size", "include_services"}
                return service.get_tasks(**_params(query, fields))
            case ["tasks", key]:
                return service.get_task_detail(key)
            case ["tasks", key, "changelog"]:
                return service.get_task_changelog(key, **_params(query, {"limit", "offset"}))
            case ["projects"]:
                return service.get_projects()
            case ["cfuse", request, "logs"]:
                return service.get_cfuse_log(request, **_params(query, {"filename", "tail_bytes"}))
            case ["analytics"]:
                return service.get_analytics()
            case ["changelog"]:
                return service.get_changelog(**_params(query, {"limit", "offset", "key", "action"}))
            case _:
                raise KeyError

    def _events(self):
        service = self.server.service
        stop = self.server.shutdown_event
        version = service.version_token()
        state = _json(service.event_state(version))
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Connection", "keep-alive")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        if self.command == "HEAD":
            return
        self.close_connection = True
        try:
            self._send_state(state)
            sent = time.monotonic()
            while not stop.wait(timeout=2.5):
                current = service.version_token()
                if current != version:
                    version = current
                    self._send_state(_json(service.event_state(version)))
                elif time.monotonic() - sent >= 15:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                else:
                    continue
                sent = time.monotonic()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            return
        except Exception as exc:
            # HTTP headers are already on the wire. End the stream so EventSource can retry.
            self.log_error("SSE interrupted (%s)", type(exc).__name__)

    def _send_state(self, state):
        self.wfile.write(b"event: state\ndata: " + state + b"\n\n")
        self.wfile.flush()


def create_server(host="127.0.0.1", port=8765, root=None, home=None, static_dir=None):
    if host not in HOSTS:
        raise ValueError("只允许回环地址")
    address = ("127.0.0.1" if host == "localhost" else host, port)
    directory = Path(static_dir) if static_dir is not None else Path(__file__).resolve().parent / "static"
    return MonitorServer(address, TaskBoardDataService(root, home), directory)
