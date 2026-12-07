"""Runs the core experiments of DESIGN §15 with the offline test doubles and writes results/summary.md.

  E1  crash recovery at every write-ahead point (real kill -9)
  E2  model fault injection at 0 / 10 / 30 %
  E6  contract role: event trigger -> approval -> external side effect -> kill -9 mid side effect -> verify
  E7  two worker processes, one frozen with SIGSTOP longer than the lease TTL (zombie writes fenced)
  E12 poison task (a source that kills the worker every time)
  E14 fork replay: field-by-field state equality at the fork point

usage: python experiments/run_experiments.py
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from collections import Counter
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "experiments" / "fixtures" / "mockweb" / "site.json"
GOAL = "对比 Alpha、Beta、Gamma 三款 Coding Agent 在任务规划、工具使用、上下文管理上的差异"
RESULTS = ROOT / "experiments" / "results"


def fresh_env() -> dict:
    d = Path(tempfile.mkdtemp(prefix="de_exp_"))
    cfg = {"lease": {"ttl_s": 3, "renew_every_s": 0.5, "safety_margin_s": 1},
           "scheduler": {"poll_s": 0.05, "infra_probe_every_s": 0.5, "shutdown_grace_s": 2}}
    (d / "cfg.yaml").write_text(yaml.safe_dump(cfg))
    env = {"DE_CONFIG": str(d / "cfg.yaml"), "DE_DATA_DIR": str(d / "data"), "DE_WEB": f"mock:{FIXTURE}",
           "DE_LLM_PROVIDER": "mock", "DE_QUIET": "1", "DE_BACKOFF_BASE": "0.01"}
    os.environ.update(env)
    for k in ("DE_FAULT_KILL_AT", "DE_FAULT_CRASH_TOOL", "FAULT_LLM_RATE", "DE_FAULT_KILL_AFTER_RESTART"):
        os.environ.pop(k, None)
    from de.platform.config import load_config
    load_config.cache_clear()
    return env


def platform():
    from de.platform.config import load_config
    from de.platform.context import Platform
    return Platform(load_config())


def make_task(p, role="researcher", goal=GOAL, **kw):
    from de.platform.tasks import create_task
    from de.roles.loader import load_role
    kw.setdefault("overrides", {"confirm": "auto"})
    with p.store.tx() as tx:
        return create_task(p, tx, load_role(role), goal, **kw)[0]


def worker_proc(env, extra=None, wait=True):
    e = dict(os.environ, **env, **(extra or {}))
    proc = subprocess.Popen([sys.executable, "-m", "de.cli", "worker", "--until-idle"], env=e, cwd=ROOT,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if wait:
        proc.wait(timeout=180)
    return proc


def st(p, tid):
    from de.runtime.commit import load_state
    return load_state(p, tid, use_snapshot=False)


def dup_counts(p, tid):
    evs = p.store.events(tid)
    llm = Counter(e.step for e in evs if e.type == "llm.responded" and e.payload.get("purpose") == "agent_step")
    res = Counter(e.payload["call_id"] for e in evs if e.type in ("tool.succeeded", "tool.failed", "tool.outcome_unknown"))
    return sum(n - 1 for n in llm.values() if n > 1), sum(n - 1 for n in res.values() if n > 1)


# ------------------------------------------------------------------ experiments
def e1():
    rows = []
    for point in ["llm.requested:4", "llm.responded:5", "tool.invoked:6", "tool.succeeded:7", "step.completed:9",
                  "source.registered:2", "note.created:3", "subagent.spawned:1", "artifact.written:1",
                  "issue.opened:1"]:
        env = fresh_env()
        p = platform()
        tid = make_task(p)
        t0 = time.time()
        rc = worker_proc(env, {"DE_FAULT_KILL_AT": point}).returncode
        worker_proc(env)
        s = st(p, tid)
        dl, dr = dup_counts(p, tid)
        rows.append([point, "kill -9" if rc == -9 else f"rc={rc}", s.lifecycle.label(), dl, dr,
                     sum(1 for e in p.store.events(tid) if e.type == "task.crash_detected"), f"{time.time() - t0:.1f}s"])
    return ("E1 崩溃恢复（真实 kill -9）", ["崩溃点", "注入", "最终状态", "重复的模型决策", "重复的工具结果", "crash_detected", "总耗时"], rows)


def e2():
    rows = []
    for rate in ("0", "0.1", "0.3"):
        env = fresh_env()
        os.environ["FAULT_LLM_RATE"] = rate
        p = platform()
        tid = make_task(p)
        from de.platform.scheduler import Worker
        asyncio.run(Worker(p).run(until_idle=True, max_seconds=120))
        s = st(p, tid)
        rows.append([f"{float(rate):.0%}", s.lifecycle.label(), s.usage["llm_calls"], s.usage["llm_failures"],
                     s.usage["fallbacks"], s.steps_completed])
        os.environ.pop("FAULT_LLM_RATE")
    return ("E2 模型故障注入", ["故障率", "最终状态", "成功模型调用", "失败（已重试）", "降级", "步数"], rows)


def e6():
    env = fresh_env()
    p = platform()
    from de.platform.inbox import Inbox
    from de.platform.triggers import fire
    from de.roles.ops_oncall.plugins import load_env, make_env
    make_env(p.cfg, "checkout", "error_rate>5%")
    tid, _ = fire(p, "ops_oncall", {"service": "checkout", "alert": "error_rate>5%", "id": "E6"}, "E6")
    worker_proc(env)
    waiting = st(p, tid).lifecycle.label()
    Inbox(p).approve(tid, True)
    rc = worker_proc(env, {"DE_FAULT_KILL_AFTER_RESTART": "1"}).returncode
    worker_proc(env)
    s = st(p, tid)
    unknown = sum(1 for e in p.store.events(tid) if e.type == "tool.outcome_unknown")
    e = load_env(p.cfg, "checkout")
    rows = [["审批前状态", waiting], ["重启执行中 kill -9", "是" if rc == -9 else f"rc={rc}"],
            ["恢复后 outcome_unknown 事件", unknown], ["实际重启次数（应为 1）", e["restarts"]],
            ["环境验收 C1", s.acceptance["results"].get("C1", {}).get("status")], ["最终状态", s.lifecycle.label()],
            ["平台/运行时为该岗位新增代码", "0 行（P3 架构测试 tests/test_ops_contract.py 强制）"]]
    return ("E6 契约测试岗位 ops_oncall", ["指标", "结果"], rows)


def e7():
    env = fresh_env()
    p = platform()
    tids = [make_task(p, goal=GOAL + f"（{i}）") for i in range(3)]
    slow = {"DE_MOCK_LATENCY": "0.15"}  # keep tasks in flight while the worker is frozen
    a = worker_proc(env, slow, wait=False)
    b = worker_proc(env, slow, wait=False)
    time.sleep(2.5)
    a.send_signal(signal.SIGSTOP)      # long GC pause / VM freeze
    time.sleep(6)                      # > lease TTL (3s): its tasks are taken over by b
    a.send_signal(signal.SIGCONT)      # the zombie wakes up and tries to keep writing
    for proc in (a, b):
        proc.wait(timeout=180)
    worker_proc(env)
    from de.observability import platform_log
    fenced = [r for r in platform_log.read(p.data_dir) if r["event"] == "fenced"]
    rows = []
    for t in tids:
        s = st(p, t)
        dl, dr = dup_counts(p, t)
        rows.append([t[-8:], s.lifecycle.label(), s.attempt, dl, dr])
    rows.append(["被 fencing 拒绝的僵尸写入", len(fenced), "", "", ""])
    return ("E7 并发与 fencing（SIGSTOP 冻结一个 worker）", ["任务", "最终状态", "attempts", "重复决策", "重复结果"], rows)


def e12():
    env = fresh_env()
    p = platform()
    tid = make_task(p)
    runs = 0
    for _ in range(5):
        runs += 1
        if worker_proc(env, {"DE_FAULT_CRASH_TOOL": "fetch_url:gamma.example"}).returncode == 0:
            break
    s = st(p, tid)
    acts = [e.payload["action"] for e in p.store.events(tid) if e.type == "crash_guard.action"]
    return ("E12 反复崩溃（poison task）", ["指标", "结果"],
            [["worker 启动次数", runs], ["CrashGuard 动作", acts], ["崩溃次数", s.crash.get("total")],
             ["最终状态", s.lifecycle.label()]])


def e14():
    env = fresh_env()
    p = platform()
    from de.observability.diff import diff
    from de.observability.fork import fork
    from de.platform.scheduler import Worker
    from de.runtime.state import fold
    tid = make_task(p)
    asyncio.run(Worker(p).run(until_idle=True, max_seconds=60))
    evs = p.store.events(tid)
    cut = next(e.seq for e in evs if e.type == "step.started" and e.payload["step"] == 10)
    exp = fold([e for e in evs if e.seq < cut])
    nid = fork(p, tid, 10, inject_message="只关注上下文管理", replay_tools=True)
    got = fold([e for e in p.store.events(nid) if e.type not in ("task.forked", "human.message")])

    def strip(x):
        if isinstance(x, dict):
            return {k: strip(v) for k, v in x.items() if k not in ("event", "started_ev")}
        return [strip(v) for v in x] if isinstance(x, list) else x
    fields = ("plan", "notes", "sources", "acceptance", "issues", "subagents", "lc", "steps_completed")
    eq = {f: strip(getattr(exp, f)) == strip(getattr(got, f)) for f in fields}
    asyncio.run(Worker(p).run(until_idle=True, max_seconds=60))
    d = diff(p, tid, nid).splitlines()
    return ("E14 分叉重放", ["指标", "结果"],
            [["分叉点状态逐字段一致", all(eq.values())], ["比较字段", ", ".join(fields)],
             ["分叉任务最终状态", st(p, nid).lifecycle.label()], ["diff 首行", d[1] if len(d) > 1 else ""]])


def table(title, head, rows) -> str:
    out = [f"### {title}", "", "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    for r in rows:
        out.append("| " + " | ".join(str(x).replace("|", "\\|") for x in r) + " |")
    return "\n".join(out) + "\n"


def main():
    RESULTS.mkdir(parents=True, exist_ok=True)
    which = sys.argv[1:] or ["e1", "e2", "e6", "e7", "e12", "e14"]
    parts = [f"# 实验结果（离线替身：mock 模型 + mock 网页；{time.strftime('%Y-%m-%d %H:%M')}）\n",
             "所有平台机制真实运行；只有模型与互联网是确定性替身。复现：`python experiments/run_experiments.py`\n"]
    for name in which:
        t0 = time.time()
        title, head, rows = globals()[name]()
        parts.append(table(title, head, rows) + f"\n（耗时 {time.time() - t0:.1f}s）\n")
        print(parts[-1])
    (RESULTS / "summary.md").write_text("\n".join(parts), encoding="utf-8")
    print(f"written {RESULTS / 'summary.md'}")


if __name__ == "__main__":
    main()
