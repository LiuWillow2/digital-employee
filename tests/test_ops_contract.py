"""Contract-test role ops_oncall (DESIGN §13.4, E6) + the P3 boundary rule as an architecture test."""
import json
import re
import signal
from pathlib import Path

from de.platform.inbox import Inbox
from de.platform.triggers import fire

from conftest import ROOT, run_worker, run_worker_subprocess, state


def _env(p):
    from de.roles.ops_oncall.plugins import load_env, make_env
    make_env(p.cfg, "checkout", "error_rate>5%")
    return lambda: load_env(p.cfg, "checkout")


def test_event_trigger_is_idempotent(platform):
    _env(platform)
    a, c1 = fire(platform, "ops_oncall", {"service": "checkout", "alert": "x", "id": "A1"}, "A1")
    b, c2 = fire(platform, "ops_oncall", {"service": "checkout", "alert": "x", "id": "A1"}, "A1")
    assert a == b and c1 and not c2


def test_full_ops_flow_with_approval(platform):
    p = platform
    env = _env(p)
    tid, _ = fire(p, "ops_oncall", {"service": "checkout", "alert": "error_rate>5%", "id": "A2"}, "A2")
    run_worker(p)
    st = state(p, tid)
    assert (st.status, st.lc["wait_reason"]) == ("WAITING", "approval")
    assert env()["restarts"] == 0  # nothing happened before approval
    Inbox(p).approve(tid, True)
    run_worker(p)
    st = state(p, tid)
    assert st.status == "CLOSED" and st.lc["reason"] == "acceptance_off"
    assert st.acceptance["results"]["C1"]["status"] == "pass"  # environment-verifiable acceptance
    assert env()["restarts"] == 1 and env()["notes"]


def test_approval_denied_means_no_side_effect(platform):
    p = platform
    env = _env(p)
    tid, _ = fire(p, "ops_oncall", {"service": "checkout", "alert": "e", "id": "A3"}, "A3")
    run_worker(p)
    Inbox(p).approve(tid, False, "先别重启")
    run_worker(p, seconds=10)
    assert env()["restarts"] == 0
    assert any(e.type == "approval.resolved" and e.payload["executed"] is False for e in p.store.events(tid))


def test_crash_during_external_side_effect_verifies_instead_of_redoing(platform, env):
    """E6 #3: kill -9 after restart_service changed the world but before its result was recorded."""
    p = platform
    envf = _env(p)
    tid, _ = fire(p, "ops_oncall", {"service": "checkout", "alert": "e", "id": "A4"}, "A4")
    run_worker_subprocess(env)
    Inbox(p).approve(tid, True)
    rc = run_worker_subprocess(env, {"DE_FAULT_KILL_AFTER_RESTART": "1"})
    assert rc == -signal.SIGKILL
    assert envf()["restarts"] == 1
    assert run_worker_subprocess(env) == 0
    st = state(p, tid)
    evs = p.store.events(tid)
    assert any(e.type == "tool.outcome_unknown" for e in evs)  # not replayed automatically
    assert envf()["restarts"] == 1                              # no duplicate restart
    assert st.status == "CLOSED", st.lc
    # after the unknown outcome the agent verified with a read before anything else
    names = [c["name"] for t in st.trajectory for c in t["calls"]]
    i = max(i for i, c in enumerate(st.trajectory) if any(x["ok"] is None for x in c["calls"]))
    assert st.trajectory[i + 1]["calls"][0]["name"] == "get_metrics"


ROLE_TERMS = ["researcher", "ops_oncall", "coverage", "citation", "explore", "restart_service", "get_metrics",
              "覆盖矩阵"]


def test_runtime_and_platform_contain_no_role_logic():
    """P3 as an executable rule: no role-specific concepts in runtime/ or platform/ code."""
    offenders = []
    for d in ("de/runtime", "de/platform"):
        for f in (ROOT / d).rglob("*.py"):
            text = f.read_text(encoding="utf-8")
            code = re.sub(r'""".*?"""', "", text, flags=re.S)        # docstrings may cite the design
            code = "\n".join(l.split("#")[0] for l in code.splitlines())
            for t in ROLE_TERMS:
                if t in code:
                    offenders.append(f"{f.relative_to(ROOT)}: {t}")
    assert not offenders, offenders
