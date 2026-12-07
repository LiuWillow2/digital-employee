"""Understanding and analysis (DESIGN §12, E14): provenance, fork replay, diff, explain, analyze."""
import json

from de.observability import provenance, trace
from de.observability.diff import diff
from de.observability.explain import explain
from de.observability.fork import fork
from de.runtime.state import fold

from conftest import make_task, run_worker, state


def _done_task(p):
    tid = make_task(p)
    run_worker(p)
    return tid


def test_why_traces_a_report_line_to_its_decisions(platform):
    p = platform
    tid = _done_task(p)
    report = p.blobs.get_text(state(p, tid).artifacts["report.md"]["blob"]).splitlines()
    n = next(i for i, l in enumerate(report, 1) if "[S1]" in l and l.startswith("**"))
    out = provenance.why(p, tid, line=n)
    assert "note.created" in out and "source.registered" in out and "fetch_url" in out
    assert "模型理由" in out and "当时上下文" in out  # the decision and what the model saw


def test_fork_reproduces_state_exactly_then_diverges(platform):
    p = platform
    tid = _done_task(p)
    src_events = p.store.events(tid)
    cut = next(e.seq for e in src_events if e.type == "step.started" and e.payload["step"] == 10)
    expected = fold([e for e in src_events if e.seq < cut])
    nid = fork(p, tid, 10, inject_message="只关注上下文管理", replay_tools=True)
    copied = fold([e for e in p.store.events(nid) if e.type not in ("task.forked", "human.message")])
    def strip(x):  # event ids are re-minted in the fork; everything else must match exactly
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k not in ("event", "started_ev")}
        if isinstance(x, list):
            return [strip(v) for v in x]
        return x
    for field in ("plan", "notes", "acceptance", "issues", "subagents", "steps_completed", "lc", "sources"):
        assert strip(getattr(copied, field)) == strip(getattr(expected, field)), field  # E14: field-by-field identical
    run_worker(p)
    assert state(p, nid).status == "DELIVERED"
    d = diff(p, tid, nid)
    assert "第一个分歧点" in d or "完全一致" in d


def test_trace_views_render(platform):
    p = platform
    tid = _done_task(p)
    for v in (trace.timeline, trace.plan_history, trace.cost, trace.errors, trace.tree, trace.acceptance, trace.issues,
              trace.interventions):
        assert v(p, tid)
    assert "llm.requested" in trace.step_detail(p, tid, 3)
    out = explain(p, tid)
    assert "关键转折" in out and "模式 explore → write" in out


def test_analyze_and_otel_export(platform):
    from de.observability.analyze import analyze, otel_export
    from de.platform.inbox import Inbox
    p = platform
    tid = _done_task(p)
    Inbox(p).accept(tid, rating=4)
    assert "'CLOSED(accepted)': 1" in analyze(p)
    spans = otel_export(p, tid)["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert any(s["name"].startswith("tool ") for s in spans) and any(s["name"].startswith("step ") for s in spans)
