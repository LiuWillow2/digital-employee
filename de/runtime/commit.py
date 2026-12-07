"""The single place where lifecycle transitions are committed (DESIGN §4.2, §5.1 step 7).

Used by the worker at the step boundary (execution kind, fenced) and by external writers on
un-leased tasks (input kind, CAS on tasks.version). Same-transaction side effects:
human requests + timeout timers, child creation, deliver -> close chain, outcome at terminal (I5),
cascading cancel of children (I6), notifying / waking the parent, lease release (I4).
"""
from __future__ import annotations

import json
import time

from ..platform.events import EXECUTION, INPUT, ev, ulid
from ..platform.lifecycle import (ACTIVE, DELIVERED, PAUSED, QUEUED, TERMINAL, WAITING, Lifecycle, Rejected,
                                  after_deliver, transition)
from ..platform.store import Conflict
from ..roles.loader import RoleDef, role_from_bundle
from .plugins import PluginRegistry
from .state import STATE_SCHEMA_VERSION, TaskState, fold, reduce

_LC_PARAMS = {"wait": ("reason", "detail"), "switch_mode": ("mode",), "deliver": ("degraded", "open_issues", "force"),
              "close": ("reason",), "fail": ("reason",), "cancel": ("reason",), "wake": ("reason",)}


def load_state(platform, task_id: str, use_snapshot: bool = True) -> TaskState:
    st = None
    after = 0
    if use_snapshot:
        snap = platform.store.load_snapshot(task_id)
        if snap and snap["state_schema_version"] == STATE_SCHEMA_VERSION:
            try:
                st = TaskState.from_json(snap["state"])
                after = snap["seq"]
            except Exception:
                st = None  # incompatible snapshot: drop it and rebuild from events (§4.4)
    return fold(platform.store.events(task_id, after_seq=after), st)


def load_role(platform, task_row: dict) -> RoleDef:
    return role_from_bundle(platform.blobs.get_json(task_row["role_blob"]))


def lease_is_held(row: dict, now: float) -> bool:
    return bool(row.get("lease_owner")) and (row.get("lease_expires_at") or 0) > now


class Committer:
    def __init__(self, platform):
        self.p = platform

    # ------------------------------------------------------------------ public API
    def apply(self, tx, task_id: str, state: TaskState, role: RoleDef, intent: dict, *, kind: str,
              fence: tuple[str, int] | None = None, step: int | None = None, caused_by: list[str] | None = None,
              actor: str = "system", pre_events: list | None = None, expect_version: int | None = None) -> list:
        """Apply one lifecycle intent. Raises Rejected for transitions not in the table."""
        lc = state.lifecycle
        spec = role.phase_spec
        k = intent["kind"]
        params = {p: intent[p] for p in _LC_PARAMS.get(k, ()) if p in intent}
        if k == "wait" and intent.get("reason") == "infra" and "detail" not in params:
            params["detail"] = {"dependency": intent.get("dependency")}
        new = transition(lc, k, spec, **params)
        events = list(pre_events or [])
        side_after = []
        reason = intent.get("why") or intent.get("reason") or k

        if k == "wait":
            events += self._wait_side_effects(tx, task_id, state, role, intent, step, caused_by)
        if k in ("wake", "resume", "cancel") or (lc.status == WAITING and new.status != WAITING):
            tx.cancel_timers(task_id, ["ask_timeout", "approval_timeout", "children_timeout", "wait_timer",
                                       "infra_timeout"] if k != "cancel" else None)
        if k == "resume" and new.status == WAITING:
            # timers that came due during the pause fire immediately (§4.2.3)
            pass
        if k == "pause":
            tx.schedule_timer("pause_" + ulid(), task_id, time.time() + self.p.cfg["scheduler"]["max_pause_s"],
                              "pause_expiry", {})
        if k == "resume":
            tx.cancel_timers(task_id, ["pause_expiry"])

        chain = [(lc, new, k)]
        if new.status == DELIVERED:
            art = state.artifacts.get(role.deliverable_path)
            events.append(ev("task.delivered", {"artifact": role.deliverable_path,
                                                "artifact_version": art["version"] if art else None,
                                                "degraded": new.degraded, "open_issues": new.open_issues},
                             actor=actor, step=step, caused_by=caused_by))
            closed = after_deliver(new, spec)
            if closed is not new:
                chain.append((new, closed, "close"))
                new = closed
            else:
                hours = role.acceptance.get("acceptance_timeout_hours", 72)
                tid = "acc_" + ulid()
                tx.schedule_timer(tid, task_id, time.time() + hours * 3600, "acceptance_timeout", {})
                events.append(ev("timer.scheduled", {"timer_id": tid, "due_at": time.time() + hours * 3600,
                                                     "purpose": "acceptance_timeout"}, actor="system", step=step))
                self.p.notifier.send(task_id, "delivered", f"交付物已就绪，等待验收（degraded={new.degraded}, "
                                                           f"open_issues={new.open_issues}）", quiet=True)

        for frm, to, why in chain:
            events.append(ev("task.status_changed", {"from": frm.to_dict(), "to": to.to_dict(), "intent": why,
                                                     "reason": reason, "label": f"{frm.label()} -> {to.label()}"},
                             actor=actor, step=step, caused_by=caused_by))

        if new.status in TERMINAL:
            tmp = state.clone()
            for e in events:
                reduce(tmp, e)
            outcome = self._outcome(tmp, role, new)
            events.append(ev("task.outcome", outcome, actor="system", step=step))
            side_after.append(("outcome", outcome))
            tx.cancel_timers(task_id)

        if new.status not in (ACTIVE, QUEUED) and kind == EXECUTION:
            events.append(ev("task.lease_released", {"attempt": fence[1] if fence else None,
                                                     "reason": "terminal" if new.status in TERMINAL else
                                                     new.status.lower()}, actor="system", step=step))

        if kind == INPUT:
            row = tx.task(task_id)
            if expect_version is not None and row["version"] != expect_version:
                raise Conflict(f"{task_id} version changed")
            if lease_is_held(row, time.time()) and k not in ("cancel_force",):
                raise Conflict(f"{task_id} is leased; write a control request instead")
        appended = tx.append(task_id, events, kind=kind, fence=fence)
        tx.set_lifecycle(task_id, new.to_dict(), clear_lease=new.status not in (ACTIVE, QUEUED))
        if k in ("pause", "cancel"):
            tx.update_task(task_id, control_requested=None)
        for e in appended:
            reduce(state, e)

        for what, data in side_after:
            if what == "outcome":
                self._write_outcome_row(tx, task_id, state, role, data)
        if new.status in TERMINAL:
            self._cascade_children(tx, task_id, state)
            if state.task.get("parent_id"):
                self._notify_parent(tx, state)
            if new.status in ("FAILED",) or (new.status == "CLOSED" and new.open_issues):
                self.p.notifier.send(task_id, new.status, f"{new.label()}", quiet=new.status == "CLOSED")
        if new.status == WAITING and new.wait_reason in ("human", "approval", "infra"):
            self.p.notifier.send(task_id, f"WAITING({new.wait_reason})",
                                 (intent.get("request") or {}).get("question", "") or str(intent.get("dependency", "")),
                                 quiet=True)
        return appended

    def external(self, task_id: str, intent: dict, *, pre_events: list | None = None, actor: str = "human:cli",
                 allow_control_request: bool = True) -> str:
        """External writer: transition directly if un-leased (CAS), else write a control request."""
        for _ in range(5):
            row = self.p.store.task(task_id)
            if row is None:
                raise KeyError(task_id)
            state = load_state(self.p, task_id)
            role = load_role(self.p, row)
            try:
                with self.p.store.tx() as tx:
                    row = tx.task(task_id)
                    if lease_is_held(row, time.time()):
                        if not allow_control_request or intent["kind"] not in ("pause", "cancel"):
                            if pre_events:
                                tx.append(task_id, pre_events, kind=INPUT)
                            return "leased"
                        tx.append(task_id, (pre_events or []) + [ev("task.control_requested",
                                                                    {"kind": intent["kind"], "reason": intent.get("reason"),
                                                                     "by": actor}, actor=actor)], kind=INPUT)
                        tx.update_task(task_id, control_requested=intent["kind"])
                        return "requested"
                    self.apply(tx, task_id, state, role, intent, kind=INPUT, actor=actor, pre_events=pre_events,
                               expect_version=row["version"])
                    return "applied"
            except Conflict:
                continue
        raise Conflict(f"could not apply {intent} to {task_id}")

    # ------------------------------------------------------------------ side effects
    def _wait_side_effects(self, tx, task_id, state, role, intent, step, caused_by) -> list:
        out = []
        reason = intent["reason"]
        now = time.time()
        if reason in ("human", "approval"):
            req = dict(intent.get("request") or {})
            req.setdefault("kind", reason)
            timeout = float(req.get("timeout_s") or 600)
            req["due_at"] = now + timeout
            out.append(ev("human.requested", req, actor="agent", step=step, caused_by=caused_by))
            tid = f"{reason}_" + ulid()
            purpose = "ask_timeout" if reason == "human" else "approval_timeout"
            tx.schedule_timer(tid, task_id, now + timeout, purpose, {"default_action": req.get("default_action")})
            out.append(ev("timer.scheduled", {"timer_id": tid, "due_at": now + timeout, "purpose": purpose},
                          actor="system", step=step))
        elif reason == "children":
            from ..platform.tasks import create_task
            from ..roles.loader import load_role as load_role_def
            for spec in intent.get("spawn", []):
                child_role = load_role_def(spec["role"])
                cid, created = create_task(self.p, tx, child_role, spec["goal"], parent_id=task_id,
                                           client_request_id=spec["client_request_id"],
                                           child_sources=spec.get("child_sources"), brief=spec.get("brief"),
                                           principal=state.task.get("principal") or "default",
                                           budgets=spec.get("budgets"), actor=f"agent:{task_id}")
                out.append(ev("subagent.spawned", {"child_task_id": cid, "role": spec["role"],
                                                   "brief": spec.get("brief"), "source_ids": spec.get("source_ids", []),
                                                   "created": created}, step=step, caused_by=caused_by))
                mins = child_role.spec.get("child_timeout_minutes") or role.spec.get("child_timeout_minutes", 10)
                tx.schedule_timer("child_" + ulid(), cid, now + mins * 60, "child_timeout", {"parent": task_id})
            tid = "children_" + ulid()
            tx.schedule_timer(tid, task_id, now + 3 * 3600, "children_timeout", {})
        elif reason == "timer":
            secs = float(intent.get("seconds", 60))
            tid = "wait_" + ulid()
            tx.schedule_timer(tid, task_id, now + secs, "wait_timer", {})
            out.append(ev("timer.scheduled", {"timer_id": tid, "due_at": now + secs, "purpose": "wait_timer"},
                          actor="system", step=step))
        elif reason == "infra":
            out.append(ev("infra.suspended", {"dependency": intent.get("dependency"),
                                              "message": intent.get("message", "")[:300]}, actor="system", step=step))
            tid = "infra_" + ulid()
            tx.schedule_timer(tid, task_id, now + self.p.cfg["scheduler"]["max_infra_suspend_s"], "infra_timeout", {})
        return out

    def _outcome(self, st: TaskState, role: RoleDef, lc: Lifecycle) -> dict:
        plugins = PluginRegistry(role)
        crit = st.acceptance.get("criteria", [])
        res = st.acceptance.get("results", {})
        passed = sum(1 for c in crit if res.get(c["id"], {}).get("status") == "pass")
        verdicts = [f for f in st.feedback if f.get("verdict") in ("accept", "reject")]
        last = verdicts[-1] if verdicts else {}
        return {
            "final_status": lc.status, "reason": lc.reason, "degraded": lc.degraded,
            "acceptance_summary": {"criteria": len(crit), "passed": passed,
                                   "pass_rate": round(passed / len(crit), 3) if crit else None},
            "issues": {"opened": len(st.issues), "verified": sum(1 for i in st.issues.values() if i["status"] == "verified"),
                       "waived": sum(1 for i in st.issues.values() if i["status"] == "waived"),
                       "open": len(st.unresolved_issues())},
            "failure_tags": plugins.failure_tags(st) if lc.status != "CANCELLED" else ["cancelled"],
            "cost": round(st.usage["cost"], 6), "tokens": st.usage["input_tokens"] + st.usage["output_tokens"],
            "steps": st.steps_completed, "active_seconds": round(st.usage["active_seconds"], 2),
            "human_verdict": last.get("verdict"), "human_rating": last.get("rating"),
            "self_assessment": (st.delivered or {}).get("self_assessment"),
        }

    def _write_outcome_row(self, tx, task_id, st: TaskState, role: RoleDef, o: dict):
        row = tx.task(task_id)
        tx.upsert_outcome({"task_id": task_id, "role": role.id, "goal": st.task.get("goal", "")[:300],
                           "final_status": o["final_status"], "reason": o["reason"],
                           "failure_tags": json.dumps(o["failure_tags"]),
                           "criteria_pass_rate": o["acceptance_summary"]["pass_rate"],
                           "issues_opened": o["issues"]["opened"], "issues_verified": o["issues"]["verified"],
                           "human_verdict": o["human_verdict"], "human_rating": o["human_rating"],
                           "cost": o["cost"], "duration_s": time.time() - (row["created_at"] or time.time()),
                           "ended_at": time.time()})

    def _cascade_children(self, tx, task_id: str, st: TaskState):
        for cid, ch in st.subagents.items():
            row = tx.task(cid)
            if not row or row["status"] in TERMINAL:
                continue
            if lease_is_held(row, time.time()):
                tx.append(cid, [ev("task.control_requested", {"kind": "cancel", "reason": "parent_terminal",
                                                              "by": f"parent:{task_id}"}, actor="system")], kind=INPUT)
                tx.update_task(cid, control_requested="cancel")
                continue
            cstate = fold(self.p.store.events(cid))
            crole = load_role(self.p, row)
            try:
                self.apply(tx, cid, cstate, crole, {"kind": "cancel", "reason": "parent_terminal"}, kind=INPUT,
                           actor=f"parent:{task_id}")
            except Rejected:
                pass

    def _notify_parent(self, tx, st: TaskState):
        pid = st.task["parent_id"]
        prow = tx.task(pid)
        if not prow or prow["status"] in TERMINAL:
            return
        notes = [{k: v for k, v in n.items() if k != "event"} for n in st.notes.values()]
        art = st.artifacts.get((st.task.get("deliverable") or {}).get("path", "report.md"))
        e = ev("subagent.finished", {"child_task_id": st.task["id"], "final_status": st.status,
                                     "reason": st.lc.get("reason"), "notes": notes,
                                     "cost": round(st.usage["cost"], 6), "steps": st.steps_completed,
                                     "summary": self.p.blobs.get_text(art["blob"])[:800] if art else ""},
               actor=f"subagent:{st.task['id']}")
        tx.append(pid, [e], kind=INPUT)
        if prow["status"] == WAITING and prow["wait_reason"] == "children" and not lease_is_held(prow, time.time()):
            pstate = fold(self.p.store.events(pid))
            running = [c for c, ch in pstate.subagents.items() if ch.get("status") == "running"]
            if not running:
                prole = load_role(self.p, prow)
                self.apply(tx, pid, pstate, prole, {"kind": "wake", "why": "children_done"}, kind=INPUT,
                           actor="system")
