"""Control tools (DESIGN §11.2): implemented by the runtime, not the executor.

They never change the lifecycle directly: they validate, record domain events when needed
(plan.updated, issue.addressed, progress.reported) and return an *intent* that is executed at the
step boundary (I9). All are idempotent under replay (idempotency_key).
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from ..platform.lifecycle import REVISE, SCOPE, VERIFY, WORK, WRAPUP
from ..platform.tools.registry import obj


@dataclass
class ControlResult:
    ok: bool
    content: str
    intent: dict | None = None
    error_type: str | None = None


@dataclass
class ControlSpec:
    name: str
    description: str
    schema: dict
    fn: Callable[[dict, Any, dict], Awaitable[ControlResult]]
    phases: tuple[str, ...] = (SCOPE, WORK, REVISE, WRAPUP)

    def anthropic_schema(self):
        return {"name": self.name, "description": self.description, "input_schema": self.schema}


CONTROL_TOOLS: dict[str, ControlSpec] = {}


def control(name, description, schema, phases=(SCOPE, WORK, REVISE, WRAPUP)):
    def deco(fn):
        CONTROL_TOOLS[name] = ControlSpec(name, description, schema, fn, tuple(phases))
        return fn
    return deco


def _plan_diff(old: list, new: list) -> dict:
    o = {i["id"]: i for i in old}
    n = {i["id"]: i for i in new}
    return {"added": [k for k in n if k not in o], "removed": [k for k in o if k not in n],
            "changed": [k for k in n if k in o and n[k] != o[k]]}


@control("update_plan", "更新研究/工作计划（整体替换），必须给出变更原因。计划项字段：id、title、status(pending|in_progress|done|blocked)、"
         "evidence(笔记 id 列表)、criterion_id（负责的验收条目）、added_because。",
         obj({"items": {"type": "array", "items": {"type": "object"}}, "reason": {"type": "string"}}, ["items", "reason"]),
         phases=(SCOPE, WORK, REVISE, WRAPUP))
async def update_plan(args, r, call):
    items = args["items"]
    for i, it in enumerate(items):
        if not isinstance(it, dict) or "title" not in it:
            return ControlResult(False, f"第 {i + 1} 个计划项缺少 title", error_type="invalid_args")
        it.setdefault("id", f"q{i + 1}")
        it.setdefault("status", "pending")
    st = r.state
    if st.plan["items"] == items:
        return ControlResult(True, f"计划未变化（v{st.plan['version']}）")
    v = st.plan["version"] + 1
    r.emit("plan.updated", {"version": v, "items": items, "reason": args["reason"],
                            "diff": _plan_diff(st.plan["items"], items)}, caused_by=[call["event"]])
    return ControlResult(True, f"计划已更新到 v{v}")


@control("report_progress", "向委托人汇报进展（不改变任务状态）。", obj({"summary": {"type": "string"}}, ["summary"]),
         phases=(SCOPE, WORK, REVISE, WRAPUP))
async def report_progress(args, r, call):
    r.emit("progress.reported", {"summary": args["summary"]}, caused_by=[call["event"]])
    return ControlResult(True, "已汇报")


@control("ask_human", "向委托人提问并等待回答（任务会暂停占用资源）。给出选项与超时后的默认做法。",
         obj({"question": {"type": "string"}, "options": {"type": "array", "items": {"type": "string"}},
              "timeout_minutes": {"type": "number"}, "default_action": {"type": "string"}}, ["question"]),
         phases=(SCOPE, WORK, REVISE))
async def ask_human(args, r, call):
    req = {"question": args["question"], "options": args.get("options", []),
           "timeout_s": float(args.get("timeout_minutes", 30)) * 60,
           "default_action": args.get("default_action", "按你的最佳判断继续"), "kind": "question"}
    return ControlResult(True, "问题已提交，等待回答", intent={"kind": "wait", "reason": "human", "request": req})


@control("delegate_read", "把来源交给 reader 子 Agent 精读（并行），返回结构化笔记。items: [{source_id, questions[]}]。",
         obj({"items": {"type": "array", "items": {"type": "object"}}}, ["items"]), phases=(WORK,))
async def delegate_read(args, r, call):
    if "reader" not in r.role.spec.get("subagents", []):
        return ControlResult(False, "本岗位没有 reader 子岗位", error_type="not_allowed")
    spawn, bad = [], []
    for i, it in enumerate(args["items"][:8]):
        sid = (it or {}).get("source_id")
        if sid not in r.state.sources:
            bad.append(sid)
            continue
        src = dict(r.state.sources[sid])
        src.pop("event", None)
        qs = it.get("questions") or ["提取与研究目标相关的关键事实"]
        spawn.append({"role": "reader", "goal": f"精读来源 {sid}（{src.get('title', '')}），回答：" + "；".join(qs),
                      "brief": {"source_ids": [sid], "questions": qs, "parent_goal": r.state.task.get("goal")},
                      "child_sources": {sid: src}, "source_ids": [sid],
                      "client_request_id": f"{call['key']}:{i}"})
    if not spawn:
        return ControlResult(False, f"来源不存在：{bad}", error_type="unknown_source")
    work, _ = r.guards.limits()
    remaining = work["cost"] - r.guards.used()["cost"]
    per_child = round(remaining * 0.5 / len(spawn), 4)  # at most half of what is left, split across children
    if per_child < 0.03:
        return ControlResult(False, f"剩余工作预算 ${remaining:.2f} 不足以委派 {len(spawn)} 个子任务；请自己精读或减少委派数量",
                             error_type="budget")
    for s in spawn:
        s["budgets"] = {"max_cost_usd": per_child}
    msg = f"已派出 {len(spawn)} 个 reader 子任务" + (f"；忽略不存在的来源 {bad}" if bad else "")
    return ControlResult(True, msg, intent={"kind": "wait", "reason": "children", "spawn": spawn})


@control("wait_children", "再次等待尚未结束的子任务。", obj({}), phases=(WORK,))
async def wait_children(args, r, call):
    running = [c for c, ch in r.state.subagents.items() if ch.get("status") == "running"]
    if not running:
        return ControlResult(False, "没有进行中的子任务", error_type="nothing_to_wait")
    return ControlResult(True, f"等待 {len(running)} 个子任务", intent={"kind": "wait", "reason": "children", "spawn": []})


@control("wait_for", "主动等待一段时间后再继续（例如 5 分钟后复查）。", obj({"minutes": {"type": "number"},
                                                                    "reason": {"type": "string"}}, ["minutes"]),
         phases=(WORK, REVISE))
async def wait_for(args, r, call):
    return ControlResult(True, f"将在 {args['minutes']} 分钟后继续",
                         intent={"kind": "wait", "reason": "timer", "seconds": float(args["minutes"]) * 60})


@control("switch_mode", "切换 work 阶段内的工作模式（模式由岗位定义）。", obj({"mode": {"type": "string"},
                                                                  "reason": {"type": "string"}}, ["mode"]),
         phases=(WORK,))
async def switch_mode(args, r, call):
    modes = r.role.modes()
    if args["mode"] not in modes:
        return ControlResult(False, f"未知模式 {args['mode']}，可用：{list(modes)}", error_type="invalid_args")
    if args["mode"] == r.state.mode:
        return ControlResult(True, f"已处于 {args['mode']} 模式")
    return ControlResult(True, f"将切换到 {args['mode']} 模式",
                         intent={"kind": "switch_mode", "mode": args["mode"], "why": args.get("reason", "agent")})


@control("resolve_issue", "声明已处理某个问题单：指出改了哪里（交付物版本、新增笔记）并说明。",
         obj({"issue_id": {"type": "string"}, "change_ref": {"type": "string"}, "explanation": {"type": "string"}},
             ["issue_id", "explanation"]), phases=(REVISE,))
async def resolve_issue(args, r, call):
    i = r.state.issues.get(args["issue_id"])
    if not i:
        return ControlResult(False, f"问题单 {args['issue_id']} 不存在", error_type="unknown_issue")
    if i["status"] not in ("opened", "reopened"):
        return ControlResult(True, f"{args['issue_id']} 当前状态 {i['status']}，无需处理")
    art = r.state.artifacts.get(r.role.deliverable_path)
    r.emit("issue.addressed", {"issue_id": args["issue_id"],
                               "change_ref": args.get("change_ref") or (f"{r.role.deliverable_path}@v{art['version']}" if art else ""),
                               "explanation": args["explanation"],
                               "artifact_version": art["version"] if art else None}, caused_by=[call["event"]])
    return ControlResult(True, f"{args['issue_id']} 已标记为 addressed，将在下一轮复核")


@control("finish", "完成当前阶段：work 阶段表示交付物已写好（进入校验）；revise 阶段表示所有问题已处理；"
         "wrapup 阶段表示已用现有材料产出交付物。", obj({"summary": {"type": "string"},
                                                "self_assessment": {"type": "string"}}),
         phases=(WORK, REVISE, WRAPUP))
async def finish(args, r, call):
    st = r.state
    path = r.role.deliverable_path
    if path and path not in st.artifacts:
        return ControlResult(False, f"交付物 {path} 尚未写入", error_type="no_deliverable",
                             )
    if st.phase == REVISE:
        left = [i["issue_id"] for i in st.open_issues()]
        if left:
            return ControlResult(False, f"还有未处理的问题单 {left}，逐条修改后调用 resolve_issue", error_type="open_issues")
        return ControlResult(True, "修订完成，进入复核", intent={"kind": "finish"})
    if st.phase == WRAPUP:
        findings = await r.verify.deterministic_only()
        return ControlResult(True, f"收尾交付（确定性校验发现 {len(findings)} 个问题，已记录）",
                             intent={"kind": "deliver", "degraded": True, "open_issues": len(r.state.unresolved_issues()),
                                     "self_assessment": args.get("self_assessment")})
    return ControlResult(True, "进入校验", intent={"kind": "finish", "self_assessment": args.get("self_assessment")})


def control_tools_for(role, phase: str) -> list[ControlSpec]:
    return [CONTROL_TOOLS[n] for n in role.spec.get("control_tools", []) if n in CONTROL_TOOLS
            and phase in CONTROL_TOOLS[n].phases]
