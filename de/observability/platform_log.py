"""Structured platform log correlated with tasks by task_id / attempt / worker_id (DESIGN §12.6)."""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

_PATH: Path | None = None


def init(data_dir: str | Path):
    global _PATH
    p = Path(data_dir) / "logs"
    p.mkdir(parents=True, exist_ok=True)
    _PATH = p / "platform.log"


def log(event: str, **fields):
    if _PATH is None:
        return
    rec = {"ts": time.time(), "pid": os.getpid(), "event": event, **fields}
    with open(_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")


def read(data_dir: str | Path, task_id: str | None = None) -> list[dict]:
    p = Path(data_dir) / "logs" / "platform.log"
    if not p.exists():
        return []
    out = []
    for line in p.read_text(encoding="utf-8").splitlines():
        try:
            r = json.loads(line)
        except Exception:
            continue
        if task_id is None or r.get("task_id") == task_id:
            out.append(r)
    return out
