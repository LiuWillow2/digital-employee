"""Platform-level circuit breakers (DESIGN §5.10).

One breaker per external dependency ("llm:<model>", "search:<provider>", "github", "disk").
State is shared across worker processes through the infra_breakers table.
- transient failures (5xx/timeout) open the breaker after N consecutive failures; half-open after cooldown
- infrastructure failures (auth/quota/disk) open it immediately and keep it open until a probe succeeds
"""
from __future__ import annotations

import time
from typing import Awaitable, Callable

from .store import Store

CLOSED, OPEN, HALF = "closed", "open", "half_open"


class InfraHealth:
    def __init__(self, store: Store, failures_to_open: int = 5, cooldown_s: float = 60):
        self.store = store
        self.failures_to_open = failures_to_open
        self.cooldown_s = cooldown_s
        self.probes: dict[str, Callable[[], Awaitable[bool]]] = {}

    def _row(self, dep: str) -> dict:
        r = self.store.conn.execute("SELECT * FROM infra_breakers WHERE dependency=?", (dep,)).fetchone()
        return dict(r) if r else {"dependency": dep, "state": CLOSED, "failures": 0, "opened_at": None,
                                  "last_error": None, "kind": None}

    def _save(self, row: dict):
        with self.store.tx() as tx:
            tx.conn.execute("INSERT OR REPLACE INTO infra_breakers VALUES(?,?,?,?,?,?)",
                            (row["dependency"], row["state"], row["failures"], row["opened_at"],
                             row["last_error"], time.time()))

    def state(self, dep: str) -> str:
        return self._row(dep)["state"]

    def allow(self, dep: str) -> bool:
        r = self._row(dep)
        if r["state"] == CLOSED:
            return True
        if r["state"] == OPEN and (r["last_error"] or "").startswith("transient") and \
                r["opened_at"] and time.time() - r["opened_at"] > self.cooldown_s:
            r["state"] = HALF
            self._save(r)
            return True
        return r["state"] == HALF

    def record_success(self, dep: str):
        r = self._row(dep)
        if r["state"] != CLOSED or r["failures"]:
            r.update(state=CLOSED, failures=0, opened_at=None)
            self._save(r)

    def record_failure(self, dep: str, *, infra: bool, message: str = "") -> bool:
        """Returns True when the breaker is (now) open."""
        r = self._row(dep)
        r["failures"] = (r["failures"] or 0) + 1
        if infra:
            r.update(state=OPEN, opened_at=time.time(), last_error=f"infra:{message[:200]}")
        elif r["state"] == HALF or r["failures"] >= self.failures_to_open:
            r.update(state=OPEN, opened_at=time.time(), last_error=f"transient:{message[:200]}")
        self._save(r)
        return r["state"] == OPEN

    def force(self, dep: str, state: str, message: str = "manual"):
        r = self._row(dep)
        r.update(state=state, opened_at=time.time() if state == OPEN else None,
                 failures=0 if state == CLOSED else r["failures"], last_error=f"infra:{message}")
        self._save(r)

    def open_dependencies(self) -> list[dict]:
        return [dict(r) for r in self.store.conn.execute("SELECT * FROM infra_breakers WHERE state!='closed'")]

    def register_probe(self, dep_prefix: str, fn: Callable[[], Awaitable[bool]]):
        self.probes[dep_prefix] = fn

    async def probe_open(self) -> list[str]:
        """Probe every open dependency; return the ones that recovered."""
        recovered = []
        for r in self.open_dependencies():
            dep = r["dependency"]
            fn = next((f for p, f in self.probes.items() if dep.startswith(p)), None)
            ok = False
            if fn is not None:
                try:
                    ok = await fn()
                except Exception:
                    ok = False
            elif r["state"] == OPEN and r["opened_at"] and time.time() - r["opened_at"] > self.cooldown_s \
                    and (r["last_error"] or "").startswith("transient"):
                ok = True
            if ok:
                self.record_success(dep)
                recovered.append(dep)
        return recovered
