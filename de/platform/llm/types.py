from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field


@dataclass
class LLMRequest:
    system: str
    messages: list[dict]                 # [{"role": "user", "content": "..."}]
    tools: list[dict] = field(default_factory=list)   # [{"name","description","input_schema"}]
    tier: str = "main"
    purpose: str = "agent_step"          # agent_step | acceptance | critic | citation_check | compact | split_feedback | explain
    max_tokens: int = 8000
    meta: dict = field(default_factory=dict)          # structured view for test doubles; never sent to real models
    model: str | None = None             # resolved by the gateway

    def request_hash(self) -> str:
        body = json.dumps({"system": self.system, "messages": self.messages, "tools": [t["name"] for t in self.tools],
                           "purpose": self.purpose}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(body.encode()).hexdigest()[:24]


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[dict] = field(default_factory=list)   # [{"id","name","args"}]
    stop_reason: str = "end_turn"
    usage: dict = field(default_factory=dict)              # input_tokens, output_tokens, cost
    model: str = ""
    latency_ms: int = 0
    fallback: bool = False
    raw: dict | None = None

    def to_payload(self) -> dict:
        return {"text": self.text, "tool_calls": self.tool_calls, "stop_reason": self.stop_reason,
                "usage": self.usage, "model": self.model, "latency_ms": self.latency_ms,
                "fallback": self.fallback}

    @staticmethod
    def from_payload(p: dict) -> "LLMResponse":
        return LLMResponse(text=p.get("text", ""), tool_calls=p.get("tool_calls", []),
                           stop_reason=p.get("stop_reason", "end_turn"), usage=p.get("usage", {}),
                           model=p.get("model", ""), latency_ms=p.get("latency_ms", 0),
                           fallback=p.get("fallback", False))
