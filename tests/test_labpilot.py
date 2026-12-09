from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

from labpilot.agent import Agent, validate_args
from labpilot.api import Server
from labpilot.app import LabPilot
from labpilot.context import compact
from labpilot.domain import ExperimentSpec, LabError, canonical, file_hash, within
from labpilot.mcp import MCPPool, StdioClient
from labpilot.runtime import GoalGate, Runtime
from labpilot.workspace import generate_dataset, verify_metrics


class Base(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="labpilot-test-")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name)
        self.app = LabPilot(self.home)

    def create(self, **changes):
        return self.app.create({"samples": 100, "epochs": 3, "seeds": [11],
                                "variants": ["baseline", "standardized"], "use_worktrees": False, **changes})

    def approved(self, **changes):
        run = self.create(**changes)
        return self.app.approve(run["id"], run["spec_hash"])

    def execute(self, **changes):
        run = self.approved(**changes)
        runtime = Runtime(self.app, 2)
        try:
            final = runtime.wait(run["id"], 30)
        finally:
            runtime.close()
        self.assertEqual(final["state"], "completed", final["error"])
        return final


class ValidationTests(Base):
    def test_strict_spec(self):
        for value in ([], False, "text", {"epochs": True}, {"epochs": 0}, {"samples": 90000},
                      {"learning_rate": float("nan")}, {"features": -1}, {"seeds": [1, 1]},
                      {"variants": ["baseline", "../bad"]}, {"unknown": 1},
                      {"use_worktrees": 1}, {"variants": ["standardized"]}):
            with self.subTest(value=value), self.assertRaises(LabError):
                ExperimentSpec.parse(value)

    def test_path_boundary(self):
        with self.assertRaises(LabError):
            within(self.home, "../outside")
        self.assertEqual(within(self.home, "safe"), self.home / "safe")

    def test_symlink_boundary(self):
        link = self.home / "escape"
        try:
            link.symlink_to(self.home.parent, target_is_directory=True)
        except OSError:
            self.skipTest("symlink privilege unavailable")
        with self.assertRaises(LabError):
            within(self.home, "escape/outside")

    def test_deterministic_dataset(self):
        spec = ExperimentSpec.parse().dict()
        generate_dataset(spec, self.home / "a.json")
        generate_dataset(spec, self.home / "b.json")
        self.assertEqual(file_hash(self.home / "a.json"), file_hash(self.home / "b.json"))
        data = json.loads((self.home / "a.json").read_text())
        self.assertEqual(len(data["train"]) + len(data["test"]), spec["samples"])

    def test_tool_schema(self):
        schema = {"type": "object", "properties": {"n": {"type": "integer"}}, "required": ["n"]}
        for value in ({"n": True}, {"n": 1, "other": 2}, {}):
            with self.assertRaises(LabError):
                validate_args(schema, value)


class LifecycleTests(Base):
    def test_approval_required_and_hash_bound(self):
        run = self.create()
        self.assertIsNone(self.app.store.claim(run["id"], "worker"))
        with self.assertRaises(LabError):
            self.app.approve(run["id"], "wrong")
        self.app.approve(run["id"], run["spec_hash"])
        with self.assertRaises(LabError):
            self.app.approve(run["id"], run["spec_hash"])

    def test_atomic_claim_across_store_instances(self):
        run = self.approved()
        def claim(i):
            return LabPilot(self.home).store.claim(run["id"], str(i))
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            claimed = [t for t in pool.map(claim, range(8)) if t]
        self.assertEqual(len(claimed), 1)  # only prepare has no dependency

    def test_cross_process_claim(self):
        run = self.approved()
        program = ("import json,sys; from pathlib import Path; from labpilot.store import Store; "
                   "s=Store(Path(sys.argv[1])); t=s.claim(sys.argv[2],sys.argv[3]); print(json.dumps(t))")
        processes = [subprocess.Popen([sys.executable, "-c", program, str(self.app.store.path), run["id"], str(i)],
                                     stdout=subprocess.PIPE, text=True) for i in range(3)]
        values = [json.loads(p.communicate(timeout=15)[0]) for p in processes]
        self.assertEqual(sum(v is not None for v in values), 1)

    def test_lease_recovery_fences_old_attempt(self):
        run = self.approved()
        first = self.app.store.claim(run["id"], "old", -1)
        second = self.app.store.claim(run["id"], "new")
        self.assertEqual(second["id"], first["id"])
        self.assertFalse(self.app.store.finish(first, {"stale": True}))
        self.assertTrue(self.app.store.finish(second, {"fresh": True}))
        self.assertFalse(self.app.store.heartbeat(first))

    def test_stale_worker_cannot_publish_artifacts(self):
        run = self.approved()
        first = self.app.store.claim(run["id"], "old", -1)
        self.app.store.claim(run["id"], "new")
        evidence = self.home / "late.json"
        evidence.write_text("{}")
        with self.assertRaises(LabError):
            self.app.record_artifacts(run["id"], first["id"], [evidence], task=first)

    def test_retry_limit_and_dependency_failure(self):
        run = self.approved(max_attempts=1)
        task = self.app.store.claim(run["id"], "worker")
        self.app.store.finish(task, error="intentional failure")
        for _ in range(4):
            self.app.store.claim(run["id"], "worker")
        Runtime(self.app).tick()
        self.assertEqual(self.app.get(run["id"])["state"], "failed")

    def test_cancel_before_execution(self):
        run = self.approved()
        self.app.cancel(run["id"])
        Runtime(self.app).tick()
        self.assertEqual(self.app.get(run["id"])["state"], "cancelled")
        self.assertIsNone(self.app.store.claim(run["id"], "worker"))

    def test_resume_preserves_consumed_budget_and_attempt_history(self):
        run = self.approved(max_attempts=1)
        call = self.app.store.reserve_tokens(run["id"], 100)
        self.app.store.settle_tokens(call, 70)
        task = self.app.store.claim(run["id"], "worker")
        self.app.store.finish(task, error="simulated crash")
        for _ in range(4):
            self.app.store.claim(run["id"], "worker")
        Runtime(self.app).tick()
        restored = self.app.resume(run["id"])
        self.assertEqual(restored["tokens"], 70)
        first = restored["tasks"][0]
        self.assertEqual(first["attempt"], 1)
        self.assertEqual(first["max_attempts"], 2)

    def test_schedule_once_and_catchup_coalescing(self):
        run = self.approved()
        schedule = self.app.schedule(run["id"], 60)
        self.assertEqual(len(self.app.fire_schedules(schedule["next_due"] + 600)), 1)
        self.assertEqual(self.app.fire_schedules(schedule["next_due"] + 600), [])
        fires = self.app.store.rows("SELECT * FROM schedule_fires")
        scheduled = self.app.get(fires[0]["run_id"])
        self.assertEqual(scheduled["approved_hash"], run["spec_hash"])
        self.app.disable_schedule(schedule["id"])
        self.assertEqual(self.app.fire_schedules(schedule["next_due"] + 9999), [])

    def test_schedule_cannot_authorize_tampered_plan(self):
        run = self.approved()
        schedule = self.app.schedule(run["id"], 60)
        with self.app.store.transaction() as db:
            spec = run["spec"] | {"epochs": 40}
            db.execute("UPDATE runs SET spec=? WHERE id=?", (canonical(spec), run["id"]))
        self.assertEqual(self.app.fire_schedules(schedule["next_due"] + 1), [])

    def test_budget_reservation_is_atomic_and_settlement_idempotent(self):
        run = self.approved(token_budget=1000)
        def reserve(_):
            try:
                return self.app.store.reserve_tokens(run["id"], 600)
            except LabError:
                return None
        with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
            calls = [v for v in pool.map(reserve, range(3)) if v]
        self.assertEqual(len(calls), 1)
        self.app.store.settle_tokens(calls[0], 400)
        self.app.store.settle_tokens(calls[0], 400)
        final = self.app.get(run["id"])
        self.assertEqual((final["tokens"], final["reserved"]), (400, 0))

    def test_unknown_model_usage_is_charged_conservatively(self):
        run = self.approved()
        call = self.app.store.reserve_tokens(run["id"], 500)
        self.app.store.settle_tokens(call)
        self.assertEqual(self.app.get(run["id"])["tokens"], 500)


class ExecutionTests(Base):
    def test_real_training_verification_and_report(self):
        run = self.execute()
        self.assertTrue(run["goal"]["passed"])
        self.assertEqual(run["goal"]["verified_experiments"], 2)
        report = json.loads((self.app.workspaces.run_dir(run["id"]) / "report.json").read_text())
        self.assertEqual(len(report["experiments"]), 2)
        self.assertEqual(len(report["evidence"]), 2)
        for row in report["experiments"]:
            self.assertTrue(0 <= row["accuracy"] <= 1)
            self.assertEqual(row["test_samples"], 25)
        self.assertTrue(self.app.export(run["id"]).exists())

    def test_completed_resume_uses_cache(self):
        run = self.execute()
        attempts = [t["attempt"] for t in run["tasks"]]
        self.app.resume(run["id"])
        runtime = Runtime(self.app)
        try:
            final = runtime.wait(run["id"], 10)
        finally:
            runtime.close()
        self.assertEqual(final["state"], "completed")
        self.assertEqual(attempts, [t["attempt"] for t in final["tasks"]])

    def test_goal_feedback_repairs_missing_evidence_once(self):
        run = self.execute(variants=["baseline"])
        (self.app.workspaces.run_dir(run["id"]) / "report.md").write_text("corrupted")
        # Inject corruption immediately before final acceptance.
        with self.app.store.transaction() as db:
            db.execute("UPDATE runs SET state='running',goal=NULL WHERE id=?", (run["id"],))
        runtime = Runtime(self.app, 1)
        try:
            final = runtime.wait(run["id"], 20)
        finally:
            runtime.close()
        self.assertEqual(final["state"], "completed", final["error"])
        blocked = self.app.store.rows("SELECT * FROM events WHERE run_id=? AND kind='goal.blocked'", (run["id"],))
        self.assertEqual(len(blocked), 1)

    def test_old_goal_verdict_cannot_finish_new_generation(self):
        run = self.execute(variants=["baseline"])
        report = next(t for t in run["tasks"] if t["kind"] == "report")
        with self.app.store.transaction() as db:
            db.execute("UPDATE runs SET state='running' WHERE id=?", (run["id"],))
        app = self.app
        class ConcurrentGate:
            def evaluate(self, snapshot):
                with app.store.transaction() as db:
                    db.execute("UPDATE runs SET updated=? WHERE id=?", (time.time()+1, run["id"]))
                    db.execute("UPDATE tasks SET state='pending' WHERE id=?", (report["id"],))
                return {"passed": True, "issues": [], "verified_experiments": 1}
        runtime = Runtime(self.app)
        runtime.gate = ConcurrentGate()
        runtime.tick()
        final = self.app.get(run["id"])
        self.assertEqual(final["state"], "running")
        self.assertEqual(next(t for t in final["tasks"] if t["id"] == report["id"])["state"], "pending")

    def test_cancel_running_process_and_resume_checkpoint(self):
        run = self.approved(variants=["baseline"], samples=4000, epochs=200)
        task = next(t for t in run["tasks"] if t["kind"] == "train")
        runtime = Runtime(self.app, 1).start()
        checkpoint = self.app.workspaces.run_dir(run["id"]) / "attempts" / task["id"] / "1" / "checkpoint.json"
        try:
            deadline = time.monotonic() + 15
            while time.monotonic() < deadline and not checkpoint.exists():
                time.sleep(0.01)
            self.assertTrue(checkpoint.exists(), "training did not reach a checkpoint")
            self.app.cancel(run["id"])
            stopped = runtime.wait(run["id"], 15)
            self.assertEqual(stopped["state"], "cancelled")
        finally:
            runtime.close()
        self.app.resume(run["id"])
        runtime = Runtime(self.app, 1)
        try:
            final = runtime.wait(run["id"], 60)
        finally:
            runtime.close()
        self.assertEqual(final["state"], "completed", final["error"])
        resumed_task = next(t for t in final["tasks"] if t["id"] == task["id"])
        metrics = json.loads(within(self.home, resumed_task["result"]["metrics"]).read_text())
        self.assertGreater(metrics["resumed_from_epoch"], 0)
        self.assertEqual(resumed_task["attempt"], 2)

    def test_corrupt_artifact_rejected_and_repaired(self):
        run = self.execute()
        task = next(t for t in run["tasks"] if t["kind"] == "train")
        metrics = within(self.home, task["result"]["metrics"])
        metrics.write_text("{}")
        self.assertFalse(GoalGate(self.app).evaluate(self.app.get(run["id"]))["passed"])
        self.app.resume(run["id"])
        runtime = Runtime(self.app)
        try:
            final = runtime.wait(run["id"], 30)
        finally:
            runtime.close()
        self.assertEqual(final["state"], "completed", final["error"])
        after = next(t for t in final["tasks"] if t["id"] == task["id"])
        self.assertGreater(after["attempt"], task["attempt"])
        self.assertTrue(metrics.exists())  # historical attempt is preserved
        self.assertNotEqual(after["result"]["metrics"], task["result"]["metrics"])

    def test_metric_recomputation_detects_false_accuracy(self):
        run = self.execute(variants=["baseline"])
        task = next(t for t in run["tasks"] if t["kind"] == "train")
        result = task["result"]
        metrics = within(self.home, result["metrics"])
        row = json.loads(metrics.read_text())
        row["accuracy"] = 2.0
        metrics.write_text(json.dumps(row))
        with self.assertRaises(LabError):
            verify_metrics(self.app.workspaces.run_dir(run["id"]) / "dataset.json", metrics,
                           within(self.home, result["predictions"]), result["expected"])

    def test_checkpoint_resume_reproduces_result(self):
        run = self.execute(variants=["baseline"], epochs=5)
        task = next(t for t in run["tasks"] if t["kind"] == "train")
        config_path = within(self.home, task["result"]["files"][0])
        original = json.loads(within(self.home, task["result"]["metrics"]).read_text())
        output = self.home / "checkpoint-replay"
        output.mkdir()
        config = json.loads(config_path.read_text())
        config["checkpoint"] = str(config_path.parent / "checkpoint.json")
        new_config = output / "config.json"
        new_config.write_text(json.dumps(config))
        source = self.app.workspaces.code_dir(run, task) / "trainer.py"
        subprocess.run([sys.executable, str(source), str(new_config)], check=True, capture_output=True, timeout=15)
        replay = json.loads((output / "metrics.json").read_text())
        self.assertEqual(original["accuracy"], replay["accuracy"])
        self.assertEqual(replay["resumed_from_epoch"], 5)
        self.assertEqual(json.loads((output / "checkpoint.json").read_text())["epoch"], 5)

    def test_imported_csv_runs_real_experiment(self):
        text = "a,b,label\n" + "\n".join(f"{i/100},{(i%7)/7},{i%2}" for i in range(100))
        dataset = self.app.import_dataset("course-data", text)
        run = self.execute(dataset_id=dataset["id"], variants=["baseline"])
        self.assertEqual(run["spec"]["features"], 2)
        data = json.loads((self.app.workspaces.run_dir(run["id"]) / "dataset.json").read_text())
        self.assertEqual(data["source"], dataset["id"])

    def test_invalid_csv_and_dataset_integrity(self):
        with self.assertRaises(LabError):
            self.app.import_dataset("bad", "a,b,label\n1,nan,1")
        text = "a,b,label\n" + "\n".join(f"{i},{i+1},{i%2}" for i in range(100))
        dataset = self.app.import_dataset("data", text)
        within(self.home, dataset["path"]).write_text("{}")
        run = self.approved(dataset_id=dataset["id"], variants=["baseline"], max_attempts=1)
        runtime = Runtime(self.app)
        try:
            final = runtime.wait(run["id"], 15)
        finally:
            runtime.close()
        self.assertEqual(final["state"], "failed")
        self.assertIn("integrity", final["tasks"][0]["error"])

    @unittest.skipUnless(shutil.which("git"), "Git not installed")
    def test_real_git_worktree(self):
        run = self.execute(variants=["baseline"], use_worktrees=True)
        task = next(t for t in run["tasks"] if t["kind"] == "train")
        directory = self.app.workspaces.code_dir(run, task)
        self.assertTrue((directory / ".git").is_file())
        commit = subprocess.run(["git", "-C", str(directory), "rev-parse", "HEAD"],
                                capture_output=True, text=True, check=True).stdout.strip()
        prep = next(t for t in run["tasks"] if t["kind"] == "prepare")
        self.assertEqual(commit, prep["result"]["commit"])

    def test_memory_records_evidence_source(self):
        run = self.execute(variants=["baseline"])
        memories = self.app.store.recall(run["id"])
        self.assertEqual(memories[0]["source"], run["id"])


class AgentTests(Base):
    def test_real_tool_loop_contract_with_injected_test_provider(self):
        run = self.create()
        class Provider:
            count = 0
            def complete(self, system, messages, tools, max_tokens):
                self.count += 1
                if self.count == 1:
                    return {"content": [{"type": "tool_use", "id": "t1", "name": "get_run", "input": {}}],
                            "usage": {"input_tokens": 20, "output_tokens": 10}}
                assert messages[-1]["content"][0]["tool_use_id"] == "t1"
                return {"content": [{"type": "text", "text": "The plan needs approval."}],
                        "usage": {"input_tokens": 30, "output_tokens": 10}}
        answer = Agent(self.app, Provider()).ask(run["id"], "Check the plan")
        self.assertEqual(answer["turns"], 2)
        self.assertEqual(answer["tokens"], 70)
        self.assertEqual(self.app.get(run["id"])["state"], "awaiting_approval")

    def test_model_cannot_approve_or_execute_shell(self):
        run = self.create()
        class Provider:
            count = 0
            def complete(self, system, messages, tools, max_tokens):
                self.count += 1
                if self.count == 1:
                    return {"content": [{"type": "tool_use", "id": "bad", "name": "approve_run", "input": {}}],
                            "usage": {"input_tokens": 1, "output_tokens": 1}}
                assert messages[-1]["content"][0]["is_error"]
                return {"content": [{"type": "text", "text": "Approval is a user action."}],
                        "usage": {"input_tokens": 1, "output_tokens": 1}}
        Agent(self.app, Provider()).ask(run["id"], "start")
        self.assertEqual(self.app.get(run["id"])["state"], "awaiting_approval")

    def test_provider_error_preserves_uncertain_charge(self):
        run = self.create()
        class Broken:
            def complete(self, *_):
                raise LabError("connection lost")
        with self.assertRaises(LabError):
            Agent(self.app, Broken()).ask(run["id"], "check")
        state = self.app.get(run["id"])
        self.assertGreater(state["tokens"], 0)
        self.assertEqual(state["reserved"], 0)

    def test_fresh_subagent_context(self):
        run = self.create()
        class Provider:
            def complete(self, system, messages, tools, max_tokens):
                assert len(messages) == 1
                assert tools == []
                return {"content": [{"type": "text", "text": "No experiment has executed."}],
                        "usage": {"input_tokens": 2, "output_tokens": 2}}
        answer = Agent(self.app, Provider()).call_tool(run["id"], "delegate_analysis", {"question": "Check evidence"}, [])
        self.assertIn("No experiment", answer)

    def test_context_archives_large_output_without_breaking_pair(self):
        messages = [
            {"role": "assistant", "content": [{"type": "tool_use", "id": "a", "name": "read_artifact", "input": {}}]},
            {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "a", "content": "x" * 20000}]},
        ]
        output = compact(messages, self.home / "context")
        self.assertEqual(output[1]["content"][0]["tool_use_id"], "a")
        self.assertEqual(len(list((self.home / "context").glob("*.txt"))), 1)
        self.assertLess(len(canonical(output)), 2000)
        self.assertEqual(len(messages[1]["content"][0]["content"]), 20000)

    def test_agent_artifact_scope(self):
        first, second = self.create(), self.create()
        path = self.home / "evidence.txt"
        path.write_text("private evidence")
        aid = self.app.record_artifacts(first["id"], None, [path])[0]
        with self.assertRaises(LabError):
            Agent(self.app).call_tool(second["id"], "read_artifact", {"artifact_id": aid}, [])


class MCPTests(Base):
    def command(self):
        return [sys.executable, "-m", "labpilot", "--home", str(self.home), "mcp-serve"]

    def test_real_stdio_initialization_discovery_and_call(self):
        run = self.create()
        client = StdioClient(self.command())
        try:
            self.assertEqual(len(client.tools()), 2)
            value = client.call("experiment_status", {"run_id": run["id"]})
            parsed = json.loads(value["content"][0]["text"])
            self.assertEqual(parsed["id"], run["id"])
        finally:
            client.close()
        self.assertIsNotNone(client.process.poll())

    def test_host_allowlist(self):
        pool = MCPPool()
        try:
            names = pool.connect("records", self.command(), ["list_artifacts"])
            self.assertEqual(names, ["mcp__records__list_artifacts"])
            with self.assertRaises(LabError):
                pool.call("mcp__records__experiment_status", {})
        finally:
            pool.close()

    def test_timeout_closes_connection(self):
        program = (
            "import sys,json,time; r=json.loads(sys.stdin.readline()); "
            "print(json.dumps({'jsonrpc':'2.0','id':r['id'],'result':{'protocolVersion':'2025-06-18'}}),flush=True); "
            "time.sleep(10)"
        )
        client = StdioClient([sys.executable, "-u", "-c", program], timeout=0.2)
        with self.assertRaises(LabError):
            client.tools()
        self.assertTrue(client.closed)


class APITests(Base):
    def setUp(self):
        super().setUp()
        self.server = Server(self.app, port=0, workers=1, token="test-token")
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.close_server)

    def close_server(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)

    def request(self, path, body=None, token="test-token", origin=None):
        headers = {"Authorization": "Bearer " + token, "Content-Type": "application/json"}
        if origin:
            headers["Origin"] = origin
        request = urllib.request.Request(self.base + path, headers=headers,
            data=json.dumps(body).encode() if body is not None else None)
        return urllib.request.urlopen(request, timeout=10)

    def test_health_and_console(self):
        with urllib.request.urlopen(self.base + "/health") as response:
            self.assertEqual(json.load(response)["status"], "ok")
        with urllib.request.urlopen(self.base + "/") as response:
            self.assertIn("LabPilot", response.read().decode())

    def test_auth_and_origin(self):
        for token, origin in (("wrong", None), ("test-token", "http://untrusted.invalid")):
            with self.assertRaises(urllib.error.HTTPError) as error:
                self.request("/api/runs", token=token, origin=origin)
            self.assertEqual(error.exception.code, 401)

    def test_create_approve_and_poll(self):
        spec = {"samples": 100, "epochs": 2, "seeds": [1], "variants": ["baseline"], "use_worktrees": False}
        with self.request("/api/runs", spec) as response:
            run = json.load(response)
        self.assertEqual(run["state"], "awaiting_approval")
        with self.request(f"/api/runs/{run['id']}/approve", {"spec_hash": run["spec_hash"]}) as response:
            self.assertEqual(json.load(response)["state"], "running")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with self.request(f"/api/runs/{run['id']}") as response:
                final = json.load(response)
            if final["state"] == "completed":
                break
            time.sleep(0.1)
        self.assertEqual(final["state"], "completed", final.get("error"))
        with self.request(f"/api/runs/{run['id']}/events?after=0") as response:
            self.assertTrue(json.load(response)["events"])
        aid = final["artifacts"][0]["id"]
        with self.request("/api/artifacts/" + aid) as response:
            self.assertTrue(response.read())

    def test_sse_has_persisted_event_ids(self):
        run = self.create()
        self.app.cancel(run["id"])
        Runtime(self.app).tick()
        with self.request(f"/api/runs/{run['id']}/stream") as response:
            data = response.read().decode()
        self.assertIn("event: update", data)
        self.assertIn("id: ", data)

    def test_invalid_request_is_client_error(self):
        with self.assertRaises(urllib.error.HTTPError) as error:
            self.request("/api/runs", {"epochs": "bad"})
        self.assertEqual(error.exception.code, 400)


if __name__ == "__main__":
    unittest.main()
