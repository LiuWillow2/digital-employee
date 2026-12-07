"""Rebuild every projection from the authoritative event streams (DESIGN §2.2, `de rebuild`)."""
from __future__ import annotations

import json

from .lifecycle import Lifecycle
from .tools.quality import chunk


def rebuild(p, task_id: str | None = None) -> dict:
    from ..runtime.state import fold
    ids = [task_id] if task_id else [r["id"] for r in p.store.tasks()]
    stats = {"tasks": 0, "outcomes": 0, "chunks": 0, "memory": 0}
    with p.store.tx() as tx:
        for tid in ids:
            st = fold(p.store.events(tid))
            lc = Lifecycle.from_dict(st.lc)
            row = tx.task(tid)
            if row is None:
                continue
            tx.conn.execute("UPDATE tasks SET status=?, phase=?, mode=?, wait_reason=?, resume_to=?, lifecycle=? WHERE id=?",
                            (lc.status, lc.phase, lc.mode, lc.wait_reason, lc.resume_to, json.dumps(lc.to_dict()), tid))
            tx.conn.execute("DELETE FROM snapshots WHERE task_id=?", (tid,))
            tx.conn.execute("DELETE FROM corpus_fts WHERE task_id=?", (tid,))
            for sid, s in st.sources.items():
                if p.blobs.exists(s["content_blob"]):
                    ch = chunk(p.blobs.get_text(s["content_blob"]))
                    tx.index_chunks(tid, sid, ch)
                    stats["chunks"] += len(ch)
            if st.outcome:
                o = st.outcome
                tx.upsert_outcome({"task_id": tid, "role": row["role"], "goal": row["goal"][:300],
                                   "final_status": o["final_status"], "reason": o.get("reason"),
                                   "failure_tags": json.dumps(o.get("failure_tags", [])),
                                   "criteria_pass_rate": (o.get("acceptance_summary") or {}).get("pass_rate"),
                                   "issues_opened": (o.get("issues") or {}).get("opened"),
                                   "issues_verified": (o.get("issues") or {}).get("verified"),
                                   "human_verdict": o.get("human_verdict"), "human_rating": o.get("human_rating"),
                                   "cost": o.get("cost"), "duration_s": None, "ended_at": row["updated_at"]})
                stats["outcomes"] += 1
            stats["tasks"] += 1
        if task_id is None:
            tx.conn.execute("DELETE FROM memory_index")
            streams = [r["stream_id"] for r in tx.conn.execute("SELECT DISTINCT stream_id FROM events WHERE stream_id LIKE 'memory:%'")]
            for s in streams:
                for e in p.store.events(s):
                    pl = e.payload
                    if e.type == "memory.written":
                        tx.conn.execute("INSERT OR REPLACE INTO memory_index VALUES(?,?,?,?,0)",
                                        (pl["scope"], pl["entry_id"], pl["text"], pl.get("source_task_id")))
                        stats["memory"] += 1
                    elif e.type == "memory.revoked":
                        tx.conn.execute("UPDATE memory_index SET revoked=1 WHERE scope=? AND entry_id=?",
                                        (pl["scope"], pl["entry_id"]))
    return stats


def materialize(p, task_id: str, at_seq: int | None = None, out_dir=None):
    """Render workspace files from events at any version (§11.3)."""
    from pathlib import Path
    from ..runtime.state import fold
    st = fold(p.store.events(task_id, until_seq=at_seq))
    d = Path(out_dir) if out_dir else p.workspace(task_id) / (f"at_{at_seq}" if at_seq else "materialized")
    (d / "notes").mkdir(parents=True, exist_ok=True)
    (d / "sources").mkdir(parents=True, exist_ok=True)
    (d / "plan.md").write_text(f"# 计划 v{st.plan['version']}\n\n" + "\n".join(
        f"- [{i.get('status')}] {i.get('id')} {i.get('title')}" for i in st.plan["items"]), encoding="utf-8")
    for nid, n in st.notes.items():
        (d / "notes" / f"{nid}.md").write_text(
            f"# {nid} ← {n['source_id']}\n\n" + "\n".join(f"- {c}" for c in n["claims"]) + "\n\n" +
            "\n".join(f"> {q}" for q in n["quotes"]) + f"\n\n位置：{n.get('locator')}  置信度：{n.get('confidence')}\n",
            encoding="utf-8")
    for sid, s in st.sources.items():
        (d / "sources" / f"{sid}.md").write_text(f"# {sid} {s.get('title')}\n{s.get('url')}\n\n" +
                                                 p.blobs.get_text(s["content_blob"]), encoding="utf-8")
    for path, a in st.artifacts.items():
        f = d / path
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(p.blobs.get_text(a["blob"]), encoding="utf-8")
    return d
