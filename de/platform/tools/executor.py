"""ToolExecutor (DESIGN §11.2): validation, permissions, timeout, retries, truncation, error wrapping.

Errors are observations: every failure comes back as a structured ToolResult for the model, except
infrastructure-level failures which also carry `infra=<dependency>` so the runtime can suspend.
"""
from __future__ import annotations

import asyncio
import hashlib
import traceback

from .registry import REGISTRY, ToolError, ToolResult, ToolSpec, validate_args


def fingerprint(exc: BaseException) -> str:
    tb = traceback.extract_tb(exc.__traceback__)
    top = tb[-1] if tb else None
    raw = f"{type(exc).__name__}:{top.filename.split('/')[-1] if top else ''}:{top.lineno if top else ''}"
    return hashlib.sha256(raw.encode()).hexdigest()[:12]


class ToolExecutor:
    def __init__(self, infra=None):
        self.infra = infra

    def spec(self, name: str) -> ToolSpec | None:
        return REGISTRY.get(name)

    async def run(self, name: str, args: dict, ctx, *, role_permissions: set[str] | None = None) -> ToolResult:
        spec = REGISTRY.get(name)
        if spec is None:
            return ToolResult(False, f"未知工具 {name}", error_type="unknown_tool")
        err = validate_args(spec, args)
        if err:
            return ToolResult(False, err, error_type="invalid_args", hint="按工具 schema 修正参数后重试")
        if role_permissions is not None:
            missing = [p for p in spec.permissions if not _granted(p, role_permissions)]
            if missing:
                return ToolResult(False, f"岗位没有权限 {missing}", error_type="permission_denied")
        replay = getattr(ctx, "replay_lookup", None)
        if replay:
            rec = replay(name, args)
            if rec is not None:
                return rec
        attempt = 0
        while True:
            try:
                out = await asyncio.wait_for(spec.fn(args, ctx), timeout=spec.timeout_s)
                res = _coerce(out)
                break
            except asyncio.TimeoutError:
                res = ToolResult(False, f"工具执行超过 {spec.timeout_s}s", error_type="timeout", retriable=True)
            except ToolError as e:
                res = ToolResult(False, e.message, data=e.data, error_type=e.error_type, retriable=e.retriable,
                                 hint=e.hint, infra=e.infra)
            except Exception as e:  # tool bug: observation for the model + platform error for developers
                fp = fingerprint(e)
                if hasattr(ctx, "platform_error"):
                    ctx.platform_error(e, fp)
                res = ToolResult(False, f"工具内部错误 {type(e).__name__}: {e}", error_type="tool_exception",
                                 data={"fingerprint": fp})
            if res.ok or not res.retriable or attempt >= spec.retries or res.infra:
                break
            attempt += 1
            await asyncio.sleep(min(8, 0.5 * 2 ** attempt))
        if len(res.content) > spec.max_result_chars:
            full = res.content
            res.content = full[:spec.max_result_chars] + f"\n…（已截断，共 {len(full)} 字符）"
            if hasattr(ctx, "blobs"):
                res.data.setdefault("full_blob", ctx.blobs.put(full))
        return res


def _granted(perm: str, granted: set[str]) -> bool:
    if perm in granted:
        return True
    ns = perm.split(".")[0]
    return f"{ns}.*" in granted or (perm.endswith(".read") and f"{ns}.write" in granted)


def _coerce(out) -> ToolResult:
    if isinstance(out, ToolResult):
        return out
    if isinstance(out, str):
        return ToolResult(True, out)
    if isinstance(out, dict):
        import json
        return ToolResult(True, json.dumps(out, ensure_ascii=False), data=out)
    return ToolResult(True, str(out))
