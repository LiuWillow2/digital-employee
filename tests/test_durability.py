"""Durable execution under real process kills (DESIGN §5, E1 / E12 / E13 subsets).

Each crash test runs the worker in a subprocess with a fault-injection point that SIGKILLs the process
right after a given event is appended, then runs a fresh worker to completion and checks:
  - the task finishes (DELIVERED)
  - recorded model decisions are never recomputed (one llm.responded per agent step)
  - no tool call gets two results
  - CrashGuard classified the previous attempt as a crash
"""
import os
import signal
from collections import Counter

import pytest

from conftest import make_task, run_worker, run_worker_subprocess, state

CRASH_POINTS = [
    "llm.requested:4",      # during the model call
    "llm.responded:5",      # decision recorded, tools not invoked yet
    "tool.invoked:6",       # write-ahead record written, tool not executed
    "tool.succeeded:7",     # mid-step, results partially recorded
    "step.completed:9",     # right after a boundary
    "source.registered:2",  # inside a tool, after a domain event
    "subagent.spawned:1",   # boundary that created child tasks
]


@pytest.mark.parametrize("point", CRASH_POINTS)
def test_kill9_at_crash_point_then_recover(platform, env, point):
    p = platform
    tid = make_task(p)
    rc = run_worker_subprocess(env, {"DE_FAULT_KILL_AT": point})
    assert rc == -signal.SIGKILL, f"fault point {point} not reached (rc={rc})"
    rc = run_worker_subprocess(env)   # a new worker takes over after the 3s lease expires
    assert rc == 0
    st = state(p, tid)
    assert st.status == "DELIVERED", (point, st.lc)
    evs = p.store.events(tid)
    # record, don't recompute: at most one agent decision per step
    per_step = Counter(e.step for e in evs if e.type == "llm.responded" and e.payload.get("purpose") == "agent_step")
    assert all(n == 1 for n in per_step.values()), per_step
    results = Counter(e.payload["call_id"] for e in evs
                      if e.type in ("tool.succeeded", "tool.failed", "tool.outcome_unknown"))
    assert all(n == 1 for n in results.values()), [k for k, n in results.items() if n > 1]
    crashes = [e for e in evs if e.type == "task.crash_detected"]
    if point.startswith("subagent"):
        return  # the crash may have hit the child task's attempt instead
    assert crashes and crashes[0].payload["end_reason"] == "expired"


def test_poison_task_skips_the_crashing_call(platform, env):
    """E12: a tool call that kills the worker every time is skipped (level 1), the task still completes."""
    p = platform
    tid = make_task(p)
    for _ in range(4):
        rc = run_worker_subprocess(env, {"DE_FAULT_CRASH_TOOL": "fetch_url:gamma.example"})
        if rc == 0:
            break
    st = state(p, tid)
    acts = [e.payload for e in p.store.events(tid) if e.type == "crash_guard.action"]
    assert acts and acts[0]["action"] == "skip_call", acts
    skipped = [e for e in p.store.events(tid) if e.type == "tool.failed" and e.payload.get("error_class") == "platform_crash"]
    assert skipped
    assert st.status == "DELIVERED", st.lc


def test_graceful_shutdown_is_not_counted_as_crash(platform, env):
    import subprocess, sys, time
    p = platform
    tid = make_task(p)
    e = dict(os.environ, **env, DE_FAULT_HANG_TOOL="web_search")
    proc = subprocess.Popen([sys.executable, "-m", "de.cli", "worker", "--until-idle"], env=e,
                            cwd=os.path.dirname(os.path.dirname(__file__)))
    for _ in range(100):
        time.sleep(0.1)
        if any(x.type == "tool.invoked" for x in p.store.events(tid)):
            break
    proc.send_signal(signal.SIGTERM)
    proc.wait(timeout=20)
    rel = [x for x in p.store.events(tid) if x.type == "task.lease_released"]
    assert rel and rel[-1].payload["reason"] == "shutdown"
    assert p.store.task(tid)["lease_owner"] is None  # immediately claimable, no TTL wait
    rc = run_worker_subprocess(env)
    assert rc == 0
    st = state(p, tid)
    assert st.status == "DELIVERED"
    assert not [x for x in p.store.events(tid) if x.type == "task.crash_detected"]


def test_infra_outage_suspends_then_batch_wakes(platform, env, tmp_path, monkeypatch):
    """§5.10: search provider key revoked -> WAITING(infra) (not failed) -> probe recovers -> resumes."""
    p = platform
    flag = tmp_path / "search_down"
    flag.write_text("1")
    monkeypatch.setenv("DE_MOCK_SEARCH_DOWN", str(flag))
    tid = make_task(p)
    run_worker(p, seconds=8)
    st = state(p, tid)
    assert (st.status, st.lc["wait_reason"]) == ("WAITING", "infra"), st.lc
    assert "search:mock" in st.lc["wait_detail"]["dependency"]
    flag.unlink()
    monkeypatch.delenv("DE_MOCK_SEARCH_DOWN")
    run_worker(p, seconds=30)
    st = state(p, tid)
    assert st.status == "DELIVERED"
    types = [e.type for e in p.store.events(tid)]
    assert "infra.suspended" in types and "infra.resumed" in types


def test_llm_faults_are_retried_and_counted(platform, monkeypatch):
    """E2 subset: 30% injected model failures; task still completes, failures visible in events."""
    monkeypatch.setenv("FAULT_LLM_RATE", "0.3")
    monkeypatch.setenv("FAULT_LLM_KINDS", "overloaded,timeout,rate_limited")
    p = platform
    tid = make_task(p)
    run_worker(p, seconds=90)
    st = state(p, tid)
    assert st.status == "DELIVERED"
    assert st.usage["llm_failures"] > 0


def test_watchdog_revokes_a_stuck_lease(platform, monkeypatch):
    """§5.8: heartbeat alive but no progress -> lease revoked, attempt+1 fences the stuck worker."""
    p = platform
    p.cfg["scheduler"]["stuck_after_s"] = 1.5
    monkeypatch.setenv("DE_FAULT_HANG_TOOL", "web_search")
    tid = make_task(p)
    run_worker(p, seconds=6)
    rel = [e for e in p.store.events(tid) if e.type == "task.lease_released"]
    assert any(e.payload["reason"] == "revoked_by_watchdog" for e in rel)
    monkeypatch.delenv("DE_FAULT_HANG_TOOL")
    p.cfg["scheduler"]["stuck_after_s"] = 900
    run_worker(p, seconds=60)
    st = state(p, tid)
    assert st.status == "DELIVERED"
    assert any(e.type == "task.crash_detected" and e.payload["kind"] == "stuck" for e in p.store.events(tid))


def test_runner_stops_on_fencing(platform):
    """A worker whose lease was taken over cannot write anything more (zombie protection in the runner)."""
    import asyncio
    from de.platform.store import Fenced
    from de.runtime.loop import TaskRunner
    p = platform
    tid = make_task(p)
    _, att = p.store.claim("old", ttl=30)
    r = TaskRunner(p, tid, "old", att)
    r.load()
    with p.store.tx() as tx:  # someone else takes over (e.g. after the old worker was frozen)
        tx.conn.execute("UPDATE tasks SET lease_owner='new', attempt=attempt+1 WHERE id=?", (tid,))
    with pytest.raises(Fenced):
        r.emit("step.started", {"step": 1})
