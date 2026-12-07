"""Trace views (DESIGN §12.2): decision paths, not code paths."""
from __future__ import annotations

import json
import time
from collections import defaultdict

from . import platform_log
from ..runtime.commit import load_state
from ..runtime.state import fold


def _t(ts):
    return time.strftime("%H:%M:%S", time.localtime(ts))


def _short(x, n=90):
    s = x if isinstance(x, str) else json.dumps(x, ensure_ascii=False)
    s = s.replace("\n", " ")
    return s if len(s) <= n else s[:n] + "…"


def timeline(p, tid: str) -> str:
    evs = p.store.events(tid)
    out = []
    steps = defaultdict(list)
    for e in evs:
        steps[e.step].append(e)
    plat = {(r.get("attempt"), r["event"]): r for r in platform_log.read(p.data_dir, tid)}
    cost_by_step = defaultdict(float)
    for e in evs:
        if e.type == "llm.responded":
            cost_by_step[e.step] += float((e.payload.get("usage") or {}).get("cost", 0))
    for e in evs:
        p_ = e.payload
        if e.type == "step.started":
            out.append(f"\n── 第{p_['step']}步 [{p_.get('phase')}{'/' + p_['mode'] if p_.get('mode') else ''}] {_t(e.ts)} (attempt {e.attempt})")
        elif e.type == "llm.responded" and p_.get("purpose") == "agent_step":
            if p_.get("text"):
                out.append(f"   💭 {_short(p_['text'], 120)}")
        elif e.type == "llm.responded":
            out.append(f"   🤖 内部模型调用 {p_.get('purpose')} ({p_.get('model')})")
        elif e.type == "tool.invoked":
            out.append(f"   → {p_['name']}({_short(p_.get('args'), 80)}) [{p_.get('effect_class')}]")
        elif e.type == "tool.succeeded":
            out.append(f"     ✓ {_short(p_.get('result_preview', ''), 100)}{' (cached)' if p_.get('cached') else ''}")
        elif e.type == "tool.failed":
            out.append(f"     ✗ {p_.get('error_class')}: {_short(p_.get('message', ''), 90)}")
        elif e.type == "tool.outcome_unknown":
            out.append(f"     ? 结果未知（恢复时发现）: {_short(p_.get('message', ''), 80)}")
        elif e.type == "llm.failed":
            out.append(f"   ⚠ 模型调用失败 {p_.get('error_class')} ({p_.get('model')}) retry={p_.get('will_retry')}")
        elif e.type == "step.completed":
            c = cost_by_step.get(p_["step"], 0)
            out.append(f"   ⏱ {p_.get('duration', 0):.2f}s" + (f"  ${c:.4f}" if c else ""))
        elif e.type == "task.status_changed":
            out.append(f"   ◆ 状态：{p_.get('label')}（{p_.get('reason')}）")
        elif e.type == "mode.changed":
            out.append(f"   ◇ 模式：{p_.get('from')} → {p_.get('to')}（{p_.get('reason')}）")
        elif e.type in ("guard.triggered", "intervention.applied", "intervention.evaluated", "progress.assessed",
                        "budget.warning", "budget.exhausted", "content.flagged", "llm.output_invalid",
                        "issue.opened", "issue.addressed", "issue.verified", "issue.reopened", "issue.waived",
                        "review.completed", "deliverable.validated", "acceptance.defined", "plan.updated",
                        "subagent.spawned", "subagent.finished", "human.message", "human.requested", "human.responded",
                        "human.feedback", "task.crash_detected", "crash_guard.action", "infra.suspended", "infra.resumed",
                        "task.attempt_started", "task.lease_released", "error.platform", "context.compacted",
                        "task.created", "task.forked", "task.outcome", "task.delivered", "budget.added",
                        "memory.injected", "approval.resolved"):
            out.append(f"   • {e.type} {_short(_brief(e), 110)}")
    for (att, kind), r in sorted(plat.items(), key=lambda x: x[1]["ts"]):
        if kind in ("fenced", "runner_error", "lease_revoked", "lease_lost"):
            out.append(f"[platform] {_t(r['ts'])} attempt {att}: {kind} {_short(r, 100)}")
    return "\n".join(out).strip()


def _brief(e) -> dict | str:
    p = e.payload
    t = e.type
    if t == "plan.updated":
        return {"v": p["version"], "reason": p.get("reason"), "diff": p.get("diff")}
    if t == "progress.assessed":
        return {"verdict": p.get("verdict"), "detail": p.get("detail")}
    if t == "intervention.applied":
        return {"level": p.get("level"), "trigger": p.get("trigger"), "action": p.get("action")}
    if t == "acceptance.defined":
        return {"v": p.get("version"), "n": len(p.get("criteria", [])), "confirmed_by": p.get("confirmed_by"),
                "reason": p.get("reason")}
    if t == "issue.opened":
        return f"{p['issue_id']} [{p.get('severity')}/{p.get('origin')}] {p.get('description')}"
    if t == "subagent.finished":
        return {"child": p.get("child_task_id"), "status": p.get("final_status"), "notes": len(p.get("notes", []))}
    if t == "task.created":
        return {"role": p.get("role"), "goal": p.get("goal"), "role_version": p.get("role_version")}
    if t == "task.outcome":
        return {k: p.get(k) for k in ("final_status", "reason", "failure_tags", "cost")}
    return {k: v for k, v in p.items() if k not in ("traceback_blob", "notes", "criteria", "items", "metrics")}


def step_detail(p, tid: str, n: int) -> str:
    evs = [e for e in p.store.events(tid) if e.step == n]
    out = []
    for e in evs:
        if e.type == "llm.requested":
            out.append(f"== llm.requested ({e.payload.get('purpose')}, tier={e.payload.get('tier')}) id={e.id}")
            out.append("context_manifest: " + json.dumps(e.payload.get("context_manifest"), ensure_ascii=False))
            if e.payload.get("prompt_blob"):
                pr = p.blobs.get_json(e.payload["prompt_blob"])
                out.append("---- system ----\n" + pr.get("system", "")[:3000])
                out.append("---- user (projection) ----\n" + pr.get("user", ""))
                if pr.get("tools"):
                    out.append("---- tools ---- " + ", ".join(pr["tools"]))
        elif e.type == "llm.responded":
            out.append(f"== llm.responded model={e.payload.get('model')} usage={e.payload.get('usage')}")
            out.append(e.payload.get("text", ""))
            for c in e.payload.get("tool_calls", []):
                out.append(f"  tool_call {c.get('name')} {json.dumps(c.get('args'), ensure_ascii=False)[:800]}")
        elif e.type.startswith("tool."):
            out.append(f"== {e.type} {json.dumps(e.payload, ensure_ascii=False)[:1500]}")
        else:
            out.append(f"== {e.type} {_short(e.payload, 300)}")
    return "\n".join(out) or f"第 {n} 步没有事件"


def plan_history(p, tid: str) -> str:
    st = load_state(p, tid)
    out = []
    for e in p.store.events(tid):
        if e.type == "plan.updated":
            out.append(f"v{e.payload['version']} (第{e.step}步) 原因：{e.payload.get('reason')}  diff={e.payload.get('diff')}")
            for i in e.payload["items"]:
                out.append(f"    {i.get('id')} [{i.get('status')}] {i.get('title')}")
    return "\n".join(out) or "无计划"


def cost(p, tid: str) -> str:
    rows = p.store.conn.execute("SELECT tier, model, COUNT(*) n, SUM(input_tokens) i, SUM(output_tokens) o, SUM(cost) c "
                                "FROM usage WHERE task_id=? GROUP BY tier, model", (tid,)).fetchall()
    out = [f"{r['tier']:<7} {r['model']:<22} calls={r['n']:<4} in={r['i']:<8} out={r['o']:<7} ${r['c']:.4f}" for r in rows]
    st = load_state(p, tid)
    for cid, ch in st.subagents.items():
        out.append(f"子任务 {cid} {ch.get('status')} ${float(ch.get('cost') or 0):.4f}")
    out.append(f"总计（含子任务）: ${st.usage['cost'] + sum(float(c.get('cost') or 0) for c in st.subagents.values()):.4f}  "
               f"steps={st.steps_completed} active={st.usage['active_seconds']:.1f}s")
    return "\n".join(out)


def errors(p, tid: str) -> str:
    kinds = ("llm.failed", "tool.failed", "tool.outcome_unknown", "guard.triggered", "llm.output_invalid", "error.platform",
             "task.crash_detected", "crash_guard.action", "infra.suspended", "content.flagged", "budget.exhausted")
    out = [f"第{e.step}步 {e.type} {_short(e.payload, 140)}" for e in p.store.events(tid) if e.type in kinds]
    return "\n".join(out) or "无错误"


def tree(p, tid: str, depth: int = 0) -> str:
    row = p.store.task(tid)
    if not row:
        return ""
    lc = json.loads(row["lifecycle"] or "{}")
    from ..platform.lifecycle import Lifecycle
    line = "  " * depth + f"{tid} [{row['role']}] {Lifecycle.from_dict(lc).label()}  {row['goal'][:50]}"
    kids = p.store.tasks("parent_id=?", (tid,))
    return "\n".join([line] + [tree(p, k["id"], depth + 1) for k in kids])


def acceptance(p, tid: str) -> str:
    out = []
    for e in p.store.events(tid):
        if e.type == "acceptance.defined":
            out.append(f"v{e.payload['version']} ({e.payload.get('reason')}; confirmed_by={e.payload.get('confirmed_by')})")
            for c in e.payload["criteria"]:
                out.append(f"   {c['id']} [{c.get('check')}/{c.get('source')}] {c['text']}")
        elif e.type == "acceptance.checked":
            for r in e.payload["results"]:
                out.append(f"   第{e.step}步 判定 {r['criterion_id']}: {r['status']} — {_short(r.get('evidence', ''), 100)}")
    st = load_state(p, tid)
    m = st.acceptance.get("matrix")
    if m:
        out.append("覆盖矩阵：")
        for k, c in (m.get("cells") or {}).items():
            out.append(f"   {k.replace('|', ' × ')}: {c['status']} {c.get('note_ids') or c.get('tried_queries') or ''}")
    return "\n".join(out) or "无验收清单"


def issues(p, tid: str) -> str:
    st = load_state(p, tid)
    out = []
    for iid, i in st.issues.items():
        out.append(f"{iid} [{i['severity']}/{i['origin']}] {i['description']}")
        for h in i["history"]:
            d = h.get("detail") or {}
            out.append(f"     → {h['status']} {_short(d.get('explanation') or d.get('reason') or '', 100)}")
    return "\n".join(out) or "无问题单"


def interventions(p, tid: str) -> str:
    st = load_state(p, tid)
    out = []
    for i in st.interventions:
        out.append(f"{i['intervention_id']} L{i['level']} {i['trigger']} → {i['action']}  期望：{i['expect']}  "
                   f"结果：{i['status']} {i.get('metrics_delta') or ''}\n     {i.get('detail', '')}")
    return "\n".join(out) or "无干预"
