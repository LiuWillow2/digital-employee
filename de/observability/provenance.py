"""Provenance (DESIGN §12.1): walk the caused_by DAG from a conclusion back to decisions."""
from __future__ import annotations

import json
import re

from ..runtime.commit import load_state


def _desc(p, e) -> str:
    pl = e.payload
    t = e.type
    if t == "source.registered":
        return f"source.registered {pl['source_id']} 「{pl.get('title', '')[:50]}」 {pl.get('url')}"
    if t == "note.created":
        return f"note.created {pl['note_id']} ← {pl['source_id']}：{'；'.join(pl.get('claims', []))[:80]}"
    if t == "tool.invoked":
        return f"tool.invoked {pl['name']}({json.dumps(pl.get('args'), ensure_ascii=False)[:80]}) 第{e.step}步"
    if t == "llm.responded":
        return f"llm.responded 第{e.step}步 模型理由：「{(pl.get('text') or '')[:120]}」"
    if t == "llm.requested":
        m = pl.get("context_manifest") or {}
        return f"llm.requested 第{e.step}步 当时上下文：plan v{m.get('plan_version')}, notes={m.get('notes', [])[:8]}, steps={m.get('steps')}"
    if t == "subagent.finished":
        return f"subagent.finished 子任务 {pl.get('child_task_id')}（笔记内联）"
    if t == "artifact.written":
        return f"artifact.written {pl['path']} v{pl['version']}"
    return f"{t} {json.dumps(pl, ensure_ascii=False)[:80]}"


def chain(p, start_ids: list[str], max_depth: int = 12) -> list[str]:
    out, seen = [], set()

    def walk(eid, depth):
        if eid in seen or depth > max_depth:
            return
        seen.add(eid)
        e = p.store.event_by_id(eid)
        if not e:
            return
        out.append("  " * depth + "└─ " + _desc(p, e))
        causes = list(e.caused_by)
        if e.type == "llm.responded":  # step context: the request with its manifest
            causes = causes or []
        if e.type == "tool.invoked" and not causes:
            pass
        for c in causes:
            walk(c, depth + 1)
        if e.type == "llm.requested":
            m = e.payload.get("context_manifest") or {}
            if m.get("plan_version"):
                pass
        if e.type == "subagent.finished":
            # follow into the child stream (if still present) for the original note
            for n in e.payload.get("notes", [])[:1]:
                for ce in p.store.events(e.payload["child_task_id"]):
                    if ce.type == "note.created" and ce.payload.get("note_id") == n.get("note_id"):
                        walk(ce.id, depth + 1)
    for s in start_ids:
        walk(s, 0)
    return out


def why(p, tid: str, cite: str | None = None, note: str | None = None, line: int | None = None) -> str:
    st = load_state(p, tid)
    out = []
    if line is not None:
        path = (st.task.get("deliverable") or {}).get("path") or "report.md"
        a = st.artifacts.get(path)
        if not a:
            return "没有交付物"
        lines = p.blobs.get_text(a["blob"]).splitlines()
        if not 1 <= line <= len(lines):
            return f"行号超出范围（共 {len(lines)} 行）"
        text = lines[line - 1]
        out.append(f"第 {line} 行：{text}")
        out += chain(p, [a["event"]], max_depth=4)
        for s in dict.fromkeys(re.findall(r"\[(S\d+)\]", text)):
            out.append(f"\n引用 {s}：")
            out.append(why(p, tid, cite=s))
        return "\n".join(out)
    if cite:
        s = st.sources.get(cite)
        if not s:
            return f"来源 {cite} 不存在"
        notes = [n for n in st.notes.values() if n["source_id"] == cite]
        for n in notes[:3]:
            out.append(f"支撑笔记 {n['note_id']}（{n.get('origin', 'agent')}）：引用原文「{n['quotes'][0][:80]}」")
            out += chain(p, [n["event"]])
        if not notes:
            out.append("（该来源没有笔记）")
            out += chain(p, [s["event"]])
        return "\n".join(out)
    if note:
        n = st.notes.get(note)
        if not n:
            return f"笔记 {note} 不存在"
        return "\n".join(chain(p, [n["event"]]))
    return "需要 --cite / --note / --line 之一"
