"""Deterministic test double for ops_oncall."""
from __future__ import annotations


def call(name, **args):
    return {"name": name, "args": args}


def agent_step(meta, req):
    v = meta["view"]
    svc = (meta.get("brief") or {}).get("service", "checkout")
    phase, mode = meta.get("phase"), meta.get("mode")
    calls = v["recent_calls"]
    if phase == "revise":
        open_i = [i for i in v["issues"].values() if i["status"] in ("opened", "reopened")]
        if open_i and not any(c["name"] == "post_incident_note" for c in calls):
            return "补发事件记录。", [call("post_incident_note", service=svc, text=f"{svc} 告警已处理")]
        return "问题已处理。", [call("resolve_issue", issue_id=i["issue_id"], explanation="已补充") for i in open_i] + \
            [call("finish", summary="修订完成")]
    if phase == "wrapup":
        if "incident.md" not in v["artifacts"]:
            return "收尾。", [call("write_file", path="incident.md", content=_note(svc, "未完成"))]
        return "收尾交付。", [call("finish")]
    if mode == "diagnose":
        if not any(c["name"] == "get_metrics" for c in calls):
            return "先看指标与日志。", [call("get_metrics", service=svc), call("get_logs", service=svc)]
        return "连接池耗尽导致错误率升高，假设重启可恢复，进入修复。", [call("switch_mode", mode="remediate", reason="证据足够")]
    last = (v.get("last") or {}).get("calls", [])
    if any(c["name"] == "restart_service" and c.get("ok") is None for c in last):
        return "上次重启结果未知，先核实当前状态，不盲目重做。", [call("get_metrics", service=svc)]
    metrics = next((c for c in reversed(calls) if c["name"] == "get_metrics" and c.get("ok")), None)
    healthy = metrics and "healthy=true" in (metrics.get("result") or "")
    restarted = any(c["name"] == "restart_service" and c.get("ok") for c in calls) or \
        any(c["name"] == "restart_service" and c.get("ok") is None for c in calls)
    if not healthy:
        if restarted and metrics and last and last[0]["name"] == "get_metrics":
            return "重启后仍不健康，求助。", [call("ask_human", question=f"{svc} 重启后仍异常，如何处理？")]
        if restarted:
            return "核实重启效果。", [call("get_metrics", service=svc)]
        return "申请重启服务。", [call("restart_service", service=svc)]
    if not any(c["name"] == "post_incident_note" and c.get("ok") for c in calls):
        return "服务已恢复，发布事件记录。", [call("post_incident_note", service=svc,
                                               text=f"{svc}：连接池耗尽导致错误率升高，经审批重启后恢复。")]
    if "incident.md" not in v["artifacts"]:
        return "写事件报告。", [call("write_file", path="incident.md", content=_note(svc, "已恢复"))]
    return "处理完成。", [call("finish", summary="告警已处理")]


def _note(svc, result):
    return (f"# 事件记录：{svc}\n\n## 现象\n\n错误率升高，日志显示连接池耗尽。\n\n## 处置\n\n经审批重启服务，重启后核实指标。\n\n"
            f"## 结果\n\n{result}。\n")
