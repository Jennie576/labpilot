from __future__ import annotations

import concurrent.futures
import json
import math
import os
import platform
import signal
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

from .domain import LabError, digest, file_hash, within
from .store import uid
from .workspace import verify_metrics, write_json


class StopTask(LabError):
    pass


def stop_process(process):
    if process.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(["taskkill", "/PID", str(process.pid), "/T", "/F"],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            process.kill()
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=3)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=3)


class GoalGate:
    """Independent deterministic artifact verifier; negative results can still pass."""
    def __init__(self, app):
        self.app = app

    def evaluate(self, run):
        issues = []
        if any(t["state"] != "completed" for t in run["tasks"]):
            issues.append("not every required task completed")
        expected = len(run["spec"]["variants"]) * len(run["spec"]["seeds"])
        verified = [t for t in run["tasks"] if t["kind"] == "verify" and t["state"] == "completed"]
        if len(verified) != expected:
            issues.append("verified experiment matrix is incomplete")
        if not run["artifacts"]:
            issues.append("no registered artifacts")
        for artifact in run["artifacts"]:
            try:
                self.app.artifact(artifact["id"])
            except LabError:
                issues.append(f"artifact corrupted or missing: {artifact['path']}")
        dataset = self.app.workspaces.run_dir(run["id"]) / "dataset.json"
        # Recompute metrics again at the final gate rather than trusting worker prose.
        for task in verified:
            try:
                value = task["result"]
                verify_metrics(dataset, within(self.app.home, value["metrics"]),
                               within(self.app.home, value["predictions"]),
                               value["expected"])
            except (LabError, OSError, ValueError, KeyError, TypeError) as exc:
                issues.append(f"independent verification failed: {exc}")
        return {"passed": not issues, "issues": issues, "verified_experiments": len(verified),
                "expected_experiments": expected}


class Executor:
    def __init__(self, app, stop_event):
        self.app, self.stop_event = app, stop_event

    def execute(self, task):
        run = self.app.get(task["run_id"])
        self.app.hooks.emit("PreTask", task=task, run=run)
        heartbeat_stop = threading.Event()
        lease_lost = threading.Event()

        def heartbeat():
            while not heartbeat_stop.wait(2):
                if not self.app.store.heartbeat(task):
                    lease_lost.set()
                    break
        thread = threading.Thread(target=heartbeat, daemon=True)
        thread.start()
        try:
            result = getattr(self, task["kind"])(run, task, lease_lost)
            if lease_lost.is_set():
                raise StopTask("task ownership changed")
            self.app.hooks.emit("PostTask", task=task, result=result)
            return result
        finally:
            heartbeat_stop.set()
            thread.join(timeout=3)

    def prepare(self, run, task, _lost):
        result = self.app.workspaces.prepare(run, [t for t in run["tasks"] if t["kind"] == "train"])
        root = self.app.workspaces.run_dir(run["id"])
        environment = root / "environment.json"
        write_json(environment, {"python": sys.version, "platform": platform.platform(),
                                 "executable": sys.executable, "trainer_hash": result["code_hash"]})
        files = [root / "dataset.json", root / "source" / "trainer.py", environment]
        self.app.record_artifacts(run["id"], task["id"], files, task=task)
        return result | {"files": [str(p.relative_to(self.app.home)) for p in files]}

    def train(self, run, task, lost):
        root = self.app.workspaces.run_dir(run["id"])
        code = self.app.workspaces.code_dir(run, task)
        prep = next(t for t in run["tasks"] if t["kind"] == "prepare")["result"]
        if file_hash(code / "trainer.py") != prep["code_hash"] or file_hash(root / "dataset.json") != prep["dataset_hash"]:
            raise LabError("approved executable snapshot or dataset changed")
        output = self.app.workspaces.attempt_dir(run["id"], task)
        checkpoints = []
        for path in output.parent.glob("*/checkpoint.json"):
            try:
                saved = json.loads(path.read_text(encoding="utf-8"))
                if type(saved.get("epoch")) is int:
                    checkpoints.append((saved["epoch"], path))
            except (OSError, ValueError):
                continue
        checkpoint = str(max(checkpoints, key=lambda p: p[0])[1]) if checkpoints else None
        config = output / "config.json"
        write_json(config, {"dataset": str(root / "dataset.json"), "params": task["payload"], "checkpoint": checkpoint})
        log = output / "stdout.log"
        with log.open("w", encoding="utf-8") as stream:
            kwargs = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
            process = subprocess.Popen([sys.executable, "-u", str(code / "trainer.py"), str(config)],
                                       cwd=code, stdout=stream, stderr=subprocess.STDOUT, **kwargs)
            self.app.store.event(run["id"], "experiment.started",
                                 {"task_id": task["id"], "pid": process.pid, "attempt": task["attempt"]})
            deadline = time.monotonic() + run["spec"]["timeout_seconds"]
            try:
                while process.poll() is None:
                    current = self.app.store.run(run["id"])
                    if self.stop_event.is_set() or lost.is_set() or current["cancel_requested"]:
                        raise StopTask("execution stopped or cancelled")
                    if time.monotonic() >= deadline:
                        raise LabError("experiment execution timed out")
                    time.sleep(0.05)
            finally:
                stop_process(process)
        if process.returncode:
            raise LabError(f"experiment exited {process.returncode}; log={log.relative_to(self.app.home)}")
        files = [config, log, output / "metrics.json", output / "predictions.json", output / "checkpoint.json"]
        if any(not p.is_file() for p in files):
            raise LabError("experiment exited without required artifacts")
        self.app.record_artifacts(run["id"], task["id"], files, task=task)
        expected = {"variant": task["payload"]["variant"], "seed": task["payload"]["seed"],
                    "epochs": task["payload"]["epochs"], "code_hash": prep["code_hash"],
                    "config_hash": digest({"params": task["payload"], "dataset_hash": prep["dataset_hash"],
                                           "code_hash": prep["code_hash"]})}
        return {"metrics": str((output / "metrics.json").relative_to(self.app.home)),
                "predictions": str((output / "predictions.json").relative_to(self.app.home)),
                "expected": expected, "files": [str(p.relative_to(self.app.home)) for p in files]}

    def verify(self, run, task, _lost):
        training = next(t for t in run["tasks"] if t["id"] == task["payload"]["training_task"])
        result = training["result"]
        # A one-shot, isolated verifier receives only the evidence for one experiment.
        metrics = verify_metrics(self.app.workspaces.run_dir(run["id"]) / "dataset.json",
                                 within(self.app.home, result["metrics"]),
                                 within(self.app.home, result["predictions"]), result["expected"])
        self.app.store.event(run["id"], "subagent.verified", {"task_id": task["id"], "training_task": training["id"]})
        return result | {"verified_metrics": metrics}

    def report(self, run, task, _lost):
        rows = [t["result"]["verified_metrics"] for t in run["tasks"] if t["kind"] == "verify"]
        summaries = []
        for variant in run["spec"]["variants"]:
            selected = [r for r in rows if r["variant"] == variant]
            scores = [r["accuracy"] for r in selected]
            summaries.append({"variant": variant, "seeds": [r["seed"] for r in selected],
                              "mean_accuracy": statistics.mean(scores),
                              "sample_std_accuracy": statistics.stdev(scores) if len(scores) > 1 else None,
                              "mean_log_loss": statistics.mean(r["log_loss"] for r in selected)})
        root = self.app.workspaces.run_dir(run["id"])
        evidence = [{"task_id": t["id"], "logical_key": t["logical_key"], "result": t["result"]}
                    for t in run["tasks"] if t["kind"] == "verify"]
        report = root / "report.json"
        write_json(report, {"run_id": run["id"], "spec_hash": run["spec_hash"], "summaries": summaries,
                            "experiments": rows, "evidence": evidence,
                            "limitations": [("Imported binary CSV dataset." if run["spec"].get("dataset_id") else "Synthetic CPU dataset.") + " No claim of paper reproduction.",
                                           "Seeds vary initialization, not data split; not independent dataset replicates.",
                                           "No statistical significance claim; no test-set hyperparameter tuning."]})
        lines = [f"# {run['spec']['name']}", "", f"Run: {run['id']}", f"Specification: {run['spec_hash']}", "",
                 ("Imported CSV" if run["spec"].get("dataset_id") else "Synthetic dataset") + " / CPU logistic regression / fixed train-test split.", "",
                 "| Variant | Seeds | Mean accuracy | Sample SD | Mean log loss |",
                 "|---|---|---:|---:|---:|"]
        for row in summaries:
            sd = f"{row['sample_std_accuracy']:.6f}" if row["sample_std_accuracy"] is not None else "N/A"
            lines.append(f"| {row['variant']} | {row['seeds']} | {row['mean_accuracy']:.6f} | {sd} | {row['mean_log_loss']:.6f} |")
        lines += ["", "## Evidence", ""]
        for item in evidence:
            metrics = within(self.app.home, item["result"]["metrics"])
            relative = os.path.relpath(metrics, root).replace(os.sep, "/")
            lines.append(f"- {item['logical_key']} / {item['task_id']}: [metrics]({relative})")
        lines += ["", "## Limits", "", "These are real local CPU experiments on " + ("an imported CSV dataset." if run["spec"].get("dataset_id") else "synthetic data."),
                  "Different seeds share the same data split. No general superiority or significance is claimed."]
        markdown = root / "report.md"
        markdown.write_text("\n".join(lines) + "\n", encoding="utf-8")
        self.app.record_artifacts(run["id"], task["id"], [report, markdown], task=task)
        return {"files": [str(p.relative_to(self.app.home)) for p in (report, markdown)], "summaries": summaries}


class Runtime:
    def __init__(self, app, workers=3):
        if type(workers) is not int or not 1 <= workers <= 8:
            raise LabError("workers must be 1 to 8")
        self.app, self.workers = app, workers
        self.stop_event = threading.Event()
        self.threads = []
        self.executor = Executor(app, self.stop_event)
        self.gate = GoalGate(app)

    def start(self):
        if self.threads:
            return self
        for index in range(self.workers):
            thread = threading.Thread(target=self.worker, args=(f"teammate-{index}-{uid('worker')}",), daemon=True)
            thread.start()
            self.threads.append(thread)
        thread = threading.Thread(target=self.supervise, daemon=True)
        thread.start()
        self.threads.append(thread)
        return self

    def close(self):
        self.stop_event.set()
        for thread in self.threads:
            thread.join(timeout=40)
        self.threads.clear()

    def worker(self, owner):
        cursor = 0
        while not self.stop_event.is_set():
            claimed = False
            runs = self.app.store.rows("SELECT id FROM runs WHERE state='running' ORDER BY created")
            if runs:
                cursor %= len(runs)
                runs = runs[cursor:] + runs[:cursor]
                cursor += 1
            for row in runs:
                if self.stop_event.is_set():
                    break
                try:
                    task = self.app.store.claim(row["id"], owner)
                    if not task:
                        continue
                    claimed = True
                    try:
                        value = self.executor.execute(task)
                        self.app.store.finish(task, result=value)
                    except Exception as exc:
                        self.app.store.finish(task, error=f"{type(exc).__name__}: {exc}",
                                              cancelled=bool(self.app.store.run(row["id"])["cancel_requested"]))
                except Exception as exc:
                    self.app.store.event(row["id"], "worker.error", {"error": str(exc)})
            if not claimed:
                self.stop_event.wait(0.15)

    def tick(self):
        self.app.fire_schedules()
        runs = self.app.store.rows("SELECT id FROM runs WHERE state IN ('running','cancelling')")
        for row in runs:
            run = self.app.get(row["id"])
            for message in self.app.store.drain_mailbox(run["id"], "lead"):
                self.app.store.event(run["id"], "team.message", message)
            if run["cancel_requested"]:
                # If the original host died, expired tasks must not block cancellation forever.
                with self.app.store.transaction() as db:
                    db.execute("UPDATE tasks SET state='cancelled',owner=NULL WHERE run_id=? AND state='running' AND lease_until<?",
                               (run["id"], time.time()))
                run = self.app.get(run["id"])
            if any(t["state"] in ("pending", "running") for t in run["tasks"]):
                continue
            verdict = self.gate.evaluate(run)
            if (not verdict["passed"] and not run["cancel_requested"]
                    and all(t["state"] == "completed" for t in run["tasks"])):
                blocks = self.app.store.rows(
                    "SELECT COUNT(*) AS n FROM events WHERE run_id=? AND kind='goal.blocked'", (run["id"],))[0]["n"]
                if blocks < 1:
                    # Feed missing/corrupt evidence back through the same persisted workflow once.
                    self.app.resume(run["id"], _goal_feedback=verdict)
                    continue
            state = "cancelled" if run["cancel_requested"] else "completed" if verdict["passed"] else "failed"
            with self.app.store.transaction() as db:
                current = db.execute("SELECT cancel_requested FROM runs WHERE id=?", (run["id"],)).fetchone()
                if current["cancel_requested"]:
                    state = "cancelled"
                changed = db.execute(
                    "UPDATE runs SET state=?,goal=?,error=?,updated=? WHERE id=? AND updated=? AND state IN ('running','cancelling')",
                    (state, json.dumps(verdict), None if verdict["passed"] else "; ".join(verdict["issues"]),
                     time.time(), run["id"], run["updated"])).rowcount
                if changed:
                    self.app.store.event_in(db, run["id"], "goal.evaluated", verdict | {"state": state})
            if changed:
                self.app.store.remember("run:" + run["id"], json.dumps({
                    "name": run["spec"]["name"], "state": state, "goal": verdict,
                }, ensure_ascii=False), run["id"])

    def supervise(self):
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:
                self.app.store.event(None, "runtime.error", {"error": str(exc)})
            self.stop_event.wait(0.25)

    def wait(self, run_id, timeout=120):
        self.start()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            run = self.app.get(run_id)
            if run["state"] in ("completed", "failed", "cancelled", "awaiting_approval"):
                return run
            time.sleep(0.1)
        raise LabError("wait timed out; run remains persisted and can continue")
