"""ProgressMonitor (DESIGN §8.2) + EscalationLadder (§9.2): the L2 intervention loop.

sense (role progress signals) -> decide (verdict) -> act (level 1..4) -> verify (expect within N steps)
-> escalate -> terminate (level 4 = wrapup). Every decision is an event.
"""
from __future__ import annotations

from ..platform.events import ulid
from ..platform.lifecycle import WORK

HINTS = {
    "stalled": "进展停滞：换关键词或换语言、换来源类型（官方文档/论文/源码/博客）、或跳过当前项，先推进其他计划项。",
    "drifting": "偏离目标：新发现与计划项关联度低。回到验收清单与计划中尚未覆盖的部分。",
    "low_quality": "来源质量偏低：优先寻找一手资料（官方文档、论文、源码、官方博客）。",
    "at_risk": "预算风险：按当前速度无法完成。收缩范围、优先完成交付物的必需部分。",
}


class Monitor:
    def __init__(self, runner):
        self.r = runner

    def maybe_assess(self):
        r = self.r
        st = r.state
        if st.phase != WORK:
            return
        every = r.role.spec["monitor"].get("every_n_steps", 5)
        done = st.steps_completed + 1  # this step is about to complete
        if done - (st.monitor.get("last_done") or 0) < every:
            return
        signals = r.plugins.signals(st)
        hist = st.monitor["history"]
        verdict, detail = "on_track", ""
        v = r.plugins.verdict(signals, hist, st)
        if v:
            verdict, detail = v
        ratio, _ = r.guards.work_ratio()
        if verdict == "on_track" and ratio >= 0.8:
            verdict, detail = "at_risk", f"工作预算已用 {ratio:.0%}"
        ready = r.plugins.ready(st, signals)
        if ready and ready.get("action") == "switch_mode" and ready.get("mode") != st.mode:
            verdict, detail = "ready", ready.get("why", "")
        r.emit("progress.assessed", {"metrics": signals, "verdict": verdict, "detail": detail, "done": done})
        if verdict == "ready":
            r.record_intent({"kind": "switch_mode", "mode": ready["mode"], "why": f"ready: {detail}"})
        elif verdict != "on_track":
            r.escalation.trigger(verdict, detail, signals)


class EscalationLadder:
    def __init__(self, runner):
        self.r = runner

    def _cfg(self, trigger: str) -> dict:
        esc = self.r.role.spec["escalation"]
        return esc.get(trigger) or {"start_level": 1, "check_within_steps": 5}

    def trigger(self, trigger: str, detail: str, signals: dict, level: int | None = None):
        st = self.r.state
        pending = [i for i in st.interventions if i["trigger"] == trigger and i["status"] == "pending"]
        if pending and level is None:
            return
        if level is None:
            prev = [i for i in st.interventions if i["trigger"] == trigger]
            level = self._cfg(trigger).get("start_level", 1)
            if prev and prev[-1]["status"] == "ineffective":
                level = max(level, prev[-1]["level"] + 1)
        if level == 3 and not self.r.role.spec["escalation"].get("allow_ask_human", True):
            level = 4
        self.act(trigger, level, detail, signals)

    def act(self, trigger: str, level: int, detail: str, signals: dict):
        r = self.r
        st = r.state
        metric = r.plugins.progress_metric
        if trigger == "at_risk":
            metric = "artifact_versions"  # expectation must match the action: at_risk -> deliverable progress
        cfg = self._cfg(trigger)
        payload = {"intervention_id": "I" + ulid()[-6:], "loop": "L2", "level": level, "trigger": trigger,
                   "detail": detail, "metric_before": signals.get(metric, 0),
                   "at_done": st.steps_completed + 1,
                   "expect": {"within_steps": cfg.get("check_within_steps", 5), "metric": metric, "min_delta": 1}}
        if level <= 1:
            payload.update(action="inject_hint", hint=f"{HINTS.get(trigger, '')}（{detail}）")
        elif level == 2:
            force = r.plugins.force(trigger, st) or {}
            act = force.get("action", "hint")
            payload.update(action=f"force:{act}", force=force,
                           hint="【强制】" + (force.get("text") or HINTS.get(trigger, "")))
            if act == "switch_mode":
                payload["expect"]["metric"] = "artifact_versions"  # judged by deliverable progress, not notes
                payload["metric_before"] = signals.get("artifact_versions", 0)
            if act == "switch_mode" and force.get("mode") and force["mode"] != st.mode:
                r.record_intent({"kind": "switch_mode", "mode": force["mode"], "why": f"L2 level 2 ({trigger})"})
            if act == "disable_tool" and force.get("tool"):
                payload["disable_tool"] = force["tool"]
            if act == "block_plan_item" and force.get("item"):
                items = [dict(i, status="blocked") if i["id"] == force["item"] else i for i in st.plan["items"]]
                r.emit("plan.updated", {"version": st.plan["version"] + 1, "items": items,
                                        "reason": f"运行时干预：{trigger}，标记 {force['item']} 为 blocked", "by": "runtime"})
        elif level == 3:
            q = (f"任务进展遇到问题（{trigger}：{detail}）。已尝试：" +
                 "；".join(f"L{i['level']} {i['action']}" for i in st.interventions if i["trigger"] == trigger) +
                 "。请指示：继续当前方向 / 缩小范围 / 跳过当前部分直接收尾？")
            payload.update(action="ask_human", hint="已向委托人求助")
            r.record_intent({"kind": "wait", "reason": "human", "why": f"L2 level 3 ({trigger})",
                             "request": {"question": q, "options": ["继续", "缩小范围", "直接收尾"],
                                         "timeout_s": r.role.spec["escalation"].get("ask_timeout_minutes", 30) * 60,
                                         "default_action": "缩小范围，优先完成交付物", "kind": "escalation"}})
        else:
            payload.update(action="wrapup", hint="干预阶梯走完，进入收尾")
            r.record_intent({"kind": "wrapup", "why": f"L2 level 4 ({trigger})"})
        r.emit("intervention.applied", payload)

    def evaluate_pending(self):
        r = self.r
        st = r.state
        done = st.steps_completed + 1
        for i in list(st.interventions):
            if i["status"] != "pending":
                continue
            if done - i.get("at_done", 0) < i["expect"]["within_steps"]:
                continue
            signals = r.plugins.signals(st)
            now = signals.get(i["expect"]["metric"], 0)
            delta = (now or 0) - (i.get("metric_before") or 0)
            effective = delta >= i["expect"]["min_delta"]
            r.emit("intervention.evaluated", {"intervention_id": i["intervention_id"], "effective": effective,
                                              "metrics_delta": {i["expect"]["metric"]: delta}})
            if not effective and i["level"] < 4 and st.phase == WORK:
                self.trigger(i["trigger"], f"上一级干预（L{i['level']}）无效", signals, level=i["level"] + 1)
