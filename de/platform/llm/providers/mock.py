"""Deterministic test-double model.

The platform part only handles platform purposes generically. Agent behaviour for a role comes from
that role's own `mock_policy.py` (P3: no role logic in the platform). The policy receives the
structured `meta` view that the ContextProjector also renders into the real prompt.
"""
from __future__ import annotations

import importlib
import os
import json
import re

from ...events import ulid
from ..types import LLMRequest, LLMResponse


class MockProvider:
    name = "mock"

    def __init__(self):
        self._policies = {}
        self._n = 0

    def _policy(self, role: str):
        if role not in self._policies:
            try:
                self._policies[role] = importlib.import_module(f"de.roles.{role}.mock_policy")
            except ModuleNotFoundError:
                self._policies[role] = None
        return self._policies[role]

    async def complete(self, req: LLMRequest) -> LLMResponse:
        self._n += 1
        lat = float(os.environ.get("DE_MOCK_LATENCY", "0") or 0)  # simulate model latency (chaos experiments)
        if lat:
            import asyncio
            await asyncio.sleep(lat)
        role = (req.meta or {}).get("role", "")
        pol = self._policy(role)
        if pol is not None and hasattr(pol, req.purpose):
            out = getattr(pol, req.purpose)(req.meta or {}, req)
        else:
            h = getattr(self, "_" + req.purpose, None)
            out = h(req) if h else "(mock) nothing to do"
        if isinstance(out, LLMResponse):
            return out
        text, calls = out if isinstance(out, tuple) else (out, [])
        return self._resp(text=text, calls=calls, req=req)

    def _resp(self, text="", calls=None, req: LLMRequest | None = None) -> LLMResponse:
        calls = calls or []
        for i, c in enumerate(calls):
            c.setdefault("id", f"toolu_mock_{ulid()[-10:]}{i}")
        inp = len((req.system if req else "") + json.dumps(req.messages if req else "", ensure_ascii=False)) // 3
        return LLMResponse(text=text, tool_calls=calls, stop_reason="tool_use" if calls else "end_turn",
                           usage={"input_tokens": inp, "output_tokens": 50 + len(text) // 3}, model="mock")

    # ---------------------------------------------------------------- generic platform purposes
    def _agent_step(self, req: LLMRequest):
        names = [t["name"] for t in req.tools]
        if "finish" in names:
            return "(mock) no role policy; finishing", [{"name": "finish", "args": {}}]
        return "(mock) idle"

    def _acceptance(self, req: LLMRequest):
        goal = (req.meta or {}).get("goal", "")
        return json.dumps({"criteria": [
            {"id": "C1", "text": f"交付物回应了任务目标：{goal[:60]}", "check": "llm", "source": "goal"},
            {"id": "C2", "text": "交付物包含必需章节", "check": "structure", "source": "role"}],
            "matrix": None}, ensure_ascii=False)

    def _critic(self, req: LLMRequest):
        crit = (req.meta or {}).get("criteria", [])
        return json.dumps({"results": [{"criterion_id": c["id"], "status": "pass", "evidence": "mock"} for c in crit],
                           "issues": []}, ensure_ascii=False)

    def _compact(self, req: LLMRequest):
        steps = (req.meta or {}).get("steps", [])
        lines = [f"- 第{s['step']}步：" + "、".join(c["name"] for c in s.get("calls", [])) for s in steps]
        return "进展摘要（mock）：\n" + "\n".join(lines)

    def _split_feedback(self, req: LLMRequest):
        text = (req.meta or {}).get("comment", "")
        parts = [p.strip() for p in re.split(r"[；;。\n]", text) if p.strip()]
        return json.dumps({"issues": [{"description": p, "severity": "blocker"} for p in parts]}, ensure_ascii=False)

    def _verify_issue(self, req: LLMRequest):
        return json.dumps({"resolved": True, "reason": "mock: change addresses the issue"})

    def _explain(self, req: LLMRequest):
        return (req.meta or {}).get("draft", "")
