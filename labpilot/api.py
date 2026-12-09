from __future__ import annotations

import hmac
import json
import mimetypes
import secrets
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from .agent import Agent
from .domain import LabError, canonical
from .runtime import Runtime


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, app, port=8765, workers=3, token=None, agent=None):
        self.app = app
        self.token = token or secrets.token_urlsafe(32)
        self.agent = agent or Agent(app)
        self.runtime = Runtime(app, workers)
        super().__init__(("127.0.0.1", port), Handler)

    def server_close(self):
        self.runtime.close()
        super().server_close()

    def serve_forever(self, poll_interval=0.2):
        self.runtime.start()
        super().serve_forever(poll_interval=poll_interval)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass

    def send_bytes(self, status, data, content_type="application/json; charset=utf-8", headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self'; script-src 'self'; frame-ancestors 'none'")
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def json(self, value, status=200):
        self.send_bytes(status, canonical(value).encode("utf-8"))

    def body(self):
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise LabError("invalid content length") from exc
        if not 0 < length <= 2100000:
            raise LabError("JSON body is required and must be <= 2.1 MB")
        try:
            value = json.loads(self.rfile.read(length))
        except (ValueError, UnicodeError) as exc:
            raise LabError("invalid JSON body") from exc
        if not isinstance(value, dict):
            raise LabError("JSON body must be an object")
        return value

    def authorize(self):
        port = self.server.server_address[1]
        allowed = {f"127.0.0.1:{port}", f"localhost:{port}"}
        if self.headers.get("Host") not in allowed:
            raise PermissionError("invalid Host header")
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{host}" for host in allowed}:
            raise PermissionError("cross-origin requests are not allowed")
        supplied = self.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied, "Bearer " + self.server.token):
            raise PermissionError("Bearer token required")

    def route(self, method):
        parsed = urllib.parse.urlsplit(self.path)
        parts = [urllib.parse.unquote(p) for p in parsed.path.strip("/").split("/") if p]
        app = self.server.app
        if method == "GET" and parsed.path == "/health":
            return self.json({"status": "ok", "version": "0.1.0"})
        if method == "GET" and parsed.path in ("/", "/static/app.js", "/static/style.css"):
            name = {"/": "index.html", "/static/app.js": "app.js", "/static/style.css": "style.css"}[parsed.path]
            content_type = {"index.html": "text/html; charset=utf-8", "app.js": "text/javascript; charset=utf-8",
                            "style.css": "text/css; charset=utf-8"}[name]
            return self.send_bytes(200, (Path(__file__).with_name("static") / name).read_bytes(), content_type)
        self.authorize()
        if parts == ["api", "datasets"]:
            if method == "GET":
                return self.json({"datasets": app.store.rows("SELECT * FROM datasets ORDER BY created DESC")})
            if method == "POST":
                value = self.body()
                return self.json(app.import_dataset(value.get("name"), value.get("csv")), 201)
        if parts == ["api", "runs"]:
            if method == "GET":
                return self.json({"runs": app.list_runs()})
            if method == "POST":
                value = self.body()
                return self.json(app.create(value.get("spec", value)), 201)
        if parts == ["api", "skills"] and method == "GET":
            return self.json({"skills": app.skills.catalog()})
        if parts == ["api", "schedules"] and method == "GET":
            return self.json({"schedules": app.store.rows("SELECT * FROM schedules ORDER BY created DESC")})
        if len(parts) == 4 and parts[:2] == ["api", "schedules"] and parts[3] == "disable" and method == "POST":
            self.body()
            app.disable_schedule(parts[2])
            return self.json({"disabled": parts[2]})
        if len(parts) == 3 and parts[:2] == ["api", "artifacts"] and method == "GET":
            row, path = app.artifact(parts[2])
            return self.send_bytes(200, path.read_bytes(), "application/octet-stream",
                                   {"Content-Disposition": f'attachment; filename="artifact-{row["id"]}{path.suffix}"'})
        if len(parts) >= 3 and parts[:2] == ["api", "runs"]:
            run_id = parts[2]
            if len(parts) == 3 and method == "GET":
                return self.json(app.get(run_id))
            if len(parts) == 4:
                action = parts[3]
                if method == "GET" and action == "events":
                    app.get(run_id)
                    query = urllib.parse.parse_qs(parsed.query)
                    try:
                        after = max(0, int(query.get("after", ["0"])[0]))
                    except ValueError as exc:
                        raise LabError("invalid event cursor") from exc
                    return self.json({"events": app.store.events(run_id, after)})
                if method == "GET" and action == "stream":
                    query = urllib.parse.parse_qs(parsed.query)
                    try:
                        after = max(0, int(query.get("after", ["0"])[0]))
                    except ValueError as exc:
                        raise LabError("invalid event cursor") from exc
                    app.get(run_id)
                    return self.stream(run_id, after)
                if method == "GET" and action == "manifest":
                    path = app.export(run_id)
                    return self.send_bytes(200, path.read_bytes())
                if method == "POST":
                    value = self.body()
                    if action == "approve":
                        return self.json(app.approve(run_id, value.get("spec_hash")))
                    if action == "cancel":
                        return self.json(app.cancel(run_id))
                    if action == "resume":
                        return self.json(app.resume(run_id))
                    if action == "schedule":
                        return self.json(app.schedule(run_id, value.get("interval_seconds")), 201)
                    if action == "chat":
                        return self.json(self.server.agent.ask(run_id, value.get("prompt")))
        self.json({"error": "route not found"}, 404)

    def stream(self, run_id, after):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            events = self.server.app.store.events(run_id, after)
            for event in events:
                self.wfile.write(f"id: {event['seq']}\nevent: update\ndata: {canonical(event)}\n\n".encode("utf-8"))
                after = event["seq"]
            if not events:
                self.wfile.write(b": heartbeat\n\n")
            self.wfile.flush()
            state = self.server.app.store.run(run_id)["state"]
            if state in ("completed", "failed", "cancelled") and not events:
                break
            time.sleep(0.3)
        self.close_connection = True

    def dispatch(self, method):
        try:
            self.route(method)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True
        except PermissionError as exc:
            self.close_connection = True
            self.json({"error": str(exc)}, 401)
        except LabError as exc:
            self.json({"error": str(exc)}, 400)
        except (KeyError, ValueError, TypeError) as exc:
            self.json({"error": "invalid request: " + str(exc)}, 400)
        except Exception as exc:
            self.server.app.store.event(None, "http.error", {"error": type(exc).__name__})
            self.json({"error": "internal error; see runtime events"}, 500)

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")
