"""Cross-task analysis (DESIGN §9.5, §12.4) + a minimal eval set + OTel export."""
from __future__ import annotations

import json
import time
from collections import Counter
from pathlib import Path


def analyze(p, role: str | None = None, since_days: float | None = None) -> str:
    q = "SELECT * FROM outcomes WHERE 1=1"
    args = []
    if role:
        q += " AND role=?"
        args.append(role)
    if since_days:
        q += " AND ended_at>?"
        args.append(time.time() - since_days * 86400)
    rows = [dict(r) for r in p.store.conn.execute(q, args)]
    if not rows:
        return "没有已结束的任务"
    st = Counter(r["final_status"] + (f"({r['reason']})" if r["reason"] else "") for r in rows)
    tags = Counter(t for r in rows for t in json.loads(r["failure_tags"] or "[]"))
    hv = Counter(r["human_verdict"] or "none" for r in rows)
    cost = [r["cost"] or 0 for r in rows]
    fails = Counter()
    for r in rows:
        for e in p.store.events(r["task_id"]):
            if e.type == "acceptance.checked":
                for x in e.payload["results"]:
                    if x["status"] == "fail":
                        fails[x["criterion_id"]] += 1
    out = [f"任务数 {len(rows)}；状态分布 {dict(st)}", f"失败标签 {dict(tags)}", f"人工验收 {dict(hv)}",
           f"成本 平均 ${sum(cost) / len(cost):.4f} 最大 ${max(cost):.4f}",
           f"最常不通过的验收条目 {fails.most_common(5)}", "代表性任务："]
    for t, _ in tags.most_common(3):
        ex = next((r for r in rows if t in json.loads(r["failure_tags"] or "[]")), None)
        if ex:
            out.append(f"   {t}: de trace timeline {ex['task_id']}   # {ex['goal'][:40]}")
    return "\n".join(out)


def eval_add(p, task_id: str) -> Path:
    row = p.store.task(task_id)
    from ..runtime.commit import load_state
    st = load_state(p, task_id)
    path = Path(p.data_dir) / "evalset.jsonl"
    rec = {"task_id": task_id, "role": row["role"], "goal": row["goal"], "criteria": st.acceptance.get("criteria"),
           "human": [f for f in st.feedback], "added_at": time.time()}
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return path


def otel_export(p, task_id: str) -> dict:
    """OTLP-style JSON: one trace per task, a span per step, child spans for model / tool calls."""
    import hashlib
    trace_id = hashlib.sha256(task_id.encode()).hexdigest()[:32]
    spans, open_ = [], {}
    for e in p.store.events(task_id):
        if e.type == "step.started":
            open_[("step", e.payload["step"])] = e
        elif e.type == "step.completed" and ("step", e.payload["step"]) in open_:
            s = open_.pop(("step", e.payload["step"]))
            spans.append({"traceId": trace_id, "spanId": s.id[-16:], "name": f"step {e.payload['step']}",
                          "startTimeUnixNano": int(s.ts * 1e9), "endTimeUnixNano": int(e.ts * 1e9),
                          "attributes": {"phase": s.payload.get("phase"), "mode": s.payload.get("mode")}})
        elif e.type in ("llm.requested", "tool.invoked"):
            open_[(e.type, e.payload.get("call_id") or e.id)] = e
        elif e.type == "llm.responded":
            req = next((v for k, v in open_.items() if k[0] == "llm.requested" and v.id in e.caused_by), None)
            if req:
                spans.append({"traceId": trace_id, "spanId": e.id[-16:], "name": f"llm {e.payload.get('purpose')}",
                              "startTimeUnixNano": int(req.ts * 1e9), "endTimeUnixNano": int(e.ts * 1e9),
                              "attributes": {"model": e.payload.get("model"), **(e.payload.get("usage") or {})}})
        elif e.type in ("tool.succeeded", "tool.failed", "tool.outcome_unknown"):
            inv = open_.pop(("tool.invoked", e.payload["call_id"]), None)
            if inv:
                spans.append({"traceId": trace_id, "spanId": e.id[-16:], "name": f"tool {inv.payload['name']}",
                              "startTimeUnixNano": int(inv.ts * 1e9), "endTimeUnixNano": int(e.ts * 1e9),
                              "attributes": {"ok": e.type == "tool.succeeded", "effect": inv.payload.get("effect_class")}})
    return {"resourceSpans": [{"resource": {"attributes": {"service.name": "digital-employee", "task_id": task_id}},
                               "scopeSpans": [{"spans": spans}]}]}
