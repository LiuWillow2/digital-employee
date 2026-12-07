"""AcceptanceManager (DESIGN §8.1): task-level, versioned acceptance criteria."""
from __future__ import annotations

import json
import re

from .llm_util import internal_json

ACC_SYSTEM = """你负责把一个任务目标转成可以逐条检查的"验收清单"（做完是什么样），而不是工作计划。
要求：
- 每条标准具体、可判定；覆盖目标中用户点名的每个对象和维度；
- check 字段只能取给定的检查器类型；
- 如果目标天然是"多个对象 × 多个方面"的二维检查（例如多对象比较），给出 matrix：rows 为对象（未列出可留空，执行中确定），cols 为方面。
输出格式：{"criteria":[{"id":"C1","text":"...","check":"llm","source":"goal"}],"matrix":{"rows":[],"cols":[]} 或 null}"""


AFFIRM = re.compile(r"^\s*(确认|同意|可以|好的?|ok|okay|yes|y|没问题|采用|按此执行|default)\s*[。.!！]?\s*$", re.I)


class AcceptanceManager:
    def __init__(self, runner):
        self.r = runner

    def check_types(self) -> list[str]:
        mod = self.r.plugins.mod
        return ["llm", "structure"] + list((getattr(mod, "CHECKERS", {}) or {}).keys())

    async def ensure_defined(self) -> bool:
        """Returns True if a new definition was written."""
        st = self.r.state
        if st.acceptance["version"]:
            return False
        acc = self.r.role.acceptance
        if acc.get("fixed_criteria"):
            self.r.emit("acceptance.defined", {"version": 1, "criteria": acc["fixed_criteria"], "matrix": None,
                                               "confirmed_by": "role", "reason": "岗位固定验收标准"})
            return True
        await self.generate(reason="初始生成")
        return True

    async def generate(self, reason: str, feedback: str | None = None, confirmed_by: str | None = None):
        r = self.r
        st = r.state
        role_criteria = r.role.acceptance.get("role_criteria") or []
        user = (f"任务目标：{st.task.get('goal')}\n约束：{st.task.get('constraints') or '无'}\n"
                f"交付物规范：{json.dumps(r.role.deliverable, ensure_ascii=False)}\n"
                f"可用检查器类型：{self.check_types()}（llm=独立评审模型判断；structure=程序检查结构/表格）\n"
                f"岗位通用标准（系统会自动追加，无需重复）：{[c['text'] for c in role_criteria]}\n")
        if st.acceptance["criteria"]:
            user += f"\n当前清单 v{st.acceptance['version']}：{json.dumps(st.acceptance['criteria'], ensure_ascii=False)}\n"
            user += "来自用户目标（source=goal）的条目不能删除，只能细化或新增。\n"
        if feedback:
            user += f"\n委托人的补充/修改意见：{feedback}\n"
        meta = {"goal": st.task.get("goal"), "feedback": feedback, "prior": st.acceptance,
                "check_types": self.check_types()}
        data = await internal_json(r, "acceptance", "main", ACC_SYSTEM, user, meta) or {}
        crit = [c for c in (data.get("criteria") or []) if isinstance(c, dict) and c.get("text")]
        if not crit:
            crit = [{"id": "C1", "text": f"交付物完整回应任务目标：{st.task.get('goal')}", "check": "llm", "source": "goal"}]
        types = set(self.check_types())
        out = []
        for i, c in enumerate(crit, 1):
            out.append({"id": f"C{i}", "text": c["text"], "check": c.get("check") if c.get("check") in types else "llm",
                        "source": c.get("source", "goal")})
        # keep goal-sourced criteria from the previous version (only the user may delete them)
        prev_goal = [c for c in st.acceptance["criteria"] if c.get("source") == "goal"]
        for c in prev_goal:
            if not any(c["text"] == o["text"] for o in out):
                out.append(dict(c, id=f"C{len(out) + 1}"))
        for rc in role_criteria:
            out.append({"id": f"C{len(out) + 1}", "text": rc["text"], "check": rc.get("check", "llm"), "source": "role"})
        matrix = data.get("matrix") if r.role.acceptance.get("matrix") else None
        if matrix is not None and not isinstance(matrix, dict):
            matrix = None
        r.emit("acceptance.defined", {"version": st.acceptance["version"] + 1, "criteria": out,
                                      "matrix": matrix, "confirmed_by": confirmed_by, "reason": reason})

    def confirm(self, by: str):
        st = self.r.state
        self.r.emit("acceptance.defined", {"version": st.acceptance["version"], "criteria": st.acceptance["criteria"],
                                           "matrix": st.acceptance.get("matrix"), "confirmed_by": by,
                                           "reason": "委托人确认"})

    def is_affirmative(self, answer: str) -> bool:
        return bool(AFFIRM.match(answer or ""))
