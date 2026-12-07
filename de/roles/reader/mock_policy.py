"""Deterministic test double for the reader sub-agent."""
from __future__ import annotations

from de.roles.researcher.mock_policy import COL_KW, call, parse_goal, sentences


def agent_step(meta, req):
    v = meta["view"]
    brief = meta.get("brief") or {}
    rows, cols = parse_goal(brief.get("parent_goal") or "")
    noted = {n["source_id"] for n in v["notes"].values()}
    for sid in brief.get("source_ids", []):
        if sid in noted or sid not in v["sources"]:
            continue
        src = v["sources"][sid]
        out = []
        for s in sentences(src.get("text", "")):
            topics_c = [c for c in cols if any(k in s for k in COL_KW.get(c, [c[:2]]))]
            topics_r = [r for r in rows if r.lower() in s.lower() or r.lower() in (src.get("title") or "").lower()]
            if topics_c and topics_r:
                out.append(call("save_note", source_id=sid, claims=[f"{topics_r[0]} 的{topics_c[0]}：{s[:50]}"],
                                quotes=[s], locator="正文", confidence="high", topics=topics_r + topics_c))
            if len(out) >= 4:
                break
        if out:
            return f"精读 {sid}，记录 {len(out)} 条笔记。", out
        return f"{sid} 中没有与问题相关的内容。", [call("finish", summary=f"{sid} 无相关内容")]
    return "精读完成。", [call("finish", summary="精读完成")]
