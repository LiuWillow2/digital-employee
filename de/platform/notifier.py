"""Notifier (DESIGN §10): terminal + local notification file + optional webhook (DE_WEBHOOK)."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path


class Notifier:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / "notifications.log"

    def send(self, task_id: str, reason: str, text: str, quiet: bool = False):
        rec = {"ts": time.time(), "task_id": task_id, "reason": reason, "text": text}
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if not quiet and os.environ.get("DE_QUIET") != "1":
            print(f"🔔 [{task_id[:8]}] {reason}: {text}", file=sys.stderr)
        hook = os.environ.get("DE_WEBHOOK")
        if hook:
            try:
                import httpx
                httpx.post(hook, json=rec, timeout=5)
            except Exception:
                pass
        return rec
