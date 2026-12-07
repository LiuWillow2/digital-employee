"""Compactor (DESIGN §6.4): summaries replace process narration, never notes."""
from __future__ import annotations

from .context import est_tokens
from .llm_util import internal_call

COMPACT_SYSTEM = ("把下面这段 Agent 执行轨迹压缩成结构化进展摘要：做了什么、发现了什么（引用笔记/来源编号）、"
                  "放弃了什么及原因、悬而未决的问题。事实性发现已保存在笔记中，摘要只记录过程。")


class Compactor:
    def __init__(self, runner):
        self.r = runner

    async def maybe_compact(self, force: bool = False):
        r = self.r
        st = r.state
        pol = r.role.spec["context_policy"]
        covered = st.summaries[-1]["upto_step"] if st.summaries else 0
        recent = [s for s in st.trajectory if s["step"] > covered]
        keep = pol.get("recent_steps_min", 4)
        if len(recent) <= keep + 1:
            return
        size = est_tokens(str(recent))
        if not force and size < pol.get("compaction_trigger_tokens", 24000):
            return
        old = recent[:-keep]
        unnoted = sum(1 for s in old for c in s["calls"] if c["name"] in ("fetch_url", "read_source") and c.get("ok"))
        text = "\n".join(f"[第{s['step']}步] {s.get('text', '')[:200]} | " +
                         "; ".join(f"{c['name']}({(c.get('args') or '')[:80]})→{(c.get('result') or '')[:160]}"
                                   for c in s["calls"]) for s in old)
        summary = await internal_call(r, "compact", "light", COMPACT_SYSTEM, text, {"steps": old})
        r.emit("context.compacted", {"upto_step": old[-1]["step"], "summary": summary,
                                     "covered": [old[0]["step"], old[-1]["step"]], "tokens_before": size,
                                     "tokens_after": est_tokens(summary), "reads_in_range": unnoted})
