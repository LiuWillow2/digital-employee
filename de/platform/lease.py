"""Leases with a progress-aware heartbeat on an independent thread (DESIGN §5.4, §5.8, §5.9).

- The heartbeat thread is not starved by a blocked event loop.
- Each renewal reports heartbeat_seq (latest event seq) and the current operation, so the Watchdog
  can tell "alive" from "making progress".
- Self-fencing: if the last successful renewal is older than TTL - margin, the handle reports unsafe and
  the runner stops issuing new model/tool calls.
"""
from __future__ import annotations

import threading
import time

from ..observability import platform_log
from .store import Store


class LeaseHandle:
    def __init__(self, keeper: "LeaseKeeper", task_id: str, attempt: int):
        self.keeper, self.task_id, self.attempt = keeper, task_id, attempt
        self.last_ok = time.monotonic()
        self.lost = False
        self.seq: int | None = None
        self.op = "claimed"
        self.op_since = time.time()

    def safe(self) -> bool:
        return not self.lost and time.monotonic() - self.last_ok < self.keeper.ttl - self.keeper.margin

    def set_seq(self, seq: int):
        self.seq = seq

    def set_op(self, op: str):
        if op != self.op:
            self.op, self.op_since = op, time.time()


class LeaseKeeper:
    def __init__(self, store_path: str, worker_id: str, ttl: float = 60, every: float = 10, margin: float = 15):
        self.store = Store(store_path)  # own connection per thread via thread-local
        self.worker_id, self.ttl, self.every, self.margin = worker_id, ttl, every, margin
        self.handles: dict[str, LeaseHandle] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._paused = threading.Event()  # chaos testing: simulate a frozen heartbeat
        self._t = threading.Thread(target=self._loop, name=f"lease-{worker_id}", daemon=True)

    def start(self):
        self._t.start()

    def stop(self):
        self._stop.set()

    def add(self, task_id: str, attempt: int) -> LeaseHandle:
        h = LeaseHandle(self, task_id, attempt)
        with self._lock:
            self.handles[task_id] = h
        return h

    def remove(self, task_id: str):
        with self._lock:
            self.handles.pop(task_id, None)

    def renew_all(self):
        with self._lock:
            hs = list(self.handles.values())
        for h in hs:
            if h.lost:
                continue
            try:
                ok = self.store.renew(h.task_id, self.worker_id, h.attempt, self.ttl, h.seq, h.op, h.op_since)
            except Exception as e:  # DB unreachable: do not mark lost, but last_ok ages -> self-fencing
                platform_log.log("renew_error", task_id=h.task_id, worker_id=self.worker_id, error=repr(e))
                continue
            if ok:
                h.last_ok = time.monotonic()
            else:
                row = self.store.task(h.task_id)
                still = row and row["lease_owner"] == self.worker_id and row["attempt"] == h.attempt
                if not still:
                    h.lost = True
                    platform_log.log("lease_lost", task_id=h.task_id, attempt=h.attempt, worker_id=self.worker_id)

    def _loop(self):
        while not self._stop.wait(self.every):
            if not self._paused.is_set():
                self.renew_all()
