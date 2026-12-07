"""Tool declarations (DESIGN §11.2). Domain tools only; control tools live in the runtime."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

PURE, IDEMPOTENT, EXTERNAL, CONTROL = "pure", "idempotent", "external", "control"


class ToolError(Exception):
    def __init__(self, error_type: str, message: str = "", *, retriable: bool = False, hint: str | None = None,
                 infra: str | None = None, data: dict | None = None):
        super().__init__(message or error_type)
        self.error_type, self.message, self.retriable = error_type, message or error_type, retriable
        self.hint, self.infra, self.data = hint, infra, data or {}


@dataclass
class ToolResult:
    ok: bool
    content: str = ""                       # what the model sees (preview)
    data: dict = field(default_factory=dict)
    error_type: str | None = None
    retriable: bool = False
    hint: str | None = None
    infra: str | None = None                # dependency name for infrastructure-level failures (§5.10)
    cached: bool = False

    def observation(self) -> str:
        if self.ok:
            return self.content
        s = f"[失败 {self.error_type}] {self.content}"
        if self.hint:
            s += f"\n提示：{self.hint}"
        return s


@dataclass
class ToolSpec:
    name: str
    description: str
    schema: dict
    fn: Callable[[dict, Any], Awaitable[ToolResult | str | dict]]
    effect: str = PURE
    timeout_s: float = 60
    retries: int = 0
    max_result_chars: int = 4000
    permissions: tuple[str, ...] = ()
    acquires: bool = False                  # fetches new external material (disabled in wrapup)

    def anthropic_schema(self) -> dict:
        return {"name": self.name, "description": self.description, "input_schema": self.schema}


REGISTRY: dict[str, ToolSpec] = {}


def tool(name: str, description: str, schema: dict, *, effect: str = PURE, timeout_s: float = 60, retries: int = 0,
         max_result_chars: int = 4000, permissions: tuple[str, ...] = (), acquires: bool = False):
    def deco(fn):
        REGISTRY[name] = ToolSpec(name=name, description=description, schema=schema, fn=fn, effect=effect,
                                  timeout_s=timeout_s, retries=retries, max_result_chars=max_result_chars,
                                  permissions=tuple(permissions), acquires=acquires)
        return fn
    return deco


def obj(props: dict, required: list[str] | None = None) -> dict:
    return {"type": "object", "properties": props, "required": required or []}


def load_builtin_tools():
    from .builtin import sources, web, notes, files, repo, paper  # noqa: F401  (registers tools)


def validate_args(spec: ToolSpec, args: Any) -> str | None:
    if not isinstance(args, dict):
        return "参数必须是 JSON 对象"
    sch = spec.schema
    for r in sch.get("required", []):
        if r not in args or args[r] in (None, ""):
            return f"缺少必需参数 {r}"
    types = {"string": str, "integer": int, "number": (int, float), "array": list, "object": dict, "boolean": bool}
    for k, v in args.items():
        p = sch.get("properties", {}).get(k)
        if p is None:
            continue
        t = p.get("type")
        if t and t in types and not isinstance(v, types[t]):
            if t == "integer" and isinstance(v, str) and v.isdigit():
                args[k] = int(v)
                continue
            if t == "array" and isinstance(v, str):  # common model slip: a single value instead of a list
                args[k] = [v]
                continue
            return f"参数 {k} 应为 {t}"
        if "enum" in p and v not in p["enum"]:
            return f"参数 {k} 必须是 {p['enum']} 之一"
    return None
