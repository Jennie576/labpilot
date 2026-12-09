"""Standalone CPU experiment executable. No network or third-party packages."""
from __future__ import annotations

import hashlib
import json
import math
import os
import random
import sys
from pathlib import Path


def encode(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def hash_file(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def atomic_json(path, value):
    path = Path(path)
    temp = path.with_suffix(path.suffix + ".tmp")
    with temp.open("w", encoding="utf-8") as stream:
        stream.write(encode(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp, path)


def sigmoid(z):
    return 1 / (1 + math.exp(-max(-40, min(40, z))))


def train(config_path: Path):
    config = json.loads(config_path.read_text(encoding="utf-8"))
    data_path, output = Path(config["dataset"]), config_path.parent
    data = json.loads(data_path.read_text(encoding="utf-8"))
    params = config["params"]
    data_hash, code_hash = hash_file(data_path), hash_file(__file__)
    signature = hashlib.sha256(encode({
        "params": params, "dataset_hash": data_hash, "code_hash": code_hash,
    }).encode("utf-8")).hexdigest()
    rows = data["train"]
    d = len(rows[0]) - 1
    standardized = params["variant"] != "baseline"
    means = [sum(r[j] for r in rows) / len(rows) if standardized else 0 for j in range(d)]
    scales = [max(1e-9, math.sqrt(sum((r[j] - means[j]) ** 2 for r in rows) / len(rows)))
              if standardized else 1 for j in range(d)]

    def transform(source):
        return [([(r[j] - means[j]) / scales[j] for j in range(d)], r[-1]) for r in source]

    training, testing = transform(rows), transform(data["test"])
    rng = random.Random(params["seed"])
    weights, bias, start = [rng.gauss(0, 0.02) for _ in range(d)], 0.0, 0
    resume = config.get("checkpoint")
    if resume:
        saved = json.loads(Path(resume).read_text(encoding="utf-8"))
        if saved.get("signature") != signature:
            raise ValueError("checkpoint does not match data/code/configuration")
        if (type(saved.get("epoch")) is not int or not 0 <= saved["epoch"] <= params["epochs"]
                or len(saved.get("weights", [])) != d
                or any(type(v) not in (int, float) or not math.isfinite(v)
                       for v in saved["weights"] + [saved.get("bias")])):
            raise ValueError("invalid checkpoint")
        weights, bias, start = saved["weights"], saved["bias"], saved["epoch"]
    regularization = 0 if params["variant"] == "no_regularization" else params["regularization"]
    for epoch in range(start, params["epochs"]):
        grad, gb, loss = [0.0] * d, 0.0, 0.0
        for x, y in training:
            probability = sigmoid(sum(w * v for w, v in zip(weights, x)) + bias)
            error = probability - y
            for j in range(d):
                grad[j] += error * x[j]
            gb += error
            loss -= y * math.log(max(probability, 1e-12)) + (1 - y) * math.log(max(1 - probability, 1e-12))
        weights = [w - params["learning_rate"] * (g / len(training) + regularization * w)
                   for w, g in zip(weights, grad)]
        bias -= params["learning_rate"] * gb / len(training)
        # Each checkpoint belongs to one execution attempt. Old workers cannot overwrite a new attempt.
        atomic_json(output / "checkpoint.json", {
            "signature": signature, "epoch": epoch + 1, "weights": weights, "bias": bias,
        })
        print(encode({"epoch": epoch + 1, "training_loss": loss / len(training)}), flush=True)
    atomic_json(output / "checkpoint.json", {
        "signature": signature, "epoch": params["epochs"], "weights": weights, "bias": bias,
    })
    probabilities = [sigmoid(sum(w * v for w, v in zip(weights, x)) + bias) for x, _ in testing]
    predictions = [int(v >= 0.5) for v in probabilities]
    labels = [y for _, y in testing]
    accuracy = sum(a == b for a, b in zip(predictions, labels)) / len(labels)
    log_loss = -sum(y * math.log(max(p, 1e-12)) + (1-y) * math.log(max(1-p, 1e-12))
                    for y, p in zip(labels, probabilities)) / len(labels)
    atomic_json(output / "predictions.json", {"predictions": predictions, "probabilities": probabilities})
    atomic_json(output / "metrics.json", {
        "variant": params["variant"], "seed": params["seed"], "epochs": params["epochs"],
        "accuracy": accuracy, "log_loss": log_loss, "test_samples": len(labels),
        "dataset_hash": data_hash, "code_hash": code_hash, "config_hash": signature,
        "resumed_from_epoch": start,
    })


if __name__ == "__main__":
    train(Path(sys.argv[1]))
