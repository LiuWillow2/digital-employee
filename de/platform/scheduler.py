"""Worker pool + scheduler housekeeping (DESIGN §5.4, §5.7–§5.10).

Every worker process runs:
  claim loop (admission control) | durable timers | control requests on un-leased tasks |
  watchdog (stuck tasks) | InfraHealth probes + batched wake-up | graceful shutdown on SIGTERM
Housekeeping is idempotent (conditional updates / CAS), so several workers can run it concurrently.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import time

from ..observability import platform_log
from .events import INPUT, ev, ulid
from .lease import LeaseKeeper
from .lifecycle import ACTIVE, DELIVERED, PAUSED, QUEUED, TERMINAL, WAITING, Rejected
from .store import Conflict


class Worker:
    def __init__(self, platform, worker_id: str | None = None, concurrency: int | None = None,
                 roles: set[str] | None = None):
        self.p = platform
        cfg = platform.cfg
        self.worker_id = worker_id or f"{socket.gethostname()}:{os.getpid()}:{ulid()[-4:]}"
        self.concurrency = concurrency or cfg["scheduler"]["concurrency"]
        self.roles = roles
        lc = cfg["lease"]
        self.ttl = lc["ttl_s"]
        self.keeper = LeaseKeeper(platform.store.path, self.worker_id, ttl=lc["ttl_s"], every=lc["renew_every_s"],
                                  margin=lc["safety_margin_s"])
        self.running: dict[str, asyncio.Task] = {}
        self.runners = {}
        self.stop_event = asyncio.Event()
        self.shutdown_deadline: float | None = None
        self.tasks_done = 0
        self._last_probe = 0.0
        platform_log.init(cfg["data_dir"])
        from ..runtime.commit import Committer
        self.committer = Committer(platform)
        self._register_probes()

    # ------------------------------------------------------------------ probes
    def _register_probes(self):
        async def probe_search():
            if os.environ.get("DE_MOCK_SEARCH_DOWN"):
                v = os.environ["DE_MOCK_SEARCH_DOWN"]
                if v == "1" or os.path.exists(v):
                    return False
            return await self.p.web.probe()  # direct provider call: a probe must bypass the open breaker

        async def probe_llm():
            if self.p.gateway.is_mock:
                return not os.environ.get("DE_MOCK_LLM_DOWN")
            from .llm.types import LLMRequest
            try:
                await self.p.gateway.provider.complete(LLMRequest(system="ping", messages=[{"role": "user", "content": "ping"}],
                                                                  max_tokens=1, model=self.p.cfg["llm"]["tiers"]["light"]))
                return True
            except Exception:
                return False
        self.p.infra.register_probe("search", probe_search)
        self.p.infra.register_probe("llm:", probe_llm)

    # ------------------------------------------------------------------ main loop
    async def run(self, until_idle: bool = False, wait_timers_s: float = 0, max_seconds: float | None = None,
                  only: set[str] | None = None):
        self.keeper.start()
        loop = asyncio.get_running_loop()
        try:
            loop.add_signal_handler(signal.SIGTERM, self.request_shutdown)
        except (NotImplementedError, RuntimeError):
            pass
        platform_log.log("worker_start", worker_id=self.worker_id, concurrency=self.concurrency)
        t_start = time.time()
        idle_rounds = 0
        try:
            while True:
                await self.housekeeping()
                if not self.stop_event.is_set():
                    self.fill_slots(only)
                self.reap()
                if self.stop_event.is_set():
                    await self.graceful_shutdown()
                    break
                if until_idle and not self.running:
                    if self.nothing_to_do(only, wait_timers_s):
                        idle_rounds += 1
                        if idle_rounds >= 2:
                            break
                    else:
                        idle_rounds = 0
                if max_seconds and time.time() - t_start > max_seconds:
                    self.request_shutdown()
                await asyncio.sleep(self.p.cfg["scheduler"]["poll_s"])
        finally:
            self.keeper.stop()
            platform_log.log("worker_exit", worker_id=self.worker_id, tasks_done=self.tasks_done)

    def request_shutdown(self):
        if not self.stop_event.is_set():
            platform_log.log("sigterm", worker_id=self.worker_id)
            self.shutdown_deadline = time.monotonic() + self.p.cfg["scheduler"]["shutdown_grace_s"]
            self.stop_event.set()

    def nothing_to_do(self, only, wait_timers_s) -> bool:
        now = time.time()
        q = "status IN ('QUEUED','ACTIVE') AND (lease_owner IS NULL OR lease_expires_at < ?)"
        rows = self.p.store.tasks(q, (now,))
        if only:
            rows = [r for r in rows if r["id"] in only or r["parent_id"] in only or self._descends(r, only)]
        if rows:
            return False
        # tasks leased by another (possibly dead) worker become claimable when that lease expires
        others = self.p.store.tasks("status IN ('QUEUED','ACTIVE') AND lease_owner IS NOT NULL AND lease_owner != ?",
                                    (self.worker_id,))
        if only:
            others = [r for r in others if r["id"] in only or self._descends(r, only)]
        if others:
            return False
        if wait_timers_s:
            r = self.p.store.conn.execute(
                "SELECT COUNT(*) c FROM timers WHERE fired_at IS NULL AND cancelled=0 AND due_at < ? "
                "AND purpose NOT IN ('acceptance_timeout','pause_expiry','infra_timeout','children_timeout')",
                (now + wait_timers_s,)).fetchone()
            if r["c"]:
                return False
        if self.p.store.tasks("control_requested IS NOT NULL AND status NOT IN ('CLOSED','FAILED','CANCELLED')"):
            return False
        return True

    def _descends(self, row, only) -> bool:
        pid = row.get("parent_id")
        depth = 0
        while pid and depth < 5:
            if pid in only:
                return True
            pr = self.p.store.task(pid)
            pid = pr and pr.get("parent_id")
            depth += 1
        return False

    def fill_slots(self, only=None):
        from ..runtime.loop import TaskRunner
        while len(self.running) < self.concurrency:
            got = self.p.store.claim(self.worker_id, self.ttl, roles=self.roles, exclude=set(self.running))
            if not got:
                return
            tid, attempt = got
            if only:
                row = self.p.store.task(tid)
                if tid not in only and not self._descends(row, only):
                    # not ours: give it back immediately
                    with self.p.store.tx() as tx:
                        tx.release_lease(tid, self.worker_id, attempt)
                        tx.conn.execute("UPDATE tasks SET attempt=attempt-1 WHERE id=?", (tid,))
                    return
            h = self.keeper.add(tid, attempt)
            runner = TaskRunner(self.p, tid, self.worker_id, attempt, lease=h, stop_event=self.stop_event)
            self.runners[tid] = runner
            self.running[tid] = asyncio.create_task(runner.run(), name=f"task-{tid}")
            platform_log.log("claim", task_id=tid, attempt=attempt, worker_id=self.worker_id)

    def reap(self):
        for tid, t in list(self.running.items()):
            if t.done():
                self.running.pop(tid)
                self.runners.pop(tid, None)
                self.keeper.remove(tid)
                self.tasks_done += 1
                if not t.cancelled() and t.exception() and self.p.cfg.get("raise_errors"):
                    raise t.exception()

    async def graceful_shutdown(self):
        """§5.9: stop claiming; let runners reach a boundary or the deadline; release leases (shutdown)."""
        while self.running and time.monotonic() < (self.shutdown_deadline or 0):
            self.reap()
            await asyncio.sleep(0.2)
        for tid, t in list(self.running.items()):
            r = self.runners.get(tid)
            if r is not None and r.in_external:
                continue  # never abandon an in-flight external side effect voluntarily
            t.cancel()
        await asyncio.gather(*self.running.values(), return_exceptions=True)
        for tid, t in list(self.running.items()):
            r = self.runners.get(tid)
            if r is None:
                continue
            try:
                r.release("shutdown")
            except Exception:
                pass
        self.reap()

    # ------------------------------------------------------------------ housekeeping
    async def housekeeping(self):
        try:
            self.fire_timers()
            self.apply_control_requests()
            self.watchdog()
            now = time.time()
            if now - self._last_probe > self.p.cfg["scheduler"]["infra_probe_every_s"] or self._infra_waiting():
                if now - self._last_probe > min(5.0, self.p.cfg["scheduler"]["infra_probe_every_s"]):
                    self._last_probe = now
                    await self.p.infra.probe_open()
                    self.wake_infra()
        except Exception as e:
            platform_log.log("housekeeping_error", worker_id=self.worker_id, error=repr(e))
            if self.p.cfg.get("raise_errors"):
                raise

    def _infra_waiting(self) -> bool:
        return bool(self.p.store.tasks("status='WAITING' AND wait_reason='infra'"))

    def fire_timers(self):
        now = time.time()
        rows = self.p.store.conn.execute(
            "SELECT * FROM timers WHERE fired_at IS NULL AND cancelled=0 AND due_at<=? ORDER BY due_at LIMIT 50",
            (now,)).fetchall()
        for t in rows:
            t = dict(t)
            row = self.p.store.task(t["task_id"])
            if not row:
                continue
            if row["status"] == PAUSED and t["purpose"] != "pause_expiry":
                continue  # fires on resume (§4.2.3)
            intent, pre = self._timer_intent(t, row)
            fired = ev("timer.fired", {"timer_id": t["id"], "purpose": t["purpose"]}, actor="system")
            try:
                with self.p.store.tx() as tx:
                    if not tx.fire_timer(t["id"]):
                        continue
                if intent is None:
                    continue
                self.committer.external(t["task_id"], intent, pre_events=[fired] + pre, actor="system:timer")
            except (Rejected, Conflict, KeyError) as e:
                platform_log.log("timer_skip", task_id=t["task_id"], purpose=t["purpose"], error=str(e))

    def _timer_intent(self, t: dict, row: dict):
        p, s, wr = t["purpose"], row["status"], row["wait_reason"]
        payload = json.loads(t["payload"] or "{}")
        if p == "ask_timeout" and s == WAITING and wr == "human":
            return {"kind": "wake", "why": "ask timeout"}, [
                ev("human.responded", {"answer": payload.get("default_action") or "按你的最佳判断继续",
                                       "by": "timeout"}, actor="system:timer")]
        if p == "approval_timeout" and s == WAITING and wr == "approval":
            return {"kind": "wake", "why": "approval timeout"}, [
                ev("human.responded", {"approved": False, "answer": "审批超时，视为拒绝", "by": "timeout"},
                   actor="system:timer")]
        if p == "wait_timer" and s == WAITING and wr == "timer":
            return {"kind": "wake", "why": "timer"}, []
        if p == "children_timeout" and s == WAITING and wr == "children":
            return {"kind": "wake", "why": "children timeout"}, []
        if p == "child_timeout" and s not in TERMINAL:
            return {"kind": "cancel", "reason": "child_timeout"}, []
        if p == "acceptance_timeout" and s == DELIVERED:
            return {"kind": "close", "reason": "acceptance_timeout"}, []
        if p == "pause_expiry" and s == PAUSED:
            return {"kind": "cancel", "reason": "pause_expired"}, []
        if p == "infra_timeout" and s == WAITING and wr == "infra":
            return {"kind": "fail", "reason": "infra_outage"}, []
        return None, []

    def apply_control_requests(self):
        now = time.time()
        for row in self.p.store.tasks("control_requested IS NOT NULL AND status NOT IN ('CLOSED','FAILED','CANCELLED') "
                                      "AND (lease_owner IS NULL OR lease_expires_at < ?)", (now,)):
            kind = row["control_requested"]
            try:
                self.committer.external(row["id"], {"kind": kind, "reason": "control request"}, actor="system:scheduler",
                                        allow_control_request=False)
            except (Rejected, Conflict) as e:
                with self.p.store.tx() as tx:
                    tx.update_task(row["id"], control_requested=None)
                platform_log.log("control_skip", task_id=row["id"], error=str(e))

    def watchdog(self):
        """§5.8: alive-but-not-progressing tasks get their lease revoked (attempt+1 fences the old worker)."""
        now = time.time()
        stuck_after = self.p.cfg["scheduler"]["stuck_after_s"]
        for row in self.p.store.tasks("lease_owner IS NOT NULL AND lease_expires_at > ? AND heartbeat_op_since < ?",
                                      (now, now - stuck_after)):
            with self.p.store.tx() as tx:
                cur = tx.conn.execute("UPDATE tasks SET attempt=attempt+1, lease_owner=NULL, lease_expires_at=NULL "
                                      "WHERE id=? AND lease_owner=? AND attempt=?",
                                      (row["id"], row["lease_owner"], row["attempt"]))
                if cur.rowcount != 1:
                    continue
                tx.append(row["id"], [ev("task.lease_released", {"attempt": row["attempt"], "reason": "revoked_by_watchdog",
                                                                 "op": row["heartbeat_op"],
                                                                 "op_age_s": round(now - (row["heartbeat_op_since"] or now))},
                                         actor="system:watchdog")], kind=INPUT)
            platform_log.log("lease_revoked", task_id=row["id"], attempt=row["attempt"], owner=row["lease_owner"],
                             op=row["heartbeat_op"])
            self.p.notifier.send(row["id"], "watchdog", f"任务卡在 {row['heartbeat_op']} 超过 {stuck_after}s，已撤销租约", quiet=True)

    def wake_infra(self):
        """§5.10: batched wake-up of WAITING(infra) tasks whose dependency recovered."""
        batch = self.p.cfg["scheduler"]["wake_batch"]
        woke = 0
        for row in self.p.store.tasks("status='WAITING' AND wait_reason='infra'"):
            lc = json.loads(row["lifecycle"] or "{}")
            dep = (lc.get("wait_detail") or {}).get("dependency") or ""
            deps = [d for d in dep.split(",") if d] or [dep]
            if not any(self.p.infra.allow(d) if d else True for d in deps):
                continue
            try:
                self.committer.external(row["id"], {"kind": "wake", "why": f"infra recovered: {dep}"},
                                        pre_events=[ev("infra.resumed", {"dependency": dep}, actor="system:infra")],
                                        actor="system:infra")
                woke += 1
            except (Rejected, Conflict):
                pass
            if woke >= batch:
                break
