from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path

from .app import LabPilot
from .domain import LabError
from .runtime import Runtime


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2))


def main(argv=None):
    parser = argparse.ArgumentParser(description="LabPilot research experiment runtime")
    parser.add_argument("--home", type=Path, default=Path(".state"), help="SQLite and artifacts directory")
    commands = parser.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="Run the real CPU benchmark after explicit CLI approval")
    demo.add_argument("--no-worktrees", action="store_true")
    demo.add_argument("--workers", type=int, default=3)
    create = commands.add_parser("create", help="Create an experiment plan; it does not execute")
    create.add_argument("--spec", type=Path)
    commands.add_parser("list")
    dataset = commands.add_parser("import-data", help="Import numeric binary-classification CSV")
    dataset.add_argument("path", type=Path)
    dataset.add_argument("--name")
    commands.add_parser("datasets")
    for name in ("show", "approve", "cancel", "resume", "export"):
        commands.add_parser(name).add_argument("run_id")
    work = commands.add_parser("work", help="Execute approved runs until interrupted")
    work.add_argument("--workers", type=int, default=3)
    wait = commands.add_parser("wait")
    wait.add_argument("run_id")
    wait.add_argument("--timeout", type=int, default=180)
    serve = commands.add_parser("serve")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--workers", type=int, default=3)
    serve.add_argument("--mcp-config", type=Path)
    commands.add_parser("mcp-serve", help="Run the read-only MCP stdio server")
    mcp = commands.add_parser("mcp-check", help="Initialize a real MCP subprocess and list/call a tool")
    mcp.add_argument("--run-id")
    chat = commands.add_parser("chat", help="Ask the real model to inspect run evidence")
    chat.add_argument("run_id")
    chat.add_argument("prompt")
    schedule = commands.add_parser("schedule")
    schedule.add_argument("run_id")
    schedule.add_argument("--interval", type=int, default=86400)
    commands.add_parser("schedules")
    disable = commands.add_parser("disable-schedule")
    disable.add_argument("schedule_id")
    args = parser.parse_args(argv)
    try:
        app = LabPilot(args.home)
        if args.command == "demo":
            run = app.create({"use_worktrees": not args.no_worktrees})
            # Choosing the demo command explicitly authorizes this bounded, printed plan.
            print(f"Approving local demo: {run['id']} / {run['spec_hash']}")
            app.approve(run["id"], run["spec_hash"])
            runtime = Runtime(app, args.workers)
            try:
                final = runtime.wait(run["id"], 180)
            finally:
                runtime.close()
            emit({"id": final["id"], "state": final["state"], "goal": final["goal"],
                  "manifest": str(app.export(run["id"])), "error": final["error"]})
            return 0 if final["state"] == "completed" else 1
        if args.command == "create":
            emit(app.create(json.loads(args.spec.read_text(encoding="utf-8")) if args.spec else None))
        elif args.command == "import-data":
            emit(app.import_dataset(args.name or args.path.stem, args.path.read_text(encoding="utf-8-sig")))
        elif args.command == "datasets":
            emit(app.store.rows("SELECT * FROM datasets ORDER BY created DESC"))
        elif args.command == "list":
            emit(app.list_runs())
        elif args.command == "show":
            emit(app.get(args.run_id))
        elif args.command == "approve":
            run = app.get(args.run_id)
            emit(app.approve(args.run_id, run["spec_hash"]))
        elif args.command == "cancel":
            emit(app.cancel(args.run_id))
        elif args.command == "resume":
            emit(app.resume(args.run_id))
        elif args.command == "export":
            print(app.export(args.run_id))
        elif args.command == "wait":
            runtime = Runtime(app)
            try:
                run = runtime.wait(args.run_id, args.timeout)
                emit({"id": run["id"], "state": run["state"], "goal": run["goal"], "error": run["error"]})
                return 0 if run["state"] == "completed" else 1
            finally:
                runtime.close()
        elif args.command == "work":
            runtime = Runtime(app, args.workers).start()
            print("Workers running; Ctrl+C stops workers and preserves pending work.")
            try:
                while True:
                    runtime.stop_event.wait(1)
            except KeyboardInterrupt:
                pass
            finally:
                runtime.close()
        elif args.command == "serve":
            from .agent import Agent
            from .api import Server
            from .mcp import MCPPool
            pool = MCPPool()
            try:
                if args.mcp_config:
                    config = json.loads(args.mcp_config.read_text(encoding="utf-8"))
                    for name, entry in config.items():
                        pool.connect(name, entry["command"], entry.get("allow_tools", []))
                server = Server(app, args.port, args.workers, token=os.getenv("LABPILOT_HTTP_TOKEN"),
                                agent=Agent(app, mcp=pool))
                print(f"Console: http://127.0.0.1:{server.server_port}")
                print(f"API token: {server.token}", flush=True)
                try:
                    server.serve_forever()
                except KeyboardInterrupt:
                    pass
                finally:
                    server.server_close()
            finally:
                pool.close()
        elif args.command == "mcp-serve":
            from .mcp import serve_mcp
            serve_mcp(app)
        elif args.command == "mcp-check":
            from .mcp import StdioClient
            client = StdioClient([sys.executable, "-m", "labpilot", "--home", str(app.home), "mcp-serve"])
            try:
                emit(client.tools())
                if args.run_id:
                    emit(client.call("experiment_status", {"run_id": args.run_id}))
            finally:
                client.close()
        elif args.command == "chat":
            from .agent import Agent
            emit(Agent(app).ask(args.run_id, args.prompt))
        elif args.command == "schedule":
            emit(app.schedule(args.run_id, args.interval))
        elif args.command == "schedules":
            emit(app.store.rows("SELECT * FROM schedules ORDER BY created DESC"))
        elif args.command == "disable-schedule":
            app.disable_schedule(args.schedule_id)
            emit({"disabled": args.schedule_id})
        return 0
    except (LabError, OSError, ValueError) as exc:
        print(f"LabPilot: {exc}", file=sys.stderr)
        return 2
