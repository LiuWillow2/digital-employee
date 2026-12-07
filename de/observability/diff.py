"""Run comparison (DESIGN §12.5): first divergence + plan / sources / coverage / acceptance / cost."""
from __future__ import annotations

import json

from ..runtime.commit import load_state


def _calls_by_step(p, tid):
    out = {}
    for e in p.store.events(tid):
        if e.type == "tool.invoked" and e.step is not None:
            out.setdefault(e.step, []).append(f"{e.payload['name']}({json.dumps(e.payload.get('args'), ensure_ascii=False, sort_keys=True)[:100]})")
    return out


def diff(p, a: str, b: str) -> str:
    sa, sb = load_state(p, a), load_state(p, b)
    ca, cb = _calls_by_step(p, a), _calls_by_step(p, b)
    out = [f"A={a} {sa.lifecycle.label()}   B={b} {sb.lifecycle.label()}"]
    first = None
    for s in sorted(set(ca) | set(cb)):
        if ca.get(s) != cb.get(s):
            first = s
            break
    if first is None:
        out.append("工具调用序列完全一致")
    else:
        out.append(f"第一个分歧点：第 {first} 步")
        out.append(f"   A: {ca.get(first)}")
        out.append(f"   B: {cb.get(first)}")
    ua = {s.get("url") for s in sa.sources.values()}
    ub = {s.get("url") for s in sb.sources.values()}
    out.append(f"来源：A {len(ua)} / B {len(ub)}；仅A {sorted(ua - ub)[:5]}；仅B {sorted(ub - ua)[:5]}")
    out.append(f"计划版本：A v{sa.plan['version']} / B v{sb.plan['version']}；笔记：A {len(sa.notes)} / B {len(sb.notes)}")
    ma = (sa.acceptance.get("matrix") or {}).get("cells") or {}
    mb = (sb.acceptance.get("matrix") or {}).get("cells") or {}
    dm = {k: (ma.get(k, {}).get("status"), mb.get(k, {}).get("status")) for k in set(ma) | set(mb)
          if ma.get(k, {}).get("status") != mb.get(k, {}).get("status")}
    out.append(f"覆盖矩阵差异：{dm or '无'}")
    ra = {k: v["status"] for k, v in sa.acceptance.get("results", {}).items()}
    rb = {k: v["status"] for k, v in sb.acceptance.get("results", {}).items()}
    out.append(f"验收结果：A {ra} / B {rb}")
    out.append(f"问题单：A {len(sa.issues)} / B {len(sb.issues)}；步数：A {sa.steps_completed} / B {sb.steps_completed}；"
               f"成本：A ${sa.usage['cost']:.4f} / B ${sb.usage['cost']:.4f}")
    return "\n".join(out)
