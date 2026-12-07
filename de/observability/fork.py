"""Fork replay / retry (DESIGN §12.5): copy events before step N into a new task and continue with overrides.

Because state is a pure fold of events, the forked task has exactly the source state at that point.
Children are inlined in subagent.finished, blobs are immutable and shared, so nothing dangles.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from ..platform.events import INPUT, ev, ulid
from ..platform.lifecycle import ACTIVE, QUEUED, TERMINAL, Lifecycle
from ..runtime.state import fold


def fork(p, src_id: str, from_step: int | None = None, *, prompt_file: str | None = None, models: dict | None = None,
         disable_tools: list[str] | None = None, inject_message: str | None = None, replay_tools: bool = False,
         role_version: str | None = None, kind: str = "fork") -> str:
    src = p.store.task(src_id)
    if not src:
        raise KeyError(src_id)
    events = p.store.events(src_id)
    cut = None
    if from_step is not None:
        for e in events:
            if e.type == "step.started" and e.payload.get("step") == from_step:
                cut = e.seq
                break
        if cut is None:
            raise ValueError(f"源任务没有第 {from_step} 步")
    copied = [e for e in events if cut is None or e.seq < cut]
    # never copy terminal bookkeeping: the fork continues from a live state
    drop = {"task.outcome", "task.delivered"}
    copied = [e for e in copied if e.type not in drop]
    st = fold(copied)
    lc = st.lifecycle
    if lc.status in TERMINAL or lc.status not in (ACTIVE, QUEUED):
        # e.g. retry of a failed task without a step: restart from the last working phase
        lc = Lifecycle(status=ACTIVE, phase=st.lc.get("phase") or "work", mode=st.lc.get("mode"))
    overrides = {"forked": True, "replay_tools": replay_tools}
    if prompt_file:
        overrides["prompt_text"] = Path(prompt_file).read_text(encoding="utf-8")
    if models:
        overrides["models"] = models
    if disable_tools:
        overrides["disable_tools"] = disable_tools
    role_blob = src["role_blob"]
    if role_version == "latest":
        from ..roles.loader import load_role
        r = load_role(src["role"])
        role_blob = p.blobs.put_json(r.bundle())
    nid = "t_" + ulid().lower()[:16]
    idmap = {}
    max_att = max([e.attempt for e in copied] or [0])
    with p.store.tx() as tx:
        tx.conn.execute(
            "INSERT INTO tasks(id, role, parent_id, goal, principal, created_at, updated_at, budgets, status, lifecycle, "
            "version, role_version, role_blob, forked_from, retry_of, attempt, phase, mode) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,0,?,?,?,?,?,?,?)",
            (nid, src["role"], None, src["goal"], src["principal"], time.time(), time.time(), src["budgets"],
             lc.status, json.dumps(lc.to_dict()), src["role_version"], role_blob,
             src_id if kind == "fork" else None, src_id if kind == "retry" else None, max_att, lc.phase, lc.mode))
        seq = 0
        for e in copied:  # raw copy (bypasses fencing by design: history, not new execution)
            seq += 1
            new_id = ulid()
            idmap[e.id] = new_id
            payload = dict(e.payload)
            if e.type == "task.created":
                payload["id"] = nid
            tx.conn.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                            (nid, seq, new_id, e.kind, e.attempt, e.ts, e.type, e.actor, e.step,
                             json.dumps([idmap.get(c, c) for c in e.caused_by]),
                             json.dumps(payload, ensure_ascii=False, default=str)))
        extra = [ev(f"task.{'forked' if kind == 'fork' else 'retried'}",
                    {"source_task_id": src_id, "from_step": from_step, "from_seq": cut,
                     "overrides": overrides}, actor="human:cli")]
        if lc.to_dict() != st.lc:
            extra.append(ev("task.status_changed", {"from": st.lc, "to": lc.to_dict(), "intent": kind,
                                                    "reason": f"{kind} restart", "label": f"-> {lc.label()}"},
                            actor="human:cli"))
        if inject_message:
            extra.append(ev("human.message", {"text": inject_message}, actor="human:cli"))
        tx.append(nid, extra, kind=INPUT)
    return nid


def retry(p, task_id: str) -> str:
    """Retry = fork from the last healthy step with current code and role definition."""
    evs = p.store.events(task_id)
    last_done = max([e.payload["step"] for e in evs if e.type == "step.completed"] or [0])
    if last_done == 0:
        return fork(p, task_id, None, role_version="latest", kind="retry")
    return fork(p, task_id, last_done + 1 if any(e.type == "step.started" and e.payload["step"] == last_done + 1
                                                 for e in evs) else None,
                role_version="latest", kind="retry")
