"""AgentLoop / TaskRunner (DESIGN §6.1, §5.1, §5.2).

Per step (write-ahead, record-don't-recompute):
  step.started -> llm.requested -> llm.responded -> (tool.invoked -> tool.* )* -> guards/monitor/escalation
  -> step boundary (ONE transaction): step.completed + lifecycle transition + lease release  (I9)
Recovery = reload events, find the in-flight step, continue from the exact point.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import traceback

from ..observability import platform_log
from ..platform import faults
from ..platform.events import EXECUTION, ev
from ..platform.lifecycle import ACTIVE, QUEUED, REVISE, SCOPE, VERIFY, WORK, WRAPUP, Rejected
from ..platform.llm.errors import ContextTooLong, InfraUnavailable, InvalidRequest, LLMError
from ..platform.llm.types import LLMRequest, LLMResponse
from ..platform.store import Fenced
from ..platform.tools.executor import fingerprint
from ..platform.tools.registry import EXTERNAL, REGISTRY, ToolResult
from .acceptance import AcceptanceManager
from .commit import Committer, load_role, load_state
from .compactor import Compactor
from .context import ContextProjector
from .control_tools import CONTROL_TOOLS, ControlResult
from .crash_guard import CrashGuard, previous_attempt_end
from .escalation import EscalationLadder, Monitor
from .guards import Guards
from .phases import PhaseManager
from .plugins import PluginRegistry
from .review import VerifyPipeline
from .sanitizer import classify_calls
from .state import STATE_SCHEMA_VERSION, reduce

INTENT_ORDER = ["fail", "wait:infra", "wrapup", "wait", "deliver", "revise", "finish", "advance", "switch_mode"]


class LeaseLost(Exception):
    pass


class InfraSuspend(Exception):
    def __init__(self, dependency: str, message: str = ""):
        super().__init__(message or dependency)
        self.dependency = dependency


class NullLease:
    lost = False

    def safe(self):
        return True

    def set_seq(self, seq):
        pass

    def set_op(self, op):
        pass


def idem_key(task_id: str, step: int, idx: int, name: str, args) -> str:
    raw = json.dumps([task_id, step, idx, name, args], sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:20]


class ToolCtx:
    """What a domain tool can touch (§11.2): no lifecycle access."""

    def __init__(self, runner, call: dict):
        self.r = runner
        self.call = call
        self.task_id = runner.task_id
        self.state = runner.state
        self.blobs = runner.blobs
        self.store = runner.store
        self.cfg = runner.platform.cfg
        self.web = runner.platform.web
        self.role = runner.role
        self.plugins = runner.plugins
        if (runner.state.task.get("overrides") or {}).get("replay_tools"):
            self.replay_lookup = runner.replay_lookup

    def emit(self, type, payload, caused_by=None):
        return self.r.emit(type, payload, caused_by=[self.call["event"]] + [c for c in (caused_by or []) if c])

    def index_chunks(self, source_id, chunks):
        with self.store.tx() as tx:
            tx.index_chunks(self.task_id, source_id, chunks)

    def materialize_file(self, path, content, version):
        ws = self.r.platform.workspace(self.task_id)
        f = ws / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(content, encoding="utf-8")
        d = ws / "drafts"
        d.mkdir(exist_ok=True)
        (d / f"{path.replace('/', '_')}.v{version}").write_text(content, encoding="utf-8")

    def platform_error(self, exc, fp):
        self.r.platform_error(exc, fp)


class TaskRunner:
    def __init__(self, platform, task_id: str, worker_id: str = "inline", attempt: int | None = None, lease=None,
                 stop_event: asyncio.Event | None = None):
        self.platform = platform
        self.store = platform.store
        self.blobs = platform.blobs
        self.task_id = task_id
        self.worker_id = worker_id
        self.attempt = attempt
        self.lease = lease or NullLease()
        self.stop_event = stop_event
        self.step_t0 = 0.0
        self.step_start_seq = 0
        self.in_external = 0
        self.committer = Committer(platform)

    # ------------------------------------------------------------------ setup
    def load(self):
        self.row = self.store.task(self.task_id)
        self.role = load_role(self.platform, self.row)
        self.plugins = PluginRegistry(self.role)
        self.state = load_state(self.platform, self.task_id)
        self.overrides = self.state.task.get("overrides") or {}
        if self.overrides.get("prompt_text"):
            self.role.texts["prompt"] = self.overrides["prompt_text"]
        if self.overrides.get("disable_tools"):
            self.role.spec["tools"] = [t for t in self.role.spec["tools"] if t not in self.overrides["disable_tools"]]
        self.projector = ContextProjector(self)
        self.phases = PhaseManager(self)
        self.guards = Guards(self)
        self.monitor = Monitor(self)
        self.escalation = EscalationLadder(self)
        self.verify = VerifyPipeline(self)
        self.acceptance = AcceptanceManager(self)
        self.compactor = Compactor(self)
        self.crash_guard = CrashGuard(self)

    @property
    def fence(self):
        return (self.worker_id, self.attempt)

    # ------------------------------------------------------------------ event writing
    def emit(self, type: str, payload: dict, *, step: int | None = None, caused_by=None, actor: str = "agent"):
        if self.lease.lost:
            raise LeaseLost(self.task_id)
        e = ev(type, payload, actor=actor, step=step if step is not None else (self.state.step if self.state.current else None),
               caused_by=caused_by)
        with self.store.tx() as tx:
            tx.append(self.task_id, [e], kind=EXECUTION, fence=self.fence)
        reduce(self.state, e)
        self.lease.set_seq(e.seq)
        faults.after_append(e)
        return e

    def record_intent(self, intent: dict, caused_by=None):
        if self.state.current is None:
            return self.commit_now(intent)
        self.emit("intent.recorded", intent, actor="system", caused_by=caused_by)

    def platform_error(self, exc, fp):
        tb = "".join(traceback.format_exception(exc))
        self.emit("error.platform", {"message": f"{type(exc).__name__}: {exc}"[:500], "fingerprint": fp,
                                     "traceback_blob": self.blobs.put(tb)}, actor="system")

    def refresh(self):
        """Step 8 of §5.1: pull input events written by external writers."""
        for e in self.store.events(self.task_id, after_seq=self.state.last_seq):
            reduce(self.state, e)

    def guard_lease(self):
        """Self-fencing (§5.9): stop outbound calls when the lease may have been lost."""
        if self.lease.lost:
            raise LeaseLost(self.task_id)
        if not self.lease.safe():
            raise LeaseLost(f"{self.task_id}: lease not renewed recently, self-fencing")

    def stopping(self) -> bool:
        return bool(self.stop_event and self.stop_event.is_set())

    async def gateway_call(self, req: LLMRequest) -> LLMResponse:
        self.lease.set_op("llm")
        try:
            return await self.platform.gateway.complete(
                req, task_id=self.task_id, model_overrides=self.overrides.get("models") or self.role.spec.get("models"),
                on_fail=lambda f: self.emit("llm.failed", f, actor="system"), allow_op=self.guard_lease)
        except InfraUnavailable as e:
            raise InfraSuspend(e.dependency or "llm", str(e))
        finally:
            self.lease.set_op("running")

    # ------------------------------------------------------------------ main
    async def run(self):
        self.load()
        platform_log.log("attempt_start", task_id=self.task_id, attempt=self.attempt, worker_id=self.worker_id)
        try:
            await self.on_attempt_start()
            step_timeout = self.platform.cfg["scheduler"]["step_timeout_s"]
            while self.state.status == ACTIVE:
                if self.stopping():
                    self.release("shutdown")
                    return
                try:
                    await asyncio.wait_for(self.step(), timeout=step_timeout)
                except asyncio.TimeoutError:
                    self.emit("error.platform", {"message": f"step exceeded {step_timeout}s", "fingerprint": "step_timeout"},
                              actor="system")
                    self.release("step_timeout")
                    return
                self.refresh()
                self.maybe_snapshot()
        except (Fenced, LeaseLost) as e:
            platform_log.log("fenced", task_id=self.task_id, attempt=self.attempt, worker_id=self.worker_id, detail=str(e))
        except asyncio.CancelledError:
            raise
        except Exception as e:
            fp = fingerprint(e)
            platform_log.log("runner_error", task_id=self.task_id, attempt=self.attempt, error=repr(e), fingerprint=fp)
            try:
                self.platform_error(e, fp)
                self.release("platform_error")
            except Exception:
                pass
            if self.platform.cfg.get("raise_errors"):
                raise
        finally:
            platform_log.log("attempt_end", task_id=self.task_id, attempt=self.attempt,
                             status=getattr(self, "state", None) and self.state.status)

    def release(self, reason: str):
        with self.store.tx() as tx:
            tx.append(self.task_id, [ev("task.lease_released", {"attempt": self.attempt, "reason": reason},
                                        actor="system")], kind=EXECUTION, fence=self.fence)
            tx.release_lease(self.task_id, self.worker_id, self.attempt)
        self.refresh()

    def maybe_snapshot(self):
        every = self.platform.cfg.get("snapshot_every", 200)
        snap = self.store.load_snapshot(self.task_id)
        if self.state.last_seq - (snap["seq"] if snap else 0) >= every and self.state.current is None:
            self.store.save_snapshot(self.task_id, self.state.last_seq, STATE_SCHEMA_VERSION, self.state.to_json())

    async def on_attempt_start(self):
        events = self.store.events(self.task_id)
        end, prev = previous_attempt_end(events, self.attempt)
        self.emit("task.attempt_started", {"attempt": self.attempt, "worker_id": self.worker_id,
                                           "previous_attempt_end": end}, actor="system")
        self.crash_guard.on_attempt_start(end, prev)
        # control requests that arrived while leased / before this attempt
        if self.state.pending_control and self.state.status in (QUEUED, ACTIVE):
            self.apply_control()
            return
        if self.state.status == QUEUED:
            self.commit_now({"kind": "claim", "why": "claimed"})
        if self.state.status == ACTIVE and not self.state.memory_used and self.state.steps_completed == 0:
            self.inject_memory()

    def inject_memory(self):
        from ..platform.knowledge.memory import MemoryService
        ms = MemoryService(self.store)
        scopes = ms.scopes_for(self.role, self.state.task.get("principal") or "default")
        entries = ms.search(scopes, self.state.task.get("goal") or "", k=3)
        if entries:
            self.emit("memory.injected", {"entries": entries}, actor="system")

    def apply_control(self):
        pc = self.state.pending_control
        kinds = [p["kind"] for p in pc]
        intent = {"kind": "cancel", "reason": next((p.get("reason") for p in pc if p["kind"] == "cancel"), "cancelled")} \
            if "cancel" in kinds else {"kind": "pause", "why": "control request"}
        self.commit_now(intent)

    def commit_now(self, intent: dict):
        """Transition outside a step (attempt start only: claim / control / CrashGuard)."""
        with self.store.tx() as tx:
            try:
                self.committer.apply(tx, self.task_id, self.state, self.role, intent, kind=EXECUTION, fence=self.fence,
                                     actor="system")
            except Rejected as e:
                platform_log.log("rejected", task_id=self.task_id, intent=intent, error=str(e))

    # ------------------------------------------------------------------ one step
    async def step(self):
        st = self.state
        if st.current is None:
            self.emit("step.started", {"step": st.step + 1, "phase": st.phase, "mode": st.mode}, step=st.step + 1)
        self.step_t0 = time.monotonic()
        self.step_start_seq = st.current.get("start_seq", 0)
        self.lease.set_op("running")
        try:
            if st.phase == VERIFY:
                await self.verify.run()
            else:
                skip = await self.phases.pre_step()
                if not skip and not self._has_blocking_intent():
                    resp = await self.get_response()
                    if resp is not None:
                        await self.execute_calls(resp)
            if self.state.phase != VERIFY:
                self.escalation.evaluate_pending()
                self.monitor.maybe_assess()
            self.guards.check()
            await self.phases.post_step()
            if self.state.phase in (WORK, REVISE, WRAPUP):
                await self.compactor.maybe_compact()
        except InfraSuspend as e:
            self.record_intent({"kind": "wait", "reason": "infra", "dependency": e.dependency, "message": str(e),
                                "why": f"infra unavailable: {e.dependency}"})
        await self.commit_boundary()

    def _has_blocking_intent(self) -> bool:
        cur = self.state.current or {}
        return any(i.get("kind") in ("wait", "wrapup", "fail") for i in cur.get("intents", []))

    async def get_response(self) -> LLMResponse | None:
        cur = self.state.current
        if cur.get("llm_resp"):  # record, don't recompute (§5.2 row 3)
            r = cur["llm_resp"]
            return LLMResponse(text=r["text"], tool_calls=r["tool_calls"], stop_reason=r.get("stop_reason"))
        max_tokens = 8000
        for attempt in range(3):
            system, user, manifest, meta = self.projector.build()
            tools = self.phases.tool_schemas()
            req = LLMRequest(system=system, messages=[{"role": "user", "content": user}], tools=tools,
                             tier=self.phases.tier(), purpose="agent_step", max_tokens=max_tokens, meta=meta)
            blob = self.blobs.put_json({"system": system, "user": user, "tools": [t["name"] for t in tools]})
            e_req = self.emit("llm.requested", {"purpose": "agent_step", "tier": req.tier, "context_manifest": manifest,
                                                "prompt_blob": blob, "request_hash": req.request_hash(),
                                                "tools": [t["name"] for t in tools]})
            try:
                resp = await self.gateway_call(req)
            except ContextTooLong:
                self.emit("llm.output_invalid", {"kind": "context_too_long", "repair_action": "compact"}, actor="system")
                await self.compactor.maybe_compact(force=True)
                continue
            except InvalidRequest as e:
                self.emit("error.platform", {"message": f"invalid request: {e}"[:400], "fingerprint": "invalid_request"},
                          actor="system")
                return None
            payload = dict(resp.to_payload(), purpose="agent_step", output_blob=self.blobs.put_json(resp.to_payload()))
            if resp.stop_reason == "max_tokens" and attempt == 0:  # discarded, but it was paid for
                self.emit("llm.output_invalid", {"kind": "truncated", "repair_action": "retry_larger",
                                                 "usage": resp.usage}, actor="system")
                max_tokens *= 2
                continue
            if not resp.text and not resp.tool_calls and attempt == 0:
                self.emit("llm.output_invalid", {"kind": "empty", "repair_action": "retry", "usage": resp.usage},
                          actor="system")
                continue
            if resp.stop_reason == "max_tokens":
                payload["tool_calls"] = [c for c in resp.tool_calls if isinstance(c.get("args"), dict) and "_raw" not in c["args"]]
                self.emit("signal.injected", {"kind": "truncated", "text": "上一步输出被截断：请把长内容分多次写入。"})
            self.emit("llm.responded", payload, caused_by=[e_req.id])
            if resp.stop_reason == "refusal":
                self.emit("llm.output_invalid", {"kind": "refusal", "repair_action": "ask_human"}, actor="system")
                self.record_intent({"kind": "wait", "reason": "human", "why": "model refusal",
                                    "request": {"question": "模型拒绝继续当前任务，可能涉及需要人判断的内容。请指示如何处理。",
                                                "default_action": "跳过相关部分继续", "timeout_s": 1800, "kind": "refusal"}})
                return None
            r = self.state.current["llm_resp"]
            return LLMResponse(text=r["text"], tool_calls=r["tool_calls"], stop_reason=r.get("stop_reason"))
        return None

    async def execute_calls(self, resp: LLMResponse):
        st = self.state
        cur = st.current
        calls = resp.tool_calls or []
        allowed = self.phases.allowed()
        verdicts = {c.get("id"): (err, msg) for c, err, msg in classify_calls(calls, allowed)}
        queue = []
        for i, c in enumerate(calls):
            cid = c.get("id") or f"c{st.step}_{i}"
            c["id"] = cid
            existing = cur["calls"].get(cid)
            if existing and existing.get("ok") is not None:
                continue  # already finished before the crash
            if existing and existing.get("observation") is None and existing.get("ok") is None and \
                    cid in [x for x in st.crash.get("skipped", [])]:
                continue
            if existing is None:
                name = c.get("name")
                spec = REGISTRY.get(name)
                effect = "control" if name in CONTROL_TOOLS else (spec.effect if spec else "unknown")
                key = idem_key(self.task_id, st.step, i, name, c.get("args"))
                self.emit("tool.invoked", {"call_id": cid, "name": name, "args": c.get("args"), "effect_class": effect,
                                           "idempotency_key": key, "call_index": i},
                          caused_by=[cur["llm_resp"]["event"]])
            else:
                # invoked before the crash, no result (§5.2 row 5)
                if existing.get("effect") == EXTERNAL:
                    self.emit("tool.outcome_unknown", {"call_id": cid, "name": existing["name"],
                                                       "message": "上次执行在途中断，外部副作用结果未知。请先核实当前状态，再决定是否重做。",
                                                       "result_preview": "结果未知（outcome_unknown）：请先核实再决定是否重做"},
                              actor="system", caused_by=[existing["event"]])
                    continue
            queue.append(cid)
        # control tools sequentially (they write state), domain tools concurrently
        ctl = [cid for cid in queue if cur["calls"][cid]["name"] in CONTROL_TOOLS]
        dom = [cid for cid in queue if cid not in ctl]
        for cid in ctl:
            await self.run_call(cid, verdicts.get(cid, (None, None)))
        if dom:
            await asyncio.gather(*(self.run_call(cid, verdicts.get(cid, (None, None))) for cid in dom))

    async def run_call(self, cid: str, verdict):
        st = self.state
        c = st.current["calls"][cid]
        name, args, key, ev_id = c["name"], c.get("args") or {}, c.get("key"), c["event"]
        err, msg = verdict
        if err:
            self.emit("llm.output_invalid", {"kind": err, "call_id": cid, "repair_action": "return_error"}, actor="system")
            self.emit("tool.failed", {"call_id": cid, "error_class": err, "retriable": False, "message": msg,
                                      "result_preview": f"[失败 {err}] {msg}"}, caused_by=[ev_id])
            return
        call = {"id": cid, "key": key, "event": ev_id}
        if name in CONTROL_TOOLS:
            try:
                res: ControlResult = await CONTROL_TOOLS[name].fn(args, self, call)
            except (Fenced, LeaseLost, InfraSuspend):
                raise
            except Exception as e:
                self.platform_error(e, fingerprint(e))
                res = ControlResult(False, f"控制工具内部错误：{e}", error_type="tool_exception")
            if res.ok:
                self.emit("tool.succeeded", {"call_id": cid, "result_preview": res.content, "intent": res.intent},
                          caused_by=[ev_id])
            else:
                self.emit("tool.failed", {"call_id": cid, "error_class": res.error_type, "retriable": False,
                                          "message": res.content, "result_preview": f"[失败 {res.error_type}] {res.content}"},
                          caused_by=[ev_id])
            return
        if name in (self.role.spec.get("approval_required_tools") or []):
            ap = self.state.approvals.get(key)
            if not ap or ap.get("status") != "approved":
                req = {"kind": "approval", "question": f"申请执行 {name}({json.dumps(args, ensure_ascii=False)})，是否批准？",
                       "call": {"name": name, "args": args}, "call_key": key, "options": ["批准", "拒绝"],
                       "timeout_s": 1800, "default_action": "拒绝"}
                self.emit("tool.succeeded", {"call_id": cid, "result_preview": "该操作需要审批，已提交申请，等待批准后由系统执行。",
                                             "intent": {"kind": "wait", "reason": "approval", "request": req}},
                          caused_by=[ev_id])
                return
        res = self.guards.precheck_call(name, args)
        if res is None:
            res = await self.exec_domain(name, args, call)
        self.record_tool_result(cid, name, res, ev_id)

    async def exec_domain(self, name: str, args: dict, call: dict) -> ToolResult:
        self.guard_lease()
        spec = REGISTRY[name]
        self.lease.set_op(f"tool:{name}")
        ext = spec.effect == EXTERNAL
        if ext:
            self.in_external += 1
        if ext and self.overrides.get("forked") and not self.overrides.get("allow_external"):
            if ext:
                self.in_external -= 1
            self.lease.set_op("running")  # §12.5: no real side effects while debugging a fork
            return ToolResult(True, f"[fork 模拟] 外部操作 {name} 未真实执行", data={"simulated": True})
        try:
            await faults.before_tool(name, args)
            res = await self.platform.executor.run(name, args, ToolCtx(self, call),
                                                   role_permissions=set(self.role.spec.get("permissions", [])))
        finally:
            if ext:
                self.in_external -= 1
            self.lease.set_op("running")
        if res.infra:
            deps = [d for d in res.infra.split(",") if d]
            if deps and not any(self.platform.infra.allow(d) for d in deps):
                self.record_intent({"kind": "wait", "reason": "infra", "dependency": res.infra,
                                    "message": res.content, "why": f"dependency down: {res.infra}"})
        return res

    def record_tool_result(self, cid, name, res: ToolResult, ev_id):
        if res.ok:
            payload = {"call_id": cid, "result_preview": res.observation()[:4000], "cached": res.cached}
            if len(res.content) > 4000:
                payload["result_blob"] = self.blobs.put(res.content)
            small = {k: v for k, v in res.data.items() if k in ("source_id", "note_id", "commit", "full_blob")}
            if small:
                payload["data"] = small
            self.emit("tool.succeeded", payload, caused_by=[ev_id])
        else:
            self.emit("tool.failed", {"call_id": cid, "error_class": res.error_type, "retriable": res.retriable,
                                      "message": res.content[:1500], "hint": res.hint, "infra": res.infra,
                                      "result_preview": res.observation()[:1500]}, caused_by=[ev_id])

    async def execute_approved(self, key: str, call: dict):
        """A human approved a call in an earlier step: execute it now (its own step, no model call)."""
        st = self.state
        cid = f"approved_{key[:10]}"
        if cid not in (st.current or {}).get("calls", {}):
            self.emit("tool.invoked", {"call_id": cid, "name": call["name"], "args": call["args"],
                                       "effect_class": REGISTRY[call["name"]].effect, "idempotency_key": key,
                                       "call_index": 0, "approved": True}, caused_by=[st.current["started_ev"]])
        else:
            c = st.current["calls"][cid]
            if c.get("ok") is None and c.get("effect") == EXTERNAL:
                self.emit("tool.outcome_unknown", {"call_id": cid, "name": call["name"],
                                                   "result_preview": "结果未知（outcome_unknown）：请先核实再决定是否重做"},
                          actor="system")
                self.emit("approval.resolved", {"key": key, "executed": None})
                return
        ev_id = st.current["calls"][cid]["event"]
        res = await self.exec_domain(call["name"], call["args"], {"id": cid, "key": key, "event": ev_id})
        self.record_tool_result(cid, call["name"], res, ev_id)
        self.emit("approval.resolved", {"key": key, "executed": True})

    def replay_lookup(self, name: str, args: dict):
        """fork --replay-tools: return the source task's recorded result for identical calls (§12.5)."""
        src = self.state.task.get("forked_from")
        if not src:
            return None
        if not hasattr(self, "_replay_table"):
            table = {}
            calls = {}
            for e in self.store.events(src):
                if e.type == "tool.invoked":
                    calls[e.payload["call_id"]] = (e.payload["name"], json.dumps(e.payload.get("args"), sort_keys=True))
                elif e.type == "tool.succeeded" and e.payload["call_id"] in calls:
                    table.setdefault(calls[e.payload["call_id"]], e.payload)
            self._replay_table = table
        rec = self._replay_table.get((name, json.dumps(args, sort_keys=True)))
        if rec is None or name not in ("web_search", "paper_search", "repo_info", "repo_tree", "repo_grep"):
            return None  # source-registering tools are re-executed (content comes from the cross-task cache)
        return ToolResult(True, rec.get("result_preview", ""), cached=True)

    # ------------------------------------------------------------------ boundary
    def resolve_intents(self) -> dict | None:
        st = self.state
        if st.pending_control:
            kinds = [p["kind"] for p in st.pending_control]
            if "cancel" in kinds:
                return {"kind": "cancel", "reason": next(p.get("reason") for p in st.pending_control if p["kind"] == "cancel")
                        or "cancelled"}
            if "pause" in kinds:
                return {"kind": "pause", "why": "control request"}
        intents = list((st.current or {}).get("intents", []))

        def rank(i):
            k = i["kind"]
            key = f"wait:{i.get('reason')}" if k == "wait" and i.get("reason") == "infra" else k
            return INTENT_ORDER.index(key) if key in INTENT_ORDER else 99
        intents.sort(key=rank)
        if not intents:
            return None
        chosen = dict(intents[0])
        if chosen["kind"] == "wrapup" and st.phase in (VERIFY, REVISE):
            chosen = {"kind": "deliver", "degraded": True, "open_issues": len(st.unresolved_issues()),
                      "why": chosen.get("why")}
        if chosen["kind"] == "finish" and st.phase == WRAPUP:
            chosen = {"kind": "deliver", "degraded": True, "open_issues": len(st.unresolved_issues())}
        if chosen["kind"] == "wait" and chosen.get("reason") == "children":
            spawn = []
            for i in intents:
                if i["kind"] == "wait" and i.get("reason") == "children":
                    spawn += i.get("spawn", [])
            chosen["spawn"] = spawn
        return chosen

    async def commit_boundary(self):
        st = self.state
        n = st.current["step"]
        dur = time.monotonic() - self.step_t0 if self.step_t0 else 0
        step_ev = ev("step.completed", {"step": n, "duration": round(dur, 3)}, actor="system", step=n)
        intent = self.resolve_intents()
        appended = []
        with self.store.tx() as tx:
            if intent is not None:
                pre = [step_ev]
                if intent["kind"] == "switch_mode":
                    pre.append(ev("mode.changed", {"from": st.mode, "to": intent["mode"], "reason": intent.get("why")},
                                  actor="system", step=n))
                try:
                    appended = self.committer.apply(tx, self.task_id, st, self.role, intent, kind=EXECUTION,
                                                    fence=self.fence, step=n,
                                                    caused_by=[intent.get("event")] if intent.get("event") else None,
                                                    pre_events=pre)
                except Rejected as e:
                    platform_log.log("rejected", task_id=self.task_id, intent=intent, error=str(e))
                    intent = None
            if intent is None:
                appended = tx.append(self.task_id, [step_ev], kind=EXECUTION, fence=self.fence)
                for x in appended:
                    reduce(st, x)
        self.lease.set_seq(st.last_seq)
        for x in appended:  # fault-injection points after the boundary transaction committed
            faults.after_append(x)
