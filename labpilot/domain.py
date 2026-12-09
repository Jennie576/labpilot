from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path


class LabError(Exception):
    """An expected validation, permission, or lifecycle error."""


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def digest(value) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            h.update(block)
    return h.hexdigest()


def within(root: Path, raw: str | Path) -> Path:
    root = root.resolve()
    path = (root / raw).resolve()
    if not path.is_relative_to(root):
        raise LabError("path is outside the workspace")
    return path


def identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,100}", value):
        raise LabError("invalid identifier")
    return value


def integer(value, name, low, high):
    if type(value) is not int or not low <= value <= high:
        raise LabError(f"{name} must be an integer in [{low}, {high}]")
    return value


@dataclass(frozen=True)
class ExperimentSpec:
    name: str = "Logistic regression reproducibility study"
    samples: int = 360
    features: int = 6
    dataset_seed: int = 1729
    seeds: list[int] = field(default_factory=lambda: [11, 23, 37])
    variants: list[str] = field(default_factory=lambda: ["baseline", "standardized", "no_regularization"])
    epochs: int = 24
    learning_rate: float = 0.08
    regularization: float = 0.03
    max_attempts: int = 2
    timeout_seconds: int = 120
    use_worktrees: bool = True
    token_budget: int = 30000
    dataset_id: str | None = None

    @classmethod
    def parse(cls, raw: dict | None = None):
        raw = {} if raw is None else raw
        if not isinstance(raw, dict):
            raise LabError("experiment specification must be an object")
        extra = set(raw) - set(cls.__dataclass_fields__)
        if extra:
            raise LabError(f"unknown specification fields: {', '.join(sorted(extra))}")
        spec = cls(**raw)
        if not isinstance(spec.name, str) or not 1 <= len(spec.name.strip()) <= 160:
            raise LabError("name must have 1 to 160 characters")
        integer(spec.samples, "samples", 100, 5000)
        integer(spec.features, "features", 2, 16)
        integer(spec.dataset_seed, "dataset_seed", 0, 2**31 - 1)
        integer(spec.epochs, "epochs", 1, 300)
        integer(spec.max_attempts, "max_attempts", 1, 5)
        integer(spec.timeout_seconds, "timeout_seconds", 2, 1800)
        integer(spec.token_budget, "token_budget", 1000, 2000000)
        if type(spec.use_worktrees) is not bool:
            raise LabError("use_worktrees must be boolean")
        if spec.dataset_id is not None:
            identifier(spec.dataset_id)
        for key in ("learning_rate", "regularization"):
            v = getattr(spec, key)
            if type(v) not in (int, float) or not math.isfinite(v) or not 0 <= v <= 1:
                raise LabError(f"{key} must be a finite number in [0, 1]")
        if spec.learning_rate == 0:
            raise LabError("learning_rate must be positive")
        if not isinstance(spec.seeds, list) or not 1 <= len(spec.seeds) <= 8:
            raise LabError("provide 1 to 8 distinct random seeds")
        for seed in spec.seeds:
            integer(seed, "seed", 0, 2**31 - 1)
        if len(set(spec.seeds)) != len(spec.seeds):
            raise LabError("random seeds must be distinct")
        allowed = {"baseline", "standardized", "no_regularization"}
        if not isinstance(spec.variants, list) or not spec.variants:
            raise LabError("variants must be a nonempty list")
        if any(not isinstance(v, str) or v not in allowed for v in spec.variants):
            raise LabError("unsupported experiment variant")
        if len(set(spec.variants)) != len(spec.variants):
            raise LabError("variants must be distinct")
        if "baseline" not in spec.variants:
            raise LabError("baseline is required for comparison")
        return spec

    def dict(self):
        return asdict(self)
