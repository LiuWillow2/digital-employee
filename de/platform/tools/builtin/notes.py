"""Structured notes (DESIGN §7.3): claim + verbatim quotes + locator, verified against the source text."""
from __future__ import annotations

import re

from ..registry import IDEMPOTENT, PURE, ToolError, ToolResult, obj, tool
from .sources import source_text


def _norm(s: str) -> str:
    return re.sub(r"\s+", "", s).lower()


@tool("save_note", "保存一条结构化笔记：论断 + 原文引用（必须逐字出现在来源中）+ 位置 + 置信度。",
      obj({"source_id": {"type": "string"},
           "claims": {"type": "array", "items": {"type": "string"}},
           "quotes": {"type": "array", "items": {"type": "string"}},
           "locator": {"type": "string"},
           "confidence": {"type": "string", "enum": ["high", "medium", "low"]},
           "plan_items": {"type": "array", "items": {"type": "string"}},
           "topics": {"type": "array", "items": {"type": "string"}}},
          ["source_id", "claims", "quotes"]), effect=IDEMPOTENT, permissions=("workspace.write",))
async def save_note(args, ctx):
    key = ctx.call.get("key")
    for nid, n in ctx.state.notes.items():  # idempotent replay
        if key and n.get("key") == key:
            return ToolResult(True, f"笔记 {nid} 已保存", data={"note_id": nid})
    text = _norm(source_text(ctx, args["source_id"]))
    quotes = [q for q in args.get("quotes", []) if q.strip()]
    if not quotes:
        raise ToolError("no_quote", "至少需要一条原文引用")
    bad = [q for q in quotes if _norm(q) not in text]
    if bad:
        raise ToolError("quote_not_found", f"以下引用未在 {args['source_id']} 原文中找到：{bad[:3]}",
                        hint="引用必须逐字摘自原文；先用 search_source 定位原句")
    nid = ctx.state.next_id("N", ctx.state.notes)
    src = ctx.state.sources[args["source_id"]]
    ctx.emit("note.created", {"note_id": nid, "source_id": args["source_id"], "claims": args["claims"],
                              "quotes": quotes, "locator": args.get("locator", ""),
                              "confidence": args.get("confidence", "medium"), "plan_items": args.get("plan_items", []),
                              "topics": args.get("topics", []), "key": key},
             caused_by=[src.get("event")])
    return ToolResult(True, f"已保存笔记 {nid}（来源 {args['source_id']}）", data={"note_id": nid})


@tool("get_notes", "查看笔记。可按 ids、关键词 query 或 plan_item 过滤。",
      obj({"ids": {"type": "array", "items": {"type": "string"}}, "query": {"type": "string"},
           "plan_item": {"type": "string"}}), effect=PURE, max_result_chars=8000)
async def get_notes(args, ctx):
    notes = ctx.state.notes
    sel = list(notes.values())
    if args.get("ids"):
        sel = [notes[i] for i in args["ids"] if i in notes]
    if args.get("plan_item"):
        sel = [n for n in sel if args["plan_item"] in (n.get("plan_items") or [])]
    if args.get("query"):
        q = args["query"].lower()
        sel = [n for n in sel if q in (" ".join(n["claims"] + n["quotes"] + n.get("topics", []))).lower()]
    if not sel:
        return "没有匹配的笔记"
    out = []
    for n in sel[:40]:
        out.append(f"{n['note_id']} [{n['source_id']}] ({n.get('confidence')}) " + "；".join(n["claims"]) +
                   "\n   引用：" + " | ".join(q[:160] for q in n["quotes"]))
    return "\n".join(out)
