"""Researcher plugins (DESIGN §8 plugin table): everything research-specific lives here, not in the runtime.

progress signals : notes, coverage_ratio, primary_source_ratio, search_hit_rate
checkers         : citation, matrix
validators       : citations_resolve, paragraph_citation, cited_sources_have_notes, flagged_source_citations
failure tags     : retrieval_failure, unsupported_claims
ready rule       : coverage_ratio >= 0.9 -> switch_mode(write)
role tool        : update_coverage
"""
from __future__ import annotations

import re
import time

from de.platform.tools.registry import IDEMPOTENT, ToolError, ToolResult, obj, tool

PROGRESS_METRIC = "notes"
PRIMARY_HINTS = ("docs", "doc.", "github.com", "arxiv.org", "official", "/blog", "developer", "readme", "paper")
CITE = re.compile(r"\[(S\d+)\]")


# ---------------------------------------------------------------- role tool
@tool("update_coverage", "更新覆盖矩阵的一格（行=调研对象，列=维度）。covered 需附笔记 id；not_found 需附已尝试的查询。",
      obj({"row": {"type": "string"}, "col": {"type": "string"},
           "status": {"type": "string", "enum": ["covered", "not_found", "empty"]},
           "note_ids": {"type": "array", "items": {"type": "string"}},
           "tried_queries": {"type": "array", "items": {"type": "string"}}}, ["row", "col", "status"]),
      effect=IDEMPOTENT, permissions=("workspace.write",))
async def update_coverage(args, ctx):
    st = ctx.state
    m = st.acceptance.get("matrix") or {"cols": [], "rows": []}
    if m.get("cols") and args["col"] not in m["cols"]:
        raise ToolError("unknown_col", f"维度 {args['col']} 不在矩阵中：{m['cols']}")
    if args["status"] == "covered":
        bad = [n for n in args.get("note_ids", []) if n not in st.notes]
        if not args.get("note_ids") or bad:
            raise ToolError("bad_notes", f"covered 需要有效的笔记 id（无效：{bad}）")
    if args["status"] == "not_found" and not args.get("tried_queries"):
        raise ToolError("no_queries", "标记 not_found 必须给出尝试过的查询")
    cell = (m.get("cells") or {}).get(f"{args['row']}|{args['col']}")
    if cell and cell["status"] == args["status"] and cell.get("note_ids") == args.get("note_ids", []):
        return "未变化"
    ctx.emit("acceptance.cell_updated", {"row": args["row"], "col": args["col"], "status": args["status"],
                                  "note_ids": args.get("note_ids", []), "tried_queries": args.get("tried_queries", [])})
    return ToolResult(True, f"覆盖矩阵 [{args['row']} × {args['col']}] = {args['status']}；当前覆盖率 "
                            f"{coverage(ctx.state)[0]:.0%}")


# ---------------------------------------------------------------- helpers
def coverage(st) -> tuple[float, int, list[tuple[str, str]]]:
    m = st.acceptance.get("matrix")
    if not m or not m.get("rows") or not m.get("cols"):
        return 0.0, 0, []
    total = len(m["rows"]) * len(m["cols"])
    empty = [(r, c) for r in m["rows"] for c in m["cols"]
             if (m.get("cells") or {}).get(f"{r}|{c}", {}).get("status", "empty") == "empty"]
    return (total - len(empty)) / total, total, empty


def is_primary(src: dict) -> bool:
    u = (src.get("url") or "").lower()
    return src.get("kind") in ("repo", "pdf") or any(h in u for h in PRIMARY_HINTS)


def deliverable(ctx) -> str:
    return ctx.deliverable_text()


def sections(text: str) -> list[tuple[str, str]]:
    out, cur, buf = [], "（开头）", []
    for line in text.splitlines():
        m = re.match(r"^#{1,3}\s+(.+)$", line)
        if m:
            out.append((cur, "\n".join(buf)))
            cur, buf = m.group(1).strip(), []
        else:
            buf.append(line)
    out.append((cur, "\n".join(buf)))
    return out


# ---------------------------------------------------------------- progress signals / verdict / ready / force
def signals(st) -> dict:
    ratio, total, empty = coverage(st)
    srcs = list(st.sources.values())
    noted = {n["source_id"] for n in st.notes.values()}
    return {
        "notes": len(st.notes),
        "sources": len(srcs),
        "coverage_ratio": round(ratio, 3),
        "cells_total": total,
        "cells_empty": len(empty),
        "primary_source_ratio": round(sum(1 for s in srcs if is_primary(s)) / len(srcs), 3) if srcs else 0.0,
        "search_hit_rate": round(len(noted) / len(st.searches), 3) if st.searches else 0.0,
    }


def verdict(sig: dict, history: list[dict], st):
    prev = (history[-1]["metrics"] if history else None) or {}
    if st.mode == "write":
        return None  # builtin rule (artifact versions) handles stalls while writing
    if history and sig["notes"] == prev.get("notes") and sig["coverage_ratio"] == prev.get("coverage_ratio"):
        return "stalled", f"自上次评估以来没有新笔记，覆盖率仍为 {sig['coverage_ratio']:.0%}（空格 {sig['cells_empty']}）"
    if sig["sources"] >= 6 and sig["primary_source_ratio"] < 0.3:
        return "low_quality", f"一手来源占比 {sig['primary_source_ratio']:.0%}"
    return None


def ready(st, sig: dict):
    if st.mode != "explore":
        return None
    if sig["cells_total"] and sig["coverage_ratio"] >= 0.9:
        return {"action": "switch_mode", "mode": "write", "why": f"覆盖率 {sig['coverage_ratio']:.0%}"}
    if not sig["cells_total"] and sig["notes"] >= 10:
        return {"action": "switch_mode", "mode": "write", "why": "无覆盖矩阵且笔记已充足"}
    return None


def force(trigger: str, st):
    ratio, total, empty = coverage(st)
    if trigger in ("at_risk",) or (trigger == "stalled" and total and ratio >= 0.6):
        return {"action": "switch_mode", "mode": "write",
                "text": "停止检索，切换到 write 模式，用现有笔记完成报告；剩余空格标记 not_found 并在局限性中说明。"}
    if trigger == "stalled" and empty:
        r, c = empty[0]
        return {"action": "hint", "text": f"放弃格子「{r} × {c}」：立即用 update_coverage 标记 not_found（附已尝试的查询），"
                                          f"然后推进其他格子。"}
    return {"action": "hint", "text": "换一种检索策略或推进下一个计划项。"}


# ---------------------------------------------------------------- checkers
def check_matrix(criterion, st, ctx):
    m = st.acceptance.get("matrix")
    if not m or not m.get("rows"):
        return "pass", "无覆盖矩阵（目标不是多对象比较）"
    ratio, total, empty = coverage(st)
    if empty:
        return "fail", f"仍有空格：{['×'.join(e) for e in empty[:6]]}"
    text = deliverable(ctx)
    missing = []
    for k, cell in (m.get("cells") or {}).items():
        if cell["status"] == "not_found":
            row = k.split("|")[0]
            if row not in text or not re.search(r"未找到|没有公开|缺乏公开|not found", text):
                missing.append(k.replace("|", "×"))
    if missing:
        return "fail", f"not_found 的格子未在报告中说明：{missing}"
    return "pass", f"{total} 格全部有结论或说明"


CITE_SYSTEM = """判断每个"句子 + 引用来源的原文摘录"对中，摘录是否支持句子中的论断。
输出 {"results":[{"i":0,"verdict":"supported|partial|unsupported","why":"..."}]}"""


async def check_citation(criterion, st, ctx):
    text = deliverable(ctx)
    pairs = []
    for sec, body in sections(text):
        if sec in ("参考文献",):
            continue
        for sent in re.split(r"(?<=[。！？.!?])\s*|\n", body):
            cites = CITE.findall(sent)
            if cites and len(sent) > 10:
                quotes = []
                for sid in cites:
                    quotes += [q for n in st.notes.values() if n["source_id"] == sid for q in n["quotes"]][:3]
                pairs.append({"sentence": sent.strip()[:300], "cites": cites, "quotes": [q[:300] for q in quotes[:4]]})
    if not pairs:
        return "fail", "报告中没有任何引用"
    sample = pairs[:20]
    user = "\n\n".join(f"[{i}] 句子：{p['sentence']}\n摘录：{' | '.join(p['quotes']) or '（该来源没有笔记）'}"
                       for i, p in enumerate(sample))
    data = await ctx.llm_json("citation_check", "light", CITE_SYSTEM, user, {"pairs": sample}) or {}
    res = data.get("results") or []
    uns = [r for r in res if r.get("verdict") == "unsupported"]
    no_notes = [p for p in sample if not p["quotes"]]
    ratio = (len(uns) + len(no_notes)) / len(sample)
    thr = ctx.role.review.get("unsupported_citation_threshold", 0.1)
    detail = f"抽查 {len(sample)} 处引用，不支持 {len(uns)}，引用来源无笔记 {len(no_notes)}（比例 {ratio:.0%}，阈值 {thr:.0%}）"
    return ("pass" if ratio <= thr else "fail"), detail


CHECKERS = {"matrix": check_matrix, "citation": check_citation}


# ---------------------------------------------------------------- validators
def v_citations_resolve(st, text, ctx):
    bad = sorted({s for s in CITE.findall(text) if s not in st.sources})
    return [{"check": "citations_resolve", "severity": "blocker",
             "description": f"引用了不存在的来源 {bad}", "location": "全文"}] if bad else []


def v_paragraph_citation(st, text, ctx):
    """Factual paragraphs need citations. Exempt: configured sections *and their subsections*, and paragraphs
    explicitly labelled as inference (the rubric asks to separate facts from inference)."""
    exempt = set(ctx.role.deliverable.get("citation_exempt_sections", []))
    out, stack = [], []  # heading stack: [(level, title)]
    parts = re.split(r"(?m)^(#{1,4})\s+(.+)$", text)
    body0, rest = parts[0], parts[1:]
    for i in range(0, len(rest), 3):
        level, title, body = len(rest[i]), rest[i + 1].strip(), rest[i + 2]
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, title))
        if any(e in t for _, t in stack for e in exempt):
            continue
        for para in re.split(r"\n\s*\n", body):
            q = para.strip()
            if len(q) < 40 or q.startswith(("|", ">")):
                continue
            if re.match(r"^[*_]*\s*(推断|推测|判断|观点|inference)", q, re.I):
                continue
            if not CITE.search(q):
                out.append({"check": f"paragraph_citation:{title}:{q[:12]}", "severity": "blocker", "location": title,
                            "description": f"「{title}」中的段落没有引用：{q[:60]}…"})
    return out


def v_cited_sources_have_notes(st, text, ctx):
    noted = {n["source_id"] for n in st.notes.values()}
    bad = sorted({s for s in CITE.findall(text) if s in st.sources and s not in noted})
    return [{"check": "cited_sources_have_notes", "severity": "major", "location": "全文",
             "description": f"引用的来源 {bad} 没有任何笔记（可能只看了标题）"}] if bad else []


def v_flagged_sources(st, text, ctx):
    out = []
    for s in sorted(set(CITE.findall(text))):
        flags = (st.sources.get(s) or {}).get("flags") or []
        if flags:
            out.append({"check": f"flagged_source:{s}", "severity": "major", "location": "全文",
                        "description": f"引用了被标记为 {flags} 的来源 {s}，请替换为可靠来源或说明理由"})
    return out


VALIDATORS = [v_citations_resolve, v_paragraph_citation, v_cited_sources_have_notes, v_flagged_sources]


# ---------------------------------------------------------------- failure tags / rendering
def failure_tags(st) -> list[str]:
    tags = []
    m = st.acceptance.get("matrix") or {}
    bad = [c for c in (m.get("cells") or {}).values() if c["status"] in ("not_found", "empty")]
    if len(bad) >= 2 or (len(st.searches) >= 5 and signals(st)["search_hit_rate"] < 0.2):
        tags.append("retrieval_failure")
    for c in st.acceptance.get("criteria", []):
        if c.get("check") == "citation" and st.acceptance.get("results", {}).get(c["id"], {}).get("status") == "fail":
            tags.append("unsupported_claims")
    return tags


def render_deliverable(text: str, st, ctx) -> str:
    """References are generated by the system from registered sources (no fabricated URLs, §8.4 #5)."""
    body = re.split(r"\n#{1,3}\s*参考文献\s*\n", text)[0].rstrip()
    cited = []
    for s in CITE.findall(body):
        if s not in cited:
            cited.append(s)
    lines = []
    for s in cited:
        src = st.sources.get(s)
        if not src:
            continue
        date = time.strftime("%Y-%m-%d", time.localtime(src.get("fetched_at") or time.time()))
        lines.append(f"- [{s}] {src.get('title') or ''} — {src.get('url')}（获取于 {date}）")
    if lines:
        body += "\n\n## 参考文献\n\n" + "\n".join(lines) + "\n"
    return body


def render_working_memory(st) -> str:
    m = st.acceptance.get("matrix")
    if not m or not m.get("cols"):
        return ""
    ratio, total, empty = coverage(st)
    rows = m.get("rows") or []
    head = "| 对象 | " + " | ".join(m["cols"]) + " |\n|---|" + "---|" * len(m["cols"])
    body = []
    for r in rows:
        cells = []
        for c in m["cols"]:
            cell = (m.get("cells") or {}).get(f"{r}|{c}") or {"status": "empty"}
            cells.append({"covered": "✓" + ",".join(cell.get("note_ids", [])[:3]), "not_found": "未找到",
                          "empty": "·"}[cell["status"]])
        body.append(f"| {r} | " + " | ".join(cells) + " |")
    note = "（行尚未确定：用 update_coverage 写入调研对象）" if not rows else f"覆盖率 {ratio:.0%}"
    return f"## 覆盖矩阵 {note}\n" + head + ("\n" + "\n".join(body) if body else "")


def view(st) -> dict:
    ratio, total, empty = coverage(st)
    return {"coverage_ratio": ratio, "empty_cells": empty}
