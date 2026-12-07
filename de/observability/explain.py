"""Auto narrative (DESIGN §12.5): a one-page story of how the task was done, every claim linked to event ids."""
from __future__ import annotations

from collections import OrderedDict

from ..runtime.commit import load_state


def explain(p, tid: str) -> str:
    st = load_state(p, tid)
    evs = p.store.events(tid)
    out = [f"# 任务 {tid} 执行叙述", f"目标：{st.task.get('goal')}", f"岗位：{st.task.get('role')}（role_version {st.task.get('role_version')}）",
           f"最终状态：{st.lifecycle.label()}", ""]
    # phases with step ranges
    phases = OrderedDict()
    for t in st.trajectory:
        key = f"{t['phase']}{'/' + t['mode'] if t.get('mode') else ''}"
        phases.setdefault(key, []).append(t["step"])
    out.append("## 阶段")
    for k, steps in phases.items():
        out.append(f"- {k}：第 {min(steps)}–{max(steps)} 步（{len(steps)} 步）")
    out.append("\n## 关键转折")
    for e in evs:
        p_ = e.payload
        if e.type == "acceptance.defined":
            out.append(f"- [{e.id[-6:]}] 验收清单 v{p_['version']}（{p_.get('reason')}，确认：{p_.get('confirmed_by') or '未确认'}）")
        elif e.type == "plan.updated":
            out.append(f"- [{e.id[-6:]}] 第{e.step}步 计划 v{p_['version']}：{p_.get('reason')}")
        elif e.type == "mode.changed":
            out.append(f"- [{e.id[-6:]}] 第{e.step}步 模式 {p_.get('from')} → {p_.get('to')}（{p_.get('reason')}）")
        elif e.type == "subagent.spawned":
            out.append(f"- [{e.id[-6:]}] 第{e.step}步 派出子任务 {p_['child_task_id']}（来源 {p_.get('source_ids')}）")
        elif e.type == "intervention.applied":
            out.append(f"- [{e.id[-6:]}] 第{e.step}步 干预 L{p_['level']} {p_['trigger']}：{p_.get('action')}（{p_.get('detail')}）")
        elif e.type == "human.message":
            out.append(f"- [{e.id[-6:]}] 委托人指示：{p_['text']}")
        elif e.type == "human.feedback":
            out.append(f"- [{e.id[-6:]}] 人工验收：{p_.get('verdict')} {p_.get('comments') or ''}")
        elif e.type == "task.crash_detected":
            out.append(f"- [{e.id[-6:]}] 检测到上一次执行异常结束（{p_.get('end_reason')}），连续 {p_.get('crash_count')} 次")
        elif e.type == "infra.suspended":
            out.append(f"- [{e.id[-6:]}] 依赖不可用，挂起：{p_.get('dependency')}")
        elif e.type == "infra.resumed":
            out.append(f"- [{e.id[-6:]}] 依赖恢复，唤醒")
        elif e.type == "content.flagged":
            out.append(f"- [{e.id[-6:]}] 来源 {p_['source_id']} 被标记 {p_['kind']}")
        elif e.type == "review.completed":
            out.append(f"- [{e.id[-6:]}] 第{e.step}步 评审第 {p_.get('round')} 轮：{p_.get('verdict')}，未关闭问题 {p_.get('issue_ids')}")
        elif e.type == "task.status_changed" and p_.get("intent") in ("wrapup", "fail", "deliver", "close", "cancel"):
            out.append(f"- [{e.id[-6:]}] {p_.get('label')}（{p_.get('reason')}）")
    out.append("\n## 数字")
    out.append(f"- 来源 {len(st.sources)}（被标记 {len(st.flagged)}），笔记 {len(st.notes)}，子任务 {len(st.subagents)}")
    out.append(f"- 问题单 {len(st.issues)}：" + ", ".join(f"{k}={v['status']}" for k, v in st.issues.items()))
    out.append(f"- 模型调用 {st.usage['llm_calls']}（失败重试 {st.usage['llm_failures']}，降级 {st.usage['fallbacks']}），"
               f"成本 ${st.usage['cost']:.4f}，活跃时间 {st.usage['active_seconds']:.1f}s")
    if st.outcome:
        out.append(f"- 结果：{st.outcome['final_status']}，失败标签 {st.outcome['failure_tags']}")
        if st.outcome["final_status"] == "FAILED":
            out.append("\n## 可能的根因")
            for e in evs[-40:]:
                if e.type in ("error.platform", "task.crash_detected", "budget.exhausted", "infra.suspended"):
                    out.append(f"- [{e.id[-6:]}] {e.type} {str(e.payload)[:120]}")
    return "\n".join(out)
