"""Record / replay (DESIGN §15): record real responses keyed by request_hash; replay them in CI."""
from __future__ import annotations

import json
from pathlib import Path

from ..types import LLMRequest, LLMResponse


class RecordingProvider:
    def __init__(self, inner, path: Path):
        self.inner, self.path = inner, Path(path)
        self.name = f"record({inner.name})"

    async def complete(self, req: LLMRequest) -> LLMResponse:
        resp = await self.inner.complete(req)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps({"hash": req.request_hash(), "purpose": req.purpose, "response": resp.to_payload()},
                               ensure_ascii=False) + "\n")
        return resp


class ReplayProvider:
    name = "replay"

    def __init__(self, path: Path):
        self.table: dict[str, list[dict]] = {}
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                self.table.setdefault(r["hash"], []).append(r["response"])

    async def complete(self, req: LLMRequest) -> LLMResponse:
        lst = self.table.get(req.request_hash())
        if not lst:
            from ..errors import InvalidRequest
            raise InvalidRequest(f"no recording for request {req.request_hash()} ({req.purpose})")
        return LLMResponse.from_payload(lst.pop(0) if len(lst) > 1 else lst[0])
