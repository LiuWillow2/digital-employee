"""LLMGateway (DESIGN §11.1): tier routing, classified retries, fallback chain, platform breaker,
concurrency limit, usage/cost, fault injection, record/replay."""
from __future__ import annotations

import asyncio
import os
import random
import time
from pathlib import Path
from typing import Callable

from ..infra_health import InfraHealth
from ..store import Store
from .errors import (FAULT_KINDS, ContextTooLong, InfraUnavailable, InvalidRequest, LLMError)
from .types import LLMRequest, LLMResponse


def make_provider(cfg: dict):
    kind = cfg["llm"]["provider"]
    if kind == "auto":
        kind = "anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "mock"
    if kind == "anthropic":
        from .providers.anthropic_provider import AnthropicProvider
        p = AnthropicProvider(timeout_s=cfg["llm"]["request_timeout_s"])
    elif kind == "mock":
        from .providers.mock import MockProvider
        p = MockProvider()
    elif kind.startswith("replay"):
        from .providers.replay import ReplayProvider
        p = ReplayProvider(Path(kind.split(":", 1)[1] if ":" in kind else Path(cfg["data_dir"]) / "recordings.jsonl"))
    else:
        raise ValueError(f"unknown provider {kind}")
    if cfg["llm"].get("record") or os.environ.get("DE_LLM_RECORD"):
        from .providers.replay import RecordingProvider
        p = RecordingProvider(p, Path(cfg["data_dir"]) / "recordings.jsonl")
    return p


class LLMGateway:
    def __init__(self, cfg: dict, store: Store, infra: InfraHealth, provider=None):
        self.cfg = cfg["llm"]
        self.store = store
        self.infra = infra
        self.provider = provider or make_provider(cfg)
        self.sem = asyncio.Semaphore(self.cfg.get("max_concurrency", 8))
        self.backoff_base = float(os.environ.get("DE_BACKOFF_BASE", self.cfg.get("backoff_base_s", 1.0)))

    @property
    def is_mock(self) -> bool:
        return "mock" in getattr(self.provider, "name", "")

    def resolve(self, tier: str, overrides: dict | None = None) -> str:
        overrides = overrides or {}
        return overrides.get(tier) or self.cfg["tiers"].get(tier, tier)

    def _cost(self, model: str, usage: dict) -> float:
        price = self.cfg.get("price_per_mtok", {}).get(model) or self.cfg.get("price_per_mtok", {}).get("mock", [0, 0])
        if self.is_mock:  # optional simulated price so budget behaviour can be tested offline
            price = [float(os.environ.get("DE_MOCK_PRICE_IN", 0)), float(os.environ.get("DE_MOCK_PRICE_OUT", 0))]
        return usage.get("input_tokens", 0) / 1e6 * price[0] + usage.get("output_tokens", 0) / 1e6 * price[1]

    def _inject_fault(self):
        rate = float(os.environ.get("FAULT_LLM_RATE", "0") or 0)
        if rate and random.random() < rate:
            kinds = [k for k in os.environ.get("FAULT_LLM_KINDS", "overloaded,timeout,rate_limited").split(",") if k]
            k = random.choice(kinds)
            raise FAULT_KINDS[k](f"injected fault: {k}", dependency="llm")

    async def complete(self, req: LLMRequest, *, task_id: str | None = None,
                       model_overrides: dict | None = None,
                       on_fail: Callable[[dict], None] | None = None,
                       allow_op: Callable[[], None] | None = None) -> LLMResponse:
        primary = self.resolve(req.tier, model_overrides)
        chain = [primary] + [m for m in self.cfg.get("fallbacks", {}).get(primary, []) if m != primary]
        last_err: LLMError | None = None
        for idx, model in enumerate(chain):
            dep = f"llm:{model}"
            if not self.infra.allow(dep):
                continue
            for attempt in range(self.cfg.get("max_retries", 6) + 1):
                if allow_op:
                    allow_op()  # self-fencing check (§5.9) before every outbound call
                req.model = model
                try:
                    async with self.sem:
                        self._inject_fault()
                        resp = await self.provider.complete(req)
                except (ContextTooLong, InvalidRequest):
                    raise
                except LLMError as e:
                    last_err = e
                    opened = self.infra.record_failure(dep, infra=e.infra, message=str(e))
                    will_retry = e.retriable and not opened and attempt < self.cfg.get("max_retries", 6)
                    delay = 0.0
                    if will_retry:
                        delay = e.retry_after if e.retry_after else min(
                            self.cfg.get("backoff_cap_s", 60), self.backoff_base * (2 ** attempt))
                        delay *= 0.5 + random.random() / 2
                    if on_fail:
                        on_fail({"error_class": e.error_class, "message": str(e)[:300], "model": model,
                                 "will_retry": will_retry, "retry_in_ms": int(delay * 1000), "infra": e.infra})
                    if not will_retry:
                        break
                    await asyncio.sleep(delay)
                    continue
                self.infra.record_success(dep)
                resp.model = model
                resp.fallback = idx > 0
                resp.usage["cost"] = self._cost(model, resp.usage)
                if task_id:
                    self.store.record_usage(task_id, model, req.tier, resp.usage.get("input_tokens", 0),
                                            resp.usage.get("output_tokens", 0), resp.usage["cost"])
                return resp
        raise InfraUnavailable(f"no healthy model for tier {req.tier}: {last_err}", dependency=f"llm:{primary}")
