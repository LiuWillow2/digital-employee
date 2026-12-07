"""`de` command line (DESIGN §16). No complex UI by design: CLI + a read-only trace viewer."""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time


def _platform():
    from .platform.context import Platform
    return Platform()


def _tid(p, s: str) -> str:
    row = p.store.find_task(s)
    if not row:
        sys.exit(f"找不到任务：{s}")
    return row["id"]


def _label(row) -> str:
    from .platform.lifecycle import Lifecycle
    return Lifecycle.from_dict(json.loads(row["lifecycle"] or "{}")).label()


def run_foreground(p, tid: str, interactive: bool | None = None, max_seconds: float | None = None):
    from .platform.inbox import Inbox
    from .platform.scheduler import Worker
    from .runtime.commit import load_state
    if interactive is None:
        interactive = sys.stdin.isatty()
    while True:
        w = Worker(p, concurrency=int(os.environ.get("DE_CONCURRENCY", "4")))
        asyncio.run(w.run(until_idle=True, only={tid}, wait_timers_s=120, max_seconds=max_seconds))
        row = p.store.task(tid)
        st = load_state(p, tid)
        print(f"\n[{tid}] {_label(row)}  steps={st.steps_completed} cost=${st.usage['cost']:.4f}")
        if row["status"] == "WAITING" and row["wait_reason"] in ("human", "approval") and st.open_request:
            q = st.open_request
            print(f"\n❓ {q.get('question')}")
            if q.get("options"):
                print(f"   选项：{q['options']}（超时默认：{q.get('default_action')}）")
            if not interactive:
                cmd = "approve" if row["wait_reason"] == "approval" else "answer"
                print(f"\n用 `de {cmd} {tid} ...` 回复后执行 `de worker --until-idle`（或加 --run）继续。")
                return
            ans = input("> ").strip()
            if row["wait_reason"] == "approval":
                Inbox(p).approve(tid, approved=ans.lower() not in ("n", "no", "拒绝", "deny"), comment=ans)
            else:
                Inbox(p).answer(tid, ans or q.get("default_action") or "确认")
            continue
        if row["status"] == "DELIVERED":
            path = p.workspace(tid) / ((st.task.get("deliverable") or {}).get("path") or "report.md")
            print(f"📄 交付物：{path}")
            print(f"验收：de accept {tid} [--rating 5] | de reject {tid} --comment '...' [--add-budget 2]")
        elif row["status"] in ("CLOSED", "FAILED", "CANCELLED"):
            print(f"结果：{json.dumps(st.outcome, ensure_ascii=False)}")
        elif row["status"] == "WAITING":
            print(f"等待中：{row['wait_reason']}（de status {tid} 查看）")
        return


def cmd_run(a):
    from .platform.tasks import create_task
    from .roles.loader import load_role
    p = _platform()
    role = load_role(a.role)
    budgets = {}
    if a.budget_cost:
        budgets["max_cost_usd"] = a.budget_cost
    if a.budget_steps:
        budgets["max_steps"] = a.budget_steps
    if a.budget_minutes:
        budgets["max_active_minutes"] = a.budget_minutes
    ov = {}
    if a.confirm:
        ov["confirm"] = a.confirm
    with p.store.tx() as tx:
        tid, created = create_task(p, tx, role, a.goal, constraints=a.constraints or "", budgets=budgets, overrides=ov,
                                   principal=a.principal, client_request_id=a.request_id,
                                   deadline=time.time() + a.deadline_minutes * 60 if a.deadline_minutes else None)
    print(f"任务 {tid}（{'新建' if created else '已存在，幂等返回'}） role={role.id} role_version={role.version}")
    if not a.detach:
        run_foreground(p, tid, interactive=a.interactive)


def cmd_worker(a):
    from .platform.scheduler import Worker
    p = _platform()
    w = Worker(p, concurrency=a.concurrency, roles=set(a.roles.split(",")) if a.roles else None)
    print(f"worker {w.worker_id} 启动（concurrency={w.concurrency}）")
    asyncio.run(w.run(until_idle=a.until_idle, wait_timers_s=120 if a.until_idle else 0))


def cmd_status(a):
    p = _platform()
    if not a.task:
        rows = p.store.tasks("parent_id IS NULL" if not a.all else "1=1")
        for r in rows[-30:]:
            print(f"{r['id']}  {r['role']:<11} {_label(r):<40} {r['goal'][:50]}")
        return
    from .runtime.commit import load_state
    from .runtime.guards import Guards
    tid = _tid(p, a.task)
    row = p.store.task(tid)
    st = load_state(p, tid)
    print(f"{tid} [{row['role']} {row['role_version']}] {_label(row)}\n目标：{row['goal']}")
    print(f"attempt={row['attempt']} lease={row['lease_owner'] or '-'} steps={st.steps_completed} "
          f"cost=${st.usage['cost']:.4f} sources={len(st.sources)} notes={len(st.notes)} issues={len(st.issues)}")
    if st.plan["items"]:
        print(f"计划 v{st.plan['version']}：")
        for i in st.plan["items"]:
            print(f"  [{i.get('status')}] {i.get('id')} {i.get('title')}")
    if st.open_request:
        print(f"等待回答：{st.open_request.get('question')}")
    for t in st.trajectory[-5:]:
        print(f"  第{t['step']}步 {t['phase']}/{t.get('mode') or '-'}: " +
              ", ".join(f"{c['name']}{'✓' if c['ok'] else ('?' if c['ok'] is None else '✗')}" for c in t["calls"]))


def _maybe_run(p, tid, a):
    if getattr(a, "run", False):
        run_foreground(p, tid, interactive=False)


def cmd_human(a):
    from .platform.inbox import Inbox, InboxError
    p = _platform()
    tid = _tid(p, a.task)
    ib = Inbox(p)
    try:
        if a.cmd == "say":
            print(ib.say(tid, a.text))
        elif a.cmd == "answer":
            print(ib.answer(tid, a.text))
        elif a.cmd == "approve":
            print(ib.approve(tid, approved=not a.deny, comment=a.comment or ""))
        elif a.cmd in ("pause", "resume", "cancel"):
            print(ib.control(tid, a.cmd, reason=getattr(a, "reason", "") or ""))
        elif a.cmd == "accept":
            print(ib.accept(tid, rating=a.rating, comment=a.comment or ""))
        elif a.cmd == "reject":
            print("新问题单：", ib.reject(tid, a.comment, add_budget=a.add_budget))
        elif a.cmd == "waive":
            ib.waive(tid, a.issue, a.reason)
            print("ok")
    except InboxError as e:
        sys.exit(str(e))
    _maybe_run(p, tid, a)


def cmd_budget(a):
    from .platform.inbox import Inbox
    p = _platform()
    tid = _tid(p, a.task)
    Inbox(p).budget_add(tid, cost=a.cost, steps=a.steps, minutes=a.minutes)
    print("ok")


def cmd_trace(a):
    from .observability import provenance, trace
    p = _platform()
    tid = _tid(p, a.task)
    v = a.view
    if v == "timeline":
        print(trace.timeline(p, tid))
    elif v == "step":
        print(trace.step_detail(p, tid, int(a.n)))
    elif v == "why":
        print(provenance.why(p, tid, cite=a.cite, note=a.note, line=a.line))
    elif v == "otel":
        from .observability.analyze import otel_export
        print(json.dumps(otel_export(p, tid), ensure_ascii=False, indent=1))
    else:
        print(getattr(trace, {"plan": "plan_history"}.get(v, v))(p, tid))


def cmd_fork(a):
    from .observability.fork import fork
    p = _platform()
    models = dict(kv.split("=", 1) for kv in a.model) if a.model else None
    nid = fork(p, _tid(p, a.task), a.from_step, prompt_file=a.override_prompt, models=models,
               disable_tools=a.disable_tool, inject_message=a.inject_message, replay_tools=a.replay_tools,
               role_version=a.role_version)
    print(f"分叉任务 {nid}")
    if a.run:
        run_foreground(p, nid, interactive=False)


def cmd_retry(a):
    from .observability.fork import retry
    p = _platform()
    nid = retry(p, _tid(p, a.task))
    print(f"重试任务 {nid}")
    if a.run:
        run_foreground(p, nid, interactive=False)


def cmd_misc(a):
    p = _platform()
    if a.cmd == "diff":
        from .observability.diff import diff
        print(diff(p, _tid(p, a.a), _tid(p, a.b)))
    elif a.cmd == "explain":
        from .observability.explain import explain
        print(explain(p, _tid(p, a.task)))
    elif a.cmd == "rebuild":
        from .platform.rebuild import rebuild
        print(rebuild(p, _tid(p, a.task) if a.task else None))
    elif a.cmd == "materialize":
        from .platform.rebuild import materialize
        print(materialize(p, _tid(p, a.task), a.at_seq))
    elif a.cmd == "analyze":
        from .observability.analyze import analyze
        print(analyze(p, a.role, a.since))
    elif a.cmd == "roles":
        from .roles.loader import list_roles, load_role
        for r in list_roles():
            d = load_role(r)
            print(f"{r:<12} v{d.version} phases={d.spec['phases']} trigger={d.trigger.get('kind')} — {d.description}")


def cmd_eval(a):
    from .observability.analyze import eval_add
    p = _platform()
    if a.action == "add":
        print(eval_add(p, _tid(p, a.task)))
        return
    from .platform.tasks import create_task
    from .roles.loader import load_role
    path = p.data_dir / "evalset.jsonl"
    if not path.exists():
        sys.exit("评测集为空：先 de eval add <task>")
    ids = []
    for line in path.read_text(encoding="utf-8").splitlines():
        rec = json.loads(line)
        if a.role and rec["role"] != a.role:
            continue
        with p.store.tx() as tx:
            tid, _ = create_task(p, tx, load_role(rec["role"]), rec["goal"], overrides={"confirm": "auto"})
        ids.append((rec["task_id"], tid))
    from .platform.scheduler import Worker
    asyncio.run(Worker(p).run(until_idle=True))
    from .runtime.commit import load_state
    for old, new in ids:
        s = load_state(p, new)
        print(f"{old} → {new}: {s.lifecycle.label()} issues={len(s.issues)} cost=${s.usage['cost']:.4f}")


def cmd_trigger(a):
    from .platform import triggers
    p = _platform()
    if a.action == "fire":
        payload = json.loads(a.payload)
        tid, created = triggers.fire(p, a.role, payload, str(payload.get("id") or time.time()))
        print(f"任务 {tid}（{'新建' if created else '重复事件，幂等返回'}）")
        return
    srv = triggers.serve(p, port=a.port)
    print(f"监听 http://127.0.0.1:{a.port}/trigger/<role>（POST JSON）")
    srv.serve_forever()


def cmd_memory(a):
    from .platform.knowledge.memory import MemoryService
    p = _platform()
    ms = MemoryService(p.store)
    if a.action == "add":
        print(ms.write(a.scope, a.text, source_task_id=None, written_by="human:cli"))
    elif a.action == "revoke":
        ms.revoke(a.scope, a.entry, a.text or "revoked")
        print("ok")
    else:
        for r in p.store.conn.execute("SELECT * FROM memory_index ORDER BY scope"):
            print(f"{r['scope']:<24} {r['entry_id']} {'(revoked) ' if r['revoked'] else ''}{r['text'][:80]}  ← {r['source_task_id']}")


def cmd_viewer(a):
    from .observability.viewer import serve
    p = _platform()
    print(f"Trace viewer: http://127.0.0.1:{a.port}")
    serve(p, a.port)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="de", description="研究数字员工")
    sp = ap.add_subparsers(dest="cmd", required=True)

    r = sp.add_parser("run", help="委派任务（默认前台运行）")
    r.add_argument("role")
    r.add_argument("goal")
    r.add_argument("--constraints")
    r.add_argument("--budget-cost", type=float)
    r.add_argument("--budget-steps", type=int)
    r.add_argument("--budget-minutes", type=float)
    r.add_argument("--deadline-minutes", type=float)
    r.add_argument("--confirm", choices=["ask", "auto"])
    r.add_argument("--principal", default="default")
    r.add_argument("--request-id", help="幂等键：重复提交返回同一任务")
    r.add_argument("--detach", action="store_true")
    r.add_argument("--interactive", action="store_true", default=None)
    r.set_defaults(fn=cmd_run)

    w = sp.add_parser("worker")
    w.add_argument("--concurrency", type=int)
    w.add_argument("--roles")
    w.add_argument("--until-idle", action="store_true")
    w.set_defaults(fn=cmd_worker)

    s = sp.add_parser("status")
    s.add_argument("task", nargs="?")
    s.add_argument("--all", action="store_true")
    s.set_defaults(fn=cmd_status)

    for name, args in [("say", ["text"]), ("answer", ["text"]), ("pause", []), ("resume", []), ("cancel", [])]:
        x = sp.add_parser(name)
        x.add_argument("task")
        for ar in args:
            x.add_argument(ar)
        x.add_argument("--run", action="store_true", help="之后继续前台运行")
        x.set_defaults(fn=cmd_human)
    x = sp.add_parser("approve")
    x.add_argument("task")
    x.add_argument("--deny", action="store_true")
    x.add_argument("--comment")
    x.add_argument("--run", action="store_true")
    x.set_defaults(fn=cmd_human)
    x = sp.add_parser("accept")
    x.add_argument("task")
    x.add_argument("--rating", type=int)
    x.add_argument("--comment")
    x.set_defaults(fn=cmd_human)
    x = sp.add_parser("reject")
    x.add_argument("task")
    x.add_argument("--comment", required=True)
    x.add_argument("--add-budget", type=float)
    x.add_argument("--run", action="store_true")
    x.set_defaults(fn=cmd_human)
    x = sp.add_parser("waive")
    x.add_argument("task")
    x.add_argument("issue")
    x.add_argument("--reason", required=True)
    x.set_defaults(fn=cmd_human)

    b = sp.add_parser("budget")
    b.add_argument("action", choices=["add"])
    b.add_argument("task")
    b.add_argument("--cost", type=float, default=0)
    b.add_argument("--steps", type=int, default=0)
    b.add_argument("--minutes", type=float, default=0)
    b.set_defaults(fn=cmd_budget)

    t = sp.add_parser("trace")
    t.add_argument("view", choices=["timeline", "step", "why", "plan", "cost", "errors", "tree", "acceptance", "issues",
                                    "interventions", "otel"])
    t.add_argument("task")
    t.add_argument("n", nargs="?")
    t.add_argument("--cite")
    t.add_argument("--note")
    t.add_argument("--line", type=int)
    t.set_defaults(fn=cmd_trace)

    f = sp.add_parser("fork")
    f.add_argument("task")
    f.add_argument("--from-step", type=int, required=True)
    f.add_argument("--override-prompt")
    f.add_argument("--model", action="append", help="tier=model")
    f.add_argument("--disable-tool", action="append")
    f.add_argument("--inject-message")
    f.add_argument("--replay-tools", action="store_true")
    f.add_argument("--role-version", choices=["source", "latest"], default=None)
    f.add_argument("--run", action="store_true")
    f.set_defaults(fn=cmd_fork)
    x = sp.add_parser("retry")
    x.add_argument("task")
    x.add_argument("--run", action="store_true")
    x.set_defaults(fn=cmd_retry)

    x = sp.add_parser("diff")
    x.add_argument("a")
    x.add_argument("b")
    x.set_defaults(fn=cmd_misc)
    for name in ("explain",):
        x = sp.add_parser(name)
        x.add_argument("task")
        x.set_defaults(fn=cmd_misc)
    x = sp.add_parser("rebuild")
    x.add_argument("task", nargs="?")
    x.set_defaults(fn=cmd_misc)
    x = sp.add_parser("materialize")
    x.add_argument("task")
    x.add_argument("--at-seq", type=int)
    x.set_defaults(fn=cmd_misc)
    x = sp.add_parser("analyze")
    x.add_argument("--role")
    x.add_argument("--since", type=float, help="天")
    x.set_defaults(fn=cmd_misc)
    x = sp.add_parser("roles")
    x.set_defaults(fn=cmd_misc)

    e = sp.add_parser("eval")
    e.add_argument("action", choices=["add", "run"])
    e.add_argument("task", nargs="?")
    e.add_argument("--role")
    e.set_defaults(fn=cmd_eval)

    g = sp.add_parser("trigger")
    g.add_argument("action", choices=["serve", "fire"])
    g.add_argument("role", nargs="?")
    g.add_argument("--payload", default="{}")
    g.add_argument("--port", type=int, default=8787)
    g.set_defaults(fn=cmd_trigger)

    m = sp.add_parser("memory")
    m.add_argument("action", choices=["add", "list", "revoke"])
    m.add_argument("--scope", default="principal/default")
    m.add_argument("--text")
    m.add_argument("--entry")
    m.set_defaults(fn=cmd_memory)

    v = sp.add_parser("viewer")
    v.add_argument("--port", type=int, default=8790)
    v.set_defaults(fn=cmd_viewer)

    a = ap.parse_args(argv)
    a.fn(a)


if __name__ == "__main__":
    main()
