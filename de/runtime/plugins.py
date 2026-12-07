"""PluginRegistry (DESIGN §8 plugin table, §13.2).

Four plugin points with runtime built-ins:
  progress signals | acceptance checkers | deliverable validators | failure-tag rules
plus role hooks: ready rule, level-2 force action, deliverable rendering, mock policy.
The runtime never contains role-specific logic; it calls these.
"""
from __future__ import annotations

import re
from typing import Any

from ..roles.loader import RoleDef, load_plugins


def _sections(text: str) -> list[str]:
    return [m.group(2).strip() for m in re.finditer(r"^(#{1,3})\s+(.+)$", text, re.M)]


# ---------------------------------------------------------------- built-ins

def builtin_signals(state) -> dict:
    items = state.plan.get("items", [])
    return {
        "plan_done": sum(1 for i in items if i.get("status") == "done"),
        "plan_total": len(items),
        "artifact_versions": sum(a["version"] for a in state.artifacts.values()),
        "steps": state.steps_completed,
    }


def builtin_structure_check(criterion: dict, state, ctx) -> tuple[str, str]:
    text = ctx.deliverable_text()
    if not text:
        return "fail", "交付物不存在"
    want = criterion.get("expect") or criterion.get("text", "")
    if "表" in want or "table" in want.lower():
        ok = bool(re.search(r"^\|.+\|\s*$\n^\|[\s:|-]+\|\s*$", text, re.M))
        return ("pass", "找到 Markdown 表格") if ok else ("fail", "未找到 Markdown 表格")
    secs = ctx.role.deliverable.get("required_sections", [])
    missing = [s for s in secs if not any(s in h for h in _sections(text))]
    return ("pass", "必需章节齐全") if not missing else ("fail", f"缺少章节 {missing}")


def builtin_validators(state, text: str, ctx) -> list[dict]:
    out = []
    path = ctx.role.deliverable_path
    if not text:
        return [{"check": "deliverable_exists", "description": f"交付物 {path} 不存在", "severity": "blocker",
                 "location": path}]
    heads = _sections(text)
    for s in ctx.role.deliverable.get("required_sections", []):
        if not any(s in h for h in heads):
            out.append({"check": f"required_section:{s}", "description": f"缺少必需章节「{s}」", "severity": "blocker",
                        "location": path})
    return out


def builtin_failure_tags(state) -> list[str]:
    tags = []
    if any(i.get("level", 0) >= 3 for i in state.interventions):
        tags.append("stalled")
    if state.budget_flags.get("budget.exhausted:work") or any(t.get("phase") == "wrapup" for t in state.trajectory):
        tags.append("budget_exhausted")
    if state.unresolved_issues(blocker_only=True):
        tags.append("unresolved_issues")
    if state.usage.get("llm_failures", 0) >= 5 or state.usage.get("fallbacks", 0) >= 2:
        tags.append("external_instability")
    if state.lc.get("reason") == "poison_task":
        tags.append("poison_task")
    if any(f.get("verdict") == "reject" for f in state.feedback):
        tags.append("human_rejected")
    return tags


class PluginRegistry:
    def __init__(self, role: RoleDef):
        self.role = role
        self.mod = load_plugins(role.id)

    def _get(self, name: str, default: Any = None):
        return getattr(self.mod, name, default) if self.mod is not None else default

    # progress signals
    def signals(self, state) -> dict:
        s = builtin_signals(state)
        fn = self._get("signals")
        if fn:
            s.update(fn(state))
        return s

    @property
    def progress_metric(self) -> str:
        return self._get("PROGRESS_METRIC", "plan_done")

    def verdict(self, signals: dict, history: list[dict], state) -> tuple[str, str] | None:
        fn = self._get("verdict")
        if fn:
            v = fn(signals, history, state)
            if v:
                return v
        if len(history) >= 2:
            prev = history[-1]["metrics"] or {}
            keys = ("plan_done", "artifact_versions", self.progress_metric)
            if all(signals.get(k) == prev.get(k) for k in keys):
                return "stalled", "两次评估之间没有任何进度信号变化"
        return None

    def ready(self, state, signals: dict) -> dict | None:
        fn = self._get("ready")
        return fn(state, signals) if fn else None

    def force(self, trigger: str, state) -> dict | None:
        fn = self._get("force")
        return fn(trigger, state) if fn else None

    # acceptance checkers
    def checker(self, name: str):
        if name == "structure":
            return builtin_structure_check
        return (self._get("CHECKERS", {}) or {}).get(name)

    # deliverable validators
    def validate(self, state, text: str, ctx) -> list[dict]:
        out = builtin_validators(state, text, ctx)
        if text:
            for fn in self._get("VALIDATORS", []) or []:
                out += fn(state, text, ctx)
        return out

    # failure tags
    def failure_tags(self, state) -> list[str]:
        tags = builtin_failure_tags(state)
        fn = self._get("failure_tags")
        if fn:
            tags += [t for t in fn(state) if t not in tags]
        return tags

    def render_deliverable(self, text: str, state, ctx) -> str:
        fn = self._get("render_deliverable")
        return fn(text, state, ctx) if fn else text

    def view(self, state) -> dict:
        """Extra structured view the role wants in its working memory / mock policy."""
        fn = self._get("view")
        return fn(state) if fn else {}

    def render_working_memory(self, state) -> str:
        fn = self._get("render_working_memory")
        return fn(state) if fn else ""
