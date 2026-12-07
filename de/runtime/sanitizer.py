"""OutputSanitizer (DESIGN §6.6): "call succeeded but output is unusable" is a runtime concern."""
from __future__ import annotations

from ..platform.tools.registry import validate_args


def classify_calls(calls: list[dict], allowed: dict) -> list[tuple[dict, str | None, str | None]]:
    """Return [(call, error_type, message)] — error_type None means the call is valid.
    `allowed` maps tool name -> spec (ToolSpec or ControlSpec)."""
    out = []
    for c in calls:
        name = c.get("name")
        args = c.get("args")
        if name not in allowed:
            out.append((c, "unknown_tool", f"工具 {name} 不存在或当前阶段/模式不可用。可用工具：{sorted(allowed)}"))
            continue
        if not isinstance(args, dict) or "_raw" in args:
            out.append((c, "invalid_args", "工具参数不是合法 JSON 对象"))
            continue
        err = validate_args(allowed[name], args)
        out.append((c, "invalid_args" if err else None, err))
    return out
