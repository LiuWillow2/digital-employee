"""VerifyPipeline (DESIGN §8.4, §8.5) + IssueTracker (§9.3): the L3 acceptance loop.

verify phase step:
  1. re-check every `addressed` issue individually (validator re-run or critic on the diff) -> verified / reopened
  2. deterministic validators (runtime built-ins + role plugins) -> issues (origin=validator)
  3. acceptance criteria checks (structure / role checkers / llm via critic) -> acceptance.checked + issues
  4. critic review against the rubric (optional per role)
  -> intent: deliver | revise   (rounds and budget bound the loop)
"""
from __future__ import annotations

import asyncio
import hashlib
import json

from .llm_util import internal_json

CRITIC_SYSTEM = """你是独立评审，不共享执行者的上下文。只根据：任务目标、验收清单、评审标准（rubric）、交付物、笔记索引，
逐条判定 llm 类验收条目（先列证据再下结论），并指出交付物的具体问题。
输出：{"results":[{"criterion_id":"C1","status":"pass|fail","evidence":"..."}],
"issues":[{"description":"...","severity":"blocker|major|minor","location":"章节或段落","criterion_id":"C1 或 null","needs_research":false}]}"""

VERIFY_SYSTEM = """你复核一个问题单是否已被真正解决。只看原问题、执行者的说明与交付物当前内容。
输出：{"resolved": true|false, "reason": "..."}"""


class VerifyCtx:
    """What checkers / validators may use (no lifecycle access)."""

    def __init__(self, runner):
        self.r = runner
        self.role = runner.role
        self.state = runner.state
        self.blobs = runner.blobs

    def deliverable_text(self) -> str:
        a = self.r.state.artifacts.get(self.role.deliverable_path)
        return self.blobs.get_text(a["blob"]) if a else ""

    async def llm_json(self, purpose: str, tier: str, system: str, user: str, meta: dict | None = None):
        return await internal_json(self.r, purpose, tier, system, user, meta)

    def source_text(self, sid: str) -> str:
        s = self.r.state.sources.get(sid)
        return self.blobs.get_text(s["content_blob"]) if s else ""


def _key(f: dict) -> str:
    return f.get("check") or ("desc:" + hashlib.sha256(f["description"].encode()).hexdigest()[:10])


class VerifyPipeline:
    def __init__(self, runner):
        self.r = runner

    @property
    def ctx(self) -> VerifyCtx:
        return VerifyCtx(self.r)

    # ---------------------------------------------------------------- issues
    def _open_issue(self, f: dict, origin: str):
        st = self.r.state
        key = _key(f)
        for i in st.issues.values():
            if i.get("check") == key and i["status"] in ("opened", "reopened", "addressed"):
                return None
        iid = st.next_id("I", st.issues)
        self.r.emit("issue.opened", {"issue_id": iid, "origin": origin, "check": key,
                                     "criterion_id": f.get("criterion_id"), "location": f.get("location"),
                                     "description": f["description"], "severity": f.get("severity", "major"),
                                     "needs_research": f.get("needs_research", False)})
        return iid

    async def _validator_findings(self) -> list[dict]:
        st = self.r.state
        ctx = self.ctx
        return self.r.plugins.validate(st, ctx.deliverable_text(), ctx)

    async def _criteria_findings(self) -> tuple[list[dict], list[dict]]:
        """Run non-llm acceptance checkers. Returns (results, findings)."""
        st = self.r.state
        ctx = self.ctx
        results, findings = [], []
        for c in st.acceptance.get("criteria", []):
            if c.get("check") in (None, "llm"):
                continue
            fn = self.r.plugins.checker(c["check"])
            if fn is None:
                results.append({"criterion_id": c["id"], "status": "unknown", "evidence": f"无检查器 {c['check']}"})
                continue
            out = fn(c, st, ctx)
            if asyncio.iscoroutine(out):
                out = await out
            status, evidence = out
            results.append({"criterion_id": c["id"], "status": status, "evidence": evidence})
            if status == "fail":
                findings.append({"check": f"criterion:{c['id']}", "criterion_id": c["id"], "severity": "blocker",
                                 "description": f"验收条目 {c['id']} 未通过：{c['text']}（{evidence}）"})
        return results, findings

    # ---------------------------------------------------------------- steps
    async def recheck_addressed(self):
        st = self.r.state
        addressed = [i for i in st.issues.values() if i["status"] == "addressed"]
        if not addressed:
            return
        prog_keys = None
        for i in addressed:
            if i["origin"] in ("validator", "acceptance"):
                if prog_keys is None:
                    vf = await self._validator_findings()
                    _, cf = await self._criteria_findings()
                    prog_keys = {_key(f): f for f in vf + cf}
                if i["check"] in prog_keys:
                    self.r.emit("issue.reopened", {"issue_id": i["issue_id"], "verifier": "validator",
                                                   "reason": prog_keys[i["check"]]["description"]})
                else:
                    self.r.emit("issue.verified", {"issue_id": i["issue_id"], "verifier": "validator", "reason": "检查通过"})
            else:
                text = self.ctx.deliverable_text()
                user = (f"原问题：{i['description']}（位置：{i.get('location')}）\n执行者说明：{i.get('explanation')}\n"
                        f"改动引用：{i.get('change_ref')}\n交付物当前内容：\n{text[:12000]}")
                res = await internal_json(self.r, "verify_issue", "critic", VERIFY_SYSTEM, user,
                                          {"issue": i, "report": text}) or {}
                ev = "issue.verified" if res.get("resolved") else "issue.reopened"
                self.r.emit(ev, {"issue_id": i["issue_id"], "verifier": "critic", "reason": res.get("reason", "")})

    async def deterministic_only(self) -> list[dict]:
        findings = await self._validator_findings()
        results, cf = await self._criteria_findings()
        if results:
            self.r.emit("acceptance.checked", {"version": self.r.state.acceptance["version"], "results": results})
        self.r.emit("deliverable.validated", {"checks": [_key(f) for f in findings + cf], "passed": not (findings + cf),
                                              "findings": findings + cf})
        for f in findings:
            self._open_issue(f, "validator")
        for f in cf:
            self._open_issue(f, "acceptance")
        return findings + cf

    async def critic(self):
        r = self.r
        st = r.state
        crit = [c for c in st.acceptance.get("criteria", []) if c.get("check") in (None, "llm")]
        text = self.ctx.deliverable_text()
        notes = "\n".join(f"{nid} [{n['source_id']}] " + "；".join(n["claims"])[:150] for nid, n in st.notes.items())
        user = (f"任务目标：{st.task.get('goal')}\n验收清单（只判定这些）：{json.dumps(crit, ensure_ascii=False)}\n"
                f"评审标准：\n{r.role.texts.get('rubric', '无')}\n笔记索引：\n{notes[:6000]}\n\n交付物：\n{text[:30000]}")
        data = await internal_json(r, "critic", "critic", CRITIC_SYSTEM, user,
                                   {"criteria": crit, "report": text, "notes": list(st.notes)}) or {}
        results = [x for x in data.get("results", []) if isinstance(x, dict) and x.get("criterion_id")]
        if results:
            r.emit("acceptance.checked", {"version": st.acceptance["version"], "results": results, "by": "critic"})
        for x in results:
            if x.get("status") == "fail":
                c = next((c for c in crit if c["id"] == x["criterion_id"]), None)
                self._open_issue({"check": f"criterion:{x['criterion_id']}", "criterion_id": x["criterion_id"],
                                  "severity": "blocker", "description": f"验收条目 {x['criterion_id']} 未通过："
                                  f"{c['text'] if c else ''}（{x.get('evidence', '')}）"}, "critic")
        for it in data.get("issues", []) or []:
            if isinstance(it, dict) and it.get("description"):
                self._open_issue(dict(it, severity=it.get("severity", "major")), "critic")

    async def run(self):
        r = self.r
        st = r.state
        cur = st.current or {}
        if any(i.get("kind") in ("deliver", "revise") for i in cur.get("intents", [])):
            return  # recovered step: decision already recorded
        cycle_round = st.review_rounds - st.task.get("cycle_base", 0) + 1
        await self.recheck_addressed()
        await self.deterministic_only()
        if r.role.review.get("enabled"):
            await self.critic()
        blockers = st.open_issues(blocker_only=True)
        unresolved = st.unresolved_issues()
        verdict = "pass" if not blockers else "fail"
        r.emit("review.completed", {"round": st.review_rounds + 1, "cycle_round": cycle_round, "verdict": verdict,
                                    "issue_ids": [i["issue_id"] for i in unresolved], "kind": "machine"})
        max_rounds = r.role.review.get("max_rounds", 2)
        if not blockers:
            r.record_intent({"kind": "deliver", "degraded": False, "open_issues": len(unresolved), "why": "verify passed"})
        elif cycle_round >= max_rounds:
            r.record_intent({"kind": "deliver", "degraded": False, "open_issues": len(unresolved),
                             "why": f"review rounds exhausted ({cycle_round}/{max_rounds})"})
        else:
            r.record_intent({"kind": "revise", "why": f"{len(blockers)} blocker issue(s)"})
