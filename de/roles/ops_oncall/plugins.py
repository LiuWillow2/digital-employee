"""ops_oncall plugins: simulated environment tools + environment-verifiable acceptance.

Nothing here required a runtime/platform change (DESIGN §13.4 E6 goal: 0 lines).
"""
from __future__ import annotations

import json
import os
import signal
import time
from pathlib import Path

from de.platform.tools.registry import EXTERNAL, PURE, ToolError, ToolResult, obj, tool

PROGRESS_METRIC = "checks"


def env_path(cfg: dict, service: str) -> Path:
    p = Path(cfg["data_dir"]) / "mock_ops"
    p.mkdir(parents=True, exist_ok=True)
    return p / f"{service}.json"


def load_env(cfg, service) -> dict:
    p = env_path(cfg, service)
    if not p.exists():
        raise ToolError("unknown_service", f"服务 {service} 不存在")
    return json.loads(p.read_text())


def save_env(cfg, service, env):
    p = env_path(cfg, service)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(env, ensure_ascii=False))
    os.replace(tmp, p)


def make_env(cfg, service: str, alert: str):
    save_env(cfg, service, {"service": service, "healthy": False, "alert": alert, "error_rate": 0.12,
                            "restarts": 0, "notes": [], "log": ["ERROR connection pool exhausted",
                                                                "ERROR upstream timeout after 30s"]})


@tool("get_metrics", "查看服务指标与告警状态。", obj({"service": {"type": "string"}}, ["service"]), effect=PURE,
      permissions=("ops.read",))
async def get_metrics(args, ctx):
    e = load_env(ctx.cfg, args["service"])
    return (f"service={e['service']} healthy={str(e['healthy']).lower()} error_rate={e['error_rate']} "
            f"alert={e['alert'] or 'none'} restarts={e['restarts']}")


@tool("get_logs", "查看服务最近日志。", obj({"service": {"type": "string"}}, ["service"]), effect=PURE,
      permissions=("ops.read",))
async def get_logs(args, ctx):
    e = load_env(ctx.cfg, args["service"])
    return "\n".join(e["log"][-20:])


@tool("restart_service", "重启服务（外部副作用，需要审批）。", obj({"service": {"type": "string"}}, ["service"]),
      effect=EXTERNAL, timeout_s=60, permissions=("ops.restart",))
async def restart_service(args, ctx):
    e = load_env(ctx.cfg, args["service"])
    e["restarts"] += 1
    e["healthy"], e["error_rate"], e["alert"] = True, 0.01, None
    e["log"].append(f"INFO restarted by digital employee (key={ctx.call.get('key')})")
    save_env(ctx.cfg, args["service"], e)
    if os.environ.get("DE_FAULT_KILL_AFTER_RESTART"):  # E6: crash after the side effect, before the result is recorded
        os.kill(os.getpid(), signal.SIGKILL)
    return f"{args['service']} 已重启（第 {e['restarts']} 次）"


@tool("post_incident_note", "发布事件记录（外部副作用）。", obj({"service": {"type": "string"}, "text": {"type": "string"}},
                                                    ["service", "text"]), effect=EXTERNAL, permissions=("ops.write",))
async def post_incident_note(args, ctx):
    e = load_env(ctx.cfg, args["service"])
    key = ctx.call.get("key")
    if any(n.get("key") == key for n in e["notes"]):  # external system dedupes by idempotency key
        return "事件记录已存在（幂等去重）"
    e["notes"].append({"text": args["text"], "key": key, "ts": time.time()})
    save_env(ctx.cfg, args["service"], e)
    return "事件记录已发布"


def _service(st) -> str | None:
    return (st.task.get("brief") or {}).get("service")


# ---------------------------------------------------------------- plugin points
def signals(st) -> dict:
    checks = sum(1 for t in st.trajectory for c in t["calls"] if c["name"] in ("get_metrics", "get_logs") and c.get("ok"))
    return {"checks": checks}


async def env_probe(criterion, st, ctx):
    svc = _service(st)
    if not svc:
        return "fail", "任务未指明服务"
    passes = 0
    for _ in range(3):
        e = load_env(ctx.r.platform.cfg, svc)
        passes += int(e["healthy"] and not e["alert"])
    return ("pass" if passes == 3 else "fail"), f"健康检查 {passes}/3 次通过，restarts={e['restarts']}"


CHECKERS = {"env_probe": env_probe}


def v_side_effects_verified(st, text, ctx):
    """Every external action with an unknown outcome must be followed by a verification read."""
    seen_unknown = False
    for t in st.trajectory:
        for c in t["calls"]:
            if c["name"] == "restart_service" and c.get("ok") is None:
                seen_unknown = True
            if c["name"] == "get_metrics" and c.get("ok") and seen_unknown:
                seen_unknown = False
    return [{"check": "side_effects_verified", "severity": "blocker",
             "description": "存在结果未知的外部操作且之后没有核实"}] if seen_unknown else []


def v_incident_note(st, text, ctx):
    svc = _service(st)
    try:
        e = load_env(ctx.r.platform.cfg, svc)
    except Exception:
        return []
    return [] if e["notes"] else [{"check": "incident_note_posted", "severity": "major",
                                   "description": "尚未发布事件记录（post_incident_note）"}]


VALIDATORS = [v_side_effects_verified, v_incident_note]


def failure_tags(st) -> list[str]:
    res = st.acceptance.get("results", {}).get("C1", {})
    return ["remediation_failed"] if res.get("status") == "fail" else []


def force(trigger, st):
    return {"action": "switch_mode", "mode": "remediate", "text": "证据已足够，进入修复。"}
