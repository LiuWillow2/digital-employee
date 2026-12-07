"""PhaseManager (DESIGN §6.5): generic phases (runtime) × work modes (role)."""
from __future__ import annotations

from ..platform.lifecycle import REVISE, SCOPE, VERIFY, WORK, WRAPUP
from ..platform.tools.registry import REGISTRY
from .control_tools import CONTROL_TOOLS, control_tools_for


class PhaseManager:
    def __init__(self, runner):
        self.r = runner

    # ---------------------------------------------------------------- tools
    def allowed(self) -> dict:
        r = self.r
        st = r.state
        phase = st.phase
        role = r.role
        names = list(role.spec.get("tools", []))
        if phase == WORK and st.mode:
            mspec = role.modes().get(st.mode) or {}
            if isinstance(mspec.get("tools"), list):
                names = [n for n in names if n in mspec["tools"]]
            for n in mspec.get("tools_disabled", []) or []:
                if n in names:
                    names.remove(n)
        if phase == SCOPE:
            names = [n for n in names if not REGISTRY[n].acquires]
        if phase == WRAPUP:  # no new material, no re-reading: write from notes
            names = [n for n in names if not REGISTRY[n].acquires and REGISTRY[n].effect != "pure"
                     or n in ("get_notes", "search_corpus", "read_file")]
        names = [n for n in names if n not in st.disabled_tools]
        out = {n: REGISTRY[n] for n in names if n in REGISTRY}
        for c in control_tools_for(role, phase):
            out[c.name] = c
        return out

    def tool_schemas(self) -> list[dict]:
        r = self.r
        allowed = self.allowed()
        mspec = r.role.modes().get(r.state.mode) or {} if r.state.phase == WORK else {}
        dep = set(mspec.get("tools_deprioritized", []) or [])
        out = []
        for n, s in allowed.items():
            sch = s.anthropic_schema()
            if n in dep:
                sch = dict(sch, description="（当前模式下不建议使用）" + sch["description"])
            out.append(sch)
        return out

    def tier(self) -> str:
        return "main"

    # ---------------------------------------------------------------- hooks
    async def pre_step(self) -> bool:
        """Runtime work before the agent's model call. Returns True to skip the model call this step."""
        r = self.r
        st = r.state
        if st.phase == SCOPE:
            return await self._scope_pre()
        if st.acceptance["version"] == 0 and st.phase in (WORK, REVISE):
            await r.acceptance.ensure_defined()
        # approvals resolved by a human since the last step (§10)
        for key, ap in list(st.approvals.items()):
            if ap.get("done"):
                continue
            if ap["status"] == "approved":
                await r.execute_approved(key, ap["call"])
                return True
            r.emit("approval.resolved", {"key": key, "executed": False})
            r.emit("signal.injected", {"kind": "approval", "text": f"审批被拒绝或超时：{ap['call']['name']} 未执行。"
                                                                f"请换一种不需要该操作的方案，或说明原因后再次申请。"})
        return False

    async def _scope_pre(self) -> bool:
        r = self.r
        st = r.state
        if st.acceptance["version"] == 0:
            await r.acceptance.ensure_defined()
        confirm = (st.task.get("overrides") or {}).get("confirm") or st.task.get("confirm") or r.role.acceptance.get("confirm")
        if confirm == "ask" and not st.acceptance["confirmed"]:
            ans = st.last_answer if st.last_answer and (st.last_answer.get("request") or {}).get("kind") == "confirm_acceptance" else None
            if ans is None:
                crit = "\n".join(f"{c['id']}. {c['text']}" for c in st.acceptance["criteria"])
                m = st.acceptance.get("matrix")
                mtxt = f"\n检查矩阵：行={m.get('rows') or '执行中确定'}，列={m.get('cols')}" if m else ""
                acc = r.role.acceptance
                r.record_intent({"kind": "wait", "reason": "human", "why": "confirm acceptance criteria",
                                 "request": {"kind": "confirm_acceptance",
                                             "question": f"请确认验收清单（回复“确认”，或直接写出要修改/补充的内容）：\n{crit}{mtxt}",
                                             "options": ["确认"], "default_action": "确认",
                                             "timeout_s": acc.get("confirm_timeout_minutes", 10) * 60}})
                return True
            answer = ans.get("answer") or ""
            if r.acceptance.is_affirmative(answer):
                r.acceptance.confirm(by=ans.get("by") or "human")
            else:
                await r.acceptance.generate(reason="委托人修改意见", feedback=answer, confirmed_by=ans.get("by") or "human")
        return False

    async def post_step(self):
        r = self.r
        st = r.state
        if st.phase == SCOPE and st.plan["version"] >= 1 and st.acceptance["version"] >= 1:
            confirm = (st.task.get("overrides") or {}).get("confirm") or st.task.get("confirm") or r.role.acceptance.get("confirm")
            if confirm != "ask" or st.acceptance["confirmed"]:
                r.record_intent({"kind": "advance", "why": "acceptance + plan ready"})
