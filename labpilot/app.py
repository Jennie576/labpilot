from __future__ import annotations

import json
import csv
import io
import math
import time
from pathlib import Path

from .context import Hooks, Skills
from .domain import ExperimentSpec, LabError, canonical, digest, file_hash, identifier, within
from .store import Store, uid
from .workspace import Workspaces, write_json


class LabPilot:
    def __init__(self, home: Path | str):
        self.home = Path(home).resolve()
        self.home.mkdir(parents=True, exist_ok=True)
        self.store = Store(self.home / "labpilot.sqlite3")
        self.workspaces = Workspaces(self.home)
        self.skills = Skills()
        self.hooks = Hooks()
        self.hooks.on("PreTask", self._permission)
        self.hooks.on("PostTask", self._audit_task)

    def _permission(self, task, run):
        if run["approved_hash"] != run["spec_hash"] or run["cancel_requested"]:
            raise LabError("task is not authorized by the approved plan")
        if digest(run["spec"]) != run["spec_hash"]:
            raise LabError("approved specification was modified")

    def _audit_task(self, task, result):
        self.store.event(task["run_id"], "hook.post_task", {"task_id": task["id"], "kind": task["kind"]})

    def _create_in(self, db, spec, approved=False):
        run_id, now, spec_hash = uid("run"), time.time(), digest(spec)
        db.execute("INSERT INTO runs(id,spec,spec_hash,state,created,updated,approved_hash) VALUES(?,?,?,?,?,?,?)",
                   (run_id, canonical(spec), spec_hash, "running" if approved else "awaiting_approval",
                    now, now, spec_hash if approved else None))

        def add(key, kind, payload, dependencies):
            task_id = uid("task")
            db.execute("INSERT INTO tasks(id,run_id,logical_key,kind,payload,dependencies,max_attempts) VALUES(?,?,?,?,?,?,?)",
                       (task_id, run_id, key, kind, canonical(payload), canonical(dependencies), spec["max_attempts"]))
            return task_id

        prep = add("prepare", "prepare", {}, [])
        verified = []
        for variant in spec["variants"]:
            for seed in spec["seeds"]:
                params = {k: spec[k] for k in ("epochs", "learning_rate", "regularization")}
                params.update(variant=variant, seed=seed)
                train = add(f"train:{variant}:{seed}", "train", params, [prep])
                verified.append(add(f"verify:{variant}:{seed}", "verify", {"training_task": train}, [train]))
        add("report", "report", {}, verified)
        self.store.event_in(db, run_id, "run.created", {"name": spec["name"], "approved": approved, "spec_hash": spec_hash})
        return run_id

    def create(self, raw=None):
        if isinstance(raw, dict) and raw.get("dataset_id"):
            datasets = self.store.rows("SELECT * FROM datasets WHERE id=?", (raw["dataset_id"],))
            if not datasets:
                raise LabError("dataset not found; import the CSV before creating a plan")
            raw = raw | {"samples": datasets[0]["samples"], "features": datasets[0]["features"]}
        spec = ExperimentSpec.parse(raw).dict()
        with self.store.transaction() as db:
            run_id = self._create_in(db, spec)
        return self.get(run_id)

    def import_dataset(self, name, text):
        if not isinstance(name, str) or not 1 <= len(name.strip()) <= 160:
            raise LabError("dataset name must have 1 to 160 characters")
        if not isinstance(text, str) or len(text.encode("utf-8")) > 2_000_000:
            raise LabError("CSV must be <= 2 MB")
        reader = csv.reader(io.StringIO(text.lstrip("\ufeff")))
        header = next(reader, [])
        if not 3 <= len(header) <= 17 or header[-1].strip().lower() != "label" or len(set(header)) != len(header):
            raise LabError("CSV needs 2 to 16 numeric feature columns and a final 'label' column")
        rows = []
        try:
            for line in reader:
                if not line:
                    continue
                if len(line) != len(header):
                    raise LabError("CSV row length mismatch")
                values = [float(value) for value in line]
                if any(not math.isfinite(value) or abs(value) > 1e6 for value in values):
                    raise LabError("CSV values must be finite and within +/- 1e6")
                if values[-1] not in (0.0, 1.0):
                    raise LabError("labels must be 0 or 1")
                rows.append(values[:-1] + [int(values[-1])])
                if len(rows) > 5000:
                    raise LabError("dataset must have 100 to 5000 rows")
        except (ValueError, csv.Error) as exc:
            raise LabError("CSV contains invalid numeric values") from exc
        if len(rows) < 100 or {row[-1] for row in rows} != {0, 1}:
            raise LabError("dataset needs 100 to 5000 rows and both binary classes")
        data = {"columns": header, "rows": rows}
        dataset_id = "dataset_" + digest(data)[:24]
        path = within(self.home / "datasets", dataset_id + ".json")
        if not path.exists():
            write_json(path, data)
        with self.store.transaction() as db:
            db.execute("INSERT OR IGNORE INTO datasets VALUES(?,?,?,?,?,?,?)",
                       (dataset_id, name, str(path.relative_to(self.home)), file_hash(path),
                        len(rows), len(header)-1, time.time()))
        return self.store.rows("SELECT * FROM datasets WHERE id=?", (dataset_id,))[0]

    def get(self, run_id):
        identifier(run_id)
        run = self.store.run(run_id)
        run["tasks"] = self.store.tasks(run_id)
        run["artifacts"] = self.store.rows("SELECT * FROM artifacts WHERE run_id=?", (run_id,))
        run["todo"] = [{"task": t["logical_key"], "state": t["state"]}
                       for t in run["tasks"] if t["state"] != "completed"][:12]
        return run

    def list_runs(self):
        return self.store.rows("SELECT id,state,created,updated,tokens,error FROM runs ORDER BY created DESC LIMIT 200")

    def approve(self, run_id, spec_hash):
        with self.store.transaction() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise LabError("run not found")
            if row["state"] != "awaiting_approval":
                raise LabError("only a pending plan can be approved")
            if spec_hash != row["spec_hash"] or digest(json.loads(row["spec"])) != spec_hash:
                raise LabError("approval must match the exact current specification hash")
            db.execute("UPDATE runs SET approved_hash=?,state='running',updated=? WHERE id=?",
                       (spec_hash, time.time(), run_id))
            self.store.event_in(db, run_id, "run.approved", {"spec_hash": spec_hash})
        return self.get(run_id)

    def cancel(self, run_id):
        with self.store.transaction() as db:
            row = db.execute("SELECT state FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise LabError("run not found")
            if row["state"] in ("completed", "failed", "cancelled"):
                return self.get(run_id)
            db.execute("UPDATE runs SET cancel_requested=1,state='cancelling',updated=? WHERE id=?",
                       (time.time(), run_id))
            db.execute("UPDATE tasks SET state='cancelled' WHERE run_id=? AND state='pending'", (run_id,))
            self.store.event_in(db, run_id, "run.cancel_requested", {})
        return self.get(run_id)

    def artifact(self, artifact_id):
        identifier(artifact_id)
        rows = self.store.rows("SELECT * FROM artifacts WHERE id=?", (artifact_id,))
        if not rows:
            raise LabError("artifact not found")
        row = rows[0]
        path = within(self.home, row["path"])
        if not path.is_file() or file_hash(path) != row["sha256"]:
            raise LabError("artifact integrity check failed")
        return row, path

    def record_artifacts(self, run_id, task_id, paths, task=None):
        records = []
        for path in paths:
            path = within(self.home, path)
            records.append((uid("artifact"), run_id, task_id, str(path.relative_to(self.home)),
                            file_hash(path), path.stat().st_size))
        with self.store.transaction() as db:
            if task is not None:
                owner = db.execute("SELECT state,owner,attempt FROM tasks WHERE id=?", (task_id,)).fetchone()
                if (not owner or owner["state"] != "running" or owner["owner"] != task["owner"]
                        or owner["attempt"] != task["attempt"]):
                    raise LabError("stale worker cannot register artifacts")
            for record in records:
                db.execute("INSERT OR IGNORE INTO artifacts VALUES(?,?,?,?,?,?)", record)
        return [r[0] for r in records]

    def resume(self, run_id, _goal_feedback=None):
        run = self.get(run_id)
        if _goal_feedback is None and run["state"] in ("running", "cancelling", "awaiting_approval"):
            raise LabError("wait for the current execution/approval before requesting resume")
        if _goal_feedback is not None and (
                run["state"] != "running" or run["cancel_requested"]
                or any(t["state"] != "completed" for t in run["tasks"])):
            raise LabError("goal feedback requires a quiescent completed task graph")
        invalid = {t["id"] for t in run["tasks"] if t["state"] != "completed"}
        for task in run["tasks"]:
            if task["state"] != "completed":
                continue
            for artifact in run["artifacts"]:
                if artifact["task_id"] == task["id"]:
                    try:
                        self.artifact(artifact["id"])
                    except LabError:
                        invalid.add(task["id"])
            for relative in (task["result"] or {}).get("files", []):
                if not within(self.home, relative).is_file():
                    invalid.add(task["id"])
        while True:
            extra = {t["id"] for t in run["tasks"] if set(t["dependencies"]) & invalid} - invalid
            if not extra:
                break
            invalid |= extra
        with self.store.transaction() as db:
            # Cross-process lifecycle check inside the write transaction.
            current = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if current["updated"] != run["updated"]:
                raise LabError("run changed while validating recovery; retry from current state")
            if _goal_feedback is not None:
                unfinished = db.execute("SELECT 1 FROM tasks WHERE run_id=? AND state!='completed' LIMIT 1", (run_id,)).fetchone()
                blocks = db.execute("SELECT COUNT(*) FROM events WHERE run_id=? AND kind='goal.blocked'", (run_id,)).fetchone()[0]
                if current["state"] != "running" or current["cancel_requested"] or unfinished or blocks >= 1:
                    raise LabError("goal repair is already active or exhausted")
                self.store.event_in(db, run_id, "goal.blocked", _goal_feedback)
            elif current["state"] in ("running", "cancelling", "awaiting_approval"):
                raise LabError("run is already active")
            for task in run["tasks"]:
                if task["id"] in invalid:
                    db.execute("UPDATE tasks SET state='pending',max_attempts=attempt+?,owner=NULL,lease_until=NULL,result=NULL,error=NULL WHERE id=?",
                               (run["spec"]["max_attempts"], task["id"]))
                    db.execute("DELETE FROM journal WHERE run_id=? AND key=?", (run_id, task["logical_key"]))
                    db.execute("DELETE FROM artifacts WHERE task_id=?", (task["id"],))
            db.execute("UPDATE runs SET state='running',cancel_requested=0,goal=NULL,error=NULL,updated=? WHERE id=?",
                       (time.time(), run_id))
            self.store.event_in(db, run_id, "run.resumed", {"rerun_tasks": len(invalid), "cached_tasks": len(run["tasks"]) - len(invalid)})
        return self.get(run_id)

    def schedule(self, run_id, interval_seconds):
        if type(interval_seconds) is not int or not 60 <= interval_seconds <= 2592000:
            raise LabError("interval_seconds must be 60 to 2592000")
        run = self.get(run_id)
        if run["approved_hash"] != run["spec_hash"]:
            raise LabError("only an approved specification can become a schedule")
        schedule_id, now = uid("schedule"), time.time()
        with self.store.transaction() as db:
            db.execute("INSERT INTO schedules VALUES(?,?,?,?,?,?)",
                       (schedule_id, run_id, interval_seconds, now + interval_seconds, 1, now))
            self.store.event_in(db, run_id, "schedule.created", {"schedule_id": schedule_id, "interval": interval_seconds})
        return {"id": schedule_id, "template_run_id": run_id, "interval_seconds": interval_seconds, "next_due": now + interval_seconds}

    def disable_schedule(self, schedule_id):
        with self.store.transaction() as db:
            if not db.execute("UPDATE schedules SET enabled=0 WHERE id=?", (schedule_id,)).rowcount:
                raise LabError("schedule not found")

    def fire_schedules(self, now=None):
        now = time.time() if now is None else now
        fired = []
        with self.store.transaction() as db:
            for schedule in db.execute("SELECT * FROM schedules WHERE enabled=1 AND next_due<=?", (now,)).fetchall():
                template = db.execute("SELECT * FROM runs WHERE id=?", (schedule["template_run_id"],)).fetchone()
                if template["approved_hash"] != template["spec_hash"]:
                    continue
                spec = json.loads(template["spec"])
                if digest(spec) != template["approved_hash"]:
                    continue
                run_id = self._create_in(db, spec, approved=True)
                db.execute("INSERT INTO schedule_fires VALUES(?,?,?)", (schedule["id"], schedule["next_due"], run_id))
                # Coalesce missed intervals. Do not launch an unbounded catch-up burst.
                due = schedule["next_due"] + (int((now - schedule["next_due"]) // schedule["interval_seconds"]) + 1) * schedule["interval_seconds"]
                db.execute("UPDATE schedules SET next_due=? WHERE id=?", (due, schedule["id"]))
                fired.append(run_id)
        return fired

    def export(self, run_id):
        run = self.get(run_id)
        path = self.workspaces.run_dir(run_id) / "manifest.json"
        write_json(path, {k: run[k] for k in ("id", "spec", "spec_hash", "state", "tokens", "goal", "tasks", "artifacts")})
        return path
