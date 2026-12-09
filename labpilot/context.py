from __future__ import annotations

import json
from pathlib import Path

from .domain import LabError, identifier


class Hooks:
    def __init__(self):
        self.callbacks = {}

    def on(self, event, callback):
        self.callbacks.setdefault(event, []).append(callback)

    def emit(self, event, **context):
        for callback in self.callbacks.get(event, []):
            callback(**context)


class Skills:
    def __init__(self):
        self.root = Path(__file__).with_name("skills")

    def catalog(self):
        return [{"name": p.stem, "summary": p.read_text(encoding="utf-8").splitlines()[0]}
                for p in sorted(self.root.glob("*.md"))]

    def load(self, name):
        identifier(name)
        path = self.root / (name + ".md")
        if not path.exists():
            raise LabError("unknown skill")
        return path.read_text(encoding="utf-8")


def compact(messages, archive_dir, max_chars=24000):
    """Persist large tool outputs, preserve tool-use/result IDs and message boundaries."""
    import hashlib
    archive_dir.mkdir(parents=True, exist_ok=True)
    result = json.loads(json.dumps(messages))
    for message in result:
        if not isinstance(message.get("content"), list):
            continue
        for block in message["content"]:
            if block.get("type") != "tool_result":
                continue
            content = block.get("content", "")
            if not isinstance(content, str):
                continue
            if len(content) > 1500:
                key = hashlib.sha256(content.encode("utf-8")).hexdigest()
                path = archive_dir / (key + ".txt")
                path.write_text(content, encoding="utf-8")
                block["content"] = content[:700] + f"\n[Full tool output: {path.name}]\n" + content[-300:]
    if len(json.dumps(result, ensure_ascii=False)) > max_chars:
        # Never silently discard tool pairs or task facts to make a request fit.
        raise LabError("context limit reached; start a new turn using persisted run state")
    return result
