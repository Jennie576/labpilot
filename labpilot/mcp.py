"""MCP 2025-06-18 stdio transport. Real subprocess JSON-RPC, no SDK required."""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import threading
from pathlib import Path

from .domain import LabError
from .runtime import stop_process

PROTOCOL = "2025-06-18"


class StdioClient:
    def __init__(self, command, timeout=10):
        if not isinstance(command, list) or not command or any(not isinstance(v, str) for v in command):
            raise LabError("MCP command must be a nonempty array of executable and arguments")
        self.timeout, self.counter = timeout, 0
        self.responses, self.lock = queue.Queue(), threading.Lock()
        self.closed = False
        kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
                                        cwd=Path(__file__).resolve().parent.parent, bufsize=1, **kwargs)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        try:
            response = self.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {},
                                                   "clientInfo": {"name": "labpilot", "version": "0.1.0"}})
            if response.get("protocolVersion") != PROTOCOL:
                raise LabError("unsupported MCP protocol version")
            self.notify("notifications/initialized", {})
        except Exception:
            self.close()
            raise

    def _read(self):
        try:
            for line in self.process.stdout:
                if len(line) > 2_000_000:
                    raise ValueError("MCP response too large")
                self.responses.put(json.loads(line))
        except Exception as exc:
            self.responses.put(exc)
        finally:
            self.responses.put(EOFError("MCP server closed stdout"))

    def _write(self, value):
        if self.closed or self.process.poll() is not None:
            raise LabError("MCP connection is closed")
        self.process.stdin.write(json.dumps(value, ensure_ascii=False) + "\n")
        self.process.stdin.flush()

    def notify(self, method, params):
        self._write({"jsonrpc": "2.0", "method": method, "params": params})

    def request(self, method, params):
        import time
        with self.lock:
            self.counter += 1
            request_id = self.counter
            self._write({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
            deadline = time.monotonic() + self.timeout
            while True:
                try:
                    response = self.responses.get(timeout=max(0.01, deadline - time.monotonic()))
                except queue.Empty as exc:
                    self.close()
                    raise LabError(f"MCP {method} timed out") from exc
                if isinstance(response, Exception):
                    self.close()
                    raise LabError(f"MCP transport failed: {response}")
                if response.get("method") and "id" in response:
                    self._write({"jsonrpc": "2.0", "id": response["id"],
                                 "error": {"code": -32601, "message": "Client method not supported"}})
                if response.get("id") != request_id:
                    if time.monotonic() >= deadline:
                        self.close()
                        raise LabError(f"MCP {method} timed out")
                    continue
                if "error" in response:
                    raise LabError(f"MCP error: {response['error']}")
                if not isinstance(response.get("result"), dict):
                    raise LabError("MCP response result must be an object")
                return response["result"]

    def tools(self):
        result, cursor = [], None
        for _ in range(10):
            page = self.request("tools/list", {"cursor": cursor} if cursor else {})
            result.extend(page.get("tools", []))
            cursor = page.get("nextCursor")
            if not cursor:
                return result
        raise LabError("MCP tools pagination limit exceeded")

    def call(self, name, arguments):
        return self.request("tools/call", {"name": name, "arguments": arguments})

    def close(self):
        if self.closed:
            return
        self.closed = True
        try:
            self.process.stdin.close()
            self.process.wait(timeout=1)
        except (OSError, subprocess.TimeoutExpired):
            stop_process(self.process)
        if threading.current_thread() is not self.reader:
            self.reader.join(timeout=2)
        self.process.stdout.close()


class MCPPool:
    def __init__(self):
        self.clients, self.exposed = {}, {}

    def connect(self, name, command, allow_tools):
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,24}", name) or name in self.clients:
            raise LabError("invalid or duplicate MCP server name")
        if not isinstance(allow_tools, list) or any(not isinstance(v, str) for v in allow_tools):
            raise LabError("host allow_tools must be an array")
        client = StdioClient(command)
        pending = {}
        try:
            for tool in client.tools():
                original = tool["name"]
                if original not in allow_tools:
                    continue
                safe = re.sub(r"[^a-zA-Z0-9_-]", "_", original)
                full = f"mcp__{name}__{safe}"
                if len(full) > 64 or full in self.exposed or full in pending:
                    raise LabError("MCP tool name collision or length violation")
                pending[full] = (client, original, tool)
        except Exception:
            client.close()
            raise
        self.clients[name] = client
        self.exposed.update(pending)
        return list(pending)

    def definitions(self):
        return [{"name": name, "description": item[2].get("description", ""),
                 "input_schema": item[2]["inputSchema"]} for name, item in self.exposed.items()]

    def call(self, name, args):
        if name not in self.exposed:
            raise LabError("MCP tool is not allowed by host configuration")
        client, original, _ = self.exposed[name]
        return client.call(original, args)

    def close(self):
        for client in self.clients.values():
            client.close()


def serve_mcp(app):
    """Local read-only experiment-record MCP server."""
    import sys
    initialized = False
    ready = False
    definitions = [
        {"name": "experiment_status", "description": "Read a persisted experiment run and tasks.",
         "inputSchema": {"type": "object", "properties": {"run_id": {"type": "string"}}, "required": ["run_id"]}},
        {"name": "list_artifacts", "description": "List registered artifacts for a run.",
         "inputSchema": {"type": "object", "properties": {"run_id": {"type": "string"}}, "required": ["run_id"]}},
    ]
    for line in sys.stdin:
        request = {}
        try:
            request = json.loads(line)
            method, params = request.get("method"), request.get("params", {})
            if method == "initialize":
                initialized = True
                value = {"protocolVersion": PROTOCOL, "capabilities": {"tools": {}},
                         "serverInfo": {"name": "labpilot-records", "version": "0.1.0"}}
            elif method == "notifications/initialized":
                if initialized:
                    ready = True
                continue
            elif method == "ping":
                value = {}
            elif not ready:
                raise LabError("MCP initialization is required")
            elif method == "tools/list":
                value = {"tools": definitions}
            elif method == "tools/call":
                args, name = params.get("arguments", {}), params.get("name")
                if name not in ("experiment_status", "list_artifacts"):
                    raise LabError("unknown MCP tool")
                run = app.get(args["run_id"])
                data = run if name == "experiment_status" else run["artifacts"]
                value = {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": False}
            else:
                raise LabError("unsupported MCP method")
            if "id" in request:
                print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": value}, ensure_ascii=False), flush=True)
        except Exception as exc:
            if isinstance(request, dict) and "id" in request:
                print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                                  "error": {"code": -32602, "message": str(exc)}}), flush=True)
