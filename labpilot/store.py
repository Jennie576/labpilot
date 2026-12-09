from __future__ import annotations

import contextlib
import json
import sqlite3
import time
import uuid
from pathlib import Path

from .domain import LabError, canonical

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs(
 id TEXT PRIMARY KEY, spec TEXT NOT NULL, spec_hash TEXT NOT NULL,
 state TEXT NOT NULL, created REAL NOT NULL, updated REAL NOT NULL,
 approved_hash TEXT, cancel_requested INTEGER NOT NULL DEFAULT 0,
 tokens INTEGER NOT NULL DEFAULT 0, reserved INTEGER NOT NULL DEFAULT 0,
 goal TEXT, error TEXT);
CREATE TABLE IF NOT EXISTS tasks(
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
 logical_key TEXT NOT NULL, kind TEXT NOT NULL, payload TEXT NOT NULL,
 dependencies TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
 owner TEXT, lease_until REAL, attempt INTEGER NOT NULL DEFAULT 0,
 max_attempts INTEGER NOT NULL, result TEXT, error TEXT,
 UNIQUE(run_id,logical_key));
CREATE INDEX IF NOT EXISTS tasks_ready ON tasks(run_id,state);
CREATE TABLE IF NOT EXISTS events(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT, kind TEXT NOT NULL,
 data TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS artifacts(
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
 task_id TEXT, path TEXT NOT NULL, sha256 TEXT NOT NULL, size INTEGER NOT NULL,
 UNIQUE(run_id,path));
CREATE TABLE IF NOT EXISTS journal(
 run_id TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
 PRIMARY KEY(run_id,key));
CREATE TABLE IF NOT EXISTS mailboxes(
 seq INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, recipient TEXT NOT NULL,
 sender TEXT NOT NULL, body TEXT NOT NULL, consumed INTEGER NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS memories(
 key TEXT PRIMARY KEY, content TEXT NOT NULL, source TEXT NOT NULL, updated REAL NOT NULL);
CREATE TABLE IF NOT EXISTS schedules(
 id TEXT PRIMARY KEY, template_run_id TEXT NOT NULL REFERENCES runs(id),
 interval_seconds INTEGER NOT NULL, next_due REAL NOT NULL,
 enabled INTEGER NOT NULL DEFAULT 1, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS schedule_fires(
 schedule_id TEXT NOT NULL, due REAL NOT NULL, run_id TEXT NOT NULL REFERENCES runs(id),
 PRIMARY KEY(schedule_id,due));
CREATE TABLE IF NOT EXISTS llm_calls(
 id TEXT PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id),
 reserved INTEGER NOT NULL, actual INTEGER, state TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS datasets(
 id TEXT PRIMARY KEY, name TEXT NOT NULL, path TEXT NOT NULL, sha256 TEXT NOT NULL,
 samples INTEGER NOT NULL, features INTEGER NOT NULL, created REAL NOT NULL);
"""


def uid(prefix):
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


class Store:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.closing(self.connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)

    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA busy_timeout=15000")
        return db

    @contextlib.contextmanager
    def transaction(self):
        db = self.connect()
        try:
            db.execute("BEGIN IMMEDIATE")
            yield db
            db.commit()
        except BaseException:
            db.rollback()
            raise
        finally:
            db.close()

    @staticmethod
    def event_in(db, run_id, kind, data):
        db.execute("INSERT INTO events(run_id,kind,data,created) VALUES(?,?,?,?)",
                   (run_id, kind, canonical(data), time.time()))

    def event(self, run_id, kind, data):
        with self.transaction() as db:
            self.event_in(db, run_id, kind, data)

    def rows(self, sql, params=()):
        with contextlib.closing(self.connect()) as db:
            return [dict(r) for r in db.execute(sql, params).fetchall()]

    def run(self, run_id):
        rows = self.rows("SELECT * FROM runs WHERE id=?", (run_id,))
        if not rows:
            raise LabError("run not found")
        row = rows[0]
        row["spec"] = json.loads(row["spec"])
        row["goal"] = json.loads(row["goal"]) if row["goal"] else None
        return row

    def tasks(self, run_id):
        rows = self.rows("SELECT * FROM tasks WHERE run_id=? ORDER BY rowid", (run_id,))
        for row in rows:
            for key in ("payload", "dependencies", "result"):
                row[key] = json.loads(row[key]) if row[key] else None
        return rows

    def events(self, run_id, after=0, limit=200):
        rows = self.rows("SELECT * FROM events WHERE run_id=? AND seq>? ORDER BY seq LIMIT ?",
                         (run_id, after, limit))
        for row in rows:
            row["data"] = json.loads(row["data"])
        return rows

    def claim(self, run_id, owner, lease_seconds=12):
        now = time.time()
        with self.transaction() as db:
            run = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not run or run["state"] != "running" or run["cancel_requested"]:
                return None
            if run["approved_hash"] != run["spec_hash"]:
                raise LabError("approval no longer matches specification")
            # Recover only abandoned leases; active workers remain fenced by owner+attempt.
            expired = db.execute(
                "SELECT * FROM tasks WHERE run_id=? AND state='running' AND lease_until<?",
                (run_id, now)).fetchall()
            for row in expired:
                state = "pending" if row["attempt"] < row["max_attempts"] else "failed"
                db.execute("UPDATE tasks SET state=?,owner=NULL,lease_until=NULL,error=? WHERE id=?",
                           (state, "worker lease expired", row["id"]))
                self.event_in(db, run_id, "task.lease_expired", {"task_id": row["id"], "state": state})
            tasks = db.execute("SELECT * FROM tasks WHERE run_id=?", (run_id,)).fetchall()
            states = {r["id"]: r["state"] for r in tasks}
            for row in tasks:
                if row["state"] != "pending":
                    continue
                deps = json.loads(row["dependencies"])
                if any(states.get(d) in ("failed", "cancelled", "blocked") for d in deps):
                    db.execute("UPDATE tasks SET state='blocked',error='dependency failed' WHERE id=?", (row["id"],))
                    continue
                if not all(states.get(d) == "completed" for d in deps):
                    continue
                db.execute("UPDATE tasks SET state='running',owner=?,lease_until=?,attempt=attempt+1 WHERE id=?",
                           (owner, now + lease_seconds, row["id"]))
                task = dict(row)
                task.update(owner=owner, attempt=row["attempt"] + 1, state="running")
                task["payload"] = json.loads(task["payload"])
                self.event_in(db, run_id, "task.claimed",
                              {"task_id": row["id"], "owner": owner, "attempt": task["attempt"]})
                return task
        return None

    def heartbeat(self, task, lease_seconds=12):
        with self.transaction() as db:
            return db.execute(
                "UPDATE tasks SET lease_until=? WHERE id=? AND owner=? AND attempt=? AND state='running'",
                (time.time() + lease_seconds, task["id"], task["owner"], task["attempt"])).rowcount == 1

    def finish(self, task, result=None, error=None, cancelled=False):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM tasks WHERE id=?", (task["id"],)).fetchone()
            if not row or row["state"] != "running" or row["owner"] != task["owner"] or row["attempt"] != task["attempt"]:
                return False
            run = db.execute("SELECT cancel_requested FROM runs WHERE id=?", (task["run_id"],)).fetchone()
            cancelled = cancelled or bool(run["cancel_requested"])
            state = "cancelled" if cancelled else (
                "pending" if error and row["attempt"] < row["max_attempts"] else
                "failed" if error else "completed")
            db.execute("UPDATE tasks SET state=?,result=?,error=?,owner=NULL,lease_until=NULL WHERE id=?",
                       (state, canonical(result) if result is not None else None, error, task["id"]))
            if state == "completed":
                db.execute("INSERT OR REPLACE INTO journal(run_id,key,value) VALUES(?,?,?)",
                           (task["run_id"], task["logical_key"], canonical(result)))
            self.event_in(db, task["run_id"], f"task.{state}", {"task_id": task["id"], "error": error})
            db.execute("INSERT INTO mailboxes(run_id,recipient,sender,body) VALUES(?,?,?,?)",
                       (task["run_id"], "lead", task["owner"], canonical({"task_id": task["id"], "state": state})))
            return True

    def drain_mailbox(self, run_id, recipient):
        with self.transaction() as db:
            rows = db.execute("SELECT * FROM mailboxes WHERE run_id=? AND recipient=? AND consumed=0 ORDER BY seq",
                              (run_id, recipient)).fetchall()
            db.execute("UPDATE mailboxes SET consumed=1 WHERE run_id=? AND recipient=?",
                       (run_id, recipient))
            return [dict(r) | {"body": json.loads(r["body"])} for r in rows]

    def reserve_tokens(self, run_id, amount):
        call_id = uid("call")
        with self.transaction() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            if not row:
                raise LabError("run not found")
            budget = json.loads(row["spec"])["token_budget"]
            if amount <= 0 or row["tokens"] + row["reserved"] + amount > budget:
                raise LabError("model token budget exhausted")
            db.execute("UPDATE runs SET reserved=reserved+? WHERE id=?", (amount, run_id))
            db.execute("INSERT INTO llm_calls VALUES(?,?,?,?,?,?)",
                       (call_id, run_id, amount, None, "reserved", time.time()))
        return call_id

    def settle_tokens(self, call_id, actual=None):
        with self.transaction() as db:
            row = db.execute("SELECT * FROM llm_calls WHERE id=?", (call_id,)).fetchone()
            if not row or row["state"] != "reserved":
                return
            charge = row["reserved"] if actual is None else actual
            db.execute("UPDATE runs SET reserved=reserved-?,tokens=tokens+? WHERE id=?",
                       (row["reserved"], charge, row["run_id"]))
            db.execute("UPDATE llm_calls SET actual=?,state=? WHERE id=?",
                       (actual, "uncertain" if actual is None else "settled", call_id))

    def remember(self, key, content, source):
        with self.transaction() as db:
            db.execute("INSERT OR REPLACE INTO memories VALUES(?,?,?,?)",
                       (key, content, source, time.time()))

    def recall(self, query, limit=5):
        words = set(query.lower().split())
        rows = self.rows("SELECT * FROM memories ORDER BY updated DESC")
        ranked = sorted(rows, key=lambda r: sum(w in (r["key"] + r["content"]).lower() for w in words), reverse=True)
        return ranked[:limit]
