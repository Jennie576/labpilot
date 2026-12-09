from __future__ import annotations

import json
import math
import random
import shutil
import subprocess
import threading
import uuid
from pathlib import Path

from .domain import LabError, canonical, file_hash, within


def write_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_text(canonical(value), encoding="utf-8")
    temp.replace(path)


def generate_dataset(spec, path):
    rng = random.Random(spec["dataset_seed"])
    weights = [rng.gauss(0, 1) for _ in range(spec["features"])]
    rows = []
    for _ in range(spec["samples"]):
        latent = [rng.gauss(0, 1) for _ in weights]
        score = sum(a*b for a, b in zip(latent, weights)) + rng.gauss(0, 0.7)
        rows.append([v * (0.3 + j * 2) for j, v in enumerate(latent)] + [int(score > 0)])
    rng.shuffle(rows)
    split = int(len(rows) * 0.75)
    write_json(path, {"train": rows[:split], "test": rows[split:],
                     "dataset_seed": spec["dataset_seed"], "generator": "synthetic-linear-v1"})


class Workspaces:
    """Per-run repositories. Git worktrees separate working copies, not permissions."""
    def __init__(self, home):
        self.home = home
        self.lock = threading.Lock()

    def run_dir(self, run_id):
        return within(self.home / "runs", run_id)

    def git(self, base, *args):
        result = subprocess.run(["git", "-c", "user.name=LabPilot", "-c", "user.email=labpilot@localhost",
                                 "-c", "core.autocrlf=false", "-C", str(base), *args],
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=30)
        if result.returncode:
            raise LabError("git: " + result.stderr.strip()[:1000])
        return result.stdout.strip()

    def prepare(self, run, train_tasks):
        root = self.run_dir(run["id"])
        root.mkdir(parents=True, exist_ok=True)
        dataset = root / "dataset.json"
        if run["spec"].get("dataset_id"):
            # Imported source is immutable and checked before creating the fixed split.
            import sqlite3
            with sqlite3.connect(self.home / "labpilot.sqlite3") as db:
                row = db.execute("SELECT path,sha256 FROM datasets WHERE id=?", (run["spec"]["dataset_id"],)).fetchone()
            db.close()
            if not row:
                raise LabError("imported dataset is missing")
            source_data = within(self.home, row[0])
            if file_hash(source_data) != row[1]:
                raise LabError("imported dataset integrity check failed")
            data = json.loads(source_data.read_text(encoding="utf-8"))
            rows = data["rows"]
            random.Random(run["spec"]["dataset_seed"]).shuffle(rows)
            split = int(len(rows)*0.75)
            write_json(dataset, {"train": rows[:split], "test": rows[split:],
                                 "dataset_seed": run["spec"]["dataset_seed"], "source_hash": row[1],
                                 "source": run["spec"]["dataset_id"], "columns": data["columns"]})
        else:
            generate_dataset(run["spec"], dataset)
        base = root / "source"
        base.mkdir(exist_ok=True)
        source = Path(__file__).with_name("trainer.py")
        snapshot = base / "trainer.py"
        if snapshot.exists() and file_hash(snapshot) != file_hash(source):
            # Existing runs must keep their original executable snapshot.
            pass
        else:
            shutil.copy2(source, snapshot)
        write_json(base / "experiment.json", run["spec"])
        if run["spec"]["use_worktrees"]:
            if not shutil.which("git"):
                raise LabError("Git is required; install Git or set use_worktrees=false")
            self.git(base, "init")
            self.git(base, "add", "trainer.py", "experiment.json")
            changes = self.git(base, "status", "--porcelain")
            if changes:
                self.git(base, "commit", "-m", "Snapshot approved experiment")
            commit = self.git(base, "rev-parse", "HEAD")
            for task in train_tasks:
                target = root / "worktrees" / task["id"]
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    self.git(base, "worktree", "add", "--detach", str(target), commit)
        else:
            commit = None
        return {"dataset": str(dataset.relative_to(self.home)), "dataset_hash": file_hash(dataset),
                "code_hash": file_hash(snapshot), "commit": commit}

    def code_dir(self, run, task):
        root = self.run_dir(run["id"])
        return root / ("worktrees/" + task["id"] if run["spec"]["use_worktrees"] else "source")

    def attempt_dir(self, run_id, task):
        path = self.run_dir(run_id) / "attempts" / task["id"] / str(task["attempt"])
        path.mkdir(parents=True, exist_ok=True)
        return path


def verify_metrics(dataset_path, metrics_path, predictions_path, expected):
    dataset = json.loads(dataset_path.read_text(encoding="utf-8"))
    metrics = json.loads(metrics_path.read_text(encoding="utf-8"))
    output = json.loads(predictions_path.read_text(encoding="utf-8"))
    labels = [r[-1] for r in dataset["test"]]
    predictions, probabilities = output["predictions"], output["probabilities"]
    if not labels or len(predictions) != len(labels) or len(probabilities) != len(labels):
        raise LabError("prediction count does not match held-out dataset")
    if any(type(p) is not int or p not in (0, 1) for p in predictions):
        raise LabError("invalid class predictions")
    if any(type(p) not in (int, float) or not math.isfinite(p) or not 0 <= p <= 1 for p in probabilities):
        raise LabError("invalid probabilities")
    if predictions != [int(p >= 0.5) for p in probabilities]:
        raise LabError("probabilities disagree with predictions")
    accuracy = sum(a == b for a, b in zip(predictions, labels)) / len(labels)
    loss = -sum(y * math.log(max(p, 1e-12)) + (1-y) * math.log(max(1-p, 1e-12))
                for y, p in zip(labels, probabilities)) / len(labels)
    if not math.isclose(metrics["accuracy"], accuracy, abs_tol=1e-12) or not math.isclose(metrics["log_loss"], loss, abs_tol=1e-12):
        raise LabError("reported metrics disagree with independent evaluation")
    for key, value in expected.items():
        if metrics.get(key) != value:
            raise LabError(f"metric provenance mismatch: {key}")
    if metrics.get("dataset_hash") != file_hash(dataset_path):
        raise LabError("dataset hash mismatch")
    return metrics
