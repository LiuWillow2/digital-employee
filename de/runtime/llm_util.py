"""Helpers for runtime-internal model calls (acceptance, critic, compaction …). Every call is an
event pair (llm.requested / llm.responded) so the decision is traceable and never recomputed."""
from __future__ import annotations

import json
import re

from ..platform.llm.types import LLMRequest


def extract_json(text: str):
    text = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", text, re.S)
    cand = m.group(1) if m else text
    for s in (cand, cand[cand.find("{"): cand.rfind("}") + 1] if "{" in cand else ""):
        if not s:
            continue
        try:
            return json.loads(s)
        except Exception:
            continue
    return None


async def internal_call(runner, purpose: str, tier: str, system: str, user: str, meta: dict | None = None,
                        max_tokens: int = 4000, caused_by: list[str] | None = None) -> str:
    """Run a recorded internal model call inside the current step."""
    req = LLMRequest(system=system, messages=[{"role": "user", "content": user}], tier=tier, purpose=purpose,
                     max_tokens=max_tokens, meta=dict(meta or {}, role=runner.role.id))
    # record, don't recompute: reuse a response already recorded in this step for the same request
    h = req.request_hash()
    for e in runner.store.events(runner.task_id, after_seq=runner.step_start_seq):
        if e.type == "llm.responded" and e.payload.get("request_hash") == h:
            return e.payload.get("text", "")
    blob = runner.blobs.put_json({"system": system, "user": user})
    e_req = runner.emit("llm.requested", {"purpose": purpose, "tier": tier, "prompt_blob": blob, "request_hash": h},
                        caused_by=caused_by)
    resp = await runner.gateway_call(req)
    runner.emit("llm.responded", dict(resp.to_payload(), purpose=purpose, request_hash=h,
                                      output_blob=runner.blobs.put_json(resp.to_payload())), caused_by=[e_req.id])
    return resp.text


async def internal_json(runner, purpose, tier, system, user, meta=None, caused_by=None):
    text = await internal_call(runner, purpose, tier, system + "\n只输出一个 JSON 对象，不要输出其他内容。", user, meta,
                               caused_by=caused_by)
    return extract_json(text)
