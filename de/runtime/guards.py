"""Guards (DESIGN §8.3) and the budget model (§4.2.4)."""
from __future__ import annotations

import time

from ..platform.lifecycle import REVISE, SCOPE, VERIFY, WORK, WRAPUP
from ..platform.tools.registry import ToolResult

DIMS = ("steps", "cost", "active_seconds")


class Guards:
    def __init__(self, runner):
        self.r = runner

    # ------------------------------------------------------------ budget model
    def limits(self) -> tuple[dict, dict]:
        st = self.r.state
        b = st.task.get("budgets") or {}
        total = {"steps": float(b.get("max_steps", 100)), "cost": float(b.get("max_cost_usd", 5)),
                 "active_seconds": float(b.get("max_active_minutes", 60)) * 60}
        reserve = float(st.task.get("finalize_reserve") or self.r.role.finalize_reserve or 0.15)
        extra = st.budget_extra
        work = {d: total[d] * (1 - reserve) + extra.get(d, 0) for d in DIMS}
        tot = {d: total[d] + extra.get(d, 0) for d in DIMS}
        return work, tot

    def used(self) -> dict:
        st = self.r.state
        child_cost = sum(float(ch.get("cost") or 0) for ch in st.subagents.values())
        elapsed = time.monotonic() - self.r.step_t0 if self.r.step_t0 and st.current else 0
        return {"steps": st.steps_completed + (1 if st.current else 0), "cost": st.usage["cost"] + child_cost,
                "active_seconds": st.usage["active_seconds"] + elapsed}

    def work_ratio(self) -> tuple[float, str]:
        work, _ = self.limits()
        u = self.used()
        return max(((u[d] / work[d]) if work[d] else 0, d) for d in DIMS)

    def budget_line(self) -> str:
        work, tot = self.limits()
        u = self.used()
        return ("## 预算\n" + "；".join(f"{d}: {u[d]:.2f}/{work[d]:.2f}（工作预算）" if d != "steps"
                                      else f"steps: {int(u[d])}/{int(work[d])}（工作预算）" for d in DIMS)
                + f"；收尾预留另有 {int(tot['steps'] - work['steps'])} 步")

    # ------------------------------------------------------------ per call
    def precheck_call(self, name: str, args: dict) -> ToolResult | None:
        import json
        st = self.r.state
        if name in st.disabled_tools:
            return ToolResult(False, f"工具 {name} 已被运行时暂时禁用（干预阶梯第 2 级）", error_type="tool_disabled",
                              hint="换一种方法推进")
        sig = name + ":" + json.dumps(args, sort_keys=True, ensure_ascii=False)
        n = st.guards["call_counts"].get(sig, 0)  # includes this invocation
        if n >= 5:
            return ToolResult(False, f"同样的调用已重复 {n} 次，拒绝执行", error_type="repeated_call",
                              hint="换参数、换工具或调整计划")
        return None

    # ------------------------------------------------------------ end of step
    def check(self):
        r = self.r
        st = r.state
        phase = st.phase
        work, tot = self.limits()
        u = self.used()
        deadline = st.task.get("deadline") or (r.row or {}).get("deadline")
        past_deadline = bool(deadline and time.time() > float(deadline))
        if phase in (SCOPE, WORK, VERIFY, REVISE):
            over = [d for d in DIMS if work[d] and u[d] >= work[d]]
            if past_deadline:
                over.append("deadline")
            if over:
                if not st.budget_flags.get("budget.exhausted:work"):
                    d = over[0]
                    r.emit("budget.exhausted", {"scope": "work", "dimension": d, "used": round(u.get(d, 0), 3),
                                                "limit": round(work.get(d, 0), 3)})
                if phase in (SCOPE, WORK):
                    r.record_intent({"kind": "wrapup", "why": f"work budget exhausted ({over[0]})"})
                else:
                    r.record_intent({"kind": "deliver", "degraded": True, "why": f"work budget exhausted ({over[0]})",
                                     "open_issues": len(st.unresolved_issues())})
                return
            ratio, d = self.work_ratio()
            if ratio >= 0.8 and not st.budget_flags.get("budget.warning:work"):
                r.emit("budget.warning", {"scope": "work", "dimension": d, "used": round(u[d], 3),
                                          "limit": round(work[d], 3)})
        elif phase == WRAPUP:
            # the reserve belongs to wrapup only: measured from the moment wrapup started, so an overshoot in
            # work (e.g. children finishing over budget) can never eat it (§4.2.4, "always a deliverable")
            entry = st.budget_flags.get("wrapup_entry") or {}
            reserve = float(st.task.get("finalize_reserve") or self.r.role.finalize_reserve or 0.15)
            base = {"steps": float((st.task.get("budgets") or {}).get("max_steps", 100)),
                    "cost": float((st.task.get("budgets") or {}).get("max_cost_usd", 5)),
                    "active_seconds": float((st.task.get("budgets") or {}).get("max_active_minutes", 60)) * 60}
            lim = {d: entry.get(d, 0) + max(base[d] * reserve, 1 if d == "steps" else 0) for d in DIMS} if entry else tot
            over = [d for d in DIMS if lim[d] and u[d] >= lim[d]]
            if over:
                if r.role.deliverable_path in st.artifacts:
                    r.record_intent({"kind": "deliver", "degraded": True, "why": "finalize reserve exhausted",
                                     "open_issues": len(st.unresolved_issues())})
                else:
                    r.record_intent({"kind": "fail", "reason": "budget", "why": "finalize reserve exhausted, no deliverable"})
                return
        # consecutive failures of the same tool
        for tool, n in st.guards["fail_streak"].items():
            if n == 3:
                r.emit("guard.triggered", {"guard": "fail_streak", "detail": {"tool": tool, "n": n},
                                           "signal": f"工具 {tool} 已连续失败 {n} 次，可能暂时不可用；换方法或换来源。"})
        # text-only streak
        recent = st.trajectory[-3:]
        if len(recent) == 3 and all(not t["calls"] for t in recent) and phase != VERIFY:
            r.emit("guard.triggered", {"guard": "text_only", "detail": {"steps": 3},
                                       "signal": "已连续 3 步没有调用工具：请继续执行，或在完成时调用 finish。"})
        # repeated calls warning (>=3)
        for sig, n in st.guards["call_counts"].items():
            if n == 3 and sig[:120] not in st.guards.get("warned", []):
                r.emit("guard.triggered", {"guard": "repeated_call", "detail": {"call": sig[:120], "n": n},
                                           "signal": f"同样的调用已出现 {n} 次（{sig[:80]}…），再重复将被拒绝。"})
