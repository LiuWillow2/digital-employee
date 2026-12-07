"""TaskState and the pure reducer (DESIGN §4.4).

reduce(state, event) -> state is pure (it mutates and returns a fresh copy-on-load object; callers
never share states between tasks). Snapshots are just a projection with a schema version.
"""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field, asdict
from typing import Any

from ..platform.events import Event
from ..platform.lifecycle import Lifecycle

STATE_SCHEMA_VERSION = 1


@dataclass
class TaskState:
    task: dict = field(default_factory=dict)
    lc: dict = field(default_factory=lambda: Lifecycle().to_dict())
    last_seq: int = 0
    attempt: int = 0
    step: int = 0                         # last started step
    steps_completed: int = 0
    current: dict | None = None           # in-flight step: {step, llm_req, llm_resp, calls{}, intents[]}
    plan: dict = field(default_factory=lambda: {"version": 0, "items": [], "history": []})
    sources: dict = field(default_factory=dict)
    notes: dict = field(default_factory=dict)
    artifacts: dict = field(default_factory=dict)
    trajectory: list = field(default_factory=list)
    summaries: list = field(default_factory=list)
    messages: list = field(default_factory=list)       # all human messages (kept in task area)
    inbox: list = field(default_factory=list)          # not yet seen by the agent
    open_request: dict | None = None
    last_answer: dict | None = None
    usage: dict = field(default_factory=lambda: {"steps": 0, "input_tokens": 0, "output_tokens": 0,
                                                 "cost": 0.0, "active_seconds": 0.0, "llm_calls": 0,
                                                 "llm_failures": 0, "fallbacks": 0})
    budget_extra: dict = field(default_factory=lambda: {"steps": 0, "cost": 0.0, "active_seconds": 0.0})
    budget_flags: dict = field(default_factory=dict)   # warning / exhausted markers
    guards: dict = field(default_factory=lambda: {"call_counts": {}, "no_progress": 0, "fail_streak": {},
                                                  "text_only": 0, "invalid": 0, "last_signature": None})
    subagents: dict = field(default_factory=dict)
    review_rounds: int = 0
    human_rounds: int = 0
    acceptance: dict = field(default_factory=lambda: {"version": 0, "criteria": [], "matrix": None,
                                                      "confirmed": False, "results": {}})
    issues: dict = field(default_factory=dict)
    interventions: list = field(default_factory=list)
    flagged: dict = field(default_factory=dict)
    crash: dict = field(default_factory=lambda: {"count": 0, "fingerprints": {}, "last_progress_seq": 0,
                                                 "skipped": [], "level": 0, "total": 0})
    approvals: dict = field(default_factory=dict)      # idempotency_key -> {status, call}
    disabled_tools: list = field(default_factory=list)
    signals: list = field(default_factory=list)        # one-shot signals for next projection
    searches: list = field(default_factory=list)       # queries issued (for monitors / mocks)
    delivered: dict | None = None
    outcome: dict | None = None
    validation: dict | None = None
    monitor: dict = field(default_factory=lambda: {"last_step": 0, "history": []})
    feedback: list = field(default_factory=list)
    mode_history: list = field(default_factory=list)
    memory_used: list = field(default_factory=list)
    pending_control: list = field(default_factory=list)
    errors: list = field(default_factory=list)

    # convenience -------------------------------------------------------
    @property
    def lifecycle(self) -> Lifecycle:
        return Lifecycle.from_dict(self.lc)

    @property
    def status(self) -> str:
        return self.lc["status"]

    @property
    def phase(self) -> str | None:
        return self.lc.get("phase")

    @property
    def mode(self) -> str | None:
        return self.lc.get("mode")

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, default=str)

    @staticmethod
    def from_json(s: str) -> "TaskState":
        d = json.loads(s)
        st = TaskState()
        for k, v in d.items():
            if hasattr(st, k):
                setattr(st, k, v)
        return st

    def clone(self) -> "TaskState":
        return copy.deepcopy(self)

    def open_issues(self, blocker_only: bool = False) -> list[dict]:
        out = [i for i in self.issues.values() if i["status"] in ("opened", "reopened")]
        if blocker_only:
            out = [i for i in out if i["severity"] == "blocker"]
        return out

    def unresolved_issues(self, blocker_only: bool = False) -> list[dict]:
        out = [i for i in self.issues.values() if i["status"] in ("opened", "reopened", "addressed")]
        if blocker_only:
            out = [i for i in out if i["severity"] == "blocker"]
        return out

    def next_id(self, prefix: str, table: dict) -> str:
        n = 1 + max([int(k[len(prefix):]) for k in table if k.startswith(prefix) and k[len(prefix):].isdigit()] or [0])
        return f"{prefix}{n}"


# ---------------------------------------------------------------------- reducer

def reduce(state: TaskState, e: Event) -> TaskState:
    h = _HANDLERS.get(e.type)
    if h:
        h(state, e)
    state.last_seq = e.seq
    return state


def fold(events: list[Event], state: TaskState | None = None) -> TaskState:
    st = state or TaskState()
    for e in events:
        reduce(st, e)
    return st


_HANDLERS: dict[str, Any] = {}


def on(*types):
    def deco(fn):
        for t in types:
            _HANDLERS[t] = fn
        return fn
    return deco


@on("task.created")
def _created(s: TaskState, e: Event):
    p = e.payload
    s.task = {k: p.get(k) for k in ("id", "role", "role_version", "goal", "constraints", "budgets",
                                     "parent_id", "principal", "overrides", "deliverable", "forked_from",
                                     "retry_of", "child_sources", "brief", "confirm", "finalize_reserve")}
    s.task["id"] = p.get("id") or e.stream_id
    for sid, src in (p.get("child_sources") or {}).items():
        s.sources[sid] = dict(src)


@on("task.forked")
def _forked(s: TaskState, e: Event):
    s.task["id"] = e.stream_id
    s.task["forked_from"] = e.payload.get("source_task_id")
    s.task["overrides"] = {**(s.task.get("overrides") or {}), **(e.payload.get("overrides") or {})}
    s.current = None  # the partial step of the source is not copied


@on("task.attempt_started")
def _attempt(s: TaskState, e: Event):
    s.attempt = e.payload.get("attempt", s.attempt + 1)
    s.crash["prev_attempt_seq"] = s.crash.get("attempt_seq", 0)
    s.crash["attempt_seq"] = e.seq


@on("crash_guard.action")
def _cg(s: TaskState, e: Event):
    s.crash["level"] = e.payload["level"]


@on("intent.recorded")
def _intent(s: TaskState, e: Event):
    if s.current is not None:
        s.current["intents"].append(dict(e.payload, event=e.id))


@on("approval.resolved")
def _approval(s: TaskState, e: Event):
    if e.payload["key"] in s.approvals:
        s.approvals[e.payload["key"]]["done"] = True
        s.approvals[e.payload["key"]]["executed"] = e.payload.get("executed")


@on("task.crash_detected")
def _crash(s: TaskState, e: Event):
    p = e.payload
    s.crash["count"] = p.get("crash_count", s.crash["count"] + 1)
    s.crash["total"] = s.crash.get("total", 0) + 1
    fp = p.get("fingerprint")
    if fp:
        s.crash["fingerprints"][fp] = s.crash["fingerprints"].get(fp, 0) + 1
    if p.get("pending_call"):
        s.crash.setdefault("pending_crashes", {})
        k = p["pending_call"]
        s.crash["pending_crashes"][k] = s.crash["pending_crashes"].get(k, 0) + 1


@on("task.status_changed")
def _status(s: TaskState, e: Event):
    s.lc = dict(e.payload["to"])
    if s.lc.get("phase") == "wrapup" and (e.payload.get("from") or {}).get("phase") != "wrapup":
        child = sum(float(c.get("cost") or 0) for c in s.subagents.values())
        s.budget_flags["wrapup_entry"] = {"steps": s.steps_completed + 1, "cost": s.usage["cost"] + child,
                                          "active_seconds": s.usage["active_seconds"]}
    if e.payload.get("intent") in ("pause", "cancel", "resume"):
        s.pending_control = []
    if s.lc["status"] != "WAITING":
        s.open_request = s.open_request if s.lc["status"] == "PAUSED" else None


@on("mode.changed")
def _mode(s: TaskState, e: Event):
    s.lc = dict(s.lc, mode=e.payload["to"])
    s.mode_history.append({"step": e.step, "from": e.payload.get("from"), "to": e.payload["to"],
                           "reason": e.payload.get("reason")})


@on("task.control_requested")
def _control(s: TaskState, e: Event):
    s.pending_control.append(dict(e.payload, event_id=e.id))


@on("task.delivered")
def _delivered(s: TaskState, e: Event):
    s.delivered = dict(e.payload)


@on("task.outcome")
def _outcome(s: TaskState, e: Event):
    s.outcome = dict(e.payload)


@on("step.started")
def _step_started(s: TaskState, e: Event):
    s.step = e.payload["step"]
    s.current = {"step": s.step, "phase": e.payload.get("phase"), "mode": e.payload.get("mode"),
                 "llm_req": None, "llm_resp": None, "calls": {}, "order": [], "intents": [],
                 "started_ev": e.id, "start_seq": e.seq}
    s.usage["steps"] += 1


@on("step.completed")
def _step_completed(s: TaskState, e: Event):
    cur = s.current or {"step": e.payload.get("step"), "calls": {}, "order": []}
    rec = {"step": cur["step"], "phase": cur.get("phase"), "mode": cur.get("mode"),
           "text": ((cur.get("llm_resp") or {}).get("text") or "")[:600],
           "calls": [{"id": cid, "name": cur["calls"][cid]["name"],
                      "args": cur["calls"][cid].get("args_preview"),
                      "ok": cur["calls"][cid].get("ok"),
                      "result": cur["calls"][cid].get("result_preview")} for cid in cur.get("order", [])
                     if cid in cur["calls"]]}
    s.trajectory.append(rec)
    s.steps_completed += 1
    s.usage["active_seconds"] += float(e.payload.get("duration", 0.0))
    s.crash["last_progress_seq"] = e.seq
    s.crash["count"] = 0
    s.crash["level"] = 0
    s.current = None


@on("llm.requested")
def _llm_req(s: TaskState, e: Event):
    if s.current is not None and e.payload.get("purpose", "agent_step") == "agent_step":
        s.current["llm_req"] = {"event": e.id, "manifest": e.payload.get("context_manifest")}
        s.signals = []  # consumed by this projection (recorded in manifest)
        for m in s.inbox:
            m["seen"] = True
        s.inbox = []


@on("llm.responded")
def _llm_resp(s: TaskState, e: Event):
    p = e.payload
    u = p.get("usage") or {}
    s.usage["input_tokens"] += int(u.get("input_tokens", 0))
    s.usage["output_tokens"] += int(u.get("output_tokens", 0))
    s.usage["cost"] += float(u.get("cost", 0.0))
    s.usage["llm_calls"] += 1
    if p.get("fallback"):
        s.usage["fallbacks"] += 1
    if s.current is not None and p.get("purpose", "agent_step") == "agent_step":
        s.current["llm_resp"] = {"event": e.id, "text": p.get("text", ""), "tool_calls": p.get("tool_calls", []),
                                 "stop_reason": p.get("stop_reason")}


@on("llm.failed")
def _llm_failed(s: TaskState, e: Event):
    s.usage["llm_failures"] += 1


@on("llm.output_invalid")
def _invalid(s: TaskState, e: Event):
    s.guards["invalid"] += 1
    u = e.payload.get("usage") or {}  # discarded responses still count toward the budget
    s.usage["input_tokens"] += int(u.get("input_tokens", 0))
    s.usage["output_tokens"] += int(u.get("output_tokens", 0))
    s.usage["cost"] += float(u.get("cost", 0.0))


@on("tool.invoked")
def _tool_invoked(s: TaskState, e: Event):
    p = e.payload
    if s.current is None:
        return
    s.current["calls"][p["call_id"]] = {"name": p["name"], "args": p.get("args"), "effect": p.get("effect_class"),
                                        "key": p.get("idempotency_key"), "event": e.id,
                                        "args_preview": json.dumps(p.get("args"), ensure_ascii=False)[:200],
                                        "ok": None, "result_preview": None}
    s.current["order"].append(p["call_id"])
    sig = p["name"] + ":" + json.dumps(p.get("args"), sort_keys=True, ensure_ascii=False)
    s.guards["call_counts"][sig] = s.guards["call_counts"].get(sig, 0) + 1
    if p["name"] == "web_search":
        s.searches.append((p.get("args") or {}).get("query", ""))


def _tool_result(s: TaskState, e: Event, ok: bool | None):
    p = e.payload
    name = None
    if s.current is not None and p["call_id"] in s.current["calls"]:
        c = s.current["calls"][p["call_id"]]
        c["ok"] = ok
        c["result_preview"] = (p.get("result_preview") or p.get("message") or "")[:1500]
        c["intent"] = p.get("intent")
        c["observation"] = p.get("observation")
        name = c["name"]
        if p.get("intent"):
            s.current["intents"].append(dict(p["intent"], call_id=p["call_id"], event=e.id))
    name = name or p.get("name")
    if name:
        fs = s.guards["fail_streak"]
        fs[name] = 0 if ok else fs.get(name, 0) + 1
    if p.get("error_class") == "platform_crash":
        s.crash["skipped"].append(p["call_id"])


@on("tool.succeeded")
def _tool_ok(s, e):
    _tool_result(s, e, True)


@on("tool.failed")
def _tool_fail(s, e):
    _tool_result(s, e, False)


@on("tool.outcome_unknown")
def _tool_unknown(s, e):
    _tool_result(s, e, None)


@on("plan.updated")
def _plan(s: TaskState, e: Event):
    p = e.payload
    s.plan["history"].append({"version": p["version"], "reason": p.get("reason"), "step": e.step,
                              "diff": p.get("diff"), "event": e.id})
    s.plan["version"] = p["version"]
    s.plan["items"] = p["items"]


@on("source.registered")
def _source(s: TaskState, e: Event):
    p = dict(e.payload)
    p["event"] = e.id
    s.sources[p["source_id"]] = p


@on("note.created")
def _note(s: TaskState, e: Event):
    p = dict(e.payload)
    p["event"] = e.id
    s.notes[p["note_id"]] = p


@on("artifact.written")
def _artifact(s: TaskState, e: Event):
    p = e.payload
    s.artifacts[p["path"]] = {"version": p["version"], "blob": p["content_blob"], "hash": p["hash"],
                              "step": e.step, "event": e.id, "chars": p.get("chars")}


@on("context.compacted")
def _compacted(s: TaskState, e: Event):
    p = e.payload
    s.summaries.append({"upto_step": p["upto_step"], "text": p["summary"], "event": e.id})


@on("subagent.spawned")
def _spawned(s: TaskState, e: Event):
    p = e.payload
    s.subagents[p["child_task_id"]] = {"status": "running", "role": p.get("role"), "brief": p.get("brief"),
                                       "source_ids": p.get("source_ids", []), "spawned_step": e.step}


@on("subagent.finished")
def _child_finished(s: TaskState, e: Event):
    p = e.payload
    ch = s.subagents.setdefault(p["child_task_id"], {"source_ids": []})
    ch["status"] = p.get("final_status", "CLOSED")
    ch["reason"] = p.get("reason")
    ch["cost"] = p.get("cost", 0)
    ch["summary"] = p.get("summary", "")
    merged = []
    for n in p.get("notes", []):
        nid = s.next_id("N", s.notes)
        note = dict(n)
        note["origin_note_id"] = n.get("note_id")
        note["note_id"] = nid
        note["origin"] = f"subagent:{p['child_task_id']}"
        note["event"] = e.id
        s.notes[nid] = note
        merged.append(nid)
    ch["note_ids"] = merged


@on("acceptance.defined")
def _acc(s: TaskState, e: Event):
    p = e.payload
    s.acceptance["version"] = p["version"]
    s.acceptance["criteria"] = p["criteria"]
    old = s.acceptance.get("matrix") or {}
    m = p.get("matrix")
    if m:
        cells = dict(old.get("cells") or {})
        s.acceptance["matrix"] = {"rows": list(m.get("rows") or old.get("rows") or []),
                                  "cols": list(m.get("cols") or []), "cells": cells}
    s.acceptance["confirmed"] = bool(p.get("confirmed_by"))
    s.acceptance["reason"] = p.get("reason")


@on("acceptance.checked")
def _acc_checked(s: TaskState, e: Event):
    for r in e.payload.get("results", []):
        s.acceptance["results"][r["criterion_id"]] = r


@on("acceptance.cell_updated")
def _cell_updated(s: TaskState, e: Event):
    p = e.payload
    m = s.acceptance.get("matrix")
    if m is None:
        m = s.acceptance["matrix"] = {"rows": [], "cols": [], "cells": {}}
    if p["row"] not in m["rows"]:
        m["rows"].append(p["row"])
    if p["col"] not in m["cols"]:
        m["cols"].append(p["col"])
    m["cells"][f"{p['row']}|{p['col']}"] = {"status": p["status"], "note_ids": p.get("note_ids", []),
                                            "tried_queries": p.get("tried_queries", [])}


@on("issue.opened")
def _issue_open(s: TaskState, e: Event):
    p = dict(e.payload)
    p["status"] = "opened"
    p["history"] = [{"status": "opened", "event": e.id}]
    s.issues[p["issue_id"]] = p


def _issue_move(status):
    def h(s: TaskState, e: Event):
        i = s.issues.get(e.payload["issue_id"])
        if not i:
            return
        i["status"] = status
        i["history"].append({"status": status, "event": e.id, "detail": {k: v for k, v in e.payload.items()
                                                                         if k != "issue_id"}})
        if status == "addressed":
            i["change_ref"] = e.payload.get("change_ref")
            i["explanation"] = e.payload.get("explanation")
    return h


_HANDLERS["issue.addressed"] = _issue_move("addressed")
_HANDLERS["issue.verified"] = _issue_move("verified")
_HANDLERS["issue.reopened"] = _issue_move("reopened")
_HANDLERS["issue.waived"] = _issue_move("waived")


@on("review.completed")
def _review(s: TaskState, e: Event):
    if e.payload.get("kind", "machine") == "machine":
        s.review_rounds = e.payload.get("round", s.review_rounds + 1)


@on("deliverable.validated")
def _validated(s: TaskState, e: Event):
    s.validation = dict(e.payload)


@on("intervention.applied")
def _interv(s: TaskState, e: Event):
    p = dict(e.payload)
    p["status"] = "pending"
    p["applied_step"] = e.step
    p["event"] = e.id
    s.interventions.append(p)
    if p.get("hint"):
        s.signals.append({"kind": "intervention", "text": p["hint"], "id": p["intervention_id"]})
    if p.get("disable_tool"):
        s.disabled_tools.append(p["disable_tool"])


@on("intervention.evaluated")
def _interv_eval(s: TaskState, e: Event):
    for i in s.interventions:
        if i["intervention_id"] == e.payload["intervention_id"]:
            i["status"] = "effective" if e.payload["effective"] else "ineffective"
            i["metrics_delta"] = e.payload.get("metrics_delta")


@on("progress.assessed")
def _assessed(s: TaskState, e: Event):
    p = e.payload
    s.monitor["last_step"] = e.step or s.step
    s.monitor["last_done"] = p.get("done", s.monitor.get("last_done", 0))
    s.monitor["history"].append({"step": e.step, "metrics": p.get("metrics"), "verdict": p.get("verdict")})
    s.guards["no_progress"] = p.get("no_progress_steps", s.guards["no_progress"])


@on("guard.triggered")
def _guard(s: TaskState, e: Event):
    if e.payload.get("signal"):
        s.signals.append({"kind": "guard", "text": e.payload["signal"]})
    if e.payload.get("guard") == "repeated_call":
        s.guards.setdefault("warned", []).append((e.payload.get("detail") or {}).get("call"))
    if e.payload.get("disable_tool"):
        s.disabled_tools.append(e.payload["disable_tool"])


@on("signal.injected")
def _signal(s: TaskState, e: Event):
    s.signals.append({"kind": e.payload.get("kind", "system"), "text": e.payload["text"]})


@on("budget.warning", "budget.exhausted")
def _budget(s: TaskState, e: Event):
    s.budget_flags[f"{e.type}:{e.payload.get('scope', 'work')}"] = True
    if e.type == "budget.warning":
        s.signals.append({"kind": "budget", "text": f"预算提醒：{e.payload.get('dimension')} 已用 "
                                                   f"{e.payload.get('used')}/{e.payload.get('limit')}，请收缩范围、优先完成交付物。"})


@on("budget.added")
def _budget_added(s: TaskState, e: Event):
    for k, v in e.payload.items():
        if k in s.budget_extra:
            s.budget_extra[k] += v
    # new budget: re-arm the exhaustion / warning markers
    s.budget_flags = {}


@on("content.flagged")
def _flagged(s: TaskState, e: Event):
    s.flagged.setdefault(e.payload["source_id"], []).append(e.payload["kind"])
    if e.payload["source_id"] in s.sources:
        s.sources[e.payload["source_id"]].setdefault("flags", []).append(e.payload["kind"])


@on("human.message")
def _hmsg(s: TaskState, e: Event):
    m = {"id": e.id, "text": e.payload["text"], "by": e.actor, "ts": e.ts}
    s.messages.append(m)
    s.inbox.append(dict(m))


@on("human.requested")
def _hreq(s: TaskState, e: Event):
    s.open_request = dict(e.payload, event=e.id)


@on("human.responded")
def _hresp(s: TaskState, e: Event):
    req = s.open_request or {}
    s.last_answer = dict(e.payload, request=req, event=e.id)
    if req.get("kind") == "approval" and req.get("call_key"):
        s.approvals[req["call_key"]] = {"status": "approved" if e.payload.get("approved") else "denied",
                                        "call": req.get("call"), "by": e.actor}
    s.inbox.append({"id": e.id, "text": f"[对你的提问的回答] {e.payload.get('answer')}", "by": e.actor})
    s.open_request = None


@on("human.feedback")
def _hfb(s: TaskState, e: Event):
    s.feedback.append(dict(e.payload, event=e.id))
    if e.payload.get("verdict") == "reject":
        s.human_rounds += 1
        s.task["cycle_base"] = s.review_rounds


@on("progress.reported")
def _progress(s: TaskState, e: Event):
    pass


@on("memory.injected")
def _mem(s: TaskState, e: Event):
    s.memory_used = e.payload.get("entries", [])


@on("error.platform")
def _err(s: TaskState, e: Event):
    s.errors.append({"fingerprint": e.payload.get("fingerprint"), "message": e.payload.get("message"), "event": e.id,
                     "seq": e.seq})


@on("timer.fired")
def _timer(s: TaskState, e: Event):
    pass
