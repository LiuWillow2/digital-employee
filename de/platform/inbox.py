"""Inbox (DESIGN §10, §9.4): human input as input events on the same timeline as the agent."""
from __future__ import annotations

import asyncio
import json
import re

from .events import INPUT, ev
from .lifecycle import DELIVERED, PAUSED, TERMINAL, WAITING, Rejected


class InboxError(Exception):
    pass


class Inbox:
    def __init__(self, platform):
        from ..runtime.commit import Committer, load_role, load_state
        self.p = platform
        self.c = Committer(platform)
        self._load_role, self._load_state = load_role, load_state

    def _row(self, task_id):
        row = self.p.store.find_task(task_id)
        if not row:
            raise InboxError(f"任务不存在：{task_id}")
        return row

    def say(self, task_id: str, text: str, by: str = "human:cli") -> str:
        row = self._row(task_id)
        if row["status"] in TERMINAL:
            raise InboxError("任务已结束")
        msg = ev("human.message", {"text": text}, actor=by)
        if row["status"] == WAITING and row["wait_reason"] in ("children", "timer"):
            return self.c.external(row["id"], {"kind": "wake", "why": "human message"}, pre_events=[msg], actor=by)
        with self.p.store.tx() as tx:
            tx.append(row["id"], [msg], kind=INPUT)
        return "queued"

    def answer(self, task_id: str, text: str, by: str = "human:cli") -> str:
        row = self._row(task_id)
        if not (row["status"] == WAITING and row["wait_reason"] == "human"):
            raise InboxError(f"任务当前不在等待回答（{row['status']} {row['wait_reason'] or ''}）")
        return self.c.external(row["id"], {"kind": "wake", "why": "human answered"},
                               pre_events=[ev("human.responded", {"answer": text, "by": by}, actor=by)], actor=by)

    def approve(self, task_id: str, approved: bool = True, comment: str = "", by: str = "human:cli") -> str:
        row = self._row(task_id)
        if not (row["status"] == WAITING and row["wait_reason"] == "approval"):
            raise InboxError("任务当前不在等待审批")
        return self.c.external(row["id"], {"kind": "wake", "why": "approval decided"},
                               pre_events=[ev("human.responded", {"approved": approved, "answer": comment or
                                                                  ("批准" if approved else "拒绝"), "by": by}, actor=by)],
                               actor=by)

    def accept(self, task_id: str, rating: int | None = None, comment: str = "", by: str = "human:cli") -> str:
        row = self._row(task_id)
        if row["status"] != DELIVERED:
            raise InboxError(f"只有 DELIVERED 的任务可以验收（当前 {row['status']}）")
        out = self.c.external(row["id"], {"kind": "close", "reason": "accepted"},
                              pre_events=[ev("human.feedback", {"verdict": "accept", "rating": rating, "comments": comment},
                                             actor=by)], actor=by)
        # L5: experience memory only from accepted tasks (§11.7)
        try:
            from .knowledge.memory import MemoryService
            st = self._load_state(self.p, row["id"])
            MemoryService(self.p.store).distill_from_task(self.p, row["id"], st, self._load_role(self.p, row))
        except Exception:
            pass
        return out

    def reject(self, task_id: str, comment: str, add_budget: float | None = None, by: str = "human:cli") -> list[str]:
        row = self._row(task_id)
        if row["status"] != DELIVERED:
            raise InboxError(f"只有 DELIVERED 的任务可以驳回（当前 {row['status']}）")
        role = self._load_role(self.p, row)
        st = self._load_state(self.p, row["id"])
        max_h = role.review.get("max_human_rounds", 3)
        if st.human_rounds >= max_h:
            raise InboxError(f"人工驳回已达上限 {max_h} 次")
        items = asyncio.run(self._split(row, role, comment)) if not _in_loop() else self._split_sync(comment)
        pre = [ev("human.feedback", {"verdict": "reject", "comments": comment}, actor=by)]
        next_n = 1 + max([int(k[1:]) for k in st.issues if k[1:].isdigit()] or [0])
        ids = []
        for i, it in enumerate(items):
            iid = f"I{next_n + i}"
            ids.append(iid)
            pre.append(ev("issue.opened", {"issue_id": iid, "origin": "human", "check": f"human:{iid}",
                                           "description": it["description"], "severity": it.get("severity", "blocker"),
                                           "location": it.get("location"), "criterion_id": None}, actor=by))
        from ..runtime.guards import Guards  # budget: explicit add, or one revise round when exhausted
        extra = {}
        if add_budget:
            extra = {"cost": float(add_budget), "steps": 30, "active_seconds": 1800}
        elif st.budget_flags.get("budget.exhausted:work"):
            extra = {"steps": 15, "cost": 0.5, "active_seconds": 900}
        if extra:
            pre.append(ev("budget.added", extra, actor=by))
        self.c.external(row["id"], {"kind": "revise", "why": "human reject"}, pre_events=pre, actor=by)
        return ids

    async def _split(self, row, role, comment: str) -> list[dict]:
        from .llm.types import LLMRequest
        from ..runtime.llm_util import extract_json
        req = LLMRequest(system="把委托人的驳回意见拆成若干条具体、可独立处理的问题。只输出 JSON："
                                "{\"issues\":[{\"description\":\"...\",\"severity\":\"blocker\",\"location\":\"...\"}]}",
                         messages=[{"role": "user", "content": comment}], tier="light", purpose="split_feedback",
                         meta={"comment": comment, "role": role.id}, max_tokens=1500)
        try:
            resp = await self.p.gateway.complete(req, task_id=row["id"])
            data = extract_json(resp.text) or {}
            items = [i for i in data.get("issues", []) if isinstance(i, dict) and i.get("description")]
            if items:
                return items
        except Exception:
            pass
        return self._split_sync(comment)

    def _split_sync(self, comment: str) -> list[dict]:
        parts = [p.strip() for p in re.split(r"[；;\n]", comment) if p.strip()]
        return [{"description": p, "severity": "blocker"} for p in parts] or [{"description": comment, "severity": "blocker"}]

    def waive(self, task_id: str, issue_id: str, reason: str, by: str = "human:cli"):
        row = self._row(task_id)
        st = self._load_state(self.p, row["id"])
        if issue_id not in st.issues:
            raise InboxError(f"问题单不存在：{issue_id}")
        with self.p.store.tx() as tx:
            tx.append(row["id"], [ev("issue.waived", {"issue_id": issue_id, "verifier": by, "reason": reason}, actor=by)],
                      kind=INPUT)

    def control(self, task_id: str, kind: str, reason: str = "", by: str = "human:cli") -> str:
        row = self._row(task_id)
        if kind == "resume" and row["status"] != PAUSED:
            raise InboxError("任务未暂停")
        try:
            return self.c.external(row["id"], {"kind": kind, "reason": reason or kind}, actor=by)
        except Rejected as e:
            raise InboxError(str(e))

    def budget_add(self, task_id: str, cost: float = 0, steps: int = 0, minutes: float = 0, by: str = "human:cli"):
        row = self._row(task_id)
        with self.p.store.tx() as tx:
            tx.append(row["id"], [ev("budget.added", {"cost": cost, "steps": steps, "active_seconds": minutes * 60},
                                     actor=by)], kind=INPUT)


def _in_loop() -> bool:
    try:
        asyncio.get_running_loop()
        return True
    except RuntimeError:
        return False
